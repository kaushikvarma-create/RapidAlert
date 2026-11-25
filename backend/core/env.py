"""
The .env file: the one place for credentials and other values that must not be in git.

    WHATSAPP_ACCESS_TOKEN=...
    CLIPS_S3_SECRET_ACCESS_KEY=...

/.env is in .gitignore; /.env.example (in git) lists the names without values.

get("NAME") returns, in order: the process environment variable if it is set, the value in
.env, the default. The file is read again whenever it changes, so editing it needs no restart.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Dict, Optional, Tuple

from backend.core.config import ROOT_DIR

ENV_PATH = ROOT_DIR / ".env"

_lock = threading.Lock()
_cache: Dict[str, Tuple[float, Dict[str, str]]] = {}


def parse(text: str) -> Dict[str, str]:
    """KEY=value lines. Blank lines and # comments are skipped; quotes around a value are removed."""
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


def load(path: Optional[Path] = None) -> Dict[str, str]:
    path = Path(path or ENV_PATH)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    key = str(path)
    with _lock:
        cached = _cache.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            values = parse(path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[Env] ⚠️ Could not read {path.name}: {e}")
            values = {}
        _cache[key] = (mtime, values)
        return values


def get(name: str, default: str = "", path: Optional[Path] = None) -> str:
    value = os.environ.get(name)
    if value:
        return value
    return load(path).get(name) or default


def set_values(updates: Dict[str, str], path: Optional[Path] = None) -> None:
    """
    Writes or replaces KEY=value lines in the file, keeping every other line and comment.
    The file is created if needed and readable only by its owner.
    """
    path = Path(path or ENV_PATH)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    pending = {k: str(v) for k, v in updates.items()}
    out = []
    for line in lines:
        stripped = line.strip()
        key = stripped.split("=", 1)[0].replace("export ", "").strip() if "=" in stripped and not stripped.startswith("#") else None
        if key in pending:
            out.append(f"{key}={pending.pop(key)}")
        else:
            out.append(line)
    out.extend(f"{k}={v}" for k, v in pending.items())
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, path)
    os.chmod(path, 0o600)
