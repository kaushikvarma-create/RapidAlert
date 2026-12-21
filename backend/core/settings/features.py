"""
The two feature switches of config/system.json, in a "features" object:

    "features": {"network_management": false, "host_process_cleanup": false}

They are not in the tracked file and no code writes them: an absent switch, an absent "features" object
or any value other than the JSON literal false means ON, which is what the system did before the switches
existed.

  network_management     false: the network watchdog is not started (it switches the radio between Wi-Fi
                         client and hotspot on every hotspot_mode value it knows). Read once, when the
                         watchdog would start (NetworkService.start_watchdog).
  host_process_cleanup   false: the watchdog's sweep kills no apport crash reporter and deletes nothing in
                         /var/crash (SystemWatchdog.audit_and_sanitize_processes). Read at every sweep.

Both are read with store.read_fresh(), so an edit applies without a restart and a broken file falls back
to its last good copy.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from backend.core.settings import store

NETWORK_MANAGEMENT = "network_management"
HOST_PROCESS_CLEANUP = "host_process_cleanup"


def enabled(name: str, settings: Optional[Dict[str, Any]] = None, config_path: Optional[Path] = None) -> bool:
    """True unless the settings file says `"features": {name: false}`."""
    data = settings if settings is not None else store.read_fresh(config_path)
    features = data.get("features") if isinstance(data, dict) else None
    if not isinstance(features, dict):
        return True
    return features.get(name, True) is not False


def network_management(settings: Optional[Dict[str, Any]] = None, config_path: Optional[Path] = None) -> bool:
    return enabled(NETWORK_MANAGEMENT, settings, config_path)


def host_process_cleanup(settings: Optional[Dict[str, Any]] = None, config_path: Optional[Path] = None) -> bool:
    return enabled(HOST_PROCESS_CLEANUP, settings, config_path)
