"""
Pins the database schema: what every table creator of today's code leaves in sqlite_master of an empty database.

What is pinned (tests/golden/schema.sql)
    Six places create tables, all in the one database file of a site:
        ErrorTracker._init_db                 backend/core/error_tracker.py     error_logs
        StorageManager._init_schema           backend/services/storage.py       analyses, incident_frames, meta,
                                                                                watchdog_sanitation_log
        AuthService._init_schema              backend/services/auth_service.py  admin_users, admin_sessions
        ReportingService._init_schema         backend/services/reporting_service.py  reports
        WatchdogEmailer._conn                 backend/services/watchdog_emailer.py   watchdog_sanitation_log (again)
        SystemWatchdog._record_sanitation     backend/services/watchdog.py      watchdog_sanitation_log (again; only
                                                                                when it has no storage object)
    The golden holds the sqlite_master text (tables, indexes, the statements exactly as stored) of all six on
    one database in the order of a real start, then of each creator alone, with the arguments each one
    connects with, the PRAGMA statements it sets, the journal mode it leaves the file in and the rows it puts in.

Which later step relies on it
    Step 32 (one owner of the database schema): the statements move verbatim into one module and the
    connection pragmas stay per role exactly as they are. The golden must be identical before and after.

How to regenerate the golden on purpose
    RA_UPDATE_GOLDEN=1 python3 -m pytest tests/characterisation/test_db_schema.py -q -p no:cacheprovider
    A golden may change only in a commit that carries the owner's sign-off.

Every database is a new file in pytest's temporary folder; nothing under data/ is opened. The first admin
password comes from the test's environment, so .env is neither read for it nor written.
"""
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core import env as env_file  # noqa: E402
from backend.core import error_tracker as error_tracker_module  # noqa: E402
from backend.services import auth_service as auth_module  # noqa: E402
from backend.services import reporting_service as reporting_module  # noqa: E402
from backend.services import storage as storage_module  # noqa: E402
from backend.services import watchdog as watchdog_module  # noqa: E402
from backend.services import watchdog_emailer as emailer_module  # noqa: E402

GOLDEN = ROOT / "tests" / "golden" / "schema.sql"
UPDATE = os.environ.get("RA_UPDATE_GOLDEN") == "1"


class Traced:
    """The sqlite3 module as one module under test sees it: connect() notes its arguments and every PRAGMA that sets a value."""

    def __init__(self, log):
        self._log = log

    def __getattr__(self, name):
        return getattr(sqlite3, name)

    def connect(self, *args, **kwargs):
        conn = sqlite3.connect(*args, **kwargs)
        call = "connect(" + ", ".join(f"{k}={v!r}" for k, v in sorted(kwargs.items())) + ")"
        if call not in self._log["connects"]:
            self._log["connects"].append(call)

        def note(statement):
            text = " ".join(statement.split())
            if text.upper().startswith("PRAGMA") and "=" in text and text not in self._log["pragmas"]:
                self._log["pragmas"].append(text)

        conn.set_trace_callback(note)
        return conn


# ── The six creators ─────────────────────────────────────────────────
# Each takes the database path and a folder for anything else it wants, and returns a function that closes
# what it left open.

def create_error_log(db, folder):
    error_tracker_module.ErrorTracker(db_path=db, journal_path=folder / "errors.jsonl")
    return lambda: None


def _close_local(service):
    def close():
        conn = getattr(service._local, "conn", None)
        if conn is not None:
            conn.close()
            service._local.conn = None
    return close


def create_storage(db, folder):
    return _close_local(storage_module.StorageManager(db))


def create_auth(db, folder):
    return _close_local(auth_module.AuthService(db))


def create_reports(db, folder):
    return _close_local(reporting_module.ReportingService(db, folder / "no-settings.json", vlm_pool=None, frame_store=None))


def create_emailer_log(db, folder):
    emailer = emailer_module.WatchdogEmailer(db_path=db, config_path=folder / "no-settings.json")
    emailer._conn()                                   # the table is made when the mailer first opens the database
    return _close_local(emailer)


def create_watchdog_log(db, folder):
    watchdog = watchdog_module.SystemWatchdog(
        camera_manager=MagicMock(), frame_store=MagicMock(), vlm_pool=MagicMock(), ws_manager=MagicMock(),
        storage=None, watchdog_emailer=None, container_mgr=MagicMock(), db_path=db)
    watchdog._record_sanitation({"pid": 1, "name": "synthetic", "cmd": "synthetic", "reason": "synthetic"})
    return lambda: None


# In the order in which a real start reaches them: the error log when backend.core.error_tracker is imported,
# then the constructors in backend/main.py (storage, auth, reports), then the mailer at its first use. The
# watchdog's own statement runs only without a storage object, which a real start always gives it.
CREATORS = [
    ("ErrorTracker", error_tracker_module, create_error_log),
    ("StorageManager", storage_module, create_storage),
    ("AuthService", auth_module, create_auth),
    ("ReportingService", reporting_module, create_reports),
    ("WatchdogEmailer", emailer_module, create_emailer_log),
    ("SystemWatchdog without storage", watchdog_module, create_watchdog_log),
]

# What each creator makes when it is alone, as read from the source.
EXPECTED_TABLES = {
    "ErrorTracker": ["error_logs"],
    "StorageManager": ["analyses", "incident_frames", "meta", "watchdog_sanitation_log"],
    "AuthService": ["admin_sessions", "admin_users"],
    "ReportingService": ["reports"],
    "WatchdogEmailer": ["watchdog_sanitation_log"],
    "SystemWatchdog without storage": ["watchdog_sanitation_log"],
}
EXPECTED_INDEXES = {
    "ErrorTracker": ["idx_err_camera", "idx_err_component", "idx_err_ts"],
    "StorageManager": [
        "idx_analyses_cam", "idx_analyses_cam_ts", "idx_analyses_event", "idx_analyses_incident", "idx_analyses_safety",
        "idx_analyses_severity", "idx_analyses_trigger", "idx_analyses_ts", "idx_incident_frames_cam",
        "idx_incident_frames_cam_ts", "idx_incident_frames_evt", "idx_incident_frames_inc", "idx_incident_frames_ts",
        "idx_watchdog_sanitation_ts"],
    "AuthService": ["idx_sessions_expires"],
    "ReportingService": ["idx_reports_generated"],
    "WatchdogEmailer": [],
    "SystemWatchdog without storage": [],
}
EXPECTED_PRAGMAS = {
    "ErrorTracker": [],
    "StorageManager": ["PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL", "PRAGMA cache_size=-8000",
                       "PRAGMA busy_timeout=30000"],
    "AuthService": ["PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL"],
    "ReportingService": ["PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL"],
    "WatchdogEmailer": ["PRAGMA journal_mode=WAL"],
    "SystemWatchdog without storage": [],
}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """No real .env, a fixed first admin password, and the error log of the test run's own."""
    monkeypatch.setattr(env_file, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "synthetic-first-password")
    return tmp_path


def run_creators(folder, monkeypatch, names, db_name):
    """Runs the named creators, in the order given, on one new database. Returns its path and what each one did."""
    home = folder / db_name
    home.mkdir()
    db = home / "synthetic.db"
    did = {}
    by_name = {name: (module, create) for name, module, create in CREATORS}
    closers = []
    for name in names:
        module, create = by_name[name]
        log = did[name] = {"connects": [], "pragmas": []}
        with monkeypatch.context() as patch:
            patch.setattr(module, "sqlite3", Traced(log))
            closers.append(create(db, home))
    for close in closers:
        close()
    return db, did


def read_master(db):
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall()
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = [name for kind, name, _, _ in rows if kind == "table"]
        content = {}
        if "meta" in tables:
            content["meta"] = [f"{key}={value}" for key, value in conn.execute("SELECT key, value FROM meta ORDER BY key")]
        if "admin_users" in tables:
            content["admin_users"] = [f"username={row[0]}" for row in conn.execute("SELECT username FROM admin_users ORDER BY id")]
        for table in tables:
            if table not in content and not table.startswith("sqlite_"):
                content[table] = [f"{conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]} row(s)"]
    finally:
        conn.close()
    # a table, then its indexes by name; the tables by name
    rows.sort(key=lambda row: (row[2], row[0] != "table", row[1]))
    return rows, mode, version, content


def render_objects(rows):
    lines = []
    for kind, name, table, sql in rows:
        if kind == "table":
            lines.append(f"-- table {name}")
        else:
            lines.append(f"-- {kind} {name} on {table}")
        lines.append(f"{sql};" if sql else "-- (made by SQLite itself: no statement is stored)")
        lines.append("")
    return lines


def render(folder, monkeypatch):
    """The whole golden text, built from what the creators do now."""
    names = [name for name, _, _ in CREATORS]
    lines = [
        "-- tests/golden/schema.sql",
        "-- Written by tests/characterisation/test_db_schema.py; not edited by hand, not run by anything.",
        "-- sqlite_master of an EMPTY database after today's table creators have run on it.",
        "-- Statements are as SQLite stores them (the text of the CREATE as it stands in the source).",
        "",
        "-- =====================================================================",
        "-- 1. All creators on one database, in the order of a real start:",
        "--    " + ", ".join(names),
        "-- =====================================================================",
    ]
    db, _ = run_creators(folder, monkeypatch, names, "all")
    rows, mode, version, content = read_master(db)
    lines += [f"-- journal mode of the file afterwards: {mode}", f"-- PRAGMA user_version: {version}"]
    lines += [f"-- rows in {table}: {', '.join(values)}" for table, values in sorted(content.items())]
    lines.append("")
    lines += render_objects(rows)

    lines += [
        "-- =====================================================================",
        "-- 2. Each creator alone on its own empty database",
        "-- =====================================================================",
        "",
    ]
    for name in names:
        db, did = run_creators(folder, monkeypatch, [name], "alone-" + name.replace(" ", "-"))
        rows, mode, version, content = read_master(db)
        lines += [
            f"-- ---------- {name} ----------",
            f"-- opens the database with: {' | '.join(did[name]['connects'])}",
            f"-- sets on its connection: {' | '.join(did[name]['pragmas']) or 'nothing'}",
            f"-- journal mode of the file afterwards: {mode}",
        ]
        lines += [f"-- rows in {table}: {', '.join(values)}" for table, values in sorted(content.items())]
        lines.append("")
        lines += render_objects(rows)
    return "\n".join(lines).rstrip("\n") + "\n"


# ── Tests ────────────────────────────────────────────────────────────

def test_each_creator_alone_makes_these_tables_and_indexes_and_sets_these_pragmas(isolated, monkeypatch):
    for name, _, _ in CREATORS:
        db, did = run_creators(isolated, monkeypatch, [name], "alone-" + name.replace(" ", "-"))
        rows, mode, _, _ = read_master(db)
        tables = sorted(n for kind, n, _, _ in rows if kind == "table" and not n.startswith("sqlite_"))
        indexes = sorted(n for kind, n, _, _ in rows if kind == "index" and not n.startswith("sqlite_"))
        assert tables == EXPECTED_TABLES[name], name
        assert indexes == EXPECTED_INDEXES[name], name
        assert did[name]["pragmas"] == EXPECTED_PRAGMAS[name], name
        assert mode == ("wal" if "PRAGMA journal_mode=WAL" in EXPECTED_PRAGMAS[name] else "delete"), name
        assert [kind for kind, _, _, _ in rows if kind not in ("table", "index")] == []        # no view, no trigger


def test_all_creators_on_one_database_make_eight_tables_whatever_the_order(isolated, monkeypatch):
    names = [name for name, _, _ in CREATORS]
    forward, _ = run_creators(isolated, monkeypatch, names, "forward")
    backward, _ = run_creators(isolated, monkeypatch, names[::-1], "backward")
    rows_f, mode, version, content = read_master(forward)
    rows_b, _, _, _ = read_master(backward)
    tables = sorted(n for kind, n, _, _ in rows_f if kind == "table" and not n.startswith("sqlite_"))
    assert tables == ["admin_sessions", "admin_users", "analyses", "error_logs", "incident_frames", "meta", "reports",
                      "watchdog_sanitation_log"]
    assert mode == "wal" and version == 0
    assert content["meta"] == [f"db_version={storage_module.StorageManager.DB_VERSION}"] == ["db_version=2"]
    assert content["admin_users"] == ["username=admin"]
    # Same objects in either order. Only the stored text of watchdog_sanitation_log depends on who came first.
    assert [(kind, name, table) for kind, name, table, _ in rows_f] == [(kind, name, table) for kind, name, table, _ in rows_b]
    differing = [name for (_, name, _, sql_f), (_, _, _, sql_b) in zip(rows_f, rows_b) if sql_f != sql_b]
    assert differing == ["watchdog_sanitation_log"]


def test_the_three_statements_for_watchdog_sanitation_log_make_the_same_columns(isolated, monkeypatch):
    columns = {}
    for name in ("StorageManager", "WatchdogEmailer", "SystemWatchdog without storage"):
        db, _ = run_creators(isolated, monkeypatch, [name], "columns-" + name.replace(" ", "-"))
        conn = sqlite3.connect(str(db))
        try:
            columns[name] = conn.execute("PRAGMA table_info(watchdog_sanitation_log)").fetchall()
        finally:
            conn.close()
    assert columns["StorageManager"] == columns["WatchdogEmailer"] == columns["SystemWatchdog without storage"]
    assert [column[1] for column in columns["StorageManager"]] == [
        "id", "ts", "timestamp", "pid", "name", "cmd", "rss_mb", "cpu_pct", "reason"]


def test_running_the_creators_a_second_time_changes_nothing(isolated, monkeypatch):
    names = [name for name, _, _ in CREATORS]
    home = isolated / "twice"
    db, _ = run_creators(isolated, monkeypatch, names, "twice")
    first = read_master(db)[0]
    by_name = {name: create for name, _, create in CREATORS}
    for name in names:
        by_name[name](db, home)()
    assert read_master(db)[0] == first


def test_schema_golden(isolated, monkeypatch):
    text = render(isolated, monkeypatch)
    assert "synthetic-first-password" not in text and str(isolated) not in text
    if UPDATE:
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(text, encoding="utf-8")
        return
    assert GOLDEN.exists(), f"{GOLDEN} is missing; see the top of this file for the command that writes it"
    golden = GOLDEN.read_text(encoding="utf-8")
    assert text.splitlines() == golden.splitlines()   # readable difference first
    assert text == golden
