"""
Pins what today's code reads from and writes to its four small state files, and what it decides from them.

What is pinned (one golden per file, in tests/golden/state_files/)
    system_state.json             WatchdogEmailer (backend/services/watchdog_emailer.py): the file written at
                                  start, by the heartbeat and at a clean shutdown, and how the previous run is
                                  classified from it at the next start: nothing (first start), crash, power
                                  outage, service restart, machine restart - with the mail that goes out.
    diagnostics_state.json        Diagnostics (backend/services/diagnostics.py): the boot report goes once per
                                  boot of the machine, and how it words the end of the previous run.
    watchdog_incidents.json       SystemWatchdog (backend/services/watchdog.py): the record of a model container
                                  that is down, read after a backend restart: which mail is sent again and
                                  which is not, when a restart is tried, when the record is cleared.
    service_requests_pending.json ServiceRequestNotifier (backend/services/service_request.py): the entry kept
                                  for a request, and for every kind of entry and every answer of the outside
                                  system whether it is looked up, sent again, kept or given up.

Which later step relies on it
    Step 30 (one mailer, output bus: the ticket sender moves) and step 36 (RunState leaves the mailer "with
    the same file and format"; the watchdog and the diagnostics are split). The files are read by the build
    before and the build after an update, so their shape and the decisions must not move with the code.

How to regenerate the goldens on purpose
    RA_UPDATE_GOLDEN=1 python3 -m pytest tests/characterisation/test_state_files.py -q -p no:cacheprovider
    A golden may change only in a commit that carries the owner's sign-off.

Every input is synthetic and built here. The clock, the process id and the time zone are fixed; every file
and database is in pytest's temporary folder; nothing is mailed, posted or looked up.
"""
import asyncio
import copy
import json
import os
import sys
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services import blackbox as bb  # noqa: E402
from backend.services import diagnostics as dg  # noqa: E402
from backend.services import service_request as sr  # noqa: E402
from backend.services import watchdog as wd  # noqa: E402
from backend.services import watchdog_emailer as we  # noqa: E402

GOLDEN_DIR = ROOT / "tests" / "golden" / "state_files"
UPDATE = os.environ.get("RA_UPDATE_GOLDEN") == "1"

NOW = 1_800_000_000.0             # the frozen wall clock of every test here
PID = 4242                        # the frozen process id
THIS_BOOT, EARLIER_BOOT = "boot-B", "boot-A"


def check_golden(name: str, document) -> None:
    """The document as canonical JSON must be the golden file, byte for byte."""
    text = json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    path = GOLDEN_DIR / name
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return
    assert path.exists(), f"{path} is missing; see the top of this file for the command that writes it"
    golden = path.read_text(encoding="utf-8")
    assert document == json.loads(golden)             # readable difference first
    assert text == golden


class Stand:
    """A module as one of the modules under test sees it: the named functions replaced, the rest real."""

    def __init__(self, real, **replaced):
        self._real = real
        self.__dict__.update(replaced)

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture
def fixed_zone():
    """Times are written as text in the files and mails; the zone is fixed so the text is the same anywhere."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "IST-5:30"
    time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


def read_file(path: Path):
    """The file as JSON, its text when it is not JSON, None when it does not exist."""
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except ValueError:
        return {"not JSON": text}


# ══════════════════════════════════════════════════════════════════════
#  system_state.json
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture
def emailer(tmp_path, monkeypatch, fixed_zone):
    """A WatchdogEmailer with a frozen clock that records its mails instead of sending them."""
    monkeypatch.setattr(we, "time", Stand(time, time=lambda: NOW, sleep=lambda seconds: None))
    monkeypatch.setattr(we, "os", Stand(os, getpid=lambda: PID))
    monkeypatch.setattr(bb.blackbox, "describe_previous_run_end", lambda: "synthetic readings before the stop")
    monkeypatch.setattr(bb.blackbox, "previous_run_end", lambda: {"kernel": ["synthetic kernel line"]})
    (tmp_path / "data").mkdir()
    e = we.WatchdogEmailer(db_path=tmp_path / "data" / "synthetic.db", config_path=tmp_path / "no-settings.json")
    e.sent = []
    e.send_critical_alert = lambda **kw: e.sent.append(kw) or True
    e._clock_synced = lambda: True
    e.get_boot_id = lambda: THIS_BOOT
    e.get_host_boot_time = lambda: NOW - 300.0
    yield e
    conn = getattr(e._local, "conn", None)
    if conn is not None:
        conn.close()


def at_start(e, boot_id, since_boot):
    e.get_boot_id = lambda: boot_id
    e.get_host_boot_time = lambda: NOW - since_boot


RUNNING_FILE = {                   # as check_and_alert_prior_crash writes it, 3700 s before this start
    "status": "RUNNING", "pid": 111, "boot_wall_time": NOW - 9000, "boot_time_str": "text of the start time",
    "last_heartbeat": NOW - 3700, "last_heartbeat_str": "text of the last heartbeat",
    "host_boot_ts": NOW - 10000, "boot_id": EARLIER_BOOT,
}
RUNNING_FILE_OLD_BUILD = {k: v for k, v in RUNNING_FILE.items() if k != "boot_id"}
RUNNING_FILE_FROM_HEARTBEAT_ONLY = {   # as heartbeat_tick writes it when it finds no file
    "status": "RUNNING", "pid": 111, "boot_wall_time": NOW - 9000,
    "last_heartbeat": NOW - 3700, "last_heartbeat_str": "text of the last heartbeat",
}
CLEAN_FILE = {                     # as mark_clean_shutdown writes it
    "status": "CLEAN_SHUTDOWN", "shutdown_at": NOW - 60, "shutdown_at_str": "text of the shutdown time",
    "reason": "synthetic reason", "pid": 111,
}
CLEAN_FILE_THEN_A_HEARTBEAT = dict(CLEAN_FILE, status="RUNNING", last_heartbeat=NOW - 45,
                                   last_heartbeat_str="text of the last heartbeat")

# name, the previous file (None: there is none), boot id of this start, seconds since the machine booted
PRIOR_RUNS = [
    ("no file: first start", None, THIS_BOOT, 300),
    ("RUNNING, same boot id: the process died", RUNNING_FILE, EARLIER_BOOT, 10000),
    ("RUNNING, other boot id: the machine went down", RUNNING_FILE, THIS_BOOT, 300),
    ("RUNNING, same boot id although the recorded boot time is hours off (stale clock)",
     dict(RUNNING_FILE, host_boot_ts=NOW - 90000), EARLIER_BOOT, 10000),
    ("RUNNING, file without boot id (older build), boot time moved by more than 15 s",
     RUNNING_FILE_OLD_BUILD, THIS_BOOT, 300),
    ("RUNNING, file without boot id, boot time within 15 s, heartbeat after the boot",
     RUNNING_FILE_OLD_BUILD, THIS_BOOT, 10005),
    ("RUNNING, file without boot id, boot time moved by 16 s: just over the 15 s tolerance",
     RUNNING_FILE_OLD_BUILD, THIS_BOOT, 10016),
    ("RUNNING, file without boot id, boot time moved by 14 s: just inside the 15 s tolerance",
     RUNNING_FILE_OLD_BUILD, THIS_BOOT, 10014),
    ("RUNNING, file without boot id and boot time, last heartbeat older than this boot",
     RUNNING_FILE_FROM_HEARTBEAT_ONLY, THIS_BOOT, 300),
    ("RUNNING, file without boot id and boot time, last heartbeat after this boot",
     RUNNING_FILE_FROM_HEARTBEAT_ONLY, THIS_BOOT, 10000),
    ("CLEAN_SHUTDOWN, the service was started again", CLEAN_FILE, EARLIER_BOOT, 10000),
    ("CLEAN_SHUTDOWN, then the machine was restarted; this start is 300 s after its boot", CLEAN_FILE, THIS_BOOT, 300),
    ("CLEAN_SHUTDOWN, then the machine was restarted; this start is 5 s after its boot", CLEAN_FILE, THIS_BOOT, 5),
    ("CLEAN_SHUTDOWN, then the machine was restarted; this start is 9 s after its boot", CLEAN_FILE, THIS_BOOT, 9),
    ("CLEAN_SHUTDOWN, then the machine was restarted; this start is 11 s after its boot", CLEAN_FILE, THIS_BOOT, 11),
    ("CLEAN_SHUTDOWN followed by one more heartbeat (the file says RUNNING again)",
     CLEAN_FILE_THEN_A_HEARTBEAT, EARLIER_BOOT, 10000),
    ("another status word, same boot id", {"status": "SOMETHING_ELSE", "boot_id": EARLIER_BOOT}, EARLIER_BOOT, 10000),
    ("another status word, other boot id", {"status": "SOMETHING_ELSE", "boot_id": EARLIER_BOOT}, THIS_BOOT, 300),
    ("a file without a status word", {"pid": 111}, THIS_BOOT, 300),
]

# The classification in one glance; the golden holds the same with the full mail of each case.
EXPECTED_CLASS = {
    "no file: first start": None,
    "RUNNING, same boot id: the process died": "UNEXPECTED_CRASH_RECOVERY",
    "RUNNING, other boot id: the machine went down": "POWER_OUTAGE_RECOVERY",
    "RUNNING, same boot id although the recorded boot time is hours off (stale clock)": "UNEXPECTED_CRASH_RECOVERY",
    "RUNNING, file without boot id (older build), boot time moved by more than 15 s": "POWER_OUTAGE_RECOVERY",
    "RUNNING, file without boot id, boot time within 15 s, heartbeat after the boot": "UNEXPECTED_CRASH_RECOVERY",
    "RUNNING, file without boot id, boot time moved by 16 s: just over the 15 s tolerance": "POWER_OUTAGE_RECOVERY",
    "RUNNING, file without boot id, boot time moved by 14 s: just inside the 15 s tolerance": "UNEXPECTED_CRASH_RECOVERY",
    "RUNNING, file without boot id and boot time, last heartbeat older than this boot": "POWER_OUTAGE_RECOVERY",
    "RUNNING, file without boot id and boot time, last heartbeat after this boot": "UNEXPECTED_CRASH_RECOVERY",
    "CLEAN_SHUTDOWN, the service was started again": "SYSTEM_RESTART",
    # As the code is today: the clean-shutdown file holds no boot id, so the machine restart is only
    # noticed when this start comes within 10 s of the boot. A normal start after a reboot reads as a
    # service restart.
    "CLEAN_SHUTDOWN, then the machine was restarted; this start is 300 s after its boot": "SYSTEM_RESTART",
    "CLEAN_SHUTDOWN, then the machine was restarted; this start is 5 s after its boot": "THOR_SYSTEM_REBOOT",
    "CLEAN_SHUTDOWN, then the machine was restarted; this start is 9 s after its boot": "THOR_SYSTEM_REBOOT",
    "CLEAN_SHUTDOWN, then the machine was restarted; this start is 11 s after its boot": "SYSTEM_RESTART",
    # As the code is today: a heartbeat written after the clean-shutdown mark turns the file back to
    # RUNNING, and the next start reports a crash.
    "CLEAN_SHUTDOWN followed by one more heartbeat (the file says RUNNING again)": "UNEXPECTED_CRASH_RECOVERY",
    "another status word, same boot id": "SYSTEM_RESTART",
    "another status word, other boot id": "THOR_SYSTEM_REBOOT",
    "a file without a status word": "SYSTEM_RESTART",
}


def classify_prior_runs(e):
    rows = []
    for name, previous, boot_id, since_boot in PRIOR_RUNS:
        e.sent.clear()
        at_start(e, boot_id, since_boot)
        e._startup_audit(copy.deepcopy(previous) if previous is not None else {})
        assert len(e.sent) <= 1
        mail = e.sent[0] if e.sent else None
        rows.append({
            "case": name,
            "previous_file": previous,
            "this_start": {"boot_id": boot_id, "seconds_since_the_machine_booted": since_boot},
            "classified_as": mail["event_type"] if mail else None,
            "mail": copy.deepcopy(mail),
        })
    return rows


def test_prior_run_classification_table(emailer):
    rows = classify_prior_runs(emailer)
    assert {row["case"]: row["classified_as"] for row in rows} == EXPECTED_CLASS
    by_class = {row["classified_as"]: row["mail"] for row in rows if row["mail"]}
    assert {k: v["severity"] for k, v in by_class.items()} == {
        "UNEXPECTED_CRASH_RECOVERY": "CRITICAL", "POWER_OUTAGE_RECOVERY": "CRITICAL",
        "SYSTEM_RESTART": "INFO", "THOR_SYSTEM_REBOOT": "INFO"}
    assert all(mail["cooldown_sec"] == 0.0 for mail in by_class.values())      # a startup mail is never held back
    # only the outage mail carries the black-box readings
    assert "Heat and power before the stop" in by_class["POWER_OUTAGE_RECOVERY"]["details"]
    assert "Heat and power before the stop" not in by_class["UNEXPECTED_CRASH_RECOVERY"]["details"]


def start_and_capture(e):
    """check_and_alert_prior_crash with the audit thread replaced by a recorder; returns what it was given."""
    seen, done = [], threading.Event()

    def audit(prior_state):
        seen.append(copy.deepcopy(prior_state))
        done.set()

    e._startup_audit = audit
    try:
        e.check_and_alert_prior_crash()
        assert done.wait(5)
    finally:
        del e._startup_audit                            # the real audit again, for whatever the test does next
    return seen[0]


def written_files(e):
    state = e.state_file
    out = {}

    # at start: the previous file is read, then replaced by the RUNNING record of this run
    for name, text in (("no file", None), ("a RUNNING file", json.dumps(RUNNING_FILE)),
                       ("an empty file", ""), ("a file cut off in the middle", '{"status": "RUNN')):
        if text is None:
            state.unlink(missing_ok=True)
        else:
            state.write_text(text)
        given = start_and_capture(e)
        out[f"start with {name}"] = {"handed_to_the_audit": given, "kept_for_the_boot_report": e.prior_state_snapshot,
                                     "file_after": read_file(state)}

    # heartbeat
    state.write_text(json.dumps(RUNNING_FILE))
    e.heartbeat_tick()
    out["heartbeat on a RUNNING file"] = read_file(state)
    state.unlink()
    e.heartbeat_tick()
    out["heartbeat without a file"] = read_file(state)
    state.write_text(json.dumps(CLEAN_FILE))
    e.heartbeat_tick()
    out["heartbeat on a CLEAN_SHUTDOWN file"] = read_file(state)
    state.write_text('{"status": "RUNN')
    e.heartbeat_tick()
    out["heartbeat on a file cut off in the middle"] = read_file(state)

    # clean shutdown
    state.write_text(json.dumps(RUNNING_FILE))
    e.mark_clean_shutdown(reason="synthetic reason")
    out["clean shutdown"] = read_file(state)
    return out


def test_what_is_written_to_system_state(emailer):
    out = written_files(emailer)
    assert emailer.state_file.name == "system_state.json" and emailer.state_file.parent == emailer.db_path.parent
    running = out["start with no file"]["file_after"]
    assert sorted(running) == ["boot_id", "boot_time_str", "boot_wall_time", "host_boot_ts", "last_heartbeat",
                               "last_heartbeat_str", "pid", "status"]
    assert all(case["file_after"] == running for name, case in out.items() if name.startswith("start with"))
    assert out["start with an empty file"]["handed_to_the_audit"] == {}            # unreadable counts as no file
    assert out["start with a RUNNING file"]["handed_to_the_audit"] == RUNNING_FILE
    assert sorted(out["clean shutdown"]) == ["pid", "reason", "shutdown_at", "shutdown_at_str", "status"]
    # As the code is today: the heartbeat keeps whatever the file held and sets RUNNING, also after a clean
    # shutdown; a file it cannot read is left as it is and the heartbeat is not recorded.
    assert out["heartbeat on a CLEAN_SHUTDOWN file"]["status"] == "RUNNING"
    assert out["heartbeat on a CLEAN_SHUTDOWN file"]["reason"] == "synthetic reason"
    assert out["heartbeat on a file cut off in the middle"] == {"not JSON": '{"status": "RUNN'}
    assert "boot_id" not in out["heartbeat without a file"]


def test_system_state_golden(emailer):
    prior_run = classify_prior_runs(emailer)
    # the golden must hold the real classification, not an empty table
    assert {row["case"]: row["classified_as"] for row in prior_run} == EXPECTED_CLASS
    check_golden("system_state.json", {
        "about": "WatchdogEmailer: system_state.json as written, and the previous run as classified from it. "
                 f"Clock frozen at {NOW:.0f}, process id {PID}, zone IST-5:30.",
        "written": written_files(emailer),
        "prior_run": prior_run,
    })


# ══════════════════════════════════════════════════════════════════════
#  diagnostics_state.json
# ══════════════════════════════════════════════════════════════════════

class RecordingEmailer:
    def __init__(self, prior_state, clock_ok=True):
        self.sent = []
        self.prior_state_snapshot = prior_state
        self.clock_ok = clock_ok

    def get_diagnostic_recipients(self):
        return ["synthetic diagnostic recipient"]

    def send_critical_alert(self, **kw):
        self.sent.append(kw)
        return True

    def _clock_synced(self):
        return self.clock_ok

    @staticmethod
    def get_host_boot_time():
        return NOW - 300.0


def make_diagnostics(tmp_path, monkeypatch, file_text, boot_id=THIS_BOOT, prior_state=None, clock_ok=True,
                     running_for=1000.0, black_box_end=None):
    monkeypatch.setattr(dg.bb, "boot_id", lambda: boot_id)
    monkeypatch.setattr(dg, "_read", lambda path, tail_lines=0: "")
    monkeypatch.setattr(dg.bb, "read_sample", lambda: {"hot": 50.0, "pwr": {"in_v": 20.0, "in_w": 60.0}, "fan_rpm": 1000})
    monkeypatch.setattr(dg.bb.blackbox, "previous_run_end", lambda: black_box_end)
    monkeypatch.setattr(dg.bb.blackbox, "describe_previous_run_end", lambda: None)
    path = tmp_path / "diagnostics_state.json"
    path.unlink(missing_ok=True)
    if file_text is not None:
        path.write_text(file_text)
    d = dg.Diagnostics(RecordingEmailer(prior_state if prior_state is not None else {}, clock_ok), state_path=path)
    d.machine_checks = lambda: {"Synthetic check": "OK: fine"}      # the real ones ask the machine
    d._started = time.monotonic() - running_for
    return d


BOOT_REPORT_CASES = [
    # name, file text (None: no file), clock set, seconds since RapidAlert started
    ("no file", None, True, 1000.0),
    ("report already sent for this boot", json.dumps({"boot_report_for": THIS_BOOT}), True, 1000.0),
    ("report sent for an earlier boot", json.dumps({"boot_report_for": EARLIER_BOOT}), True, 1000.0),
    ("earlier boot, with a key this code does not know",
     json.dumps({"boot_report_for": EARLIER_BOOT, "key_of_another_build": 7}), True, 1000.0),
    ("a file cut off in the middle", '{"boot_report_for": "bo', True, 1000.0),
    ("no file, clock not yet set", None, False, 1000.0),
    ("no file, RapidAlert started 10 s ago", None, True, 10.0),
    ("no file, RapidAlert started 320 s ago: just before the 330 s", None, True, 320.0),
    ("no file, RapidAlert started 340 s ago: just after the 330 s", None, True, 340.0),
]

PREVIOUS_RUN_WORDING = [
    # name, what the mailer read from system_state.json at start, the black box's last sample
    ("previous file said RUNNING", RUNNING_FILE, None),
    ("previous file said RUNNING, black box has a later sample", RUNNING_FILE, {"last_sample": {"t": NOW - 400}}),
    ("previous file said CLEAN_SHUTDOWN", CLEAN_FILE, None),
    ("there was no previous file", {}, None),
]


def boot_report_document(tmp_path, monkeypatch):
    once_per_boot = []
    for name, text, clock_ok, running_for in BOOT_REPORT_CASES:
        d = make_diagnostics(tmp_path, monkeypatch, text, clock_ok=clock_ok, running_for=running_for,
                             prior_state=RUNNING_FILE)
        d.check_boot_report()
        once_per_boot.append({
            "case": name,
            "file_before": None if text is None else read_file_text(text),
            "mails": [{"event_type": m["event_type"], "title": m["title"], "severity": m["severity"],
                       "recipients": m["recipients"], "cooldown_sec": m["cooldown_sec"]} for m in d.emailer.sent],
            "file_after": read_file(d.state_path),
        })
    wording = []
    for name, prior, end in PREVIOUS_RUN_WORDING:
        d = make_diagnostics(tmp_path, monkeypatch, None, prior_state=prior, black_box_end=end)
        d.check_boot_report()
        details = d.emailer.sent[0]["details"]
        wording.append({"case": name, "previous_file": prior, "black_box_end": end,
                        "report_says": {key: details[key] for key in (
                            "Machine started", "Previous run ended", "Last sign of life before that", "Time it was off")}})
    return {
        "about": "Diagnostics: diagnostics_state.json and the boot report. The machine booted 300 s before "
                 f"the frozen clock ({NOW:.0f}); this boot is {THIS_BOOT}; zone IST-5:30.",
        "once_per_boot": once_per_boot,
        "previous_run_wording": wording,
    }


def read_file_text(text):
    try:
        return json.loads(text)
    except ValueError:
        return {"not JSON": text}


def test_boot_report_once_per_boot_and_its_wording_of_the_previous_run(tmp_path, monkeypatch, fixed_zone):
    document = boot_report_document(tmp_path, monkeypatch)
    assert dg.BOOT_REPORT_AFTER_SEC == 330             # held by the cases at 320 s and 340 s
    sent = {row["case"]: len(row["mails"]) for row in document["once_per_boot"]}
    assert sent == {
        "no file": 1,
        "report already sent for this boot": 0,
        "report sent for an earlier boot": 1,
        "earlier boot, with a key this code does not know": 1,
        "a file cut off in the middle": 1,
        "no file, clock not yet set": 0,
        "no file, RapidAlert started 10 s ago": 0,
        "no file, RapidAlert started 320 s ago: just before the 330 s": 0,
        "no file, RapidAlert started 340 s ago: just after the 330 s": 1,
    }
    after = {row["case"]: row["file_after"] for row in document["once_per_boot"]}
    assert after["no file"] == {"boot_report_for": THIS_BOOT}
    assert after["earlier boot, with a key this code does not know"] == {"boot_report_for": THIS_BOOT, "key_of_another_build": 7}
    assert after["a file cut off in the middle"] == {"boot_report_for": THIS_BOOT}
    assert after["no file, clock not yet set"] is None and after["no file, RapidAlert started 10 s ago"] is None
    says = {row["case"]: row["report_says"]["Previous run ended"][:8] for row in document["previous_run_wording"]}
    assert says == {
        "previous file said RUNNING": "ABRUPTLY",
        "previous file said RUNNING, black box has a later sample": "ABRUPTLY",
        "previous file said CLEAN_SHUTDOWN": "cleanly ",
        "there was no previous file": "ABRUPTLY",          # as the code is today: a first start reads as abrupt
    }
    check_golden("diagnostics_state.json", document)


# ══════════════════════════════════════════════════════════════════════
#  watchdog_incidents.json
# ══════════════════════════════════════════════════════════════════════

CONTAINER = "synthetic_model_1"
EXITED = {"exists": True, "running": False, "status": "exited", "oom_killed": False, "exit_code": 1}
RUNNING = {"exists": True, "running": True, "status": "running", "oom_killed": False, "exit_code": 0}
NO_ANSWER_FROM_DOCKER = {"exists": True, "status": "inspect_timeout"}


def incident(**changed):
    """One open incident as _save_incidents writes it (first restart tried 10 minutes ago, one mail sent)."""
    record = {"opened_wall": NOW - 600, "attempts": 1, "mails": 1, "escalated": False, "last_mail_wall": NOW - 600,
              "crash_reason": "synthetic crash reason", "cause": "synthetic cause", "advice": "synthetic advice",
              "evidence": "synthetic evidence", "restart_can_fix": True}
    record.update(changed)
    return {CONTAINER: record}


SIX_HOURS = 6 * 3600.0             # the reminder interval, written out: a changed constant must show here

INCIDENT_CASES = [
    # name, file text (None: no file), the model answers, what docker says about the container
    ("no file, container exited", None, False, EXITED),
    ("no file, container healthy", None, True, RUNNING),
    ("open incident after 1 attempt, still exited", json.dumps(incident()), False, EXITED),
    ("open incident after 3 attempts, not yet reported as unrecovered, still exited",
     json.dumps(incident(attempts=3)), False, EXITED),
    ("reported as unrecovered an hour ago, still exited",
     json.dumps(incident(attempts=4, escalated=True, mails=2, last_mail_wall=NOW - 3600)), False, EXITED),
    ("reported as unrecovered more than 6 hours ago, still exited",
     json.dumps(incident(attempts=4, escalated=True, mails=2, last_mail_wall=NOW - SIX_HOURS - 1)), False, EXITED),
    ("open incident, container runs but the model does not answer yet", json.dumps(incident()), False, RUNNING),
    ("open incident with its last mail more than 6 hours ago, container runs, model does not answer",
     json.dumps(incident(last_mail_wall=NOW - SIX_HOURS - 1)), False, RUNNING),
    ("open incident, the model answers again", json.dumps(incident(attempts=2)), True, RUNNING),
    ("open incident, docker does not answer", json.dumps(incident()), False, NO_ANSWER_FROM_DOCKER),
    ("record that carries last_attempt_mono", json.dumps(incident(last_attempt_mono=123.0)), False, RUNNING),
    ("a file that holds a list", "[]", False, EXITED),
    ("a file cut off in the middle", '{"synthetic_model_1": {"opened_wa', False, EXITED),
]

# What goes out in each case, in one glance; the golden holds the same with the mails and the files.
EXPECTED_INCIDENT_MAILS = {
    "no file, container exited": (["down"], 1),
    "no file, container healthy": ([], 0),
    "open incident after 1 attempt, still exited": ([], 1),                      # no second "down" mail
    "open incident after 3 attempts, not yet reported as unrecovered, still exited": (["unrecovered"], 1),
    # after a backend restart the slow retry does not wait: one restart is tried at once
    "reported as unrecovered an hour ago, still exited": ([], 1),
    "reported as unrecovered more than 6 hours ago, still exited": (["reminder"], 1),
    "open incident, container runs but the model does not answer yet": ([], 0),
    "open incident with its last mail more than 6 hours ago, container runs, model does not answer": (["reminder"], 0),
    "open incident, the model answers again": (["serving again"], 0),
    "open incident, docker does not answer": ([], 0),
    "record that carries last_attempt_mono": ([], 0),
    "a file that holds a list": (["down"], 1),                                   # read as no record: reported anew
    "a file cut off in the middle": (["down"], 1),
}


def run_incident_case(tmp_path, monkeypatch, text, healthy, docker_says):
    monkeypatch.setattr(wd, "time", Stand(time, time=lambda: NOW))
    monkeypatch.setattr(wd, "error_tracker", MagicMock())
    path = tmp_path / "watchdog_incidents.json"
    path.unlink(missing_ok=True)
    if text is not None:
        path.write_text(text)
    pool = MagicMock()
    pool.get_stats.return_value = [{"url": "http://synthetic.invalid:9901", "healthy": healthy}]
    mgr = MagicMock()
    mgr._get_sys_config.return_value = {
        "vllm_endpoints": [{"url": "http://synthetic.invalid:9901", "container_name": CONTAINER,
                            "mig_uuid": "SLICE-1", "sm_count": 6, "model": "synthetic-model"}],
        "maintenance_restart_enabled": False,
    }
    mgr.inspect_container = AsyncMock(side_effect=lambda name: dict(docker_says))
    mgr.can_restart.return_value = (True, "OK")
    mgr.restart_container = AsyncMock(return_value=(True, "synthetic: restart accepted"))
    mgr.get_container_logs = AsyncMock(return_value="synthetic container log")
    mgr.get_hardware_telemetry.return_value = {"ram_status": "synthetic memory", "gpu_status": "synthetic gpu"}
    mgr.get_solving_tools_guide.return_value = {"Synthetic tool": "synthetic command"}
    mgr.diagnose_crash = lambda logs, cinfo: {"cause": "synthetic cause", "advice": "synthetic advice",
                                              "evidence": "synthetic evidence", "restart_can_fix": True}
    mailer = MagicMock()
    watchdog = wd.SystemWatchdog(
        camera_manager=MagicMock(), frame_store=MagicMock(), vlm_pool=pool, ws_manager=MagicMock(),
        storage=MagicMock(), watchdog_emailer=mailer, container_mgr=mgr, db_path=tmp_path / "synthetic.db",
        incident_state_path=path,
    )
    read_at_start = copy.deepcopy(watchdog._container_incidents)
    asyncio.run(watchdog._audit_and_heal_containers())

    mails = []
    for call in mailer.send_container_crash_alert.call_args_list:
        kw = call.kwargs
        mails.append({"mail": kw["stage"], "crash_reason": kw["crash_reason"], "action_taken": kw["action_taken"],
                      "cooldown_sec": kw["cooldown_sec"], "details": kw["details"], "diagnosis": kw["diagnosis"]})
    for call in mailer.send_resolution_alert.call_args_list:
        kw = call.kwargs
        mails.append({"mail": "serving again", "event_type": kw["event_type"], "title": kw["title"],
                      "message": kw["message"], "force": kw["force"], "details": kw["details"]})
    return {"read_at_start": read_at_start, "mails": mails, "restarts_tried": mgr.restart_container.await_count,
            "file_after": read_file(path)}


def incident_document(tmp_path, monkeypatch):
    rows = []
    for name, text, healthy, docker_says in INCIDENT_CASES:
        result = run_incident_case(tmp_path, monkeypatch, text, healthy, docker_says)
        rows.append(dict({"case": name, "file_before": None if text is None else read_file_text(text),
                          "model_answers": healthy, "docker_says": docker_says}, **result))
    return {
        "about": "SystemWatchdog: watchdog_incidents.json read by a newly started backend, then one audit. "
                 f"Clock frozen at {NOW:.0f}; zone IST-5:30.",
        "cases": rows,
    }


def test_open_incident_record_and_the_mails_after_a_backend_restart(tmp_path, monkeypatch, fixed_zone):
    assert (wd.SystemWatchdog.REMINDER_SEC, wd.SystemWatchdog.MAX_FAST_ATTEMPTS, wd.SystemWatchdog.SLOW_RETRY_SEC) \
        == (SIX_HOURS, 3, 1800.0)
    document = incident_document(tmp_path, monkeypatch)
    rows = {row["case"]: row for row in document["cases"]}
    assert {name: ([m["mail"] for m in row["mails"]], row["restarts_tried"]) for name, row in rows.items()} \
        == EXPECTED_INCIDENT_MAILS

    # the record on disk: the monotonic time of the last attempt is never written, and is 0.0 after reading
    written = rows["no file, container exited"]["file_after"][CONTAINER]
    assert sorted(written) == ["advice", "attempts", "cause", "crash_reason", "escalated", "evidence",
                               "last_mail_wall", "mails", "opened_wall", "restart_can_fix"]
    assert written["attempts"] == 1 and written["mails"] == 1 and written["opened_wall"] == NOW
    assert all(record["last_attempt_mono"] == 0.0 for row in rows.values() for record in row["read_at_start"].values())
    assert rows["a file that holds a list"]["read_at_start"] == {}
    assert rows["a file cut off in the middle"]["read_at_start"] == {}
    # cleared, not deleted, when the model answers; the mail is forced because this process never sent the alert
    assert rows["open incident, the model answers again"]["file_after"] == {}
    assert rows["open incident, the model answers again"]["mails"][0]["force"] is True
    # nothing happened: the file is not rewritten
    assert rows["open incident, docker does not answer"]["file_after"] == incident()
    assert rows["no file, container healthy"]["file_after"] is None
    after = rows["open incident after 3 attempts, not yet reported as unrecovered, still exited"]["file_after"][CONTAINER]
    assert (after["escalated"], after["mails"], after["attempts"], after["last_mail_wall"]) == (True, 2, 4, NOW)
    check_golden("watchdog_incidents.json", document)


# ══════════════════════════════════════════════════════════════════════
#  service_requests_pending.json
# ══════════════════════════════════════════════════════════════════════

FAR_FUTURE, LONG_AGO = 4e9, 1.0     # "until" of an entry: still wanted / past its resend hours

TICKET_SETTINGS = {"enabled": True, "url": "https://tickets.invalid/raise", "lookup_url": "https://tickets.invalid/list",
                   "media_upload_url": "https://tickets.invalid/upload", "enterprise_code": "SYN-ENT",
                   "property_id": "SYN-PROP", "category": "Synthetic", "title": "{camera}"}

POST_ANSWERS = {                   # what the outside system answers to the request of the entry under test
    "200 taken": (True, 200, "ok"),
    "400 refused as such": (False, 400, "refused"),
    "404 refused for itself": (False, 404, "refused"),
    "429 busy": (False, 429, "busy"),
    "503 away": (False, 503, "away"),
    "not reached": (False, 0, "network error (synthetic)"),
    "no answer": (False, sr.NO_ANSWER, "no answer after the request went out (synthetic)"),
}
LIST_ANSWERS = {"found in the list": "SYN-TICKET-1", "not in the list": "", "list cannot be asked": None}
ENTRY_KINDS = {                    # the flags of a kept entry
    "kept, never went out": {"going_out": False},
    "was going out when the backend stopped": {"going_out": True},
    "went out once without an answer": {"going_out": False, "unanswered": 1},
}


def kept_alert(key):
    return {"id": key, "event_id": key, "incident_id": f"INC-{key}", "cam": f"CAM_{key.upper()}", "severity": "HIGH",
            "ts": NOW, "timestamp": "2027-01-15 13:30:00", "observation": "synthetic observation"}


def entry(key, until=FAR_FUTURE, **flags):
    return dict({"alert": kept_alert(key), "clip_path": None, "until": until}, **flags)


def make_notifier(tmp_path, monkeypatch, answer="200 taken", in_list="list cannot be asked"):
    settings = tmp_path / "service_request.json"
    settings.write_text(json.dumps(TICKET_SETTINGS))
    n = sr.ServiceRequestNotifier(settings, tmp_path / "service_requests.jsonl", env_get=lambda name, default="": default)
    n.asked, n.posted, n.logged = [], [], []

    def post(cfg, payload, picture=None):
        n.posted.append(payload["Title"])
        return POST_ANSWERS[answer] if payload["Title"] == "CAM_ONE" else POST_ANSWERS["200 taken"]

    def upload(cfg, item):
        raise AssertionError("no media in these entries")

    def listed(cfg, alert):
        n.asked.append(alert["id"])
        return LIST_ANSWERS[in_list]

    n._post, n._upload, n.raised_already = post, upload, listed
    tracker = MagicMock()
    tracker.capture_error.side_effect = lambda message, **kw: n.logged.append(message.split("was not raised: ", 1)[-1])
    monkeypatch.setattr(sr, "error_tracker", tracker)
    return n


def one_pass(tmp_path, monkeypatch, entries, answer="200 taken", in_list="list cannot be asked", sending=()):
    """One resend pass over a synthetic pending file; what was asked, posted, logged and what the file holds after."""
    n = make_notifier(tmp_path, monkeypatch, answer, in_list)
    n.pending_path.write_text(json.dumps(entries))
    n._sending.update(sending)
    taken = asyncio.run(n.resend_pending())
    after = json.loads(n.pending_path.read_text())
    return {
        "counted_as_raised": taken,
        "asked_the_list_about": n.asked,
        "posted": n.posted,
        "written_to_the_error_log": n.logged,
        "kept_after": {item["alert"]["id"]: {k: v for k, v in item.items() if k in ("going_out", "unanswered")} for item in after},
    }


def resend_table(tmp_path, monkeypatch):
    """Every kind of entry x what the list says x what the system answers; a second entry shows whether the pass went on."""
    rows = []
    for kind, flags in ENTRY_KINDS.items():
        lookups = ["(not asked)"] if kind == "kept, never went out" else list(LIST_ANSWERS)
        for in_list in lookups:
            answers = ["(not sent)"] if in_list == "found in the list" else list(POST_ANSWERS)
            for answer in answers:
                result = one_pass(tmp_path, monkeypatch, [entry("one", **flags), entry("next", going_out=False)],
                                  answer if answer in POST_ANSWERS else "200 taken",
                                  in_list if in_list in LIST_ANSWERS else "list cannot be asked")
                rows.append(dict({"entry": kind, "list": in_list, "answer": answer}, **result))
    return rows


def decision(row):
    """One row in a word: what became of the entry / whether the pass went on to the next entry."""
    fate = "kept" if "one" in row["kept_after"] else "dropped"
    return f"{fate}, {'pass goes on' if 'CAM_NEXT' in row['posted'] else 'pass stops'}"


def test_resend_decisions_for_every_kind_of_entry_and_answer(tmp_path, monkeypatch):
    rows = resend_table(tmp_path, monkeypatch)
    assert len(rows) == 7 + 2 * (1 + 7 + 7)

    # by the answer of the system, for an entry that is sent (the same whatever the entry's flags) ...
    sent_rows = [row for row in rows if row["answer"] != "(not sent)"]
    by_answer = {}
    for row in sent_rows:
        by_answer.setdefault(row["answer"], set()).add(decision(row))
    first_time = {a: d for a, d in by_answer.items() if a != "no answer"}
    assert first_time == {
        "200 taken": {"dropped, pass goes on"},
        "400 refused as such": {"dropped, pass goes on"},          # sending it again cannot help
        "404 refused for itself": {"kept, pass goes on"},
        "429 busy": {"kept, pass stops"},
        "503 away": {"kept, pass stops"},
        "not reached": {"kept, pass stops"},
    }
    # ... except "no answer": kept the first time, given up the second (UNANSWERED_TRIES = 2)
    assert sr.UNANSWERED_TRIES == 2
    # the answers after which a request is never sent again; only 400 is sent through the table above
    assert sr.REFUSED_FOR_GOOD == (400, 413, 422)
    no_answer = {row["entry"]: decision(row) for row in sent_rows if row["answer"] == "no answer" and row["list"] != "not in the list"}
    assert no_answer == {
        "kept, never went out": "kept, pass stops",
        "was going out when the backend stopped": "kept, pass stops",
        "went out once without an answer": "dropped, pass stops",
    }

    # the list is asked only for an entry that may have reached the system, and before it is sent
    for row in rows:
        assert row["asked_the_list_about"] == ([] if row["entry"] == "kept, never went out" else ["one"])
        if row["list"] == "found in the list":
            assert row["posted"] == ["CAM_NEXT"] and "one" not in row["kept_after"] and row["counted_as_raised"] == 2
        else:
            assert row["posted"][0] == "CAM_ONE"
        # "not in the list" and "list cannot be asked" are treated alike
    same = lambda row: {k: v for k, v in row.items() if k != "list"}
    missing = [same(r) for r in rows if r["list"] == "not in the list"]
    unknown = [same(r) for r in rows if r["list"] == "list cannot be asked"]
    assert missing == unknown

    # the marks on a kept entry after the pass
    marks = {(row["entry"], row["answer"]): row["kept_after"].get("one") for row in sent_rows if row["list"] != "not in the list"}
    assert marks[("kept, never went out", "503 away")] == {"going_out": False}
    assert marks[("kept, never went out", "no answer")] == {"going_out": True, "unanswered": 1}
    assert marks[("was going out when the backend stopped", "404 refused for itself")] == {"going_out": False}
    assert marks[("went out once without an answer", "503 away")] == {"going_out": False, "unanswered": 1}
    assert marks[("went out once without an answer", "no answer")] is None


def other_passes(tmp_path, monkeypatch):
    return {
        "entry past its resend hours": one_pass(tmp_path, monkeypatch, [entry("one", until=LONG_AGO), entry("next")]),
        "entry that is being sent or waits for its second look": one_pass(
            tmp_path, monkeypatch, [entry("one"), entry("next")], sending=["one"]),
        "entry without an until": one_pass(tmp_path, monkeypatch, [{"alert": kept_alert("one"), "clip_path": None}, entry("next")]),
        "things in the file that are not entries": one_pass(
            tmp_path, monkeypatch, ["text", 7, {"clip_path": None}, {"alert": "text"}, entry("next")]),
    }


def test_entries_that_are_not_sent(tmp_path, monkeypatch):
    out = other_passes(tmp_path, monkeypatch)
    old = out["entry past its resend hours"]
    assert old["posted"] == ["CAM_NEXT"] and "one" not in old["kept_after"]
    assert old["written_to_the_error_log"] == ["the system did not take it in 24 hours; given up"]
    busy = out["entry that is being sent or waits for its second look"]
    assert busy["posted"] == ["CAM_NEXT"] and busy["kept_after"] == {"one": {}}
    # As the code is today: an entry without "until" counts as past its hours and is given up.
    assert "one" not in out["entry without an until"]["kept_after"]
    # Anything that is not an entry is not read, and is gone from the file after the next write.
    odd = out["things in the file that are not entries"]
    assert odd["posted"] == ["CAM_NEXT"] and odd["kept_after"] == {}


def kept_entries(tmp_path, monkeypatch):
    """The file as _keep writes it, and what _pending reads from files that are not what it wrote."""
    n = make_notifier(tmp_path, monkeypatch)
    cfg = n.load_config()
    full_alert = dict(kept_alert("one"), second_check="synthetic second check", thumbnail_b64="c3ludGhldGlj",
                      pictures=[{"b64": "c3ludGhldGlj", "label": "t 0.0s"}], activity="ACTIVE", safety="DANGER",
                      labels=["t 0.0s"], is_followup=False, thumbnails_b64=["c3ludGhldGlj"], clip_path="/clips/x.mp4",
                      cycle=1, parent_id=None, trigger_mode="TRIGGER")
    n._keep(full_alert, None, cfg)
    first = json.loads(n.pending_path.read_text())
    n._keep(full_alert, tmp_path / "clip.mp4", cfg, going_out=True)           # the same alert again: still one entry
    second = json.loads(n.pending_path.read_text())
    second[0]["clip_path"] = second[0]["clip_path"].replace(str(tmp_path), "<folder>")
    n._keep(kept_alert("two"), None, cfg)
    order = [item["alert"]["id"] for item in json.loads(n.pending_path.read_text())]

    read = {}
    for name, text in (("no file", None), ("an empty file", ""), ("a file cut off in the middle", '[{"alert": {"id": "o'),
                       ("an object instead of a list", '{"alert": {"id": "one"}}'),
                       ("a list with things that are not entries", json.dumps(["text", {"alert": "text"}, entry("one")]))):
        n.pending_path.unlink(missing_ok=True)
        if text is not None:
            n.pending_path.write_text(text)
        read[name] = [item["alert"]["id"] for item in n._pending()]
    return {"alert_given": full_alert, "kept_before_sending": first, "kept_while_going_out": second,
            "order_after_a_second_alert": order, "read_from": read,
            "resend_hours": cfg["resend_hours"], "file_name": n.pending_path.name,
            "beside": n.log_path.name}


def test_entry_kept_for_a_request(tmp_path, monkeypatch):
    out = kept_entries(tmp_path, monkeypatch)
    assert out["file_name"] == "service_requests_pending.json" and out["beside"] == "service_requests.jsonl"
    (first,), (second,) = out["kept_before_sending"], out["kept_while_going_out"]
    assert sorted(first) == ["alert", "clip_path", "going_out", "until"]
    assert sorted(first["alert"]) == ["cam", "event_id", "id", "incident_id", "observation", "pictures", "second_check",
                                      "severity", "thumbnail_b64", "timestamp", "ts"]
    assert first["until"] == NOW + 24 * 3600 and first["going_out"] is False and first["clip_path"] is None
    assert second["going_out"] is True and second["clip_path"] == "<folder>/clip.mp4"
    assert out["order_after_a_second_alert"] == ["one", "two"]                   # oldest first
    assert out["read_from"] == {"no file": [], "an empty file": [], "a file cut off in the middle": [],
                                "an object instead of a list": [], "a list with things that are not entries": ["one"]}


def test_service_requests_pending_golden(tmp_path, monkeypatch):
    check_golden("service_requests_pending.json", {
        "about": "ServiceRequestNotifier: service_requests_pending.json. In 'resend_pass' the entry under test "
                 "is 'one' (camera CAM_ONE); the entry 'next' behind it is always taken (200) and shows whether "
                 "the pass went on.",
        "entry": kept_entries(tmp_path, monkeypatch),
        "resend_pass": resend_table(tmp_path, monkeypatch),
        "other_passes": other_passes(tmp_path, monkeypatch),
    })
