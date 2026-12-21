"""
What the doctor and status commands read about this board and its host: release of the board's
software, operating system, GStreamer elements, ports in use, GPU slices, the service unit, the
container runtime's settings and the host copies of the guard scripts.

Everything here only reads. Files are read under `root` (the real host: "/"; tests: a scratch tree);
the two programs (`nvidia-smi -L`, `systemctl show`) go through the runner of
backend/platform/thor/runner.py, so a test replaces it with a fake and sees every command. No
container command is run, nothing is written, nothing is started or stopped.

Importing this module creates and opens nothing.
"""
from __future__ import annotations

import os
import platform
import re
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

SYSTEM_ROOT = Path("/")
LIST_TIMEOUT_SEC = 30.0
UNIT_TIMEOUT_SEC = 10.0
UNIT = "rapidalert"

# GStreamer element -> the plugin file that provides it on this board (found by file, nothing is loaded).
GST_ELEMENTS: Dict[str, str] = {
    "nvurisrcbin": "libnvdsgst_nvurisrcbin.so",
    "nvv4l2h264enc": "libgstnvvideo4linux2.so",
    "nvvideoconvert": "libgstnvvideoconvert.so",
    "x264enc": "libgstx264.so",
}

# Scripts that the setup copies onto the host (scripts/setup_always_on.sh): label, host copy, repository copy.
HOST_COPIES: Tuple[Tuple[str, Tuple[str, ...], str], ...] = (
    ("boot guard", ("usr", "local", "sbin", "rapidalert-boot-guard"), "rapidalert-boot-guard.sh"),
    ("thermal guard", ("usr", "local", "sbin", "rapidalert-thermal-guard"), "rapidalert-thermal-guard.sh"),
    ("GPU slice script", ("usr", "local", "bin", "create-thor-mig.sh"), "create-thor-mig.sh"),
)

_RELEASE = re.compile(r"#\s*R(\d+)\s*\(release\),\s*REVISION:\s*([\d.]+)")
_LISTEN = "0A"


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def board_release(root: Path = SYSTEM_ROOT) -> Optional[str]:
    """The board software release from etc/nv_tegra_release, e.g. 'R39.2.1'; None when absent."""
    text = _read(root / "etc" / "nv_tegra_release")
    match = _RELEASE.search(text or "")
    return f"R{match.group(1)}.{match.group(2)}" if match else None


def os_name(root: Path = SYSTEM_ROOT) -> Optional[str]:
    """PRETTY_NAME of etc/os-release."""
    for line in (_read(root / "etc" / "os-release") or "").splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"')
    return None


def machine() -> str:
    return platform.machine()


def gst_plugin_dirs(root: Path = SYSTEM_ROOT, environ: Optional[Mapping[str, str]] = None) -> List[Path]:
    """Where plugin files are looked for: GST_PLUGIN_PATH and GST_PLUGIN_SYSTEM_PATH, the system folder
    for this machine and its sub-folders, and the folder of the vendor's stream SDK."""
    environ = os.environ if environ is None else environ
    dirs: List[Path] = []
    for var in ("GST_PLUGIN_PATH", "GST_PLUGIN_SYSTEM_PATH"):
        dirs += [Path(p) for p in (environ.get(var) or "").split(os.pathsep) if p]
    system = root / "usr" / "lib" / f"{machine()}-linux-gnu" / "gstreamer-1.0"
    dirs.append(system)
    try:
        dirs += sorted(p for p in system.iterdir() if p.is_dir())
    except OSError:
        pass
    dirs.append(root / "opt" / "nvidia" / "deepstream" / "deepstream" / "lib" / "gst-plugins")
    return dirs


def gst_elements(root: Path = SYSTEM_ROOT, environ: Optional[Mapping[str, str]] = None) -> Dict[str, Optional[Path]]:
    """element -> the plugin file found for it, or None."""
    dirs = gst_plugin_dirs(root, environ)
    found: Dict[str, Optional[Path]] = {}
    for element, file_name in GST_ELEMENTS.items():
        found[element] = next((d / file_name for d in dirs if (d / file_name).is_file()), None)
    return found


def container_runtime_registered(root: Path = SYSTEM_ROOT) -> Optional[bool]:
    """Whether etc/docker/daemon.json registers the `nvidia` runtime; None when the file is absent or
    not JSON. The file is only read."""
    import json

    text = _read(root / "etc" / "docker" / "daemon.json")
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return isinstance(data, dict) and "nvidia" in (data.get("runtimes") or {})


def gpu_slices(runner) -> Tuple[Optional[int], str]:
    """(number of GPU slices `nvidia-smi -L` lists, the listing) or (None, why not)."""
    listed = runner.run(["nvidia-smi", "-L"], timeout=LIST_TIMEOUT_SEC)
    if listed.returncode != 0:
        return None, (listed.stderr or listed.stdout or f"exit {listed.returncode}").strip()[:200]
    lines = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
    return sum(1 for line in lines if line.startswith("MIG ")), "\n".join(lines)


def unit_state(runner, unit: str = UNIT) -> Dict[str, str]:
    """ActiveState, SubState, MainPID and WorkingDirectory of the service unit (`systemctl show`, which
    only reads); {} when systemctl gives no answer."""
    shown = runner.run(["systemctl", "show", unit, "-p", "ActiveState", "-p", "SubState", "-p", "MainPID",
                        "-p", "WorkingDirectory"], timeout=UNIT_TIMEOUT_SEC)
    if shown.returncode != 0:
        return {}
    state: Dict[str, str] = {}
    for line in shown.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            state[key.strip()] = value.strip()
    return state


def host_copies(scripts_dir: Path, root: Path = SYSTEM_ROOT) -> List[Tuple[str, Path, str]]:
    """(label, host copy, 'same' | 'differs' | 'not installed' | 'no repository copy') for each script the
    setup copies onto the host."""
    out: List[Tuple[str, Path, str]] = []
    for label, parts, name in HOST_COPIES:
        installed, repo = root.joinpath(*parts), scripts_dir / name
        try:
            host_bytes = installed.read_bytes()
        except OSError:
            out.append((label, installed, "not installed"))
            continue
        try:
            repo_bytes = repo.read_bytes()
        except OSError:
            out.append((label, installed, "no repository copy"))
            continue
        out.append((label, installed, "same" if host_bytes == repo_bytes else "differs"))
    return out


def _listening_inodes(root: Path, ports: Sequence[int]) -> Dict[int, List[str]]:
    wanted = set(ports)
    found: Dict[int, List[str]] = {p: [] for p in ports}
    for name in ("tcp", "tcp6"):
        for line in (_read(root / "proc" / "net" / name) or "").splitlines()[1:]:
            fields = line.split()
            if len(fields) < 10 or fields[3] != _LISTEN:
                continue
            try:
                port = int(fields[1].rsplit(":", 1)[1], 16)
            except (IndexError, ValueError):
                continue
            if port in wanted and fields[9] not in found[port]:
                found[port].append(fields[9])
    return found


def _socket_owners(root: Path) -> Dict[str, Tuple[int, str]]:
    """socket inode -> (pid, command name) for the processes whose descriptors this user may read."""
    owners: Dict[str, Tuple[int, str]] = {}
    try:
        entries = [e for e in (root / "proc").iterdir() if e.name.isdigit()]
    except OSError:
        return owners
    for entry in entries:
        try:
            links = [os.readlink(fd) for fd in (entry / "fd").iterdir()]
        except OSError:
            continue
        comm = (_read(entry / "comm") or "?").strip()
        for link in links:
            if link.startswith("socket:["):
                owners.setdefault(link[8:-1], (int(entry.name), comm))
    return owners


def listening_ports(ports: Sequence[int], root: Path = SYSTEM_ROOT) -> Dict[int, List[str]]:
    """port -> who listens on it ('pid 123 (name)', or 'a process of another user'); [] when the port is free.
    Read from proc/net/tcp and tcp6 and the descriptor links; no connection is made."""
    inodes = _listening_inodes(root, ports)
    owners = _socket_owners(root) if any(inodes.values()) else {}
    out: Dict[int, List[str]] = {}
    for port, port_inodes in inodes.items():
        holders = []
        for inode in port_inodes:
            owner = owners.get(inode)
            holders.append(f"pid {owner[0]} ({owner[1]})" if owner else "a process of another user")
        out[port] = sorted(set(holders))
    return out
