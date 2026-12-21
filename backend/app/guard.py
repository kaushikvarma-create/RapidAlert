"""One production instance per machine.

Importing backend.main builds every service, and building them already opens the camera streams. uvicorn
runs that before it binds its port, so a second backend started by mistake (a test run, a second checkout,
a copy) would open every camera a second time and only then fail on the taken port. This check runs before
anything is built and stops such a start at once.

Stdlib only, and nothing happens at import.
"""
from __future__ import annotations

import os
import socket
import sys
from typing import Mapping, Optional

DEFAULT_PORT = 7000
PORT_VARIABLE = "RAPIDALERT_PORT"


def _port(environ: Mapping[str, str]) -> int:
    try:
        return int(environ.get(PORT_VARIABLE, DEFAULT_PORT))
    except ValueError:
        return DEFAULT_PORT


def refusal(environ: Optional[Mapping[str, str]] = None, modules: Optional[Mapping[str, object]] = None,
            host: str = "127.0.0.1", timeout: float = 0.5) -> Optional[str]:
    """Why production wiring must not be built here, or None when it may."""
    environ = os.environ if environ is None else environ
    modules = sys.modules if modules is None else modules
    if environ.get("RAPIDALERT_TESTING") == "1" or "pytest" in modules:
        return "production wiring is never built under a test run"
    port = _port(environ)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except OSError:
        return None                       # nothing answers on the dashboard port: this is the only instance
    return f"a backend already answers on {host}:{port}"


def ensure_single_instance(environ: Optional[Mapping[str, str]] = None,
                           modules: Optional[Mapping[str, object]] = None) -> None:
    """Exit before any service is built when another backend runs or a test run imports the app."""
    reason = refusal(environ, modules)
    if reason is not None:
        sys.stderr.write(f"[RapidAlert] Not starting: {reason}. No camera was opened.\n")
        raise SystemExit(1)
