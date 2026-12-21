"""
The .env file: the one place for credentials and other values that must not be in git.

    WHATSAPP_ACCESS_TOKEN=...
    S3_SECRET_ACCESS_KEY=...

/.env is in .gitignore; /.env.example (in git) lists the names without values.

get("NAME") returns, in order: the process environment variable if it is set, the value in
.env, the default. The file is read again whenever it changes, so editing it needs no restart.

A setting file in git can point at a value kept here by writing ${NAME}: expand() puts the
value in when the setting is used, hide_login() takes a camera login out again when it is saved.

Camera logins are numbered pairs: CAMERA_USERNAME / CAMERA_PASSWORD is pair 1,
CAMERA_USERNAME_2 / CAMERA_PASSWORD_2 pair 2, and so on. camera_logins() lists them,
login_placeholder() finds (or stores) the pair for a login.
"""

from __future__ import annotations

import os
import re
import threading
import urllib.parse
from pathlib import Path
from typing import Dict, List, Optional, Tuple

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


_NAME = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

CAMERA_LOGIN = ("CAMERA_USERNAME", "CAMERA_PASSWORD")     # the login the site's cameras share


def expand(text: str, path: Optional[Path] = None) -> str:
    """Puts the value of every ${NAME} that has one into the text; a name without a value stays as written."""
    if not isinstance(text, str) or "${" not in text:
        return text
    return _NAME.sub(lambda m: get(m.group(1), "", path) or m.group(0), text)


# ── Camera logins ────────────────────────────────────────────────
# Values are stored as they stand in a stream address (percent-encoded: %40 for @).
# Logins are compared decoded, so the same login is recognised however it was written.

MAX_CAMERA_LOGINS = 20


def camera_login_names(number: int) -> Tuple[str, str]:
    """The two names of login pair `number`; pair 1 carries no number."""
    if number == 1:
        return CAMERA_LOGIN
    return (f"{CAMERA_LOGIN[0]}_{number}", f"{CAMERA_LOGIN[1]}_{number}")


def camera_login_label(number: int) -> str:
    """What a person sees in place of the login."""
    return f"stored login {number}"


def _camera_login_values(path: Optional[Path] = None) -> List[Tuple[int, str, str]]:
    """(number, user name, password) as stored, for every pair slot - empty text where nothing is set.

    The file is looked at once for all slots (get() would look once per name).
    """
    stored = load(path)
    slots = []
    for number in range(1, MAX_CAMERA_LOGINS + 1):
        user, password = (os.environ.get(name) or stored.get(name) or "" for name in camera_login_names(number))
        slots.append((number, user, password))
    return slots


def _usable(value: str) -> bool:
    """A value that can be part of a login: set, and not a ${NAME} that was never filled in."""
    return bool(value) and "${" not in value


def _stored_camera_logins(path: Optional[Path] = None) -> List[Tuple[int, str, str]]:
    """The pairs that hold a complete login, as stored."""
    return [slot for slot in _camera_login_values(path) if _usable(slot[1]) and _usable(slot[2])]


def camera_logins(path: Optional[Path] = None) -> List[Tuple[str, str, str]]:
    """The stored camera logins as (label, user name, password), decoded, pair 1 first.

    A pair with a missing half is left out: half a login is never offered to a device.
    """
    return [(camera_login_label(number), urllib.parse.unquote(user), urllib.parse.unquote(password))
            for number, user, password in _stored_camera_logins(path)]


def _placeholder(number: int) -> str:
    return "${%s}:${%s}" % camera_login_names(number)


def login_placeholder(user: str, password: str, path: Optional[Path] = None) -> str:
    """
    "${CAMERA_USERNAME_n}:${CAMERA_PASSWORD_n}" for this login (user name and password as typed,
    not encoded): the pair that already holds it, or else a new pair, which is written to the file.
    Raises ValueError when the login is incomplete or every pair is in use.
    """
    if not user or not password:
        raise ValueError("A camera login needs a user name and a password.")
    slots = _camera_login_values(path)
    for number, stored_user, stored_password in slots:
        if (_usable(stored_user) and _usable(stored_password)
                and urllib.parse.unquote(stored_user) == user and urllib.parse.unquote(stored_password) == password):
            return _placeholder(number)
    # A pair of which one half is set belongs to somebody's unfinished edit: it is not overwritten.
    free = next((number for number, stored_user, stored_password in slots
                 if not stored_user and not stored_password), None)
    if free is None:
        raise ValueError(f"All {MAX_CAMERA_LOGINS} camera login pairs in {ENV_PATH.name} are in use.")
    names = camera_login_names(free)
    set_values({names[0]: urllib.parse.quote(user, safe=""), names[1]: urllib.parse.quote(password, safe="")}, path)
    return _placeholder(free)


def _login_in_address(url: str) -> Optional[Tuple[int, int, str, str]]:
    """(start, end, user name, password) of the "user:password" in an address, both decoded; None without one."""
    start = url.find("://")
    if start < 0:
        return None
    start += 3
    # The login ends at the last '@' before the path begins.
    ends = [position for position in (url.find(mark, start) for mark in "/?#") if position >= 0]
    at = url.rfind("@", start, min(ends) if ends else len(url))
    if at < 0:
        return None
    user, colon, password = url[start:at].partition(":")
    if not colon:
        return None
    return start, at, urllib.parse.unquote(user), urllib.parse.unquote(password)


def hide_login(url: str, path: Optional[Path] = None) -> str:
    """
    A stream address as it is written to a file in git: a login kept here is replaced by its
    ${CAMERA_USERNAME_n}:${CAMERA_PASSWORD_n}. Another login, or none, stays as it is.
    """
    if not isinstance(url, str) or "://" not in url:
        return url
    logins = _stored_camera_logins(path)
    found = _login_in_address(url)
    if found is not None:
        start, end, user, password = found
        for number, stored_user, stored_password in logins:
            if urllib.parse.unquote(stored_user) == user and urllib.parse.unquote(stored_password) == password:
                return url[:start] + _placeholder(number) + url[end:]
    # An address whose login could not be told apart from the rest (a '/' in the password):
    # the login exactly as stored is still taken out.
    for number, stored_user, stored_password in logins:
        login = f"://{stored_user}:{stored_password}@"
        if login in url:
            return url.replace(login, "://" + _placeholder(number) + "@", 1)
    return url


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
    with _lock:
        _cache.pop(str(path), None)       # two writes can share one file time; never serve the older one
