"""Joins backend/locations to the rest: where its file lies, which cameras exist, where faults are logged."""
from __future__ import annotations

from typing import Any, List

from backend.core import paths
from backend.core.error_tracker import error_tracker
from backend.locations.router import build_router as build_locations_router
from backend.locations.store import LocationStore

__all__ = ["Locations", "build_locations_router"]


class Locations:
    def __init__(self, camera_manager: Any):
        self.store = LocationStore(paths.data_dir() / "locations.db")       # opens no file yet
        self._camera_manager = camera_manager

    def camera_names(self) -> List[str]:
        return [camera["name"] for camera in self._camera_manager.get_config()]

    def report(self, error: Exception, effect: str) -> None:
        error_tracker.capture_exception(error, component="Locations", effect=effect, severity="ERROR")

    def cameras_added(self, names: List[str]) -> None:
        """New cameras get the location their name belongs to, when that is beyond doubt."""
        try:
            self.store.fill(names)
        except Exception as e:            # they are added already; a location can be picked by hand
            self.report(e, f"The location of {len(names)} new camera(s) could not be looked up")

    def forget_camera(self, name: str) -> None:
        """A removed camera leaves no location behind for a later camera of the same name."""
        try:
            self.store.assign({name: None})
        except Exception as e:            # the camera is gone already; its location must not make that fail
            self.report(e, f"The location of the removed camera {name} could not be cleared")
