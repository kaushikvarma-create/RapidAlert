"""
The "time_sync" block of config/system.json. Every key may be left out; an edit applies without a restart.

    "time_sync": {"enabled": true, "port": 10123, "recorders": "follow", "check_every_min": 60, "warn_after_sec": 10}

  enabled          false: no time is given out and no device is looked at
  port             where devices ask for the time (1024 to 65535; 123 may only be opened by root)
  recorders        "follow"  devices that already ask this machine are kept pointed at it, also after its
                             address or the port changed; the clocks of the others are only checked
                   "all"     as well: a device whose clock is set by hand is switched to this machine
                   "check"   the clocks are only checked, nothing is ever changed on a device
  check_every_min  how often the devices are looked at (5 to 1440)
  warn_after_sec   a clock that is off by more than this is written to the error log

A device that takes its time from another server is never changed.
"""
from __future__ import annotations

from typing import Any, Dict, NamedTuple, Optional

from backend.core.settings import store

FOLLOW, ALL, CHECK = "follow", "all", "check"


class Settings(NamedTuple):
    enabled: bool = True
    port: int = 10123
    recorders: str = FOLLOW
    check_every_min: float = 60.0
    warn_after_sec: float = 10.0


def _number(value: Any, low: float, high: float, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        return default
    return value


def read(data: Optional[Dict[str, Any]] = None) -> Settings:
    """The settings now. A value that cannot be used counts as left out."""
    block = (store.read_fresh() if data is None else data).get("time_sync")
    if not isinstance(block, dict):
        return Settings()
    d = Settings()
    mode = block.get("recorders")
    return Settings(
        enabled=block.get("enabled", True) is not False,
        port=int(_number(block.get("port"), 1024, 65535, d.port)),
        recorders=mode if mode in (FOLLOW, ALL, CHECK) else d.recorders,
        check_every_min=_number(block.get("check_every_min"), 5, 1440, d.check_every_min),
        warn_after_sec=_number(block.get("warn_after_sec"), 1, 86400, d.warn_after_sec),
    )
