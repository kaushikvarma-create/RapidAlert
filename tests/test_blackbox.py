"""Black box: each reading reaches the disk, and the end of the previous run is read back correctly."""
import json
import time

from backend.core import paths
from backend.services import blackbox as bb
from backend.services.blackbox import BlackBox


def test_read_sample_has_time_and_boot_and_never_raises():
    s = bb.read_sample()
    assert s["t"] > 0 and isinstance(s["boot"], str)
    json.dumps(s)                                     # serialisable


def test_recorder_writes_and_syncs_lines(tmp_path):
    box = BlackBox(tmp_path, interval_sec=0.2, helpers=False)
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
    monkeypatch.setattr(bb.blackbox, "previous_run_end", lambda: {"kernel": []})      # not this machine's own record
    assert WatchdogEmailer._blackbox_details(True) == {"Heat and power before the stop": "last reading X; supply 21.5 V"}
    monkeypatch.setattr(bb.blackbox, "previous_run_end", lambda: {"kernel": ["10:50:11 a message"]})
    assert "a message" in WatchdogEmailer._blackbox_details(True)["Kernel messages in the final 5 minutes"]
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


def test_reading_carries_the_boards_own_flags():
    paths.ensure_runtime_dirs()                        # the backend makes the data folder at start; the disk reading looks at it
    bb.read_sample()
    s = bb.read_sample()                               # the second reading has processor use
    assert isinstance(s["alarms"], list)
    for key in ("cool", "cpu", "oc", "net"):
        assert isinstance(s.get(key, {}), dict)
    assert "disk_free_gb" in s


def test_anydesk_state_is_read_from_the_connection_table_and_never_asks_anydesk(monkeypatch):
    asked = []
    table = {"text": ""}

    def cmd(args, timeout=4.0):
        asked.append(args[0])
        return table["text"]

    monkeypatch.setattr(bb, "_cmd", cmd)
    relay = '0 0 192.168.1.74:60370 148.113.16.37:443 users:(("anydesk",pid=21,fd=121))\n'
    local = '0 0 127.0.0.1:41000 127.0.0.1:7070 users:(("anydesk",pid=21,fd=9))\n'
    other = '0 0 192.168.1.74:50000 142.250.1.1:443 users:(("python3",pid=30,fd=5))\n'

    table["text"] = other + local + relay
    assert bb.anydesk_state() == "online"
    monkeypatch.setattr(bb.glob, "glob", lambda pattern: ["/proc/21/comm"])
    monkeypatch.setattr(bb, "_read", lambda path: "anydesk")
    table["text"] = other + local                      # running, but no connection to the outside
    assert bb.anydesk_state() == "offline"
    monkeypatch.setattr(bb, "_read", lambda path: "bash")
    assert bb.anydesk_state() == "not running"
    table["text"] = None                               # the connection table could not be read
    assert bb.anydesk_state() == ""
    assert set(asked) == {"ss"}                        # `anydesk --get-status` leaks handles in AnyDesk: never call it


def test_slow_reading_survives_every_command_failing(monkeypatch):
    monkeypatch.setattr(bb, "_cmd", lambda args, timeout=4.0: None)        # docker, nvidia-smi, anydesk: no answer
    monkeypatch.setattr(bb, "_app_reading", lambda port: {"ok": 0, "why": "URLError", "ms": 3})
    monkeypatch.setattr(bb, "_internet_reading", lambda: 0)
    s = bb.read_slow(port=1, with_anydesk=True)
    assert s["containers"] is None and s["gpu"] is None and s["anydesk"] == "no answer"
    assert s["app"]["ok"] == 0 and s["net"]["internet"] == 0 and "backend" in s["alive"]
    json.dumps(s)


def test_slow_reading_is_attached_to_the_next_line(tmp_path, monkeypatch):
    box = BlackBox(tmp_path, interval_sec=0.2, helpers=False)
    box._slow = {"t": 1.0, "app": {"ok": 1, "cams_live": 20}}
    box._thread = None
    box.start()
    time.sleep(0.7)
    box.stop()
    box._thread.join(timeout=2)
    rows = [json.loads(l) for l in next(tmp_path.glob("[0-9]*.jsonl")).read_text().splitlines()]
    assert rows[0]["sys"]["app"]["cams_live"] == 20
    assert all("sys" not in r for r in rows[1:])       # written once, not repeated


def test_kernel_messages_are_kept_and_found_by_time(tmp_path):
    box = BlackBox(tmp_path, helpers=False)
    box._kernel_write("2026-11-26T14:00:00+05:30 clove kernel: thermal thermal_zone0: critical temperature reached")
    now = time.time()
    lines = box.kernel_lines(now - 5, now + 5)
    assert len(lines) == 1 and lines[0].endswith("critical temperature reached") and "clove kernel" not in lines[0]
    assert box.kernel_lines(now - 100, now - 50) == []
    box._prune()                                       # a fresh file is kept
    assert list(tmp_path.glob("kernel_*.log"))


def test_previous_run_end_reports_flags_links_and_kernel_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(bb, "boot_id", lambda: "newboot")
    now = time.time()
    old = [{"t": now - 700 + i * 2, "boot": "oldboot", "hot": 80.0, "pwr": {"in_v": 28.0, "in_w": 90.0},
            "alarms": ["ina238.in1_min"] if i == 299 else [], "oc": {"oc1": 0 if i < 299 else 2, "oc2": 0},
            "cool": {"cpu": 3 if i > 250 else 0, "fan": 4},
            "net": {"eth": {"up": 0 if i > 290 else 1}}} for i in range(300)]
    old[-2]["sys"] = {"app": {"ok": 0, "why": "TimeoutError"}}
    _write(tmp_path, old + [{"t": now - 10, "boot": "newboot", "hot": 50, "pwr": {"in_v": 28.0, "in_w": 60}}])
    box = BlackBox(tmp_path, helpers=False)
    with open(tmp_path / time.strftime("kernel_%Y%m%d.log"), "a") as f:
        f.write(f"{old[-1]['t'] - 3:.1f}\t2026 clove kernel: soctherm: OC ALARM 0x00000001\n")
        f.write(f"{now - 5:.1f}\t2026 clove kernel: a message from the new boot\n")
    end = box.previous_run_end()
    assert end["alarms"] == ["ina238.in1_min"] and end["oc_events"] == {"oc1": 2, "oc2": 0}
    assert end["throttled"] == ["cpu"] and end["links_down"] == ["eth"]
    assert end["kernel"] == [end["kernel"][0]] and "OC ALARM" in end["kernel"][0]
    text = box.describe_previous_run_end()
    for part in ("chip alarms raised: ina238.in1_min", "over-current events: oc1 +2", "slowed down for heat: cpu",
                 "network link down: eth", "RapidAlert was NOT answering", "OC ALARM"):
        assert part in text
