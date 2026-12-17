"""Machine status mails: who gets them, when they are sent, and that each is sent once."""
import time

import pytest

from backend.services import diagnostics as dg
from backend.services.diagnostics import Diagnostics


class FakeEmailer:
    def __init__(self):
        self.sent = []
        self.prior_state_snapshot = {"status": "RUNNING", "last_heartbeat": time.time() - 7200}

    def get_diagnostic_recipients(self):
        return ["main@example.com"]

    def send_critical_alert(self, **kw):
        self.sent.append(kw)
        return True

    @staticmethod
    def _clock_synced():
        return True

    @staticmethod
    def get_host_boot_time():
        return time.time() - 600


@pytest.fixture
def diag(tmp_path, monkeypatch):
    monkeypatch.setattr(dg, "anydesk_status", lambda: "online")
    monkeypatch.setattr(dg, "gpu_slice_count", lambda: 2)
    monkeypatch.setattr(dg, "desktop_session_ok", lambda user="clove": True)
    monkeypatch.setattr(dg, "internet_ok", lambda: True)
    monkeypatch.setattr(dg.bb, "boot_id", lambda: "bootA")
    # A machine on which setup_always_on.sh has been run: restart after a kernel crash, harmless login hook.
    files = {"/proc/sys/kernel/panic": "10", "/etc/gdm3/PostSession/Default": "#!/bin/sh\nexit 0\n",
             "/run/rapidalert-thermal-guard.status": '{"state": "RUNNING", "hottest_c": 70}'}
    monkeypatch.setattr(dg, "_read", lambda path, tail_lines=0: files.get(str(path), ""))
    monkeypatch.setattr(dg.bb, "read_sample", lambda: {"hot": 70.0, "pwr": {"in_v": 28.0, "in_w": 90.0}, "fan_rpm": 1800, "fan_pwm": 70, "temp": {"tj": 70.0}})
    monkeypatch.setattr(dg.bb.blackbox, "previous_run_end", lambda: None)
    monkeypatch.setattr(dg.bb.blackbox, "describe_previous_run_end", lambda: None)
    d = Diagnostics(FakeEmailer(), state_path=tmp_path / "state.json",
                    cameras_online=lambda: "OK: 24 of 24 sending video", shards_healthy=lambda: "OK: 2 of 2 healthy")
    d._started = time.monotonic() - 1000
    return d


def test_boot_report_goes_once_per_boot_to_the_diagnostic_address_only(diag):
    diag.check_boot_report()
    diag.check_boot_report()
    assert len(diag.emailer.sent) == 1
    m = diag.emailer.sent[0]
    assert m["recipients"] == ["main@example.com"] and m["event_type"] == "DIAG_BOOT_REPORT"
    assert m["severity"] == "INFO" and m["cooldown_sec"] == 0.0
    assert "ABRUPTLY" in m["details"]["Previous run ended"]
    assert m["details"]["Time it was off"].startswith("1 h 5")          # heartbeat 2 h ago, boot 10 min ago
    assert m["details"]["GPU slices"] == "OK: 2 of 2" and m["details"]["Cameras"].startswith("OK")
    assert "no readings on record" in m["details"]["Heat and power before the stop"]


def test_boot_report_names_the_problems(diag, monkeypatch):
    monkeypatch.setattr(dg, "gpu_slice_count", lambda: 0)
    monkeypatch.setattr(dg, "desktop_session_ok", lambda user="clove": False)
    monkeypatch.setattr(dg, "anydesk_status", lambda: "")
    diag.check_boot_report()
    m = diag.emailer.sent[0]
    assert m["severity"] == "WARNING"
    assert "GPU slices" in m["title"] and "Desktop session" in m["title"] and "AnyDesk" in m["title"]


def test_boot_report_waits_for_startup_and_a_new_boot_sends_again(diag, monkeypatch):
    diag._started = time.monotonic()
    diag.check_boot_report()
    assert diag.emailer.sent == []
    diag._started = time.monotonic() - 1000
    diag.check_boot_report()
    monkeypatch.setattr(dg.bb, "boot_id", lambda: "bootB")
    diag.check_boot_report()
    assert len(diag.emailer.sent) == 2


def test_anydesk_down_mail_after_five_minutes_then_back_mail(diag, monkeypatch):
    monkeypatch.setattr(dg, "anydesk_status", lambda: "offline")
    diag.check_anydesk()
    assert diag.emailer.sent == []                                        # not yet 5 minutes
    diag._anydesk_bad_since = time.monotonic() - 400
    diag._last_warn["anydesk_poll"] = 0
    diag.check_anydesk()
    diag._last_warn["anydesk_poll"] = 0
    diag.check_anydesk()
    assert [m["event_type"] for m in diag.emailer.sent] == ["DIAG_ANYDESK_DOWN"]      # once
    assert diag.emailer.sent[0]["recipients"] == ["main@example.com"]
    monkeypatch.setattr(dg, "anydesk_status", lambda: "online")
    diag._last_warn["anydesk_poll"] = 0
    diag.check_anydesk()
    assert [m["event_type"] for m in diag.emailer.sent] == ["DIAG_ANYDESK_DOWN", "DIAG_ANYDESK_BACK"]


def test_heat_warning_needs_a_minute_and_is_not_repeated(diag, monkeypatch):
    monkeypatch.setattr(dg.bb, "read_sample", lambda: {"hot": 99.0, "temp": {"tj": 99.0}, "fan_rpm": 3000, "fan_pwm": 255, "pwr": {"in_v": 28.0}})
    diag.check_heat_and_supply()
    assert diag.emailer.sent == []
    diag._hot_since = time.monotonic() - 61
    diag.check_heat_and_supply()
    diag.check_heat_and_supply()
    assert [m["event_type"] for m in diag.emailer.sent] == ["DIAG_HEAT"]
    assert "99°C" in diag.emailer.sent[0]["title"]


def test_supply_sag_is_judged_against_the_usual_voltage(diag, monkeypatch):
    for _ in range(30):
        diag.check_heat_and_supply()                                      # learns 28 V
    monkeypatch.setattr(dg.bb, "read_sample", lambda: {"hot": 70.0, "pwr": {"in_v": 26.5, "in_a": 3.0, "in_w": 80.0}})
    diag.check_heat_and_supply()
    assert diag._sag_since is None                                        # 5% low: not a sag
    monkeypatch.setattr(dg.bb, "read_sample", lambda: {"hot": 70.0, "pwr": {"in_v": 22.0, "in_a": 3.0, "in_w": 66.0}})
    diag.check_heat_and_supply()
    diag._sag_since = time.monotonic() - 11
    diag.check_heat_and_supply()
    assert [m["event_type"] for m in diag.emailer.sent] == ["DIAG_SUPPLY"]
    assert "22.0 V" in diag.emailer.sent[0]["title"] and "28.0 V" in diag.emailer.sent[0]["title"]


def _state(**kw):
    base = {"cams": 24, "cams_live": 20, "check_interval_s": 300.0, "last_check_age_s": 12, "oldest_check_age_s": 310,
            "overdue": [], "overdue_n": 0, "checks_stalled": False, "queue": 0, "in_flight": 2, "workers": 2,
            "shards": 2, "shards_ok": 2, "checked_total": 500}
    base.update(kw)
    return base


def _poll(diag, state):
    diag.app_state = lambda: state
    diag._last_warn.pop("checks_poll", None)           # as if a minute had passed
    diag.check_routine_checks()


def test_stopped_checks_are_logged_and_mailed_once_then_resumed(diag):
    logged = []
    diag.log_error = lambda **kw: logged.append(kw)
    stalled = _state(checks_stalled=True, overdue=["A", "B"], overdue_n=20, last_check_age_s=1000)
    _poll(diag, stalled)
    assert diag.emailer.sent == [] and logged == []     # one poll is not enough
    _poll(diag, stalled)
    _poll(diag, stalled)
    assert [m["event_type"] for m in diag.emailer.sent] == ["DIAG_CHECKS_STOPPED"]
    assert diag.emailer.sent[0]["recipients"] == ["main@example.com"]
    assert len(logged) == 1 and logged[0]["error_type"] == "ChecksStalled" and logged[0]["severity"] == "ERROR"
    _poll(diag, _state())
    assert [m["event_type"] for m in diag.emailer.sent] == ["DIAG_CHECKS_STOPPED", "DIAG_CHECKS_RESUMED"]


def test_one_camera_left_behind_is_logged_once_without_a_mail(diag):
    logged = []
    diag.log_error = lambda **kw: logged.append(kw)
    behind = _state(overdue=["GATE"], overdue_n=1, oldest_check_age_s=1300)
    for _ in range(4):
        _poll(diag, behind)
    assert diag.emailer.sent == []
    assert len(logged) == 1 and logged[0]["camera"] == "GATE" and logged[0]["severity"] == "WARNING"
    _poll(diag, _state())                               # checked again
    _poll(diag, behind)
    _poll(diag, behind)
    assert len(logged) == 2                             # a new episode is logged again


def test_routine_checks_are_not_judged_in_the_first_minutes(diag):
    diag._started = time.monotonic() - 60
    diag.log_error = lambda **kw: (_ for _ in ()).throw(AssertionError("too early"))
    for _ in range(3):
        _poll(diag, _state(checks_stalled=True, overdue=["A"]))
    assert diag.emailer.sent == []
