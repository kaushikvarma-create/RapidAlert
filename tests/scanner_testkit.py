"""Shared pieces of the scanner service and API tests.

Nothing here reaches a real network: the interface tables are invented text,
scans are pointed at fakes on 127.0.0.1, and `only_local_network` makes any
attempt to connect or send elsewhere fail the test.
"""
from __future__ import annotations

import json
import socket
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

from backend.scanner.models import Login
from backend.scanner.service import ScanService
from tests.scanner_fakes import HOST, PASSWORD, USERNAME, wait_for

STORED_LABEL = "stored login 1"

# An invented machine: one camera interface, one directly reached route, a hotspot, a bridge that is down.
# The loopback interface is left out on purpose: a scan never looks at the machine's own addresses,
# and the fake devices of these tests live on 127.0.0.1.
LOOPBACK_ENTRY = {"ifname": "lo", "flags": ["LOOPBACK", "UP", "LOWER_UP"], "operstate": "UNKNOWN",
                  "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8}]}
ADDR_JSON = json.dumps([
    {"ifname": "eth-test", "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"], "operstate": "UP",
     "addr_info": [{"family": "inet", "local": "10.9.8.2", "prefixlen": 24}]},
    {"ifname": "wifi-test", "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"], "operstate": "UP",
     "addr_info": [{"family": "inet", "local": "10.77.0.1", "prefixlen": 24}]},
    {"ifname": "docker0", "flags": ["NO-CARRIER", "BROADCAST", "MULTICAST", "UP"], "operstate": "DOWN",
     "addr_info": [{"family": "inet", "local": "172.17.0.1", "prefixlen": 16}]},
])
ROUTE_JSON = json.dumps([
    {"dst": "default", "gateway": "10.9.8.1", "dev": "eth-test", "flags": []},
    {"dst": "10.9.8.0/24", "dev": "eth-test", "protocol": "kernel", "scope": "link", "flags": []},
    {"dst": "10.9.4.0/22", "dev": "eth-test", "scope": "link", "flags": []},
    {"dst": "10.77.0.0/24", "dev": "wifi-test", "protocol": "kernel", "scope": "link", "flags": []},
])
HOTSPOT = "wifi-test"

# Fast enough for tests, still inside the bounds the settings allow.
QUICK = {
    "sweep_timeout_sec": 0.2, "sweep_attempts": 1, "discovery_listen_sec": 0.5, "discovery_sends": 2,
    "discovery_gap_sec": 0.05, "discovery_direct_wait_sec": 0.1, "http_connect_timeout_sec": 1.0,
    "http_read_timeout_sec": 2.0, "device_deadline_sec": 4.0, "overall_deadline_sec": 10.0,
}

# Where the scans of the tests send their directed discovery probes: a UDP port of this machine
# on which nothing listens (the "discard" port), unless a test names the port of a fake.
QUIET_UDP_PORT = 9


def fake_ip_reader(table: str) -> str:
    return ADDR_JSON if table == "addr" else ROUTE_JSON


def no_ip_reader(_table: str) -> str:
    """A machine whose interface tables cannot be read."""
    return ""


def stored_login(password: str = PASSWORD, label: str = STORED_LABEL, username: str = USERNAME) -> Login:
    return Login(label, username, password)


def make_service(ports: Iterable[int] = (), *, logins: Optional[List[Login]] = None,
                 known: Optional[List[Dict[str, Any]]] = None, settings: Optional[Mapping[str, Any]] = None,
                 roles: Optional[Mapping[int, str]] = None, log: Callable[[str], None] = print,
                 ip_reader: Callable[[str], str] = fake_ip_reader, service_class: type = ScanService,
                 **extra: Any) -> ScanService:
    """A service whose port sweep looks at the given (fake device) ports only."""
    merged: Dict[str, Any] = dict(QUICK)
    merged["sweep_ports"] = list(ports) or [9]
    merged.update(settings or {})
    stored = [stored_login()] if logins is None else logins
    extra.setdefault("direct_port", QUIET_UDP_PORT)
    return service_class(settings_provider=lambda: merged, logins_provider=lambda: stored,
                         known_cameras_provider=lambda: list(known or []),
                         hotspot_interface_provider=lambda: HOTSPOT, log=log, ip_reader=ip_reader,
                         port_roles=roles, **extra)


def finished(service: ScanService, job_id: str, timeout: float = 15.0) -> Dict[str, Any]:
    """Wait for the job to end and return it as the page would get it."""
    assert service.wait(job_id, timeout), "the scan did not end in time"
    job = service.get(job_id)
    assert job is not None
    return job.to_public()


def in_phase(service: ScanService, job_id: str, phase: str, timeout: float = 5.0) -> bool:
    return wait_for(lambda: service.get(job_id) is not None and service.get(job_id).phase == phase, timeout)


def install_local_only_guard(monkeypatch: Any) -> None:
    """Make every connect or send to an address other than 127.0.0.1 fail the test.

    The scanner tests must never touch a real device; this turns a mistake in
    a test (a real network as target) into a failure instead of traffic.
    """
    def checked(original: Callable[..., Any]) -> Callable[..., Any]:
        def guarded(self: socket.socket, address: Any, *rest: Any) -> Any:
            if isinstance(address, tuple) and address and address[0] not in (HOST, "localhost"):
                raise AssertionError(f"a scanner test tried to reach {address[0]}")
            return original(self, address, *rest)
        return guarded

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, checked(getattr(socket.socket, name)))

    original_sendto = socket.socket.sendto

    def guarded_sendto(self: socket.socket, data: bytes, *rest: Any) -> Any:
        address = rest[-1]
        if isinstance(address, tuple) and address and address[0] not in (HOST, "localhost"):
            raise AssertionError(f"a scanner test tried to send to {address[0]}")
        return original_sendto(self, data, *rest)

    monkeypatch.setattr(socket.socket, "sendto", guarded_sendto)
