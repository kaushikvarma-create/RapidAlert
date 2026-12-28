"""
One file per maker. A driver offers two functions and keeps no state:

    read(device)                    -> Clock, or None when the device does not speak this maker's language
    follow(device, clock, address, port)   makes the device ask address:port for the time

A new maker is a new file and one more entry in DRIVERS.
"""
from __future__ import annotations

from typing import NamedTuple


class LoginRefused(Exception):
    """The device refused the login. It is not offered again: repeated refusals can lock a device."""


class Clock(NamedTuple):
    ahead_sec: float        # the device's clock minus this machine's
    by_hand: bool           # it follows no time server
    server: str             # the time server entered in it ("" when none)
    port: int
    time_zone: str          # as the device writes it
    every_min: int


def drivers() -> tuple:
    from backend.ops.time_sync.vendors import hikvision
    return (hikvision,)
