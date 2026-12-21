"""What a scan knows: logins, the request, devices, channels and the running job.

Two rules shape this file:
  * a login lives in memory only. Nothing here that is meant for the browser
    or a log (to_public(), repr()) ever contains a user name or a password;
  * every device that was found stays in the result with a state and a plain
    sentence, also when it could not be read.
"""
from __future__ import annotations

import dataclasses
import ipaddress
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set

from backend.scanner import naming
from backend.scanner.settings import READ_CAMERAS_CHOICES, ScannerSettings

# ── Words used in results ────────────────────────────────────────
KIND_RECORDER = "recorder"
KIND_CAMERA = "camera"
KIND_UNKNOWN = "unknown"

VENDOR_HIKVISION = "hikvision"
VENDOR_DAHUA = "dahua"
VENDOR_ONVIF = "onvif"
VENDOR_UNKNOWN = "unknown"

STATE_READ = "read"
STATE_FOUND = "found"
STATE_LOGIN_NEEDED = "login_needed"
STATE_LOGIN_REJECTED = "login_rejected"
STATE_UNSUPPORTED = "unsupported"
STATE_ERROR = "error"
STATE_TIMEOUT = "timeout"
ATTENTION_STATES = (STATE_LOGIN_NEEDED, STATE_LOGIN_REJECTED, STATE_UNSUPPORTED, STATE_ERROR, STATE_TIMEOUT)

JOB_RUNNING = "running"
JOB_DONE = "done"
JOB_CANCELLED = "cancelled"
JOB_FAILED = "failed"

FOUND_BY_DISCOVERY = "ws-discovery"
FOUND_BY_SWEEP = "port-sweep"

TYPED_LOGIN_LABEL = "typed login"

_RTSP_PORTS = {554, 8554, 10554}
_HTTPS_PORTS = {443, 8443}
_MAX_NOTES = 20
_HIDDEN = "***"


def port_role(port: int, overrides: Optional[Mapping[int, str]] = None) -> str:
    """'rtsp', 'https' or 'http': what a device is expected to speak on an open port.

    `overrides` maps a port to its role where the usual numbers do not apply
    (tests run their fake devices on whatever port is free).
    """
    if overrides and port in overrides:
        return overrides[port]
    if port in _RTSP_PORTS:
        return "rtsp"
    if port in _HTTPS_PORTS:
        return "https"
    return "http"


def ip_sort_key(ip: str) -> Any:
    """Sort addresses by number (10.9.8.9 before 10.9.8.10); anything else after them, by text."""
    try:
        return (0, int(ipaddress.ip_address(ip)), "")
    except ValueError:
        return (1, 0, ip)


# ── Login ────────────────────────────────────────────────────────

@dataclass(frozen=True, repr=False)
class Login:
    """A user name and password for devices, with the label the operator sees instead of them."""

    label: str
    username: str
    password: str

    def __repr__(self) -> str:
        # A login that ends up in a log line or a traceback must not show itself.
        return f"Login(label={self.label!r})"

    __str__ = __repr__

    def scrub(self, text: object) -> str:
        """text with the password (plain and percent-encoded) blanked out.

        Used on error texts that come from libraries or from the device, where
        nobody can promise what was echoed back.
        """
        result = str(text)
        if self.password:
            for secret in {self.password, urllib.parse.quote(self.password, safe="")}:
                result = result.replace(secret, _HIDDEN)
        return result


# ── Request ──────────────────────────────────────────────────────

@dataclass(repr=False)
class ScanRequest:
    """What the operator asked for. validate() raises ValueError with a sentence for the page."""

    targets: List[str] = field(default_factory=list)
    username: Optional[str] = None
    password: Optional[str] = None
    read_cameras: Optional[str] = None

    def __repr__(self) -> str:
        return (f"ScanRequest(targets={self.targets!r}, read_cameras={self.read_cameras!r}, "
                f"typed_login={bool(self.username)})")

    def validate(self) -> None:
        """Refuse a half-typed login and an unknown read_cameras word."""
        if not isinstance(self.targets, list) or any(not isinstance(item, str) for item in self.targets):
            raise ValueError("Targets must be a list of addresses or networks.")
        user = (self.username or "").strip()
        if self.password and not user:
            raise ValueError("A password was given without a user name. Enter both, or leave both empty "
                             "to use the stored camera login.")
        if user and not self.password:
            raise ValueError("A user name was given without a password. Enter both, or leave both empty "
                             "to use the stored camera login.")
        if self.read_cameras is not None and self.read_cameras not in READ_CAMERAS_CHOICES:
            raise ValueError("read_cameras must be one of: " + ", ".join(READ_CAMERAS_CHOICES) + ".")

    def typed_login(self) -> Optional[Login]:
        """The login typed for this scan, or None when the stored one is to be used."""
        user = (self.username or "").strip()
        if user and self.password:
            return Login(TYPED_LOGIN_LABEL, user, self.password)
        return None

    def to_public(self) -> Dict[str, Any]:
        return {"targets": list(self.targets), "read_cameras": self.read_cameras,
                "typed_login": self.typed_login() is not None}


# ── Channel and device ───────────────────────────────────────────

@dataclass
class Channel:
    """One video input: a recorder channel, or the single picture of a camera."""

    number: int
    name: str = ""
    name_source: str = naming.NAME_NONE
    suggested_name: str = ""
    online: Optional[bool] = None            # None: the device does not say
    codec: str = ""
    resolution: str = ""
    stream_path: str = ""                    # path and query only - never an address with a login
    camera_ip: Optional[str] = None          # the camera behind a recorder channel
    configured_as: Optional[str] = None      # name of the configured camera that already uses this stream

    def to_public(self) -> Dict[str, Any]:
        return {
            "number": self.number, "name": self.name, "name_source": self.name_source,
            "suggested_name": self.suggested_name, "online": self.online, "codec": self.codec,
            "resolution": self.resolution, "stream_path": self.stream_path, "camera_ip": self.camera_ip,
            "configured_as": self.configured_as,
        }


@dataclass
class Identity:
    """What a device gave away about itself without a login."""

    vendor: str = VENDOR_UNKNOWN
    needs_login: Optional[bool] = None       # None: not known yet
    sure: bool = True                        # False: only a weak sign, another maker's test may overrule it
    kind: str = KIND_UNKNOWN
    model: str = ""
    realm: str = ""
    server: str = ""
    evidence: str = ""


@dataclass
class Device:
    """One address that answered. The fields after `channels` are working data and are not sent to the page."""

    ip: str
    kind: str = KIND_UNKNOWN
    vendor: str = VENDOR_UNKNOWN
    model: str = ""
    name: str = ""
    name_source: str = naming.NAME_NONE
    http_port: Optional[int] = None          # port of the web interface (plain or TLS, see https)
    https: bool = False
    rtsp_port: Optional[int] = None
    found_by: List[str] = field(default_factory=list)
    state: str = STATE_FOUND
    message: str = ""
    login_label: Optional[str] = None        # which login was offered - the label, never the login
    behind_recorder: Optional[Dict[str, Any]] = None   # {ip, channel, name}
    channels: List[Channel] = field(default_factory=list)

    open_ports: Set[int] = field(default_factory=set)
    onvif_urls: List[str] = field(default_factory=list)     # service addresses the device announced
    scopes: List[str] = field(default_factory=list)         # discovery scopes, for the maker guess
    needs_login: Optional[bool] = None
    serial: str = ""
    mac: str = ""
    notes: List[str] = field(default_factory=list)          # failures on the way, kept for diagnosis

    def add_found_by(self, tag: str) -> None:
        if tag and tag not in self.found_by:
            self.found_by.append(tag)

    def note_open_port(self, port: int, role: Optional[str] = None) -> None:
        """Remember an open port and what it is for ('rtsp', 'https', 'http'; worked out from the number
        when not given). A port that was set by hand is never overruled."""
        self.open_ports.add(int(port))
        role = role or port_role(int(port))
        if role == "rtsp":
            if self.rtsp_port is None:
                self.rtsp_port = int(port)
        elif role == "https":
            if self.http_port is None:
                self.http_port, self.https = int(port), True
        elif self.http_port is None or (self.https and self.http_port in _HTTPS_PORTS):
            # Start on plain http when both are open: the device itself then
            # says (by redirect) whether it wants https.
            self.http_port, self.https = int(port), False

    def note(self, text: str) -> None:
        """Record a failure that did not decide the outcome, so it is not lost."""
        if text and len(self.notes) < _MAX_NOTES:
            self.notes.append(str(text)[:300])

    def set_state(self, state: str, message: str) -> None:
        self.state, self.message = state, message

    def set_name(self, name: Optional[str]) -> None:
        """Store the name as the device has it (trimmed) and say whether it is a real name."""
        self.name = (name or "").strip()
        self.name_source = naming.name_source(None if name is None else self.name, self.model)

    def channel(self, number: int) -> Optional[Channel]:
        return next((item for item in self.channels if item.number == number), None)

    def draft(self) -> "Device":
        """A copy a worker fills while it talks to the device; see adopt().

        A worker can still be inside a device's answer when the scan is
        closed (cancelled, out of time). Working on a copy means that what
        it writes afterwards never lands in the finished result.
        """
        return dataclasses.replace(
            self, found_by=list(self.found_by), channels=list(self.channels), open_ports=set(self.open_ports),
            onvif_urls=list(self.onvif_urls), scopes=list(self.scopes), notes=list(self.notes),
            behind_recorder=dict(self.behind_recorder) if self.behind_recorder else None)

    def adopt(self, draft: "Device") -> None:
        """Take over what a worker found out on its draft.

        Only what identifying and reading decide is taken. How the device was
        found, its open ports and its place behind a recorder belong to the
        scan and may have changed meanwhile.
        """
        for name in _WORKER_FIELDS:
            setattr(self, name, getattr(draft, name))

    @property
    def needs_attention(self) -> bool:
        return self.state in ATTENTION_STATES

    def to_public(self) -> Dict[str, Any]:
        return {
            "ip": self.ip, "kind": self.kind, "vendor": self.vendor, "model": self.model, "name": self.name,
            "name_source": self.name_source, "http_port": self.http_port, "https": self.https,
            "rtsp_port": self.rtsp_port, "found_by": list(self.found_by), "state": self.state,
            "message": self.message, "login_label": self.login_label,
            "behind_recorder": dict(self.behind_recorder) if self.behind_recorder else None,
            "channels": [item.to_public() for item in list(self.channels)],
        }


# What identifying and reading a device may change (see Device.adopt).
_WORKER_FIELDS = ("kind", "vendor", "model", "name", "name_source", "http_port", "https", "rtsp_port", "state",
                  "message", "login_label", "channels", "needs_login", "serial", "mac", "notes")


def make_channel(number: int, name: Optional[str], model: str = "", **fields: Any) -> Channel:
    """A channel with its name trimmed and its name_source worked out. name=None: the device has no name for it."""
    trimmed = (name or "").strip()
    source = naming.name_source(None if name is None else trimmed, model)
    return Channel(number=int(number), name=trimmed, name_source=source, **fields)


def fold_behind_recorders(devices: Iterable[Device]) -> int:
    """Mark every camera whose address is the source of a recorder channel; returns how many.

    Such a camera takes the channel's name and is not offered a second time:
    the operator adds it as the recorder's channel.
    """
    listed = list(devices)
    by_ip = {device.ip: device for device in listed}
    folded = 0
    for recorder in listed:
        if recorder.kind != KIND_RECORDER:
            continue
        for item in recorder.channels:
            camera = by_ip.get(item.camera_ip or "")
            if camera is None or camera is recorder or camera.kind == KIND_RECORDER:
                continue
            if camera.behind_recorder is not None:
                continue                      # listed on two recorders: the first one keeps it
            camera.behind_recorder = {"ip": recorder.ip, "channel": item.number, "name": item.name}
            if item.name:
                camera.name, camera.name_source = item.name, item.name_source
            folded += 1
    return folded


# ── What a vendor reader is handed ───────────────────────────────

def _silent(_line: str) -> None:
    """Default log sink: say nothing."""


@dataclass
class ScanContext:
    """Passed to every vendor reader: the settings, the stop signal and a log sink."""

    settings: ScannerSettings
    cancel: threading.Event = field(default_factory=threading.Event)
    log: Callable[[str], None] = _silent


# ── Job ──────────────────────────────────────────────────────────

_PROGRESS_KEYS = ("hosts_total", "hosts_swept", "devices_found", "devices_identified", "devices_read",
                  "devices_to_read")
_MAX_WARNINGS = 50


class ScanJob:
    """One scan: its progress and its devices, safe to read from the web thread while the scan thread writes.

    The logins a scan may use are kept here, in memory, under their labels so
    that cameras can be added from a finished job. They never leave through
    to_public().
    """

    def __init__(self, job_id: str, request: ScanRequest, deadline_sec: float) -> None:
        self.job_id = job_id
        self.request = request
        self.deadline_sec = float(deadline_sec)
        self.state = JOB_RUNNING
        self.phase = "starting"
        self.started_at = time.time()                       # wall clock, for the page
        self._started = time.monotonic()                    # for measuring; never jumps
        self._finished: Optional[float] = None
        self.finished_at: Optional[float] = None
        self.progress: Dict[str, int] = {key: 0 for key in _PROGRESS_KEYS}
        self.warnings: List[str] = []
        self.cancel_event = threading.Event()
        self.lock = threading.RLock()
        self.sealed = False                                 # True: workers' results are no longer taken
        self._devices: Dict[str, Device] = {}
        self._logins: Dict[str, Login] = {}

    def __repr__(self) -> str:
        return f"ScanJob(job_id={self.job_id!r}, state={self.state!r}, phase={self.phase!r})"

    # time
    @property
    def deadline_at(self) -> float:
        """The moment (time.monotonic()) by which the scan must be over."""
        return self._started + self.deadline_sec

    def remaining(self) -> float:
        return max(0.0, self.deadline_at - time.monotonic())

    def elapsed(self) -> float:
        end = self._finished if self._finished is not None else time.monotonic()
        return max(0.0, end - self._started)

    # state
    @property
    def running(self) -> bool:
        return self.state == JOB_RUNNING

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def cancel(self) -> None:
        """Ask the scan to stop. The scan thread notices at its next step and finishes the job."""
        self.cancel_event.set()

    def set_phase(self, phase: str) -> None:
        with self.lock:
            self.phase = phase

    def seal(self) -> None:
        """From now on no worker result is taken into the job (see take()). Called when the result is completed."""
        with self.lock:
            self.sealed = True

    def take(self, device: Device, draft: Device) -> bool:
        """Take a worker's draft of a device into the result, unless the job was sealed meanwhile.

        A worker that outlives the scan (it sat in a device's answer when the
        scan was cancelled or ran out of time) must not write into a result
        that has already been linked and shown.
        """
        with self.lock:
            if self.sealed:
                return False
            device.adopt(draft)
            return True

    def finish(self, state: str, phase: Optional[str] = None) -> None:
        """Close the job once; a later call does not change the outcome."""
        with self.lock:
            if self.state != JOB_RUNNING:
                return
            self.state = state
            self.phase = phase or state
            self._finished = time.monotonic()
            self.finished_at = time.time()

    # progress and warnings
    def set_progress(self, **values: int) -> None:
        with self.lock:
            for key, value in values.items():
                if key in self.progress:
                    self.progress[key] = int(value)

    def bump(self, key: str, by: int = 1) -> None:
        with self.lock:
            if key in self.progress:
                self.progress[key] += int(by)

    def warn(self, text: str) -> None:
        with self.lock:
            if text and text not in self.warnings and len(self.warnings) < _MAX_WARNINGS:
                self.warnings.append(str(text))

    # logins (memory only)
    def remember_login(self, login: Login) -> None:
        with self.lock:
            self._logins[login.label] = login

    def login_for(self, label: Optional[str]) -> Optional[Login]:
        with self.lock:
            return self._logins.get(label or "")

    # devices
    def add_device(self, ip: str, found_by: str = "") -> Device:
        """The device at this address, created on first sight. Safe to call from several finders at once."""
        with self.lock:
            device = self._devices.get(ip)
            if device is None:
                device = Device(ip=ip)
                self._devices[ip] = device
                self.progress["devices_found"] = len(self._devices)
            device.add_found_by(found_by)
            return device

    def device(self, ip: str) -> Optional[Device]:
        with self.lock:
            return self._devices.get(ip)

    def devices(self) -> List[Device]:
        """All devices, lowest address first."""
        with self.lock:
            return sorted(self._devices.values(), key=lambda item: ip_sort_key(item.ip))

    def summary(self) -> Dict[str, int]:
        devices = self.devices()
        # A camera that is a recorder's channel is counted once, as that channel.
        own = [item for item in devices if item.behind_recorder is None]
        channels = [channel for item in own for channel in list(item.channels)]
        return {
            "recorders": sum(1 for item in devices if item.kind == KIND_RECORDER),
            "cameras": sum(1 for item in devices if item.kind == KIND_CAMERA),
            "channels": len(channels),
            "online": sum(1 for channel in channels if channel.online is True),
            "already_added": sum(1 for channel in channels if channel.configured_as),
            "need_attention": sum(1 for item in devices if item.needs_attention),
        }

    def to_public(self) -> Dict[str, Any]:
        """The job as the page gets it. Contains labels of logins, never the logins."""
        with self.lock:
            return {
                "job_id": self.job_id,
                "state": self.state,
                "phase": self.phase,
                "started_at": self.started_at,
                "elapsed_sec": round(self.elapsed(), 1),
                "deadline_sec": self.deadline_sec,
                "progress": dict(self.progress),
                "summary": self.summary(),
                "warnings": list(self.warnings),
                "devices": [item.to_public() for item in self.devices()],
            }
