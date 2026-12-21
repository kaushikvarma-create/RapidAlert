"""
The settings store: config/system.json, read and written so that a bad file can never destroy the site's
settings.

It builds on ConfigManager and SystemConfig of backend/core/config.py: same file, same key names, same
JSON layout, same atomic write (temp file + rename), the hotspot password still kept in .env. What it adds:

  * After every load that worked, and after every save, a copy of the file goes to the data folder
    (paths.last_good_config_dir(), file name unchanged). The load made while the store is built only
    remembers the text; finish_start() (called by the backend at start) writes that copy, so importing a
    module that uses the store creates no file.
  * A file that cannot be read, is not JSON, is not a JSON object or does not validate is left exactly as
    it is. The store serves the last good copy (with no copy: the built-in defaults, as before), records
    the problem (problem()), and refuses save() (returns False) and update() (raises SettingsFileInvalid)
    until the file is valid again. Each of them first reads the file again, so a repaired file is taken
    up without a restart. A missing file is not a problem: defaults are served and the first save writes
    it, as before.
  * read_fresh(path) for the services that read keys straight from the file (mail recipients and sender,
    daily_digest_*, maintenance_*, report_*, model server names): the file as written when it is valid,
    otherwise the last good copy, otherwise {} (what they got for a bad file before). It reads the disk on
    every call, so an edit is seen at once, and it writes nothing.
  * as_public_dict(): the settings without the hotspot password (not used by the routes yet).
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from backend.core import paths
from backend.core.config import SYSTEM_CONFIG_PATH, ConfigManager, SystemConfig


class SettingsFileInvalid(RuntimeError):
    """update() was refused: the settings file on disk cannot be used, so nothing is written over it."""


def last_good_path(config_path: Path) -> Path:
    """Where the last good copy of `config_path` is kept: the data folder for the site's settings file,
    a config_last_good folder beside any other file (tests, tools)."""
    config_path = Path(config_path)
    if config_path == SYSTEM_CONFIG_PATH:
        return paths.last_good_config_dir() / config_path.name
    return config_path.parent / "config_last_good" / config_path.name


def _prepare(data: Dict[str, Any], password_lookup) -> Dict[str, Any]:
    """What ConfigManager.load does to the file's content before validating it."""
    network = data.get("network")
    if not isinstance(network, dict):
        network = data["network"] = {}
    if not network.get("hotspot_password"):
        network["hotspot_password"] = password_lookup()
    return data


def _parse(text: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """(content, None) for a JSON object, otherwise (None, why not)."""
    try:
        data = json.loads(text)
    except ValueError as e:
        return None, f"not valid JSON ({e})"
    if not isinstance(data, dict):
        return None, f"holds a JSON {type(data).__name__}, not an object"
    return data, None


def _validate(data: Dict[str, Any], password_lookup) -> Tuple[Optional[SystemConfig], Optional[str]]:
    try:
        return SystemConfig(**_prepare(json.loads(json.dumps(data)), password_lookup)), None
    except Exception as e:                          # pydantic.ValidationError, TypeError for odd keys
        return None, f"does not validate ({' '.join(str(e).split())})"


def _write_text_atomically(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _no_password() -> str:
    return ""


def check_text(text: str) -> Tuple[Optional[SystemConfig], Optional[str]]:
    """What the store makes of a settings file's text: (settings, None) when it would be used, (None, why
    not) when it would be refused. Reads nothing else (not .env) and writes nothing; for the
    `config get`, `config validate` and `doctor` commands of backend/cli."""
    data, why = _parse(text)
    if data is None:
        return None, why
    return _validate(data, _no_password)


def read_fresh(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """The settings file as written (a plain dict, every key), read from disk now. A file that cannot be
    used gives its last good copy instead, and {} when there is none; a missing file gives {}. Writes
    nothing and reports nothing (it is called often)."""
    config_path = Path(config_path) if config_path is not None else SYSTEM_CONFIG_PATH
    try:
        if not config_path.exists():
            return {}
        data, _why = _parse(config_path.read_text(encoding="utf-8"))
    except OSError:
        data = None
    if data is not None and _validate(data, _no_password)[0] is not None:
        return data
    try:
        copy, _why = _parse(last_good_path(config_path).read_text(encoding="utf-8"))
    except OSError:
        copy = None
    return copy if copy is not None else {}


class SettingsStore(ConfigManager):
    """ConfigManager that keeps a last good copy and never writes over a file it could not use."""

    def __init__(self, config_path: Path = SYSTEM_CONFIG_PATH, last_good_file: Optional[Path] = None):
        self.last_good_file = Path(last_good_file) if last_good_file is not None else last_good_path(config_path)
        self._problem: Optional[str] = None
        self._starting = True              # the first load only remembers the text (see finish_start)
        self._unsaved_copy: Optional[str] = None
        self._copy_lock = threading.Lock()
        super().__init__(config_path)       # runs self.load()
        self._starting = False

    # ── reading ──────────────────────────────────────────────────────

    def _password(self) -> str:
        return self._env().get("HOTSPOT_PASSWORD")

    def load(self) -> SystemConfig:
        """Read the file. A usable file is served and copied; an unusable one is left as it is and the
        last good copy (or the defaults) is served."""
        text: Optional[str] = None
        why: Optional[str] = None
        cfg: Optional[SystemConfig] = None
        if self.config_path.exists():
            try:
                text = self.config_path.read_text(encoding="utf-8")
            except OSError as e:
                why = f"cannot be read ({e})"
        if why is None:
            data: Optional[Dict[str, Any]] = {}
            if text is not None:
                data, why = _parse(text)
            if why is None:
                cfg, why = _validate(data or {}, self._password)

        if why is not None:
            self._set_problem(f"{self.config_path} {why}")
            self._cached_config = self._from_last_good()
            return self._cached_config

        if self._problem is not None:
            print(f"[Settings] ✅ {self.config_path} is valid again; saving is allowed again")
        self._problem = None
        self._cached_config = cfg
        if text is not None:
            self._keep_copy(text)
        return self._cached_config

    def _from_last_good(self) -> SystemConfig:
        try:
            data, why = _parse(self.last_good_file.read_text(encoding="utf-8"))
        except OSError:
            data, why = None, "no copy"
        if data is not None:
            cfg, why = _validate(data, self._password)
            if cfg is not None:
                print(f"[Settings] ⚠️ Serving the last good copy {self.last_good_file}")
                return cfg
        print(f"[Settings] ⚠️ No usable last good copy ({why}); serving the built-in defaults")
        cfg, _ = _validate({}, self._password)
        return cfg if cfg is not None else SystemConfig()

    def problem(self) -> Optional[str]:
        """Why the settings file cannot be used, or None when it is fine."""
        return self._problem

    def _set_problem(self, why: str) -> None:
        new = why != self._problem
        self._problem = why
        print(f"[Settings] ❌ {why}. The file is left as it is; saving is refused until it is valid.")
        if new and not self._starting:
            self._report(why)

    @staticmethod
    def _report(why: str) -> None:
        try:
            from backend.core.error_tracker import error_tracker
            error_tracker.capture_error(
                why, component="ConfigManager",
                effect="Settings file left untouched; last good settings served; saving refused until it is valid",
                severity="ERROR", error_type="SettingsFileInvalid",
            )
        except Exception as e:                       # reporting must never break settings
            print(f"[Settings] ⚠️ Could not record the settings problem: {e}")

    # ── the last good copy ───────────────────────────────────────────

    def _keep_copy(self, text: str) -> None:
        if self._starting:
            self._unsaved_copy = text
            return
        self._write_copy(text)

    def _write_copy(self, text: str) -> None:
        with self._copy_lock:
            try:
                _write_text_atomically(self.last_good_file, text)
            except Exception as e:
                print(f"[Settings] ⚠️ Could not keep the last good copy {self.last_good_file}: {e}")

    def finish_start(self) -> None:
        """Called once by the backend at start: writes the copy of the start-up load and records a problem
        found then (neither is done while modules are being imported)."""
        text, self._unsaved_copy = self._unsaved_copy, None
        if text is not None and self._problem is None:
            self._write_copy(text)
        if self._problem is not None:
            self._report(self._problem)

    # ── writing ──────────────────────────────────────────────────────

    def _usable_now(self) -> bool:
        """Before a write: a file that was unusable is read again; True when it may be written."""
        if self._problem is not None:
            self.load()
        return self._problem is None

    def update(self, updates: Dict[str, Any]) -> SystemConfig:
        if not self._usable_now():
            raise SettingsFileInvalid(f"Settings not saved: {self._problem}. Repair the file first.")
        return super().update(updates)

    def save(self) -> bool:
        if not self._usable_now():
            print(f"[Settings] ❌ Not saved: {self._problem}")
            return False
        if not super().save():
            return False
        try:
            self._keep_copy(self.config_path.read_text(encoding="utf-8"))
        except OSError as e:
            print(f"[Settings] ⚠️ Saved, but could not read {self.config_path} back for the copy: {e}")
        return True

    # ── views ────────────────────────────────────────────────────────

    def as_admin_dict(self) -> Dict[str, Any]:
        return self.as_dict()

    def as_public_dict(self) -> Dict[str, Any]:
        data = self.as_dict()
        if isinstance(data.get("network"), dict):
            data["network"].pop("hotspot_password", None)
        return data


_default: Optional[SettingsStore] = None
_default_lock = threading.Lock()


def default() -> SettingsStore:
    """The store of config/system.json used by the whole backend (`backend.core.config.config_manager`)."""
    global _default
    if _default is None:
        with _default_lock:
            if _default is None:
                _default = SettingsStore()
    return _default
