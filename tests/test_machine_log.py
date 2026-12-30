"""The recent logs, crashes and programs in the fault and status mails: what is shown, what never is, and that the mail always goes."""
import json
import time
import types
from datetime import datetime, timedelta

import pytest

from backend.core import env
from backend.outputs.mail import machine_log as m
from backend.outputs.mail.machine_log import MachineLog, as_html, as_text
from backend.platform.thor.host_records import HostRecords
from backend.platform.thor.runner import Completed


class Tracker:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def read_journal(self, limit=100):
        return self.rows[-limit:]


def stamp(minutes_ago):
    return (datetime.now().astimezone() - timedelta(minutes=minutes_ago)).isoformat()


@pytest.fixture
def machine(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("CAMERA_PASSWORD=s3cret%40pass\n")
    monkeypatch.setattr(env, "ENV_PATH", tmp_path / ".env")
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "crash_tracebacks.log").write_text(f"\n{m.CRASH_MARK} 2026-12-29 11:10:49 pid 41 ===\n\n{m.CRASH_MARK} 2026-12-30 12:13:15 pid 42 ===\n")
    (tmp_path / "syslog").write_text("".join(f"{stamp(i)} thor {line}\n" for i, line in [
        (9, "run.sh[41]: [CamMgr] stream rtsp://admin:s3cret%40pass@10.0.0.5/1 lost"), (8, "run.sh[41]: login s3cret@pass refused <b>"),
        (7, "other[41000]: not ours"), (6, "run.sh[41]: Protocol set: 0x4"), (5, "run.sh[41]: #033[1mthe last words#033[0m")]))
    (tmp_path / "kern.log").write_bytes(b"\0" * 50 + "".join(f"{stamp(i)} thor kernel: {line}\n" for i, line in [
        (4000, "Out of memory: old"), (90, "Linux version 6"), (89, "EXT4-fs (nvme0n1p1): recovery complete"), (30, "Out of memory: Killed process 7 (python3)")]).encode())
    outputs = {"docker": "rapidalert_vllm_0|Up 2 hours\n",
               "ps": "2 0 9999 0.0 0 kthreadd [kthreadd]\n50 1 7300 12.5 204800 python3 python3 -u /opt/x/worker.py --token hidden-token\n"
                     "51 1 120 1.0 1024 sleep sleep 9\n52 1 60 1.0 1024 sleep sleep 9\n"}
    runner = types.SimpleNamespace(run=lambda argv, timeout: Completed(0, outputs.get(argv[0], "")))
    return MachineLog(logs, Tracker(), HostRecords(runner, tmp_path / "syslog", tmp_path / "kern.log", tmp_path / "none"))


def lines(sections, title):
    return next(s for s in sections if s.title == title).lines


def test_the_lines_before_a_stop_come_from_the_previous_run(machine):
    before = lines(machine.collect({"pid": 41}), "Last log lines before the stop")
    assert before[-1].endswith("the last words") and len(before) == 3          # not the other program, not the noise
    assert not any(s.title.startswith("Last log lines") for s in machine.collect())


def test_no_login_and_no_program_argument_is_mailed(machine):
    sections = machine.collect({"pid": 41})
    for text in (as_html(sections), as_text(sections)):
        assert "s3cret" not in text and "hidden-token" not in text and "worker.py" in text
    assert "<b>" not in as_html(sections)


def test_restarts_and_crashes(machine):
    text = "\n".join(lines(machine.collect(), "Crashes and restarts"))
    assert "after an ABRUPT stop" in text and "Killed process" in text and "Out of memory: old" not in text
    assert "no crash dump in the last 2 starts" in text
    path = machine.logs_dir / "crash_tracebacks.log"
    path.write_text(path.read_text() + "Fatal Python error: Segmentation fault\n")
    assert "Fatal Python error: Segmentation fault" in lines(machine.collect(), "Crashes and restarts")


def test_equal_errors_are_counted_together_and_old_ones_left_out(machine):
    row = {"ts": time.time(), "timestamp": "2026-12-30 12:00:00", "component": "Cam", "severity": "WARNING", "error_type": "X"}
    machine.tracker.rows = [dict(row, ts=0, message="old"), dict(row, message="no frame for 5 s"), dict(row, message="no frame for 65 s")]
    assert lines(machine.collect(), "Errors, last 24 hours") == ["12-30 12:00:00 WARNING Cam: no frame for 65 s   (x2)"]


def test_programs(machine):
    text = "\n".join(lines(machine.collect(), "Programs running"))
    assert "Container rapidalert_vllm_0: Up 2 hours" in text and "kthreadd" not in text
    assert "sleep (x2), 1 min ago" in text


def test_a_part_that_fails_is_named_and_the_others_stay(machine):
    machine.tracker = None
    sections = machine.collect()
    assert "could not be read" in lines(sections, "Errors, last 24 hours")[0] and lines(sections, "Programs running")


def test_without_the_host_nothing_outside_the_logs_folder_is_read(machine):
    machine.host = None
    assert [s.title for s in machine.collect({"pid": 41})] == ["Crashes and restarts", "Errors, last 24 hours", "System events, latest"]


@pytest.fixture
def emailer(tmp_path, machine, monkeypatch):
    from backend.services.watchdog_emailer import WatchdogEmailer
    (tmp_path / "system.json").write_text(json.dumps({"watchdog_email_recipients": ["a@example.com"]}))
    monkeypatch.setenv("MAIL_SENDER_PASSWORD", "x")
    monkeypatch.setattr(WatchdogEmailer, "_dashboard_url", lambda self: "http://thor:7000")
    e = WatchdogEmailer(db_path=tmp_path / "x.db", config_path=tmp_path / "system.json")
    e.machine_log, e.prior_state_snapshot, e.sent = machine, {"pid": 41}, []
    monkeypatch.setattr(e, "_smtp_send", lambda msg, *a, **k: e.sent.append(msg))
    return e


def test_every_fault_mail_carries_the_logs_and_the_file(emailer):
    emailer._send_critical_alert_sync("POWER_OUTAGE_RECOVERY", "t", "m", {}, "CRITICAL", None, None)
    emailer._send_critical_alert_sync("CAMERA_BLACKOUT", "t", "m", {}, "CRITICAL", None, None)
    emailer._send_resolution_alert_sync("CAMERA_BLACKOUT", "t", "m", None)
    emailer._send_container_crash_alert_sync("c", 8000, "r", "a", None, None, None)
    assert len(emailer.sent) == 4
    for msg in emailer.sent:
        assert "Programs running" in msg.get_body(("html",)).get_content()
        assert [a.get_filename()[:15] for a in msg.iter_attachments()] == ["rapidalert-logs"]
    assert ["before the stop" in msg.get_body(("html",)).get_content() for msg in emailer.sent] == [True, False, False, False]


def test_the_mail_goes_even_when_the_logs_cannot_be_gathered(emailer):
    emailer.machine_log = None
    emailer._send_critical_alert_sync("CAMERA_BLACKOUT", "t", "m", {}, "CRITICAL", None, None)
    assert len(emailer.sent) == 1 and not list(emailer.sent[0].iter_attachments())
