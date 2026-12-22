"""Safety settings for every test run.

This machine is a live production system. These settings make sure a test run can never touch it:

* RAPIDALERT_TESTING=1 and a temporary RAPIDALERT_HOME are set before any backend module is imported
  (error records go to a temporary folder; the path resolver of the restructure uses RAPIDALERT_HOME).
* The run is refused in the checkout the installed rapidalert service runs from.
* No test imports backend.main: importing it builds every service and opens all camera streams a second
  time. The tests that need the whole application (marked live_app) use the fixture selftest_app: a
  `python3 -m backend.cli selftest --serve` child process (temporary home, synthetic camera, local fake
  model server, its own tripwire) that they reach over HTTP on 127.0.0.1 (tests/selftest_server.py).
* A socket tripwire fails any test that connects to the dashboard, the model servers, the camera ports or
  any address that is not the machine's own loopback.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest

_CHECKOUT = Path(__file__).resolve().parent.parent

os.environ["RAPIDALERT_TESTING"] = "1"
os.environ.setdefault("RAPIDALERT_HOME", tempfile.mkdtemp(prefix="rapidalert-test-home-"))


def _service_checkout() -> str:
    try:
        out = subprocess.run(["systemctl", "show", "-p", "WorkingDirectory", "--value", "rapidalert"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    return str(Path(out).resolve()) if out else ""


if _service_checkout() == str(_CHECKOUT):
    raise pytest.UsageError(f"Refused: {_CHECKOUT} is the checkout the rapidalert service runs from. "
                            "Run the tests in a separate work tree.")

# Ports of the live system: dashboard, model servers, cameras, stream gateway.
_FORBIDDEN_PORTS = {7000, 8000, 8001, 554, 8554}
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _check(sock: socket.socket, address: object) -> None:
    if sock.family not in (socket.AF_INET, socket.AF_INET6) or not isinstance(address, tuple):
        return
    host, port = str(address[0]), int(address[1])
    try:
        loopback = ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if port in _FORBIDDEN_PORTS or not loopback:
        raise AssertionError(f"Test tried to connect to {host}:{port}; only loopback test servers are allowed "
                             "(see tests/conftest.py).")


def _guarded_connect(self: socket.socket, address: object) -> None:
    _check(self, address)
    return _real_connect(self, address)


def _guarded_connect_ex(self: socket.socket, address: object) -> int:
    _check(self, address)
    return _real_connect_ex(self, address)


socket.socket.connect = _guarded_connect          # type: ignore[method-assign]
socket.socket.connect_ex = _guarded_connect_ex    # type: ignore[method-assign]


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "live_app: needs the whole application; runs against the selftest_app fixture")


@pytest.fixture(scope="session")
def selftest_app(tmp_path_factory):
    """The application in the selftest profile, in its own process, on a free loopback port."""
    from tests.selftest_server import SelftestServer
    server = SelftestServer(tmp_path_factory.mktemp("selftest-server") / "output.txt").start()
    try:
        yield server
    finally:
        code = server.stop()
        assert code == 0, f"the selftest server ended with {code} (tripwire or stop problem):\n{server.output()[-4000:]}"
