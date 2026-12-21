"""One production instance per machine.

Importing backend.main builds every service, and building them already opens the camera streams. uvicorn
runs that before it binds its port, so a second backend started by mistake (a test run, a second checkout,
a copy) would open every camera a second time and only then fail on the taken port. This check runs before
anything is built and stops such a start at once.

The selftest profile (RAPIDALERT_PROFILE=selftest, backend/app/profiles.py) is the one second process
allowed: it is let through only with a home directory the selftest made itself (the marker file in it),
and a free selftest port that is none of the live system's ports.

Stdlib only, and nothing happens at import.
"""
from __future__ import annotations

import os
import socket
import sys
from typing import Mapping, Optional

DEFAULT_PORT = 7000
PORT_VARIABLE = "RAPIDALERT_PORT"

PROFILE_VARIABLE = "RAPIDALERT_PROFILE"
SELFTEST = "selftest"
HOME_VARIABLE = "RAPIDALERT_HOME"
SELFTEST_PORT_VARIABLE = "RAPIDALERT_SELFTEST_PORT"
SELFTEST_DEFAULT_PORT = 7100
SELFTEST_MARKER = ".rapidalert-selftest-home"      # written by backend/cli/selftest.py into the home it made
LIVE_PORTS = frozenset({7000, 8000, 8001, 554, 8554})   # dashboard, model servers, cameras, stream gateway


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
    profile = environ.get(PROFILE_VARIABLE) or "production"
    if profile == SELFTEST:
        return selftest_refusal(environ, host, timeout)
    if profile != "production":
        return f"unknown {PROFILE_VARIABLE}={profile!r}"
    if environ.get("RAPIDALERT_TESTING") == "1" or "pytest" in modules:
        return "production wiring is never built under a test run"
    port = _port(environ)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except OSError:
        return None                       # nothing answers on the dashboard port: this is the only instance
    return f"a backend already answers on {host}:{port}"


def selftest_port(environ: Mapping[str, str]) -> int:
    try:
        return int(environ.get(SELFTEST_PORT_VARIABLE, SELFTEST_DEFAULT_PORT))
    except ValueError:
        return SELFTEST_DEFAULT_PORT


def selftest_refusal(environ: Mapping[str, str], host: str = "127.0.0.1", timeout: float = 0.5) -> Optional[str]:
    """Why the selftest profile must not be built here, or None when it may (backend/app/profiles.py checks more)."""
    home = environ.get(HOME_VARIABLE, "")
    if not home or not os.path.isfile(os.path.join(home, SELFTEST_MARKER)):
        return f"the selftest needs a {HOME_VARIABLE} it made itself (no {SELFTEST_MARKER} in it)"
    port = selftest_port(environ)
    if port in LIVE_PORTS:
        return f"port {port} belongs to the live system"
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except OSError:
        return None
    return f"something already answers on the selftest port {host}:{port}"


def ensure_single_instance(environ: Optional[Mapping[str, str]] = None,
                           modules: Optional[Mapping[str, object]] = None) -> None:
    """Exit before any service is built when another backend runs or a test run imports the app."""
    reason = refusal(environ, modules)
    if reason is not None:
        sys.stderr.write(f"[RapidAlert] Not starting: {reason}. No camera was opened.\n")
        raise SystemExit(1)
