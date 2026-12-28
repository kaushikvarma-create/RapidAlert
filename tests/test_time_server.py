"""The time server that the recorders' clocks follow (backend/ops/time_server.py). Loopback only."""
from __future__ import annotations

import socket
import struct
import time

import pytest

from backend.ops import time_server as ts


def _ask(mode: int = 3, sent: bytes = b"ABCDEFGH") -> bytes:
    return bytes([(4 << 3) | mode, 0, 6]) + b"\0" * 37 + sent


def _read(reply: bytes, at: int) -> float:
    sec, part = struct.unpack("!II", reply[at:at + 8])
    return sec - 2_208_988_800 + part / 2 ** 32


def test_the_answer_is_the_time_in_the_standard_form():
    reply = ts.answer(_ask(), 1_798_427_753.25, now=lambda: 1_798_427_753.5)
    assert len(reply) == 48
    assert (reply[0] >> 6, (reply[0] >> 3) & 7, reply[0] & 7) == (0, 4, 4)      # in step, same version, a reply
    assert 1 <= reply[1] < 16
    assert reply[24:32] == b"ABCDEFGH"                                          # the asker's own stamp comes back
    assert _read(reply, 32) == 1_798_427_753.25 and _read(reply, 40) == 1_798_427_753.5


@pytest.mark.parametrize("packet", [b"", b"\x23" * 47, _ask(mode=4), _ask(mode=6)])
def test_anything_else_gets_no_answer(packet):
    assert ts.answer(packet, 1.0) is None


def test_only_private_networks_are_answered():
    assert ts._private("172.16.4.9") and ts._private("10.42.0.7")
    assert not ts._private("8.8.8.8") and not ts._private("nonsense")


def _server(**kw):
    problems = []
    server = ts.TimeServer(log_error=lambda **k: problems.append(k), port=0, host="127.0.0.1", **kw)
    return server, problems


def _started(server):
    server.start()
    for _ in range(100):
        if server.port:
            return
        time.sleep(0.02)
    raise AssertionError("the server did not open its port")


def _question(port: int, wait: float):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(wait)
        s.sendto(_ask(), ("127.0.0.1", port))
        try:
            return s.recvfrom(100)[0]
        except socket.timeout:
            return None


def test_a_device_gets_the_time_and_the_server_stops():
    server, problems = _server(in_step=lambda: True)
    _started(server)
    try:
        reply = _question(server.port, 3)
        assert abs(_read(reply, 40) - time.time()) < 1
        assert problems == []
    finally:
        server.stop()
    server._thread.join(3)
    assert not server._thread.is_alive()


def test_silent_while_the_own_clock_is_not_in_step(monkeypatch):
    monkeypatch.setattr(ts, "UNSURE_WARN_SEC", 0.0)
    server, problems = _server(in_step=lambda: False)
    _started(server)
    try:
        assert _question(server.port, 1.5) is None
        assert [p["component"] for p in problems] == ["TimeServer"]              # recorded once, not every second
    finally:
        server.stop()


def test_a_taken_port_is_recorded_once_and_tried_again(monkeypatch):
    monkeypatch.setattr(ts, "RETRY_SEC", 0.05)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.bind(("127.0.0.1", 0))
        server, problems = _server(in_step=lambda: True)
        server.port = other.getsockname()[1]
        server.start()
        time.sleep(0.4)
        assert len(problems) == 1 and "in use" in problems[0]["message"]
    try:
        assert _question(server.port, 0.1) or _question(server.port, 3)
    finally:
        server.stop()
