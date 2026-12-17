"""Error log: nothing a test records reaches the real log, the full record reaches the disk, and a refused database write is not lost."""
import json
import sqlite3

from backend.core import error_tracker as et
from backend.core.config import DATABASE_PATH, LOGS_DIR
from backend.core.error_tracker import ErrorTracker, error_tracker


def test_under_test_nothing_points_at_the_real_log_or_database():
    assert et.UNDER_TEST
    assert error_tracker.db_path != DATABASE_PATH
    assert LOGS_DIR not in error_tracker.journal_path.parents
    for h in et.logger.handlers:
        name = getattr(h, "baseFilename", "")
        assert not name or not name.startswith(str(LOGS_DIR))


def test_journal_holds_the_stack_trace_and_the_context(tmp_path):
    t = ErrorTracker(db_path=tmp_path / "e.db", journal_path=tmp_path / "errors.jsonl")
    t.set_context_provider(lambda: {"machine": {"hot": 71.5, "supply_v": 28.0}, "app": {"cams_live": 20, "queue": 3}})
    try:
        raise ValueError("bad frame")
    except ValueError as exc:
        t.capture_exception(exc, component="Scheduler", effect="check skipped", camera="GATE")
    t.capture_error("slice missing", component="Watchdog", effect="shard out", severity="CRITICAL")
    rows = [json.loads(l) for l in (tmp_path / "errors.jsonl").read_text().splitlines()]
    assert [r["error_type"] for r in rows] == ["ValueError", "RuntimeError"]
    assert "raise ValueError" in rows[0]["stack_trace"] and rows[0]["camera"] == "GATE"
    ctx = rows[0]["ctx"]
    assert ctx["machine"]["hot"] == 71.5 and ctx["app"]["queue"] == 3
    assert ctx["pid"] > 0 and ctx["thread"] and "process_up_s" in ctx
    assert [r["message"] for r in t.read_journal(limit=1)] == ["slice missing"]


def test_a_failing_context_provider_does_not_lose_the_error(tmp_path):
    t = ErrorTracker(db_path=tmp_path / "e.db", journal_path=tmp_path / "errors.jsonl")
    t.set_context_provider(lambda: 1 / 0)
    t.capture_error("still recorded", component="X", effect="none")
    row = json.loads((tmp_path / "errors.jsonl").read_text().splitlines()[0])
    assert row["message"] == "still recorded" and "ZeroDivisionError" in row["ctx"]["context_error"]


def test_a_record_the_database_refuses_is_written_with_the_next_one(tmp_path):
    db = tmp_path / "e.db"
    t = ErrorTracker(db_path=db, journal_path=tmp_path / "errors.jsonl")
    t.db_path = tmp_path / "missing_folder" / "e.db"          # the database cannot be opened
    t.capture_error("first", component="X", effect="none")
    assert len(t._unsaved) == 1 and t._db_failures == 1
    assert len((tmp_path / "errors.jsonl").read_text().splitlines()) == 1     # on disk all the same
    t.db_path = db
    t.capture_error("second", component="X", effect="none")
    assert len(t._unsaved) == 0
    with sqlite3.connect(db) as conn:
        assert sorted(r[0] for r in conn.execute("select message from error_logs")) == ["first", "second"]


def test_clear_empties_the_list_but_not_the_journal(tmp_path):
    t = ErrorTracker(db_path=tmp_path / "e.db", journal_path=tmp_path / "errors.jsonl")
    t.capture_error("kept", component="X", effect="none")
    t.clear()
    assert t.count() == 0 and len(t.read_journal()) == 1


def test_journal_rotates_and_keeps_three_old_files(tmp_path, monkeypatch):
    monkeypatch.setattr(et, "JOURNAL_MAX_BYTES", 300)
    t = ErrorTracker(db_path=tmp_path / "e.db", journal_path=tmp_path / "errors.jsonl")
    for i in range(12):
        t.capture_error(f"error {i} " + "x" * 200, component="X", effect="none")
    names = sorted(p.name for p in tmp_path.glob("errors.jsonl*"))
    assert names == ["errors.jsonl", "errors.jsonl.1", "errors.jsonl.2", "errors.jsonl.3"]
