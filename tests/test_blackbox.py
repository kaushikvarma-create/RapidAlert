"""Black box: each reading reaches the disk, and the end of the previous run is read back correctly."""
import json
import time

from backend.services import blackbox as bb
from backend.services.blackbox import BlackBox


def test_read_sample_has_time_and_boot_and_never_raises():
    s = bb.read_sample()
    assert s["t"] > 0 and isinstance(s["boot"], str)
    json.dumps(s)                                     # serialisable


def test_recorder_writes_and_syncs_lines(tmp_path):
    box = BlackBox(tmp_path, interval_sec=0.2)
    box._thread = None
    box.start()
    time.sleep(0.9)
    box.stop()
    box._thread.join(timeout=2)
    files = list(tmp_path.glob("*.jsonl"))
    assert len(files) == 1
    rows = [json.loads(l) for l in files[0].read_text().splitlines()]
    assert len(rows) >= 3 and all("t" in r and "boot" in r for r in rows)


def _write(tmp_path, rows):
    p = tmp_path / time.strftime("%Y%m%d.jsonl")
    with open(p, "a") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    return p


def test_previous_run_end_describes_the_last_five_minutes_of_the_earlier_boot(tmp_path, monkeypatch):
    monkeypatch.setattr(bb, "boot_id", lambda: "newboot")
    now = time.time()
    old = [{"t": now - 4000 + i * 2, "boot": "oldboot", "hot": 70 + i * 0.1, "fan_pwm": 128,
            "pwr": {"in_v": 28.0 if i < 290 else 21.5, "in_w": 90.0}} for i in range(300)]
    cur = [{"t": now - 10, "boot": "newboot", "hot": 50, "pwr": {"in_v": 28.0, "in_w": 60}}]
    p = _write(tmp_path, old + cur)
    with open(p, "a") as f:
        f.write('{"t": 123, "boot": "old')               # a line cut short by the power going
    box = BlackBox(tmp_path)
    end = box.previous_run_end()
    assert end["last_sample"]["boot"] == "oldboot"
    assert end["hot_last"] == old[-1]["hot"] and end["hot_max"] == old[-1]["hot"]
    assert end["in_v_min"] == 21.5 and end["in_v_last"] == 21.5 and end["fan_pwm_last"] == 128
    assert 100 <= end["samples_in_last_5min"] <= 151
    text = box.describe_previous_run_end()
    assert "supply 21.5 V" in text and "fan drive 50%" in text and "shutdown at 114" in text


def test_no_earlier_boot_gives_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(bb, "boot_id", lambda: "onlyboot")
    _write(tmp_path, [{"t": time.time(), "boot": "onlyboot", "hot": 60}])
    box = BlackBox(tmp_path)
    assert box.previous_run_end() is None and box.describe_previous_run_end() is None
    assert BlackBox(tmp_path / "empty").previous_run_end() is None


def test_outage_mail_carries_the_readings(tmp_path, monkeypatch):
    from backend.services.watchdog_emailer import WatchdogEmailer
    monkeypatch.setattr(bb.blackbox, "describe_previous_run_end", lambda: "last reading X; supply 21.5 V")
    assert WatchdogEmailer._blackbox_details(True) == {"Heat and power before the stop": "last reading X; supply 21.5 V"}
    assert WatchdogEmailer._blackbox_details(False) == {}
    monkeypatch.setattr(bb.blackbox, "describe_previous_run_end", lambda: None)
    assert "no readings on record" in WatchdogEmailer._blackbox_details(True)["Heat and power before the stop"]


def test_only_one_recorder_writes_at_a_time(tmp_path, capsys):
    first, second = BlackBox(tmp_path, interval_sec=0.2), BlackBox(tmp_path, interval_sec=0.2)
    assert first.acquire_recorder_lock() is True
    assert first.acquire_recorder_lock() is True          # asking again is fine
    assert second.acquire_recorder_lock() is False        # another recorder holds it
    second.start()                                        # so it does not start a second writer
    assert second._thread is None
    assert "recorded by the rapidalert-blackbox service" in capsys.readouterr().out
    first._lock_file.close()                              # the first recorder goes away ...
    first._lock_file = None
    assert second.acquire_recorder_lock() is True         # ... and the other can take over
