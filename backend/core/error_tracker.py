"""
RapidAlert Structured Error & Exception Tracker
Eliminates silent error swallowing by systematically recording:
- What error occurred (type and message)
- Where it occurred (component, file, line, function, camera)
- Downstream operational effects on the surveillance pipeline
- Full stack trace for root-cause diagnosis

Provides in-memory caching, SQLite persistence, structured logging, and WebSocket dispatch.

Where an error is kept, in the order it is written:
  1. logs/errors.log     one readable line per error (rotated at 20 MB, five old files kept)
  2. logs/errors.jsonl   the complete record as one JSON line: stack trace, and the "ctx"
                         block with the state of the process and the machine at that moment
                         (thread, task, uptime, heat, supply, memory, cameras, queue, ...).
                         Forced to disk, so the errors just before a sudden stop survive.
                         Never cleared by the dashboard. Rotated at 50 MB, three old files kept.
  3. the error_logs table in the database (what the dashboard lists); a record the database
     refuses is kept and written with the next one.

Under a test run (pytest, or RAPIDALERT_TESTING=1) all three go to a temporary folder: tests
used to write made-up errors into the real log and, through clear(), empty the real table.

Importing this module opens and creates nothing: the log handlers, the folders and the table are
set up by init(), which the first recorded error calls (the backend calls it at start).
"""
from __future__ import annotations

import collections
import contextlib
import dataclasses
import datetime
import json
import logging
import logging.handlers
import os
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.core import paths

UNDER_TEST = os.environ.get("RAPIDALERT_TESTING") == "1" or "pytest" in sys.modules

ERRORS_LOG_MAX_BYTES = 20 * 1024 * 1024
JOURNAL_MAX_BYTES = 50 * 1024 * 1024
JOURNAL_KEEP = 3
JOURNAL_FSYNC_MIN_GAP_SEC = 0.2      # in a storm of errors, force to disk at most this often
CONTEXT_MAX_AGE_SEC = 2.0
_PROCESS_STARTED = time.time()

# File and console logger for system errors; its handlers are added by _setup_logger().
logger = logging.getLogger("rapidalert.errors")

_setup_lock = threading.RLock()
_test_dir: Optional[Path] = None


def error_locations() -> Tuple[Path, Path]:
    """(folder of errors.log and errors.jsonl, database): logs/ and the main database; under a
    test run a temporary folder, made when first asked."""
    global _test_dir
    if not UNDER_TEST:
        return paths.log_dir(), paths.database_path()
    with _setup_lock:
        if _test_dir is None:
            _test_dir = Path(tempfile.mkdtemp(prefix="rapidalert-test-errors-"))
        return _test_dir, _test_dir / "errors.db"


def _setup_logger() -> None:
    """Console and errors.log handlers, once per process (what importing this module used to do)."""
    with _setup_lock:
        logger.setLevel(logging.INFO)
        if logger.handlers:
            return
        formatter = logging.Formatter(
            "[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        # Console handler
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(formatter)
        logger.addHandler(console)

        # File handler in logs/
        try:
            logs_dir = error_locations()[0]
            logs_dir.mkdir(parents=True, exist_ok=True)
            file_handler = logging.handlers.RotatingFileHandler(
                logs_dir / "errors.log", maxBytes=ERRORS_LOG_MAX_BYTES, backupCount=5, encoding="utf-8")
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
        except Exception as e:
            print(f"[ErrorTracker] ⚠️ errors.log cannot be opened ({type(e).__name__}: {e}); errors go to the console and errors.jsonl only")


@dataclasses.dataclass
class ErrorRecord:
    id: str
    timestamp: str
    ts: float
    component: str
    function: str
    file: str
    line: int
    camera: Optional[str]
    error_type: str
    message: str
    effect: str
    stack_trace: str
    severity: str = "ERROR"  # "CRITICAL", "ERROR", "WARNING"

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


class ErrorTracker:
    """
    Centralized error and exception recording engine.
    Ensures no exception is bypassed without visibility into its location and effect.
    """

    def __init__(self, db_path: Optional[Path] = None, maxlen: int = 300, journal_path: Optional[Path] = None):
        """Without db_path the tracker uses error_locations() and is set up by init() on first use;
        a tracker given its own database is set up at once."""
        self._db_path = db_path
        self._journal_path = Path(journal_path) if journal_path else None
        self._ready = False
        self._records: collections.deque[ErrorRecord] = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._broadcast_fn: Optional[Callable] = None
        self._watchdog_emailer = None
        self._seq = 0
        self._journal_lock = threading.Lock()
        self._journal_last_sync = 0.0
        self._journal_sync_pending = False
        self._unsaved: collections.deque[ErrorRecord] = collections.deque(maxlen=500)   # refused by the database
        self._db_failures = 0
        self._context_fn: Optional[Callable[[], Dict[str, Any]]] = None
        self._context_cache: Dict[str, Any] = {}
        self._context_at = 0.0
        if db_path is not None:
            self.init()

    @property
    def db_path(self) -> Path:
        return self._db_path if self._db_path is not None else error_locations()[1]

    @db_path.setter
    def db_path(self, value: Path) -> None:
        self._db_path = value

    @property
    def journal_path(self) -> Path:
        return self._journal_path if self._journal_path is not None else error_locations()[0] / "errors.jsonl"

    @journal_path.setter
    def journal_path(self, value: Path) -> None:
        self._journal_path = Path(value)

    def init(self) -> None:
        """Sets up the log handlers, the folders and the error_logs table; once, safe to call again."""
        if self._ready:
            return
        with _setup_lock:
            if self._ready:
                return
            _setup_logger()
            self._init_db()
            self._ready = True

    def set_context_provider(self, fn: Callable[[], Dict[str, Any]]) -> None:
        """A function returning the state of the machine and the application right now. Its
        result is stored with every error (errors.jsonl), at most CONTEXT_MAX_AGE_SEC old."""
        self._context_fn = fn

    # ── errors.jsonl: the complete record, forced to disk ────────────

    def _context(self) -> Dict[str, Any]:
        ctx: Dict[str, Any] = {
            "pid": os.getpid(),
            "thread": threading.current_thread().name,
            "process_up_s": int(time.time() - _PROCESS_STARTED),
        }
        try:
            import asyncio
            task = asyncio.current_task()
            if task is not None:
                ctx["task"] = task.get_name()
        except Exception:
            pass                                       # not inside the event loop
        if self._context_fn:
            now = time.monotonic()
            if now - self._context_at > CONTEXT_MAX_AGE_SEC:
                self._context_at = now                 # set first: a failing provider is not retried per error
                try:
                    self._context_cache = dict(self._context_fn() or {})
                except Exception as e:
                    self._context_cache = {"context_error": f"{type(e).__name__}: {e}"}
            ctx.update(self._context_cache)
        return ctx

    def _journal(self, r: ErrorRecord) -> None:
        try:
            row = r.to_dict()
            row["ctx"] = self._context()
            if self._db_failures:
                row["ctx"]["db_write_failures"] = self._db_failures
            line = json.dumps(row, ensure_ascii=False, default=str) + "\n"
            with self._journal_lock:
                self._rotate_journal()
                with open(self.journal_path, "a", encoding="utf-8") as f:
                    f.write(line)
                    f.flush()
                    now = time.monotonic()
                    if r.severity in ("CRITICAL", "FATAL") or now - self._journal_last_sync >= JOURNAL_FSYNC_MIN_GAP_SEC:
                        os.fsync(f.fileno())
                        self._journal_last_sync = now
                    elif not self._journal_sync_pending:
                        # Inside a burst: one delayed sync covers everything written meanwhile.
                        self._journal_sync_pending = True
                        timer = threading.Timer(JOURNAL_FSYNC_MIN_GAP_SEC, self._sync_journal)
                        timer.daemon = True
                        timer.start()
        except Exception as e:
            logger.error(f"[ErrorTracker] Failed to write errors.jsonl: {type(e).__name__}: {e}")

    def _sync_journal(self) -> None:
        try:
            with self._journal_lock:
                self._journal_sync_pending = False
                fd = os.open(str(self.journal_path), os.O_RDONLY)
                try:
                    os.fsync(fd)
                    self._journal_last_sync = time.monotonic()
                finally:
                    os.close(fd)
        except Exception:
            pass

    def _rotate_journal(self) -> None:
        """errors.jsonl -> .1 -> .2 -> .3 once it passes JOURNAL_MAX_BYTES (caller holds the lock)."""
        try:
            if not self.journal_path.exists() or self.journal_path.stat().st_size < JOURNAL_MAX_BYTES:
                return
            for i in range(JOURNAL_KEEP, 0, -1):
                src = self.journal_path if i == 1 else self.journal_path.with_name(f"{self.journal_path.name}.{i - 1}")
                if src.exists():
                    src.replace(self.journal_path.with_name(f"{self.journal_path.name}.{i}"))
        except OSError:
            pass

    def read_journal(self, limit: int = 100) -> List[Dict[str, Any]]:
        """The newest `limit` complete records from errors.jsonl (survive restarts and clear())."""
        try:
            with open(self.journal_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 4 * 1024 * 1024))
                lines = f.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return []
        out = []
        for line in lines[-limit:]:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue                               # a line cut short, or the cut at the start of the read
        return out

    def set_broadcaster(self, fn: Callable) -> None:
        """Inject WebSocket broadcast function."""
        self._broadcast_fn = fn

    def set_watchdog_emailer(self, emailer: Any) -> None:
        """Inject WatchdogEmailer for automated severe incident alerting."""
        self._watchdog_emailer = emailer

    def _init_db(self) -> None:
        """Initialize errors table in SQLite database."""
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(str(self.db_path)) as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS error_logs (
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
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_err_ts ON error_logs(ts)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_err_component ON error_logs(component)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_err_camera ON error_logs(camera)")
                conn.commit()
        except Exception as e:
            logger.error(f"[ErrorTracker] Failed to initialize SQLite errors table: {e}")

    def capture_exception(
        self,
        exc: BaseException,
        component: str,
        effect: str,
        camera: Optional[str] = None,
        severity: str = "ERROR",
        function: Optional[str] = None,
    ) -> ErrorRecord:
        """
        Record a caught exception with its origin and operational downstream effect.
        """
        self.init()
        with self._lock:
            self._seq += 1
            seq = self._seq

        now_ts = time.time()
        now_str = datetime.datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
        err_id = f"ERR-{time.strftime('%Y%m%d%H%M%S')}-{seq:03d}"
        
        # Extract caller location from traceback
        tb = exc.__traceback__
        filename = ""
        lineno = 0
        func_name = function or ""

        if tb:
            # Walk to the deepest frame of the exception
            last_tb = tb
            while last_tb.tb_next:
                last_tb = last_tb.tb_next
            frame = last_tb.tb_frame
            full_file = frame.f_code.co_filename
            lineno = last_tb.tb_lineno
            if not func_name:
                func_name = frame.f_code.co_name
            # Keep relative path for readability
            try:
                filename = os.path.relpath(full_file, str(paths.code_root()))
            except ValueError:
                filename = os.path.basename(full_file)
        else:
            # Inspect caller frame
            try:
                frame = sys._getframe(1)
                full_file = frame.f_code.co_filename
                lineno = frame.f_lineno
                if not func_name:
                    func_name = frame.f_code.co_name
                filename = os.path.basename(full_file)
            except Exception:
                filename = "unknown"

        st = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)) if tb else ""
        error_type = exc.__class__.__name__
        msg = str(exc) or error_type

        record = ErrorRecord(
            id=err_id,
            timestamp=now_str,
            ts=now_ts,
            component=component,
            function=func_name,
            file=f"{filename}:{lineno}",
            line=lineno,
            camera=camera,
            error_type=error_type,
            message=msg,
            effect=effect,
            stack_trace=st,
            severity=severity.upper(),
        )

        # 1. Append to memory ring buffer
        with self._lock:
            self._records.append(record)

        # 2. Log structured output
        cam_info = f" [Cam: {camera}]" if camera else ""
        log_msg = (
            f"[{record.severity}] [{component}]{cam_info} {error_type}: {msg} at {record.file} in {func_name}()\n"
            f"    ↳ EFFECT: {effect}"
        )
        if record.severity == "CRITICAL":
            logger.critical(log_msg)
        elif record.severity == "WARNING":
            logger.warning(log_msg)
        else:
            logger.error(log_msg)

        # 3. Complete record to errors.jsonl (forced to disk), then to SQLite
        self._journal(record)
        self._persist_record(record)

        # 4. Asynchronous WebSocket notification if broadcaster is present
        if self._broadcast_fn:
            try:
                import asyncio
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    asyncio.create_task(self._broadcast_fn({
                        "type": "system_error",
                        "data": record.to_dict(),
                    }))
            except Exception:
                pass

        # 5. Automated Critical Watchdog Email Alert
        if record.severity in ("CRITICAL", "FATAL") and self._watchdog_emailer:
            try:
                self._watchdog_emailer.send_critical_alert(
                    event_type="FATAL_EXCEPTION",
                    title=f"Critical Exception in {component}",
                    message=f"A severe unhandled exception was captured in {component}: {record.message}",
                    details={
                        "Component": component,
                        "Function": func_name,
                        "File Location": record.file,
                        "Downstream Effect": record.effect,
                        "Camera Context": camera or "N/A",
                    },
                    severity=record.severity,
                    stack_trace=record.stack_trace,
                    remediation=f"Investigate {record.file} in {func_name}(). Check application logs for full cascade.",
                )
            except Exception:
                pass

        return record

    def capture_error(
        self,
        message: str,
        component: str,
        effect: str,
        camera: Optional[str] = None,
        severity: str = "ERROR",
        function: Optional[str] = None,
        error_type: str = "RuntimeError",
    ) -> ErrorRecord:
        """
        Record a system error that is not raised as a Python exception.
        """
        self.init()
        with self._lock:
            self._seq += 1
            seq = self._seq

        now_ts = time.time()
        now_str = datetime.datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
        err_id = f"ERR-{time.strftime('%Y%m%d%H%M%S')}-{seq:03d}"

        try:
            frame = sys._getframe(1)
            full_file = frame.f_code.co_filename
            lineno = frame.f_lineno
            func_name = function or frame.f_code.co_name
            filename = os.path.basename(full_file)
        except Exception:
            filename = "unknown"
            lineno = 0
            func_name = function or "unknown"

        st = "".join(traceback.format_stack(limit=5))

        record = ErrorRecord(
            id=err_id,
            timestamp=now_str,
            ts=now_ts,
            component=component,
            function=func_name,
            file=f"{filename}:{lineno}",
            line=lineno,
            camera=camera,
            error_type=error_type,
            message=message,
            effect=effect,
            stack_trace=st,
            severity=severity.upper(),
        )

        with self._lock:
            self._records.append(record)

        cam_info = f" [Cam: {camera}]" if camera else ""
        log_msg = f"[{record.severity}] [{component}]{cam_info} {error_type}: {message} at {record.file} -> EFFECT: {effect}"
        if record.severity == "CRITICAL":
            logger.critical(log_msg)
        elif record.severity == "WARNING":
            logger.warning(log_msg)
        else:
            logger.error(log_msg)

        self._journal(record)
        self._persist_record(record)

        if self._broadcast_fn:
            try:
                import asyncio
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    asyncio.create_task(self._broadcast_fn({
                        "type": "system_error",
                        "data": record.to_dict(),
                    }))
            except Exception:
                pass

        # Automated Critical Watchdog Email Alert
        if record.severity in ("CRITICAL", "FATAL") and self._watchdog_emailer:
            try:
                self._watchdog_emailer.send_critical_alert(
                    event_type="CRITICAL_FAULT",
                    title=f"Critical Fault in {component}",
                    message=f"A severe fault was recorded in {component}: {record.message}",
                    details={
                        "Component": component,
                        "Function": func_name,
                        "File Location": record.file,
                        "Downstream Effect": record.effect,
                        "Camera Context": camera or "N/A",
                    },
                    severity=record.severity,
                    stack_trace=record.stack_trace,
                    remediation=f"Inspect subsystem {component}. Check active processes and hardware status.",
                )
            except Exception:
                pass

        return record

    def _persist_record(self, r: ErrorRecord) -> None:
        """Write the record to SQLite, together with any the database refused earlier."""
        with self._lock:
            batch = list(self._unsaved) + [r]
            self._unsaved.clear()
        try:
            with contextlib.closing(sqlite3.connect(str(self.db_path), timeout=5)) as conn:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO error_logs
                    (id, ts, timestamp, component, function, file, line, camera, error_type, message, effect, stack_trace, severity)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [(x.id, x.ts, x.timestamp, x.component, x.function, x.file, x.line, x.camera,
                      x.error_type, x.message, x.effect, x.stack_trace, x.severity) for x in batch],
                )
                conn.commit()
        except Exception as e:
            # Not lost: the record is already in errors.log and errors.jsonl, and stays queued here.
            with self._lock:
                self._unsaved.extend(batch)
                self._db_failures += 1
                waiting = len(self._unsaved)
            logger.error(f"[ErrorTracker] Database refused the error record ({type(e).__name__}: {e}); "
                         f"{waiting} waiting to be written with the next one")

    def get_recent(
        self,
        limit: int = 50,
        component: Optional[str] = None,
        camera: Optional[str] = None,
        severity: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Retrieve recent error records with optional filtering."""
        with self._lock:
            items = list(self._records)

        filtered = items
        if component:
            c_low = component.lower()
            filtered = [r for r in filtered if r.component.lower() == c_low]
        if camera:
            cam_low = camera.lower()
            filtered = [r for r in filtered if r.camera and r.camera.lower() == cam_low]
        if severity:
            s_up = severity.upper()
            filtered = [r for r in filtered if r.severity == s_up]

        filtered = sorted(filtered, key=lambda x: x.ts, reverse=True)
        return [r.to_dict() for r in filtered[:limit]]

    def get_summary(self) -> Dict[str, Any]:
        """Aggregate error metrics across components, severities, and effects."""
        with self._lock:
            items = list(self._records)

        by_component: Dict[str, int] = collections.defaultdict(int)
        by_severity: Dict[str, int] = collections.defaultdict(int)
        by_effect: Dict[str, int] = collections.defaultdict(int)

        for r in items:
            by_component[r.component] += 1
            by_severity[r.severity] += 1
            # Truncate effect label for clean categorical grouping
            effect_key = r.effect[:60] + "..." if len(r.effect) > 60 else r.effect
            by_effect[effect_key] += 1

        return {
            "total_errors": len(items),
            "by_component": dict(by_component),
            "by_severity": dict(by_severity),
            "by_effect": dict(by_effect),
        }

    def get_errors(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Convenience alias for get_recent."""
        return self.get_recent(limit=limit)

    def count(self) -> int:
        """Returns the number of error records currently in memory."""
        with self._lock:
            return len(self._records)

    def clear(self) -> None:
        """Clear errors from memory and SQLite (the dashboard's list). errors.log and errors.jsonl keep everything."""
        self.init()
        with self._lock:
            self._records.clear()
            self._unsaved.clear()
        try:
            with sqlite3.connect(str(self.db_path)) as conn:
                conn.execute("DELETE FROM error_logs")
                conn.commit()
        except Exception as e:
            logger.error(f"[ErrorTracker] Failed to clear error_logs: {e}")


# Global singleton instance
error_tracker = ErrorTracker()
