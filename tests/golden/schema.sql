-- tests/golden/schema.sql
-- Written by tests/characterisation/test_db_schema.py; not edited by hand, not run by anything.
-- sqlite_master of an EMPTY database after today's table creators have run on it.
-- Statements are as SQLite stores them (the text of the CREATE as it stands in the source).

-- =====================================================================
-- 1. All creators on one database, in the order of a real start:
--    ErrorTracker, StorageManager, AuthService, ReportingService, WatchdogEmailer, SystemWatchdog without storage
-- =====================================================================
-- journal mode of the file afterwards: wal
-- PRAGMA user_version: 0
-- rows in admin_sessions: 0 row(s)
-- rows in admin_users: username=admin
-- rows in analyses: 0 row(s)
-- rows in error_logs: 0 row(s)
-- rows in incident_frames: 0 row(s)
-- rows in meta: db_version=2
-- rows in reports: 0 row(s)
-- rows in watchdog_sanitation_log: 1 row(s)

-- table admin_sessions
CREATE TABLE admin_sessions (
                token         TEXT    PRIMARY KEY,
                username      TEXT    NOT NULL,
                created_at    REAL    NOT NULL,
                expires_at    REAL    NOT NULL
            );

-- index idx_sessions_expires on admin_sessions
CREATE INDEX idx_sessions_expires ON admin_sessions(expires_at);

-- index sqlite_autoindex_admin_sessions_1 on admin_sessions
-- (made by SQLite itself: no statement is stored)

-- table admin_users
CREATE TABLE admin_users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT    UNIQUE NOT NULL,
                password_hash TEXT    NOT NULL,
                salt          TEXT    NOT NULL,
                created_at    REAL    NOT NULL,
                last_login    REAL
            );

-- index sqlite_autoindex_admin_users_1 on admin_users
-- (made by SQLite itself: no statement is stored)

-- table analyses
CREATE TABLE analyses (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    cam          TEXT    NOT NULL,
                    ts           REAL    NOT NULL,
                    observation  TEXT,
                    activity     TEXT,
                    workers      TEXT,
                    machinery    TEXT,
                    safety       TEXT,
                    severity     TEXT,
                    reasoning    TEXT,
                    latency      REAL,
                    e2e_latency  REAL,
                    incident_id  TEXT,
                    event_id     TEXT,
                    parent_id    TEXT,
                    trigger_mode TEXT,
                    clip_path    TEXT,
                    keywords     TEXT,
                    threat_level TEXT,
                    confidence   REAL,
                    labels       TEXT,
                    raw          TEXT,
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    total_tokens  INTEGER,
                    error        INTEGER DEFAULT 0
                );

-- index idx_analyses_cam on analyses
CREATE INDEX idx_analyses_cam            ON analyses(cam);

-- index idx_analyses_cam_ts on analyses
CREATE INDEX idx_analyses_cam_ts         ON analyses(cam, ts);

-- index idx_analyses_event on analyses
CREATE INDEX idx_analyses_event          ON analyses(event_id);

-- index idx_analyses_incident on analyses
CREATE INDEX idx_analyses_incident       ON analyses(incident_id);

-- index idx_analyses_safety on analyses
CREATE INDEX idx_analyses_safety         ON analyses(safety);

-- index idx_analyses_severity on analyses
CREATE INDEX idx_analyses_severity       ON analyses(severity);

-- index idx_analyses_trigger on analyses
CREATE INDEX idx_analyses_trigger        ON analyses(trigger_mode);

-- index idx_analyses_ts on analyses
CREATE INDEX idx_analyses_ts             ON analyses(ts);

-- table error_logs
CREATE TABLE error_logs (
                        id TEXT PRIMARY KEY,
                        ts REAL,
                        timestamp TEXT,
                        component TEXT,
                        function TEXT,
                        file TEXT,
                        line INTEGER,
                        camera TEXT,
                        error_type TEXT,
                        message TEXT,
                        effect TEXT,
                        stack_trace TEXT,
                        severity TEXT
                    );

-- index idx_err_camera on error_logs
CREATE INDEX idx_err_camera ON error_logs(camera);

-- index idx_err_component on error_logs
CREATE INDEX idx_err_component ON error_logs(component);

-- index idx_err_ts on error_logs
CREATE INDEX idx_err_ts ON error_logs(ts);

-- index sqlite_autoindex_error_logs_1 on error_logs
-- (made by SQLite itself: no statement is stored)

-- table incident_frames
CREATE TABLE incident_frames (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    incident_id  TEXT    NOT NULL,
                    event_id     TEXT,
                    cam          TEXT    NOT NULL,
                    frame_idx    INTEGER NOT NULL,
                    frame_data   BLOB    NOT NULL,
                    ts           REAL    NOT NULL
                );

-- index idx_incident_frames_cam on incident_frames
CREATE INDEX idx_incident_frames_cam     ON incident_frames(cam);

-- index idx_incident_frames_cam_ts on incident_frames
CREATE INDEX idx_incident_frames_cam_ts  ON incident_frames(cam, ts);

-- index idx_incident_frames_evt on incident_frames
CREATE INDEX idx_incident_frames_evt     ON incident_frames(event_id);

-- index idx_incident_frames_inc on incident_frames
CREATE INDEX idx_incident_frames_inc     ON incident_frames(incident_id);

-- index idx_incident_frames_ts on incident_frames
CREATE INDEX idx_incident_frames_ts      ON incident_frames(ts);

-- table meta
CREATE TABLE meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                );

-- index sqlite_autoindex_meta_1 on meta
-- (made by SQLite itself: no statement is stored)

-- table reports
CREATE TABLE reports (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    title            TEXT    NOT NULL,
                    shift_type       TEXT    NOT NULL,
                    period_start     REAL    NOT NULL,
                    period_end       REAL    NOT NULL,
                    generated_at     REAL    NOT NULL,
                    pdf_path         TEXT    NOT NULL,
                    summary_json     TEXT    NOT NULL,
                    email_status     TEXT    NOT NULL,
                    email_recipients TEXT,
                    error_message    TEXT
                );

-- index idx_reports_generated on reports
CREATE INDEX idx_reports_generated ON reports(generated_at);

-- table sqlite_sequence
CREATE TABLE sqlite_sequence(name,seq);

-- table watchdog_sanitation_log
CREATE TABLE watchdog_sanitation_log (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts          REAL NOT NULL,
                    timestamp   TEXT NOT NULL,
                    pid         INTEGER,
                    name        TEXT,
                    cmd         TEXT,
                    rss_mb      REAL,
                    cpu_pct     REAL,
                    reason      TEXT
                );

-- index idx_watchdog_sanitation_ts on watchdog_sanitation_log
CREATE INDEX idx_watchdog_sanitation_ts  ON watchdog_sanitation_log(ts);

-- =====================================================================
-- 2. Each creator alone on its own empty database
-- =====================================================================

-- ---------- ErrorTracker ----------
-- opens the database with: connect()
-- sets on its connection: nothing
-- journal mode of the file afterwards: delete
-- rows in error_logs: 0 row(s)

-- table error_logs
CREATE TABLE error_logs (
                        id TEXT PRIMARY KEY,
                        ts REAL,
                        timestamp TEXT,
                        component TEXT,
                        function TEXT,
                        file TEXT,
                        line INTEGER,
                        camera TEXT,
                        error_type TEXT,
                        message TEXT,
                        effect TEXT,
                        stack_trace TEXT,
                        severity TEXT
                    );

-- index idx_err_camera on error_logs
CREATE INDEX idx_err_camera ON error_logs(camera);

-- index idx_err_component on error_logs
CREATE INDEX idx_err_component ON error_logs(component);

-- index idx_err_ts on error_logs
CREATE INDEX idx_err_ts ON error_logs(ts);

-- index sqlite_autoindex_error_logs_1 on error_logs
-- (made by SQLite itself: no statement is stored)

-- ---------- StorageManager ----------
-- opens the database with: connect(check_same_thread=False)
-- sets on its connection: PRAGMA journal_mode=WAL | PRAGMA synchronous=NORMAL | PRAGMA cache_size=-8000 | PRAGMA busy_timeout=30000
-- journal mode of the file afterwards: wal
-- rows in analyses: 0 row(s)
-- rows in incident_frames: 0 row(s)
-- rows in meta: db_version=2
-- rows in watchdog_sanitation_log: 0 row(s)

-- table analyses
CREATE TABLE analyses (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    cam          TEXT    NOT NULL,
                    ts           REAL    NOT NULL,
                    observation  TEXT,
                    activity     TEXT,
                    workers      TEXT,
                    machinery    TEXT,
                    safety       TEXT,
                    severity     TEXT,
                    reasoning    TEXT,
                    latency      REAL,
                    e2e_latency  REAL,
                    incident_id  TEXT,
                    event_id     TEXT,
                    parent_id    TEXT,
                    trigger_mode TEXT,
                    clip_path    TEXT,
                    keywords     TEXT,
                    threat_level TEXT,
                    confidence   REAL,
                    labels       TEXT,
                    raw          TEXT,
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    total_tokens  INTEGER,
                    error        INTEGER DEFAULT 0
                );

-- index idx_analyses_cam on analyses
CREATE INDEX idx_analyses_cam            ON analyses(cam);

-- index idx_analyses_cam_ts on analyses
CREATE INDEX idx_analyses_cam_ts         ON analyses(cam, ts);

-- index idx_analyses_event on analyses
CREATE INDEX idx_analyses_event          ON analyses(event_id);

-- index idx_analyses_incident on analyses
CREATE INDEX idx_analyses_incident       ON analyses(incident_id);

-- index idx_analyses_safety on analyses
CREATE INDEX idx_analyses_safety         ON analyses(safety);

-- index idx_analyses_severity on analyses
CREATE INDEX idx_analyses_severity       ON analyses(severity);

-- index idx_analyses_trigger on analyses
CREATE INDEX idx_analyses_trigger        ON analyses(trigger_mode);

-- index idx_analyses_ts on analyses
CREATE INDEX idx_analyses_ts             ON analyses(ts);

-- table incident_frames
CREATE TABLE incident_frames (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    incident_id  TEXT    NOT NULL,
                    event_id     TEXT,
                    cam          TEXT    NOT NULL,
                    frame_idx    INTEGER NOT NULL,
                    frame_data   BLOB    NOT NULL,
                    ts           REAL    NOT NULL
                );

-- index idx_incident_frames_cam on incident_frames
CREATE INDEX idx_incident_frames_cam     ON incident_frames(cam);

-- index idx_incident_frames_cam_ts on incident_frames
CREATE INDEX idx_incident_frames_cam_ts  ON incident_frames(cam, ts);

-- index idx_incident_frames_evt on incident_frames
CREATE INDEX idx_incident_frames_evt     ON incident_frames(event_id);

-- index idx_incident_frames_inc on incident_frames
CREATE INDEX idx_incident_frames_inc     ON incident_frames(incident_id);

-- index idx_incident_frames_ts on incident_frames
CREATE INDEX idx_incident_frames_ts      ON incident_frames(ts);

-- table meta
CREATE TABLE meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                );

-- index sqlite_autoindex_meta_1 on meta
-- (made by SQLite itself: no statement is stored)

-- table sqlite_sequence
CREATE TABLE sqlite_sequence(name,seq);

-- table watchdog_sanitation_log
CREATE TABLE watchdog_sanitation_log (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts          REAL NOT NULL,
                    timestamp   TEXT NOT NULL,
                    pid         INTEGER,
                    name        TEXT,
                    cmd         TEXT,
                    rss_mb      REAL,
                    cpu_pct     REAL,
                    reason      TEXT
                );

-- index idx_watchdog_sanitation_ts on watchdog_sanitation_log
CREATE INDEX idx_watchdog_sanitation_ts  ON watchdog_sanitation_log(ts);

-- ---------- AuthService ----------
-- opens the database with: connect(check_same_thread=False)
-- sets on its connection: PRAGMA journal_mode=WAL | PRAGMA synchronous=NORMAL
-- journal mode of the file afterwards: wal
-- rows in admin_sessions: 0 row(s)
-- rows in admin_users: username=admin

-- table admin_sessions
CREATE TABLE admin_sessions (
                token         TEXT    PRIMARY KEY,
                username      TEXT    NOT NULL,
                created_at    REAL    NOT NULL,
                expires_at    REAL    NOT NULL
            );

-- index idx_sessions_expires on admin_sessions
CREATE INDEX idx_sessions_expires ON admin_sessions(expires_at);

-- index sqlite_autoindex_admin_sessions_1 on admin_sessions
-- (made by SQLite itself: no statement is stored)

-- table admin_users
CREATE TABLE admin_users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT    UNIQUE NOT NULL,
                password_hash TEXT    NOT NULL,
                salt          TEXT    NOT NULL,
                created_at    REAL    NOT NULL,
                last_login    REAL
            );

-- index sqlite_autoindex_admin_users_1 on admin_users
-- (made by SQLite itself: no statement is stored)

-- table sqlite_sequence
CREATE TABLE sqlite_sequence(name,seq);

-- ---------- ReportingService ----------
-- opens the database with: connect(check_same_thread=False)
-- sets on its connection: PRAGMA journal_mode=WAL | PRAGMA synchronous=NORMAL
-- journal mode of the file afterwards: wal
-- rows in reports: 0 row(s)

-- table reports
CREATE TABLE reports (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    title            TEXT    NOT NULL,
                    shift_type       TEXT    NOT NULL,
                    period_start     REAL    NOT NULL,
                    period_end       REAL    NOT NULL,
                    generated_at     REAL    NOT NULL,
                    pdf_path         TEXT    NOT NULL,
                    summary_json     TEXT    NOT NULL,
                    email_status     TEXT    NOT NULL,
                    email_recipients TEXT,
                    error_message    TEXT
                );

-- index idx_reports_generated on reports
CREATE INDEX idx_reports_generated ON reports(generated_at);

-- table sqlite_sequence
CREATE TABLE sqlite_sequence(name,seq);

-- ---------- WatchdogEmailer ----------
-- opens the database with: connect(check_same_thread=False)
-- sets on its connection: PRAGMA journal_mode=WAL
-- journal mode of the file afterwards: wal
-- rows in watchdog_sanitation_log: 0 row(s)

-- table sqlite_sequence
CREATE TABLE sqlite_sequence(name,seq);

-- table watchdog_sanitation_log
CREATE TABLE watchdog_sanitation_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    timestamp TEXT NOT NULL,
                    pid INTEGER,
                    name TEXT,
                    cmd TEXT,
                    rss_mb REAL,
                    cpu_pct REAL,
                    reason TEXT
                );

-- ---------- SystemWatchdog without storage ----------
-- opens the database with: connect(check_same_thread=False)
-- sets on its connection: nothing
-- journal mode of the file afterwards: delete
-- rows in watchdog_sanitation_log: 1 row(s)

-- table sqlite_sequence
CREATE TABLE sqlite_sequence(name,seq);

-- table watchdog_sanitation_log
CREATE TABLE watchdog_sanitation_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts REAL NOT NULL,
                        timestamp TEXT NOT NULL,
                        pid INTEGER,
                        name TEXT,
                        cmd TEXT,
                        rss_mb REAL,
                        cpu_pct REAL,
                        reason TEXT
                    );
