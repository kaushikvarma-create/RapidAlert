"""`python3 -m backend.cli doctor --offline [--site DIR]`: read-only checks of an installation that need
neither root nor a running backend.

--site DIR checks the tree at DIR laid out as the source tree (DIR/config, DIR/data, DIR/.env, DIR/scripts);
without it, the locations of the path resolver (backend/core/paths.py).

What it looks at, in this order: the platform (machine, operating system, board release, Python, free
disk), the Python packages (found by name, none is imported), the GStreamer elements (by plugin file),
the ports of the system (who listens, read from the kernel's tables; no connection is made), the GPU
slices (`nvidia-smi -L`), the container runtime's settings file (read), the host copies of the guard
scripts against the tree's copies, the settings file (would the backend use it), every ${NAME} in
cameras.json against the secrets file (names only, never a value), the secrets file's mode, the database
(opened read-only with mode=ro; only sqlite_master and the schema version are read), the calibrated
settings (printed).

It changes nothing: no file is written, no service or container is started, stopped or asked, no
model server and no route of the backend is called (not /api/health/vlm, /api/vlm/health,
/api/vlm/probe or /api/vlm/containers), and the remote-desktop tool is never asked for its status.
The two programs it runs go through the platform runner. Exit 1 when a check FAILs, else 0.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

OK, INFO, WARN, FAIL = "OK", "INFO", "WARN", "FAIL"
PORTS = (7000, 8000, 8001, 8554, 8888, 8889, 9997, 1935, 8100, 8101)
# (module, distributions it may come from, needed by the backend)
PACKAGES: Tuple[Tuple[str, Tuple[str, ...], bool], ...] = (
    ("fastapi", ("fastapi",), True),
    ("uvicorn", ("uvicorn",), True),
    ("pydantic", ("pydantic",), True),
    ("jinja2", ("Jinja2", "jinja2"), True),
    ("weasyprint", ("weasyprint",), True),
    ("aiohttp", ("aiohttp",), True),
    ("httpx", ("httpx",), True),
    ("requests", ("requests",), True),
    ("yaml", ("PyYAML",), True),
    ("numpy", ("numpy",), True),
    ("cv2", ("opencv-python", "opencv-contrib-python", "opencv-python-headless"), True),
    ("torch", ("torch",), True),
    ("transformers", ("transformers",), True),
    ("gi", ("PyGObject",), False),
)
# The calibrated keys of system.json (the same list as tools/contract/calibration_from_source.py, which a
# test compares); `[]` means every item of the list.
CALIBRATED_SETTINGS: Tuple[str, ...] = (
    "max_concurrency",
    "vllm_endpoints[].max_concurrent",
    "vllm_endpoints[].queue_depth",
    "dino_major_threshold", "dino_minor_threshold", "scene_threshold", "default_threshold",
    "vllm_max_seqs", "vllm_max_model_len",
    "vlm_frame_width", "vlm_frame_quality",
)
_NAME = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

Line = Tuple[str, str, str]           # (status, check, detail)


# ── the checks; each returns lines ────────────────────────────────

def check_platform(layout: Any, root: Path) -> List[Line]:
    from backend.platform.thor import host_facts

    python = ".".join(str(n) for n in sys.version_info[:3])
    release = host_facts.board_release(root)
    lines = [
        (INFO, "machine", host_facts.machine()),
        (INFO, "operating system", host_facts.os_name(root) or "unknown"),
        (INFO if release else WARN, "board release", release or "not found"),
        (OK if sys.version_info[:2] >= (3, 10) else FAIL, "python", python),
    ]
    try:
        usage = shutil.disk_usage(str(layout.data_dir if layout.data_dir.exists() else layout.code_root))
        lines.append((INFO, "free disk", f"{usage.free / 1e9:.1f} GB free of {usage.total / 1e9:.1f} GB"))
    except OSError as exc:
        lines.append((WARN, "free disk", str(exc)))
    return lines


def check_packages(find_spec: Optional[Callable[[str], Any]] = None,
                   version_of: Optional[Callable[[str], str]] = None) -> List[Line]:
    """Each package found by name (importlib.util.find_spec: nothing is imported) and its version."""
    import importlib.metadata
    import importlib.util

    find_spec = find_spec or importlib.util.find_spec
    version_of = version_of or importlib.metadata.version
    lines: List[Line] = []
    for module, dists, needed in PACKAGES:
        try:
            spec = find_spec(module)
        except (ImportError, ValueError):
            spec = None
        if spec is None:
            lines.append((FAIL if needed else WARN, f"package {module}", "not found"))
            continue
        version = "version unknown"
        for dist in dists:
            try:
                version = version_of(dist)
                break
            except Exception:           # importlib.metadata.PackageNotFoundError
                continue
        lines.append((OK, f"package {module}", version))
    return lines


def check_gstreamer(root: Path, environ: Optional[Mapping[str, str]] = None) -> List[Line]:
    from backend.platform.thor import host_facts

    return [(OK, f"gstreamer {element}", str(path)) if path else (WARN, f"gstreamer {element}", "plugin file not found")
            for element, path in host_facts.gst_elements(root, environ).items()]


def check_ports(root: Path) -> List[Line]:
    from backend.platform.thor import host_facts

    held = host_facts.listening_ports(PORTS, root)
    return [(INFO, f"port {port}", ("listening: " + ", ".join(holders)) if holders else "free")
            for port, holders in held.items()]


def check_gpu_and_host(layout: Any, root: Path, runner: Any) -> List[Line]:
    from backend.platform.thor import host_facts

    lines: List[Line] = []
    count, listing = host_facts.gpu_slices(runner)
    lines.append((INFO, "GPU slices", f"{count} listed") if count is not None else (WARN, "GPU slices", listing or "no listing"))
    runtime = host_facts.container_runtime_registered(root)
    lines.append((OK, "container runtime", "GPU runtime registered") if runtime
                 else (WARN, "container runtime", "settings file absent or unreadable" if runtime is None
                       else "GPU runtime not registered"))
    for label, installed, state in host_facts.host_copies(layout.scripts_dir, root):
        lines.append((OK if state == "same" else (INFO if state == "not installed" else WARN),
                      f"host copy: {label}", f"{installed}: {state}"))
    return lines


def check_settings(layout: Any) -> Tuple[List[Line], Optional[Any]]:
    from backend.cli.config_cmd import check_file

    path = layout.config_dir / "system.json"
    settings, why = check_file(path)
    if settings is None:
        return [(FAIL, "settings", f"{path}: {why}")], None
    return [(OK, "settings", f"{path}" + ("" if path.exists() else " (missing: defaults)"))], settings


def check_placeholders(layout: Any, environ: Optional[Mapping[str, str]] = None) -> List[Line]:
    """Every ${NAME} of cameras.json has a value in the secrets file or the environment (names only)."""
    import json
    from backend.core import paths

    environ = os.environ if environ is None else environ
    cameras_path = layout.config_dir / "cameras.json"
    try:
        cameras = json.loads(cameras_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [(INFO, "camera placeholders", f"{cameras_path} absent")]
    except (OSError, ValueError) as exc:
        return [(FAIL, "camera placeholders", f"{cameras_path} unreadable: {type(exc).__name__}")]
    try:
        known = paths.parse_env_text(layout.env_file.read_text(encoding="utf-8"))
    except OSError:
        known = {}
    names = sorted(set(_NAME.findall(json.dumps(cameras))))
    missing = [n for n in names if not (known.get(n) or environ.get(n))]
    if missing:
        return [(FAIL, "camera placeholders", f"no value for {', '.join(missing)} (of {len(names)} names)")]
    return [(OK, "camera placeholders", f"{len(names)} names, every one has a value")]


def check_secrets_mode(layout: Any) -> List[Line]:
    try:
        mode = layout.env_file.stat().st_mode & 0o777
    except FileNotFoundError:
        return [(WARN, "secrets file", f"{layout.env_file} absent")]
    except OSError as exc:
        return [(WARN, "secrets file", str(exc))]
    if mode & 0o077:
        return [(WARN, "secrets file", f"{layout.env_file} mode {mode:04o}: readable by others (0600 expected)")]
    return [(OK, "secrets file", f"{layout.env_file} mode {mode:04o}")]


def check_database(layout: Any) -> List[Line]:
    """Opened read-only (mode=ro); only sqlite_master and the schema version are read. No integrity
    check (the file can be several GB) and no table is read."""
    import sqlite3
    from urllib.parse import quote

    path = layout.database_path
    if not path.is_file():
        return [(WARN, "database", f"{path} absent")]
    try:
        conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=2.0)
        try:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return [(FAIL, "database", f"{path}: {exc}")]
    return [(OK, "database", f"{path}: opens read-only, {len(tables)} tables, schema version {version}")]


def check_report_paths() -> List[Line]:
    return [(INFO, "stored report paths", "not checked offline: it would read the reports table, and this "
                                          "command reads no table of the database")]


def calibrated_values(settings: Any) -> List[Line]:
    if settings is None:
        return [(WARN, "calibrated values", "not shown: the settings file would be refused")]
    data = settings.model_dump()
    lines: List[Line] = []
    for key in CALIBRATED_SETTINGS:
        if "[]." in key:
            outer, inner = key.split("[].", 1)
            value: Any = [item.get(inner) for item in data.get(outer) or [] if isinstance(item, dict)]
        else:
            value = data.get(key)
        lines.append((INFO, f"calibrated {key}", repr(value)))
    return lines


# ── running them ──────────────────────────────────────────────────

def site_layout(site: Optional[Path]) -> Any:
    from backend.core import paths

    if site is None:
        return paths.layout()
    site = Path(site).resolve()
    return paths.compute(environ={paths.HOME_VAR: str(site)}, code_root=site)


def run_offline(site: Optional[Path], runner: Any, root: Path, environ: Optional[Mapping[str, str]] = None,
                out: Callable[[str], None] = print) -> int:
    layout = site_layout(site)
    out(f"RapidAlert doctor --offline: {layout.code_root}")
    settings_lines, settings = check_settings(layout)
    lines: List[Line] = []
    lines += check_platform(layout, root)
    lines += check_packages()
    lines += check_gstreamer(root, environ)
    lines += check_ports(root)
    lines += check_gpu_and_host(layout, root, runner)
    lines += settings_lines
    lines += check_placeholders(layout, environ)
    lines += check_secrets_mode(layout)
    lines += check_database(layout)
    lines += check_report_paths()
    lines += calibrated_values(settings)
    width = max(len(name) for _status, name, _detail in lines)
    for status, name, detail in lines:
        for i, part in enumerate(str(detail).splitlines() or [""]):
            out(f"[{status:<4}] {name:<{width}}  {part}" if i == 0 else f"       {'':<{width}}  {part}")
    failed = [name for status, name, _detail in lines if status == FAIL]
    warned = sum(1 for status, _name, _detail in lines if status == WARN)
    out(f"{len(failed)} failed, {warned} warnings" + (f": {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


def main(argv: Optional[Sequence[str]] = None, runner: Any = None, root: Optional[Path] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m backend.cli doctor")
    parser.add_argument("--offline", action="store_true", help="only the checks that need no running backend and no root")
    parser.add_argument("--site", type=Path, default=None, help="check the tree at DIR instead of the resolver's locations")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not args.offline:
        print("Only `doctor --offline` exists in this version.", file=sys.stderr)
        return 2
    if runner is None:
        from backend.platform.thor.runner import HostRunner
        runner = HostRunner()
    from backend.platform.thor import host_facts
    return run_offline(args.site, runner, root if root is not None else host_facts.SYSTEM_ROOT)
