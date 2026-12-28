"""The time sync (backend/ops/time_sync, backend/app/time_sync.py). Loopback and stand-in devices only."""
from __future__ import annotations

import socket
import struct
import time

import pytest

from backend.app.time_sync import camera_devices
from backend.core import net
from backend.ops.time_sync import recorders as rec
from backend.ops.time_sync import server as ts
from backend.ops.time_sync import settings as options
from backend.ops.time_sync.vendors import Clock, LoginRefused, hikvision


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


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _server(in_step=True, **settings):
    problems, now = [], {"s": options.Settings(**{"port": _free_port(), **settings})}
    server = ts.TimeServer(log_error=lambda **k: problems.append(k), host="127.0.0.1",
                           settings=lambda: now["s"], in_step=lambda: in_step)
    return server, problems, now


def _until(check, sec=4.0):
    end = time.monotonic() + sec
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


def _question(port: int, wait: float):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(wait)
        s.sendto(_ask(), ("127.0.0.1", port))
        try:
            return s.recvfrom(100)[0]
        except socket.timeout:
            return None


def test_a_device_gets_the_time_and_the_server_stops():
    server, problems, _now = _server()
    server.start()
    try:
        assert _until(lambda: server.port)
        assert abs(_read(_question(server.port, 3), 40) - time.time()) < 1
        assert ts.still_answers("127.0.0.1", server.port) and problems == []
    finally:
        server.stop()
    server._thread.join(3)
    assert not server._thread.is_alive()


def test_silent_while_the_own_clock_is_not_in_step(monkeypatch):
    monkeypatch.setattr(ts, "UNSURE_WARN_SEC", 0.0)
    server, problems, _now = _server(in_step=False)
    server.start()
    try:
        assert _until(lambda: server.port) and _question(server.port, 1.5) is None
        assert [p["component"] for p in problems] == ["TimeSync"]                # recorded once, not every second
    finally:
        server.stop()


def test_a_taken_port_is_recorded_once_and_tried_again(monkeypatch):
    monkeypatch.setattr(ts, "RETRY_SEC", 0.05)
    server, problems, now = _server()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.bind(("127.0.0.1", now["s"].port))
        server.start()
        time.sleep(0.4)
        assert len(problems) == 1 and "in use" in problems[0]["message"]
    try:
        assert _until(lambda: server.port)
    finally:
        server.stop()


def test_a_new_port_and_the_switch_apply_without_a_restart(monkeypatch):
    monkeypatch.setattr(ts, "SETTINGS_EVERY_SEC", 0.05)
    server, _problems, now = _server()
    server.start()
    try:
        assert _until(lambda: server.port == now["s"].port)
        now["s"] = now["s"]._replace(port=_free_port())
        assert _until(lambda: server.port == now["s"].port) and _question(server.port, 3)
        now["s"] = now["s"]._replace(enabled=False)
        assert _until(lambda: server.port == 0)
    finally:
        server.stop()


# ── settings ──────────────────────────────────────────────────────

def test_left_out_and_unusable_settings_are_the_defaults():
    assert options.read({}) == options.read({"time_sync": "yes"}) == options.Settings()
    bad = {"time_sync": {"port": 80, "recorders": "everything", "check_every_min": 0, "warn_after_sec": True}}
    assert options.read(bad) == options.Settings()
    assert options.read({"time_sync": {"enabled": False, "port": 20123, "recorders": "all"}}) == \
        options.Settings(enabled=False, port=20123, recorders="all")


# ── which device is pointed at this machine ───────────────────────

ME, OLD = "172.16.4.2", "172.16.4.99"


def _clock(ahead=0.0, by_hand=False, server=ME, port=10123):
    return Clock(ahead, by_hand, server, port, "CST-1:00:00", 60)


@pytest.mark.parametrize("clock, mode, expected", [
    (_clock(), "follow", False),                                    # as it should be: nothing is written
    (_clock(server=OLD), "follow", True),                           # this machine has a new address
    (_clock(port=9999), "follow", True),                            # the port was changed
    (_clock(server="time.example.org", port=123), "follow", False),  # somebody else's time server
    (_clock(server="time.example.org", port=123), "all", False),
    (_clock(by_hand=True, server="", port=123), "follow", False),
    (_clock(by_hand=True, server="", port=123), "all", True),
    (_clock(by_hand=True, server="", port=123), "check", False),
    (_clock(server=OLD), "check", False),
])
def test_who_is_written_to(clock, mode, expected):
    assert rec.wanted(clock, mode, ME, 10123) is expected
    assert rec.wanted(clock, mode, "", 10123) is False              # no way to the device: nothing


class Maker:
    def __init__(self, clock=None, error=None):
        self.clock, self.error, self.reads, self.set_to = clock, error, 0, []

    def read(self, device):
        self.reads += 1
        if self.error:
            raise self.error
        return self.clock

    def follow(self, device, clock, address, port):
        self.set_to.append((device.host, address, port))


def _recorders(maker, answers=False, devices=None):
    problems = []
    devices = devices if devices is not None else [rec.Device("172.16.4.9", "u", "synthetic")]
    return rec.Recorders(lambda: devices, lambda **k: problems.append(k["message"]), address=lambda host: ME,
                         makers=lambda: (maker,), answers=lambda a, p: answers), problems, devices


def test_a_new_address_reaches_the_device():
    maker = Maker(_clock(server=OLD))
    recorders, problems, _d = _recorders(maker)
    recorders.look(options.Settings())
    assert maker.set_to == [("172.16.4.9", ME, 10123)] and problems == []


def test_a_device_is_not_taken_from_a_machine_that_still_answers():
    maker = Maker(_clock(server=OLD))
    recorders, _p, _d = _recorders(maker, answers=True)
    recorders.look(options.Settings(recorders="all"))
    assert maker.set_to == []


def test_a_refused_login_is_offered_once_until_it_changes():
    maker = Maker(error=LoginRefused("x"))
    recorders, problems, devices = _recorders(maker)
    for _ in range(3):
        recorders.look(options.Settings())
    assert maker.reads == 1 and len(problems) == 1 and "synthetic" not in problems[0]
    devices[0] = rec.Device("172.16.4.9", "u", "another")
    recorders.look(options.Settings())
    assert maker.reads == 2


def test_a_wrong_clock_is_recorded_once_at_the_second_look_and_again_after_it_was_right():
    maker = Maker(_clock(ahead=40))
    recorders, problems, _d = _recorders(maker)
    recorders.look(options.Settings())
    assert problems == []
    recorders.look(options.Settings())
    recorders.look(options.Settings())
    assert len(problems) == 1 and "40 s ahead" in problems[0]
    maker.clock = _clock()
    recorders.look(options.Settings())
    maker.clock = _clock(ahead=-15)
    recorders.look(options.Settings())
    recorders.look(options.Settings())
    assert len(problems) == 2 and "15 s behind" in problems[1]


def test_one_faulty_device_does_not_keep_the_others_from_being_looked_at():
    maker = Maker(error=ValueError("odd answer"))
    recorders, problems, _d = _recorders(maker, devices=[rec.Device("a", "u", "p"), rec.Device("b", "u", "p")])
    recorders.look(options.Settings())
    assert maker.reads == 2 and len(problems) == 2
    maker.error = ConnectionError("off")
    recorders.look(options.Settings())
    assert len(problems) == 2                                       # unreachable is the camera check's business


def test_the_devices_come_from_the_camera_list_each_once_and_only_with_a_login():
    class Cameras:
        def get_config(self):
            url = "rtsp://%s@172.16.4.%d:554/Streaming/Channels/%d01"
            return [{"name": "a", "url": url % ("us%40er:p%3Aw", 9, 1)}, {"name": "b", "url": url % ("us%40er:p%3Aw", 9, 2)},
                    {"name": "c", "url": url % ("u:p", 8, 1), "enabled": False},
                    {"name": "d", "url": "rtsp://172.16.4.7/1"},
                    {"name": "e", "url": url % ("${CAMERA_USERNAME}:${CAMERA_PASSWORD}", 6, 1)}, {"name": "f", "url": "file.mp4"}]
    assert camera_devices(Cameras()) == [rec.Device("172.16.4.9", "us@er", "p:w")]
    assert "p:w" not in repr(camera_devices(Cameras()))


# ── Hikvision ─────────────────────────────────────────────────────

class Answer:
    def __init__(self, text="", status_code=200):
        self.text, self.status_code = text, status_code


def _hik(monkeypatch, answers):
    calls = []

    def request(method, url, data=None, **kw):
        path = url.split("/", 3)[3]
        calls.append((method, path, data))
        return answers[(method, path)]
    monkeypatch.setattr(hikvision.requests, "request", request)
    return calls


T, N = "ISAPI/System/time", "ISAPI/System/time/ntpServers/1"
EXAMPLES = "<hostNameExampleList><hostNameExample><hostName>time.example.org</hostName></hostNameExample></hostNameExampleList>"


def _shown(ahead: float) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone(timedelta(hours=5, minutes=30))) + timedelta(seconds=ahead)).isoformat(timespec="seconds")


def test_hikvision_clock_is_read_and_the_examples_are_not_taken_for_the_server(monkeypatch):
    _hik(monkeypatch, {
        ("GET", T): Answer(f"<Time><timeMode>manual</timeMode><localTime>{_shown(33)}</localTime><timeZone>CST-5:30:00</timeZone></Time>"),
        ("GET", N): Answer(f"<NTPServer><hostName></hostName><portNo>123</portNo><portType>auto</portType>"
                           f"<synchronizeInterval>60</synchronizeInterval>{EXAMPLES}</NTPServer>")})
    clock = hikvision.read(rec.Device("172.16.4.9", "u", "p"))
    assert abs(clock.ahead_sec - 33) < 2
    assert clock[1:] == (True, "", 123, "CST-5:30:00", 60)


def test_hikvision_is_set_with_its_own_time_zone_and_interval(monkeypatch):
    calls = _hik(monkeypatch, {("PUT", N): Answer(), ("PUT", T): Answer()})
    device = rec.Device("172.16.4.9", "u", "p")
    hikvision.follow(device, _clock(by_hand=True)._replace(every_min=30), ME, 20123)
    assert [c[:2] for c in calls] == [("PUT", N), ("PUT", T)]
    assert f"<ipAddress>{ME}</ipAddress>" in calls[0][2] and "<customPortNo>20123</customPortNo>" in calls[0][2]
    assert "<synchronizeInterval>30<" in calls[0][2] and "<timeZone>CST-1:00:00</timeZone>" in calls[1][2]
    calls.clear()
    hikvision.follow(device, _clock(), ME, 20123)
    assert [c[:2] for c in calls] == [("PUT", N)]                   # the clock mode is right already


def test_hikvision_refusals(monkeypatch):
    device = rec.Device("172.16.4.9", "u", "p")
    _hik(monkeypatch, {("GET", T): Answer(status_code=401)})
    with pytest.raises(LoginRefused):
        hikvision.read(device)
    _hik(monkeypatch, {("GET", T): Answer("<html>another make</html>")})
    assert hikvision.read(device) is None
    _hik(monkeypatch, {("PUT", N): Answer("<subStatusCode>badXmlContent</subStatusCode>", 400)})
    with pytest.raises(RuntimeError, match="badXmlContent"):
        hikvision.follow(device, _clock(), ME, 10123)


def test_own_address_and_dashboard_address(monkeypatch):
    assert net.own_address("127.0.0.1") == "127.0.0.1"
    monkeypatch.setattr(net, "own_address", lambda: "")
    assert net.dashboard_url(7000) == "http://localhost:7000"
