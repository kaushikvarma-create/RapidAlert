"""
Where everything is: the one place that knows the locations of the code, the settings, the data,
the logs, the run files, the frontend, the clips, the database, the secrets file (.env), the
scripts and MediaMTX (principle P4 of the restructure). Every other module asks here.

Order, decided once per process when a location is first asked for:
  1. The process environment. RAPIDALERT_HOME=<dir> puts the settings, the data, the logs, the
     secrets file and MediaMTX's files under that one directory, named as in the source tree
     (tests, the selftest). RAPIDALERT_CONFIG_DIR, RAPIDALERT_DATA_DIR, RAPIDALERT_LOG_DIR and
     RAPIDALERT_ENV_FILE set one location each and win over RAPIDALERT_HOME. With RAPIDALERT_HOME
     in the environment, paths.env is not read.
  2. When a file INSTALLED lies at the code root (beside backend/): /etc/<instance>/paths.env
     (KEY=value lines with the same names), over the installed defaults: /etc/<instance>,
     /etc/<instance>/secrets.env, /var/lib/<instance>/data, /var/log/<instance>, /run/<instance>
     and <prefix>/vendor/mediamtx. The marker's first line names the instance (default rapidalert).
     A RAPIDALERT_* variable in the process environment still wins over the file.
  3. Otherwise today's places in the source tree: config/, data/, logs/, .env and stream/ under
     the checkout.
The code itself (backend/, frontend/, scripts/, the report templates) is always where this file
lies; no setting moves it.

Paths written into data (reports.pdf_path, the clip path in the pending-ticket file) are never
rewritten: readers call resolve_stored(), which also finds a file that moved with the data
directory from one of the RAPIDALERT_LEGACY_ROOTS (old data directories, os.pathsep separated).

Importing this module creates and opens nothing. ensure_runtime_dirs() makes the folders the
backend writes into; the backend calls it once it knows it is the only one running.
"""
from __future__ import annotations

import functools
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple

HOME_VAR = "RAPIDALERT_HOME"
CONFIG_DIR_VAR = "RAPIDALERT_CONFIG_DIR"
DATA_DIR_VAR = "RAPIDALERT_DATA_DIR"
LOG_DIR_VAR = "RAPIDALERT_LOG_DIR"
ENV_FILE_VAR = "RAPIDALERT_ENV_FILE"
LEGACY_ROOTS_VAR = "RAPIDALERT_LEGACY_ROOTS"
ONE_DIR_VARS = (CONFIG_DIR_VAR, DATA_DIR_VAR, LOG_DIR_VAR, ENV_FILE_VAR)

MARKER = "INSTALLED"
DEFAULT_INSTANCE = "rapidalert"
_INSTANCE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

# The code root: this file is backend/core/paths.py.
_CODE_ROOT = Path(__file__).resolve().parent.parent.parent


@dataclass(frozen=True)
class Layout:
    code_root: Path
    config_dir: Path
    data_dir: Path
    log_dir: Path
    env_file: Path
    run_dir: Path                  # MediaMTX's settings and live_sources.json (stream/ in the tree)
    mediamtx_bin: Path
    legacy_roots: Tuple[Path, ...] = ()
    installed: bool = False
    instance: str = ""

    @property
    def backend_dir(self) -> Path:
        return self.code_root / "backend"

    @property
    def frontend_dir(self) -> Path:
        return self.code_root / "frontend"

    @property
    def scripts_dir(self) -> Path:
        return self.code_root / "scripts"

    @property
    def templates_dir(self) -> Path:
        return self.backend_dir / "templates"

    @property
    def clips_dir(self) -> Path:
        return self.data_dir / "clips"

    @property
    def database_path(self) -> Path:
        return self.data_dir / "analyses.db"

    @property
    def mediamtx_yml(self) -> Path:
        return self.run_dir / "mediamtx.yml"


def parse_env_text(text: str) -> Dict[str, str]:
    """KEY=value lines; blank lines and # comments are skipped, quotes around a value removed."""
    values: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _instance(code_root: Path) -> Optional[str]:
    """The instance named by the INSTALLED marker, or None when there is no marker."""
    marker = code_root / MARKER
    if not marker.is_file():
        return None
    try:
        first = (marker.read_text(encoding="utf-8").strip().splitlines() or [""])[0].strip()
    except (OSError, UnicodeDecodeError):
        first = ""
    return first if _INSTANCE_NAME.match(first) else DEFAULT_INSTANCE


def _tree(top: Path) -> Dict[str, Path]:
    """The source tree's names under `top` (the checkout, or RAPIDALERT_HOME)."""
    stream = top / "stream"
    return {"config_dir": top / "config", "data_dir": top / "data", "log_dir": top / "logs",
            "env_file": top / ".env", "run_dir": stream, "mediamtx_bin": stream / "mediamtx"}


def _installed(code_root: Path, instance: str, system_root: Path) -> Dict[str, Path]:
    etc = system_root / "etc" / instance
    return {"config_dir": etc, "data_dir": system_root / "var" / "lib" / instance / "data",
            "log_dir": system_root / "var" / "log" / instance, "env_file": etc / "secrets.env",
            "run_dir": system_root / "run" / instance,
            "mediamtx_bin": code_root.parent / "vendor" / "mediamtx" / "mediamtx"}


def _one_dir_overrides(values: Dict[str, Path], source: Mapping[str, str]) -> None:
    for var, key in zip(ONE_DIR_VARS, ("config_dir", "data_dir", "log_dir", "env_file")):
        if source.get(var):
            values[key] = Path(source[var])


def compute(environ: Optional[Mapping[str, str]] = None, code_root: Optional[Path] = None,
            system_root: Path = Path("/")) -> Layout:
    """The layout for this environment and code root. Pure apart from reading the marker and
    paths.env; tests call it with their own environment and a scratch root."""
    env = dict(os.environ if environ is None else environ)
    root = Path(code_root) if code_root is not None else _CODE_ROOT
    instance = _instance(root)
    host: Dict[str, str] = {}
    if env.get(HOME_VAR):
        values = _tree(Path(env[HOME_VAR]))
    elif instance is not None:
        try:
            host = parse_env_text((system_root / "etc" / instance / "paths.env").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            host = {}
        values = _tree(Path(host[HOME_VAR])) if host.get(HOME_VAR) else _installed(root, instance, system_root)
        _one_dir_overrides(values, host)
    else:
        values = _tree(root)
    _one_dir_overrides(values, env)
    legacy = env.get(LEGACY_ROOTS_VAR) or host.get(LEGACY_ROOTS_VAR) or ""
    return Layout(code_root=root, legacy_roots=tuple(Path(p) for p in legacy.split(os.pathsep) if p),
                  installed=instance is not None, instance=instance or "", **values)


@functools.lru_cache(maxsize=1)
def layout() -> Layout:
    """This process's layout, worked out on the first call."""
    return compute()


def reset() -> None:
    """Forget the layout (tests that change the environment)."""
    layout.cache_clear()


# ── The locations ────────────────────────────────────────────────────

def code_root() -> Path:
    return layout().code_root


def backend_dir() -> Path:
    return layout().backend_dir


def frontend_dir() -> Path:
    return layout().frontend_dir


def scripts_dir() -> Path:
    return layout().scripts_dir


def templates_dir() -> Path:
    return layout().templates_dir


def config_dir() -> Path:
    return layout().config_dir


def data_dir() -> Path:
    return layout().data_dir


def log_dir() -> Path:
    return layout().log_dir


def env_file() -> Path:
    return layout().env_file


def clips_dir() -> Path:
    return layout().clips_dir


def database_path() -> Path:
    return layout().database_path


def run_dir() -> Path:
    return layout().run_dir


def mediamtx_bin() -> Path:
    return layout().mediamtx_bin


def mediamtx_yml() -> Path:
    return layout().mediamtx_yml


def last_good_config_dir() -> Path:
    """Where the settings store keeps the last copy of config/system.json that loaded (data folder)."""
    return data_dir() / "config_last_good"


def ensure_runtime_dirs() -> None:
    """Makes the data, clips and log folders (what importing core/config.py used to do)."""
    for folder in (data_dir(), clips_dir(), log_dir()):
        folder.mkdir(parents=True, exist_ok=True)


def working_dir() -> Path:
    """The working directory of this process (the selftest checks that it lies inside its home)."""
    return Path(os.getcwd())


def enter(folder) -> None:
    """Make `folder` the working directory of this process (the selftest moves into its temporary home)."""
    os.chdir(str(folder))


# ── Comparing and resolving ──────────────────────────────────────────

def is_inside(path, folder) -> bool:
    """True when `path` is `folder` or lies under it, compared as real paths, component by
    component: /a/RapidAlert2 is not inside /a/RapidAlert."""
    try:
        p, f = os.path.realpath(str(path)), os.path.realpath(str(folder))
        return os.path.commonpath([p, f]) == f
    except ValueError:
        return False


def resolve_stored(stored, lay: Optional[Layout] = None) -> Optional[Path]:
    """
    A path read from stored data: the path as written when it exists; else the same path moved
    from one of the legacy roots onto the data directory, when that file exists. A path that
    would leave the data directory after the move is refused. None when nothing is found.
    """
    if not stored:
        return None
    written = Path(stored)
    if written.exists():
        return written
    lay = lay or layout()
    for old in lay.legacy_roots:
        try:
            rest = written.relative_to(old)
        except ValueError:
            continue
        candidate = Path(os.path.realpath(str(lay.data_dir / rest)))
        if not is_inside(candidate, lay.data_dir):
            return None
        if candidate.exists():
            return candidate
    return None


# ── The host's own records (read for the fault mails; never written) ──

SYSTEM_LOG = Path("/var/log/syslog")
KERNEL_LOG = Path("/var/log/kern.log")
SYSTEM_CRASH_DIR = Path("/var/crash")
