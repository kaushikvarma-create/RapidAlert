"""Writes the package lock from what the running backend uses today. Reads only.

    python3 packaging/lock/write_lock.py [--pid N] [--report FILE] [--write]

What goes into the lock:
  1. every installed distribution that owns a file mapped by the backend process
     (/proc/<pid>/maps: the compiled parts that are really loaded);
  2. every distribution that provides a module imported anywhere under backend/
     (found by reading the source, so imports inside functions count too);
  3. everything those distributions declare as a requirement, as far as it is installed.

Each distribution is then put in one of two files by where it is installed:
  requirements.lock   name==version, installed with pip (user site or /usr/local)
  apt-python.txt      Debian package, its version, what it provides: allowed to come from apt

Hashes are not written here. They are added from the wheelhouse when it has been
downloaded (packaging/build.sh), because a hash belongs to a wheel file, not to an
installed copy.

Nothing is imported from backend/, nothing is sent to the process, and no value of the
process environment is printed. Without --write the two files are printed, not written.
The report (origins of the wheels, anything ambiguous or missing) can hold paths of this
machine, so it is written only where --report says and never into the repository.
"""
from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import platform
import subprocess
import sys
from importlib import metadata
from pathlib import Path

try:
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.utils import canonicalize_name
except ImportError:  # pragma: no cover - python3-packaging is part of the base system
    sys.exit("python3-packaging is needed to read requirement lines")

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
LOCK = HERE / "requirements.lock"
APT = HERE / "apt-python.txt"
APT_DIRS = ("/usr/lib/python3/dist-packages",)
SERVER_ARGV = ("uvicorn", "backend.main:app")


# ── the running backend ─────────────────────────────────────────────

def find_backend_pid() -> int:
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        words = [a.decode("utf-8", "replace") for a in argv]
        if all(w in words for w in SERVER_ARGV):
            found.append(int(entry.name))
    if len(found) != 1:
        raise SystemExit(f"expected one running backend, found {len(found)}: give --pid")
    return found[0]


def mapped_files(pid: int) -> set[str]:
    out = set()
    for line in Path(f"/proc/{pid}/maps").read_text().splitlines():
        parts = line.split(None, 5)
        if len(parts) == 6 and parts[5].startswith("/"):
            out.add(parts[5].removesuffix(" (deleted)"))
    return out


def path_settings_of(pid: int) -> list[str]:
    """Names (never values) of the Python path settings in the process environment."""
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return ["environment not readable"]
    names = {item.split(b"=", 1)[0].decode("ascii", "replace") for item in raw if item}
    return sorted(names & {"PYTHONPATH", "PYTHONNOUSERSITE", "PYTHONHOME", "VIRTUAL_ENV"})


# ── installed distributions ─────────────────────────────────────────

def site_of(dist: metadata.Distribution) -> str:
    return str(Path(str(dist._path)).parent)  # the directory holding the *.dist-info


def all_distributions() -> dict[str, metadata.Distribution]:
    """First hit on sys.path per name: the copy an import would get."""
    out: dict[str, metadata.Distribution] = {}
    for dist in metadata.distributions():
        name = dist.metadata["Name"]
        if name:
            out.setdefault(canonicalize_name(name), dist)
    return out


def file_owners(dists: dict[str, metadata.Distribution]) -> dict[str, set[str]]:
    owners: dict[str, set[str]] = {}
    for name, dist in dists.items():
        for item in dist.files or ():
            try:
                full = os.path.realpath(dist.locate_file(item))
            except OSError:
                continue
            owners.setdefault(full, set()).add(name)
    return owners


def imported_top_levels(root: Path) -> set[str]:
    names: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            raise SystemExit(f"{path}: {exc}")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return {n for n in names if n not in sys.stdlib_module_names and n != "backend"}


def requirements_of(dist: metadata.Distribution) -> list[str]:
    out = []
    for line in dist.requires or ():
        try:
            req = Requirement(line)
        except InvalidRequirement:
            continue
        if req.marker is None or req.marker.evaluate({"extra": ""}):
            out.append(canonicalize_name(req.name))
    return out


def debian_owner(path: str) -> str | None:
    done = subprocess.run(["dpkg", "-S", path], capture_output=True, text=True)
    if done.returncode != 0 or not done.stdout.strip():
        return None
    return done.stdout.split(":", 1)[0].strip()


def debian_version(package: str) -> str:
    done = subprocess.run(["dpkg-query", "-W", "-f=${Version}", package], capture_output=True, text=True)
    return done.stdout.strip() or "?"


def module_file(module: str) -> str | None:
    """Where a top-level module would be loaded from; finding it does not run it."""
    try:
        spec = importlib.util.find_spec(module)
    except (ImportError, ValueError):
        return None
    if spec is None:
        return None
    if spec.origin and spec.origin.startswith("/"):
        return spec.origin
    places = list(spec.submodule_search_locations or ())
    return places[0] if places else None


def top_level_of(path: str) -> str:
    inside = path.split("-packages/", 1)[1]
    return inside.split("/", 1)[0].split(".", 1)[0]


# ── the lock ────────────────────────────────────────────────────────

def collect(pid: int, source_root: Path) -> dict:
    dists = all_distributions()
    owners = file_owners(dists)
    by_module = metadata.packages_distributions()
    notes: list[str] = []
    chosen: dict[str, str] = {}  # name -> why

    # 1. files the process has mapped
    mapped = {os.path.realpath(p) for p in mapped_files(pid)}
    shared: list[tuple[str, set[str]]] = []
    unowned: list[str] = []
    for path in sorted(mapped):
        if "-packages/" not in path:
            continue
        who = owners.get(path)
        if not who:
            unowned.append(path)
        elif len(who) == 1:
            chosen.setdefault(next(iter(who)), "loaded by the backend")
        else:
            shared.append((path, who))
    for path, who in shared:
        if not who & chosen.keys():
            notes.append(f"mapped file owned by several distributions, none otherwise loaded: "
                         f"{path} ({', '.join(sorted(who))})")
    apt: dict[str, set[str]] = {}  # Debian package -> what it provides here
    for path in unowned:
        package = debian_owner(path)
        if package:
            apt.setdefault(package, set()).add(top_level_of(path))
        else:
            notes.append(f"mapped file with no owner: {path}")

    # 2. modules the source imports
    modules = imported_top_levels(source_root)
    not_installed = []
    for module in sorted(modules):
        names = {canonicalize_name(n) for n in by_module.get(module, ())} & dists.keys()
        if not names:
            where = module_file(module)
            package = debian_owner(where) if where else None
            if package:
                apt.setdefault(package, set()).add(module)
            elif where:
                notes.append(f"module {module} is installed with no owner: {where}")
            else:
                not_installed.append(module)
        elif len(names) == 1:
            chosen.setdefault(next(iter(names)), f"imported as {module}")
        elif not names & chosen.keys():
            notes.append(f"module {module} is provided by several distributions and none is "
                         f"loaded: {', '.join(sorted(names))}")

    # 3. declared requirements
    missing: dict[str, list[str]] = {}
    queue = list(chosen)
    while queue:
        name = queue.pop()
        for need in requirements_of(dists[name]):
            if need not in dists:
                missing.setdefault(need, []).append(name)
            elif need not in chosen:
                chosen[need] = f"required by {name}"
                queue.append(need)

    wheels, origins = [], {}
    for name in sorted(chosen):
        dist = dists[name]
        site = site_of(dist)
        shown = dist.metadata["Name"]
        if site in APT_DIRS:
            package = debian_owner(str(dist._path))
            if package:
                apt.setdefault(package, set()).add(shown)
            else:
                notes.append(f"{shown} sits in the apt directory but no Debian package owns it")
        else:
            wheels.append((shown, dist.version))
            origin = {"site": site, "why": chosen[name],
                      "installer": (dist.read_text("INSTALLER") or "").strip()}
            direct = dist.read_text("direct_url.json")
            if direct:
                origin["direct_url"] = json.loads(direct).get("url")
            origins[shown] = origin
    apt_rows = [(package, debian_version(package), ", ".join(sorted(names, key=str.lower)))
                for package, names in sorted(apt.items())]

    return {"wheels": wheels, "apt": apt_rows, "origins": origins, "notes": notes,
            "imported_but_not_installed": not_installed,
            "requirements_not_installed": {k: sorted(v) for k, v in sorted(missing.items())},
            "path_settings_in_process": path_settings_of(pid)}


def lock_text(found: dict) -> str:
    head = ["# Written by packaging/lock/write_lock.py from the running backend. Not edited by hand.",
            f"# python {platform.python_version()}, {platform.machine()}",
            "# Hashes are added from the wheelhouse by packaging/build.sh."]
    return "\n".join(head + [f"{n}=={v}" for n, v in found["wheels"]]) + "\n"


def apt_text(found: dict) -> str:
    head = ["# Written by packaging/lock/write_lock.py. Modules that may come from apt.",
            "# Debian package | version | what it provides"]
    return "\n".join(head + [f"{p} | {v} | {n}" for p, v, n in found["apt"]]) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pid", type=int, help="the backend process (found by its command line if left out)")
    parser.add_argument("--report", type=Path, help="where to write the report (outside the repository)")
    parser.add_argument("--write", action="store_true", help="write the two files instead of printing them")
    args = parser.parse_args(argv)

    if args.report and REPO in args.report.resolve().parents:
        raise SystemExit("the report can hold paths of this machine: write it outside the repository")
    found = collect(args.pid or find_backend_pid(), REPO / "backend")
    if args.report:
        args.report.write_text(json.dumps(found, indent=2) + "\n")
    if args.write:
        LOCK.write_text(lock_text(found))
        APT.write_text(apt_text(found))
    else:
        sys.stdout.write(lock_text(found) + "\n" + apt_text(found))
    print(f"{len(found['wheels'])} pinned, {len(found['apt'])} from apt, {len(found['notes'])} notes, "
          f"{len(found['requirements_not_installed'])} declared requirements not installed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
