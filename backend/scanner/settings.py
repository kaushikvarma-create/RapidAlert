"""Scanner settings: one dict merged over DEFAULTS, every number kept inside sane bounds.

The scanner runs next to a live system, so a typing slip in the settings file
(a timeout of 0, a concurrency of a million) must never reach the network
code. Unknown keys are ignored and a value of the wrong kind falls back to
its default.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

READ_CAMERAS_CHOICES: Tuple[str, ...] = ("auto", "all", "none")

# The most addresses one scan may cover. It is a ceiling, not a default that a
# settings file can raise: a larger sweep would fill the machine's neighbour
# table (see discovery.tcp_sweep).
ADDRESS_LIMIT = 4096

DEFAULTS: Dict[str, Any] = {
    # Whole scan, and the time one device may take while it is being read.
    "overall_deadline_sec": 30.0,
    "device_deadline_sec": 8.0,
    # Finding devices by connecting to their ports.
    "sweep_ports": [554, 80, 443],
    "sweep_timeout_sec": 0.4,
    "sweep_attempts": 2,
    "sweep_concurrency": 256,
    # Not raised to make large scans shorter: every address without a device holds a place in
    # the kernel's neighbour table (1024 places by default) for about three seconds, next to
    # the places of the devices that do exist - a few hundred on a large site. This is the upper
    # limit: the sweep reads the size of the machine's table and goes slower when that asks for
    # it (discovery.tcp_sweep). The scan does not wait for the sweep anyway (see service.py).
    "sweep_hosts_per_sec": 120,
    # Finding devices by the ONVIF discovery call.
    "discovery_listen_sec": 1.8,
    "discovery_sends": 3,
    "discovery_gap_sec": 0.25,
    # A device the port sweep found and the discovery call did not hear is asked once more, alone
    # (discovery.ws_probe_hosts): so many devices a second, and it is identified this long after
    # its probe went out at the earliest, or as soon as it has answered.
    "discovery_direct": True,
    "discovery_direct_per_sec": 100,
    "discovery_direct_wait_sec": 0.5,
    # Talking to one device.
    "http_connect_timeout_sec": 1.5,
    "http_read_timeout_sec": 4.0,
    "max_response_bytes": 4 * 1024 * 1024,
    # How many devices are worked on at the same time.
    "identify_concurrency": 64,
    "read_concurrency": 16,
    # Whether single cameras are read with the login (auto: only when few).
    "read_cameras": "auto",
    "auto_read_camera_limit": 40,
    "max_addresses": ADDRESS_LIMIT,
    # Finished scans kept so the page can still add cameras from them.
    "jobs_kept": 5,
    "job_keep_sec": 1800,
}

# key -> (lowest, highest, whole number?)
_BOUNDS: Dict[str, Tuple[float, float, bool]] = {
    "overall_deadline_sec": (5.0, 300.0, False),
    "device_deadline_sec": (2.0, 60.0, False),
    "sweep_timeout_sec": (0.1, 5.0, False),
    "sweep_attempts": (1, 4, True),
    "sweep_concurrency": (8, 512, True),
    "sweep_hosts_per_sec": (10, 250, True),       # 250 x 3 s fits the neighbour table only on a small site
    "discovery_listen_sec": (0.5, 10.0, False),
    "discovery_sends": (1, 5, True),
    "discovery_gap_sec": (0.05, 1.0, False),
    "discovery_direct_per_sec": (10, 400, True),
    "discovery_direct_wait_sec": (0.1, 3.0, False),
    "http_connect_timeout_sec": (0.2, 10.0, False),
    "http_read_timeout_sec": (0.5, 30.0, False),
    "max_response_bytes": (64 * 1024, 16 * 1024 * 1024, True),
    "identify_concurrency": (1, 128, True),
    "read_concurrency": (1, 64, True),
    "auto_read_camera_limit": (0, 2000, True),
    "max_addresses": (1, ADDRESS_LIMIT, True),
    "jobs_kept": (1, 20, True),
    "job_keep_sec": (60, 86400, True),
}

_MAX_SWEEP_PORTS = 8


@dataclass(frozen=True)
class ScannerSettings:
    """The settings one scan runs with. Built by load(); never by hand in production code."""

    overall_deadline_sec: float
    device_deadline_sec: float
    sweep_ports: Tuple[int, ...]
    sweep_timeout_sec: float
    sweep_attempts: int
    sweep_concurrency: int
    sweep_hosts_per_sec: int
    discovery_listen_sec: float
    discovery_sends: int
    discovery_gap_sec: float
    discovery_direct: bool
    discovery_direct_per_sec: int
    discovery_direct_wait_sec: float
    http_connect_timeout_sec: float
    http_read_timeout_sec: float
    max_response_bytes: int
    identify_concurrency: int
    read_concurrency: int
    read_cameras: str
    auto_read_camera_limit: int
    max_addresses: int
    jobs_kept: int
    job_keep_sec: int

    def to_dict(self) -> Dict[str, Any]:
        """Plain dict, for showing the effective settings (holds no secrets)."""
        data = asdict(self)
        data["sweep_ports"] = list(self.sweep_ports)
        return data


def _number(value: Any) -> Optional[float]:
    """A finite number, or None. True/False are not numbers here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _clamped(key: str, value: Any) -> Any:
    """The value pulled into its bounds; the default when it is not a number."""
    low, high, whole = _BOUNDS[key]
    number = _number(value)
    if number is None:
        number = float(DEFAULTS[key])
    number = min(max(number, low), high)
    return int(round(number)) if whole else float(number)


def _ports(value: Any) -> Tuple[int, ...]:
    """A short list of valid, distinct port numbers; the default list when nothing usable is given."""
    ports = []
    if isinstance(value, (list, tuple)):
        for item in value:
            number = _number(item)
            if number is None or number != int(number):
                continue
            port = int(number)
            if 1 <= port <= 65535 and port not in ports:
                ports.append(port)
    if not ports:
        ports = list(DEFAULTS["sweep_ports"])
    return tuple(ports[:_MAX_SWEEP_PORTS])


def _choice(value: Any) -> str:
    """One of the read_cameras words; the default when it is anything else."""
    if isinstance(value, str) and value.strip().lower() in READ_CAMERAS_CHOICES:
        return value.strip().lower()
    return str(DEFAULTS["read_cameras"])


def _switch(key: str, value: Any) -> bool:
    """True or False as written; the default for anything else (a number or a word is not a switch)."""
    return value if isinstance(value, bool) else bool(DEFAULTS[key])


def load(raw: Optional[Mapping[str, Any]] = None) -> ScannerSettings:
    """Merge raw over DEFAULTS and return settings that are safe to run with."""
    merged: Dict[str, Any] = dict(DEFAULTS)
    if isinstance(raw, Mapping):
        for key in DEFAULTS:
            if key in raw:
                merged[key] = raw[key]
    values: Dict[str, Any] = {key: _clamped(key, merged[key]) for key in _BOUNDS}
    values["sweep_ports"] = _ports(merged["sweep_ports"])
    values["read_cameras"] = _choice(merged["read_cameras"])
    values["discovery_direct"] = _switch("discovery_direct", merged["discovery_direct"])
    # One device may never be given more time than the whole scan has.
    values["device_deadline_sec"] = min(values["device_deadline_sec"], values["overall_deadline_sec"])
    return ScannerSettings(**values)
