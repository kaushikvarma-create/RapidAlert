"""Joins backend/ops/time_sync to the rest: the devices are the ones the cameras are on, with the cameras' logins."""
from __future__ import annotations

from typing import Any, List

from backend.core.error_tracker import error_tracker
from backend.ops.time_sync import Device, TimeSync
from backend.scanner.api import split_stream_address


def camera_devices(camera_manager: Any) -> List[Device]:
    """Every recorder or camera an enabled camera's address leads to, once."""
    found = {}
    for camera in camera_manager.get_config():
        parts = split_stream_address(camera.get("url")) if camera.get("enabled", True) else None
        if parts and parts["host"] and parts["username"] and "${" not in f"{parts['username']}{parts['password']}":
            found.setdefault(parts["host"], Device(parts["host"], parts["username"], parts["password"]))
    return list(found.values())


def build_time_sync(camera_manager: Any) -> TimeSync:
    return TimeSync(devices=lambda: camera_devices(camera_manager), log_error=error_tracker.capture_error)
