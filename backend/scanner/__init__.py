"""Camera scanner: finds cameras and recorders on the local networks and reads their names and channels.

The package stands alone: its files import nothing from the rest of the
backend, everything it needs is handed in, and importing it does no work of
its own. (Python imports the parent package `backend` first; what that one
loads is said in __main__.py.)

  ScanService   runs one scan at a time in its own thread (service.py)
  build_router  the web routes under /api/scanner (api.py; imported on first
                use, so the scanner can be used without the web framework)
  python3 -m backend.scanner   a scan from the command line (__main__.py)

Underneath: models, settings, netinfo, discovery, http, naming and the vendor
readers in `vendors`.
"""
from typing import Any

from backend.scanner.models import Channel, Device, Login, ScanContext, ScanJob, ScanRequest
from backend.scanner.service import ScanBusy, ScanService
from backend.scanner.settings import DEFAULTS, ScannerSettings

_FROM_API = ("build_router", "ScannerDeps", "add_scanned_cameras", "known_cameras")

__all__ = [
    "Channel",
    "Device",
    "Login",
    "ScanBusy",
    "ScanContext",
    "ScanJob",
    "ScanRequest",
    "ScanService",
    "DEFAULTS",
    "ScannerSettings",
    *_FROM_API,
]


def __getattr__(name: str) -> Any:
    """The web routes are loaded when they are first asked for, not when the package is imported."""
    if name in _FROM_API:
        from backend.scanner import api
        return getattr(api, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
