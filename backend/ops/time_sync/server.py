"""
Gives devices on the local network this machine's clock (standard NTP, answers only).

Recorders often have no way to the internet, so they cannot reach a public time server, and a clock set by
hand runs away from the real time. They do reach this machine, whose own clock is kept right by the system.

It never changes this machine's clock and never sends anything unasked. It answers private networks only,
and it stays silent while this machine's own clock is not in step with the internet: a device that gets no
answer keeps its own time, which is better than a wrong one.
"""
from __future__ import annotations

import ctypes
import ipaddress
import socket
import struct
import threading
import time
from typing import Callable, Optional, Set

from backend.ops.time_sync import settings as options

SETTINGS_EVERY_SEC = 10.0       # how soon an edit of the settings is noticed
RETRY_SEC = 60.0                # a port that could not be opened is tried again this often
UNSURE_WARN_SEC = 3600.0        # the own clock is out of step this long before it is recorded as a problem

_NTP_EPOCH = 2_208_988_800      # seconds from 1900 (NTP) to 1970 (Unix)
_PACKET = 48
_ASKING, _ANSWERING = 3, 4      # NTP modes
_TIME_ERROR = 5                 # adjtimex(): the clock is not synchronised


def clock_in_step() -> bool:
    """Does the kernel say that this machine's clock is synchronised? Reads only."""
    try:
        return ctypes.CDLL(None).adjtimex(ctypes.create_string_buffer(512)) not in (_TIME_ERROR, -1)
    except (OSError, AttributeError):
        return False


def _stamp(t: float) -> bytes:
    return struct.pack("!II", (int(t) + _NTP_EPOCH) & 0xFFFFFFFF, int((t % 1) * 2 ** 32))


def answer(request: bytes, received: float, now: Callable[[], float] = time.time) -> Optional[bytes]:
    """The reply to one request, or None when it is not a question for the time."""
    if len(request) < _PACKET or request[0] & 7 != _ASKING:
        return None
    version = (request[0] >> 3) & 7
    head = struct.pack("!BBBbII4s", (version << 3) | _ANSWERING, 3, request[2], -20, 0x100, 0x100, b"\x7f\x00\x00\x01")
    return head + _stamp(received) + request[40:48] + _stamp(received) + _stamp(now())


def still_answers(address: str, port: int, wait_sec: float = 2.0) -> bool:
    """Does a time server answer at address:port? Asks once."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(wait_sec)
            s.connect((address, port))
            s.send(bytes([(4 << 3) | _ASKING]) + bytes(_PACKET - 1))
            return len(s.recv(512)) >= _PACKET
    except OSError:
        return False


def _private(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_private
    except ValueError:
        return False


class TimeServer:
    def __init__(self, log_error: Callable[..., object], host: str = "",
                 settings: Callable[[], options.Settings] = options.read,
                 in_step: Callable[[], bool] = clock_in_step):
        self.host, self.port = host, 0              # port: the open one, 0 while none is open
        self._log_error, self._settings, self._in_step = log_error, settings, in_step
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._known: Set[str] = set()                # devices answered since the start
        self._unsure_since: Optional[float] = None
        self._recorded: Set[str] = set()             # problems on record until they are over

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="time-sync-server", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            port = 0
            try:
                s = self._settings()
                if not s.enabled:
                    self._stop.wait(SETTINGS_EVERY_SEC)
                    continue
                port = s.port
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.bind((self.host, port))
                    sock.settimeout(1.0)
                    self.port = sock.getsockname()[1]
                    self._recorded.discard("port")
                    print(f"[TimeSync] 🕒 Devices can take their time from this machine (port {self.port})")
                    self._serve(sock, s)
            except Exception as e:
                self._record("port", f"{type(e).__name__}: {e} (port {port})")
                self._stop.wait(RETRY_SEC)
            finally:
                self.port = 0

    def _serve(self, sock: socket.socket, opened_with: options.Settings) -> None:
        """Until it is stopped, switched off or given another port."""
        read_at = time.monotonic()
        while not self._stop.is_set():
            if time.monotonic() - read_at >= SETTINGS_EVERY_SEC:
                read_at, s = time.monotonic(), self._settings()
                if (s.enabled, s.port) != (True, opened_with.port):
                    return
            sure = self._check_own_clock()
            try:
                request, sender = sock.recvfrom(512)
            except socket.timeout:
                continue
            received = time.time()
            reply = answer(request, received) if sure and _private(sender[0]) else None
            if reply is None:
                continue
            try:
                sock.sendto(reply, sender)
            except OSError as e:                     # this one device cannot be reached; it asks again
                print(f"[TimeSync] ⚠️ No answer sent to {sender[0]}: {e}")
                continue
            if sender[0] not in self._known:
                self._known.add(sender[0])
                print(f"[TimeSync] 🕒 {sender[0]} takes its time from this machine")

    def _check_own_clock(self) -> bool:
        if self._in_step():
            self._unsure_since = None
            self._recorded.discard("clock")
            return True
        if self._unsure_since is None:
            self._unsure_since = time.monotonic()
        if time.monotonic() - self._unsure_since >= UNSURE_WARN_SEC:
            self._record("clock", "This machine's clock has not been in step with the internet for an hour")
        return False

    def _record(self, problem: str, message: str) -> None:
        """Into the error log, once until the problem is over."""
        if problem in self._recorded:
            return
        self._recorded.add(problem)
        self._log_error(message=message, component="TimeSync", severity="WARNING",
                        effect="Recorders get no time from this machine; the time printed in the pictures drifts")
