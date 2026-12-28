"""
Looks at the clock of every device the cameras are on, and keeps those that follow this machine pointed at it.

Which devices exist, this machine's address and the port are asked for at every look, so a new recorder, a
new address or a new port needs no edit here or on the devices. A device is written to only when what is
entered in it differs from what it should be. A device that follows another time server is left alone, also
another machine that runs RapidAlert: a device is only taken over from an address that answers no more.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

from backend.core.net import own_address
from backend.ops.time_sync import settings as options
from backend.ops.time_sync.server import still_answers
from backend.ops.time_sync.vendors import Clock, LoginRefused, drivers

OFF_LOOKS = 2                   # a clock must be off at this many looks in a row before it is recorded


class Device(NamedTuple):
    host: str
    username: str
    password: str

    def __repr__(self) -> str:                  # the login never reaches a log
        return f"Device({self.host})"


def wanted(clock: Clock, mode: str, address: str, port: int) -> bool:
    """Should this device be pointed at address:port?"""
    if mode == options.CHECK or not address:
        return False
    if clock.by_hand:
        return mode == options.ALL
    if (clock.server, clock.port) == (address, port):
        return False
    # It is one of ours when it asks on our port (the address changed) or asks our address (the port changed).
    # The standard port is no sign of it: that would be a time server of somebody else.
    return clock.server == address or (clock.port == port and port != 123)


class Recorders:
    def __init__(self, devices: Callable[[], Iterable[Device]], log_error: Callable[..., object],
                 address: Callable[[str], str] = own_address, makers: Optional[Callable[[], tuple]] = None,
                 answers: Callable[[str, int], bool] = still_answers):
        self._devices, self._log_error, self._address = devices, log_error, address
        self._makers, self._answers = makers or drivers, answers
        self._refused: Dict[str, Tuple[str, str]] = {}      # host -> the login it refused
        self._off: Dict[str, int] = {}
        self._recorded: Set[Tuple[str, str]] = set()        # (host, problem) until it is over

    def ways(self) -> List[Tuple[str, str]]:
        """(device, this machine's address towards it): when this changes, it is time for a look."""
        return sorted((d.host, self._address(d.host)) for d in self._devices())

    def look(self, s: options.Settings) -> None:
        for device in self._devices():
            try:
                self._look_at(device, s)
            except LoginRefused:
                self._refused[device.host] = (device.username, device.password)
                self._record(device.host, "login", "refused the login its cameras use; its clock is not checked again "
                                                   "until the login changes or RapidAlert restarts")
            except OSError as e:                # requests' errors too: off or unreachable, which the camera check reports
                print(f"[TimeSync] {device.host} was not reached ({type(e).__name__})")
            except Exception as e:
                self._record(device.host, "fault", f"could not be checked or set: {type(e).__name__}: {e}")
            else:
                self._over(device.host, "fault")

    def _look_at(self, device: Device, s: options.Settings) -> None:
        if self._refused.get(device.host) == (device.username, device.password):
            return
        self._over(device.host, "login")
        for maker in self._makers():
            clock = maker.read(device)
            if clock is None:
                continue
            address = self._address(device.host)
            if wanted(clock, s.recorders, address, s.port) and (
                    clock.by_hand or clock.server == address or not self._answers(clock.server, clock.port)):
                maker.follow(device, clock, address, s.port)
                print(f"[TimeSync] 🕒 {device.host} now takes its time from this machine ({address}, port {s.port})")
            self._judge(device.host, clock, s.warn_after_sec)
            return
        print(f"[TimeSync] {device.host}: the clock of this make of device cannot be read")

    def _judge(self, host: str, clock: Clock, limit: float) -> None:
        if abs(clock.ahead_sec) <= limit:
            self._off.pop(host, None)
            self._over(host, "clock")
            return
        self._off[host] = self._off.get(host, 0) + 1
        if self._off[host] >= OFF_LOOKS:
            how = "is set by hand" if clock.by_hand else "follows a time server"
            self._record(host, "clock", f"has a clock that is {abs(clock.ahead_sec):.0f} s "
                                        f"{'ahead' if clock.ahead_sec > 0 else 'behind'} (it {how})")

    def _record(self, host: str, problem: str, text: str) -> None:
        if (host, problem) not in self._recorded:
            self._recorded.add((host, problem))
            self._log_error(message=f"The device at {host} {text}", component="TimeSync", severity="WARNING",
                            effect="The time printed in its cameras' pictures can be wrong")

    def _over(self, host: str, problem: str) -> None:
        self._recorded.discard((host, problem))
