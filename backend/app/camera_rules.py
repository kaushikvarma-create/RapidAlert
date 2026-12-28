"""No camera twice: asked before a camera is added or saved by hand.

What counts as the same camera is the scanner's rule (backend/scanner), so both ways of adding agree.
This stands on its own: when the comparison itself fails, the fault is logged and only an equal name
is still refused, so cameras can always be added.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from backend.core.error_tracker import error_tracker
from backend.scanner.api import find_clash

__all__ = ["CameraRules"]

Clash = Dict[str, str]


class CameraRules:
    def __init__(self, configured: Callable[[], List[Dict[str, Any]]], name_key: Callable[[str], str]):
        self._configured = configured
        self._name_key = name_key

    def refusal(self, cameras: Sequence[Mapping[str, Any]], new: bool = False) -> Optional[Clash]:
        """The first reason not to save these cameras, or None when all of them can be saved.

        new=True: they are meant to be added, so a name in use is refused as well; otherwise it means
        "change that camera". A camera that keeps its address is never refused.
        """
        known = [dict(camera) for camera in self._configured()]
        for camera in cameras:
            name, url = str(camera.get("name") or ""), camera.get("url") or ""
            current = next((c for c in known if c.get("name") == name), None)
            if current is not None and new:
                return {"reason": "name", "camera": name,
                        "detail": f"Another camera is already called '{name}'. Change the name and add again."}
            if current is not None and (not url or url == current.get("url")):
                continue
            others = [c for c in known if c is not current]
            clash = self._find(name, url, others, renamed=current is None)
            if clash is not None:
                return clash
            known = others + [{"name": name, "url": url}]
        return None

    def _find(self, name: str, url: object, others: List[Dict[str, Any]], renamed: bool) -> Optional[Clash]:
        try:
            clash = find_clash(name, url, others, self._name_key)
        except Exception as e:
            error_tracker.capture_exception(e, component="CameraRules", severity="ERROR",
                                            effect=f"{name} could not be compared with the other cameras; it is saved unchecked")
            return None
        # A camera that is only changed keeps its name, however close it is to another one.
        return clash if clash is None or renamed or clash["reason"] == "stream" else None
