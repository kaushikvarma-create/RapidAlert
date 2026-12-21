"""Crash hooks: failures that would otherwise reach only the console, or nothing, go to the error log.

Moved here from backend/main.py (step 10 of the restructure); the start list calls
install_crash_logging() first (backend/app/lifecycle.py). The hooks read the one shutdown flag
(lifecycle.ShutdownState) to stay quiet while the application stops.

Nothing happens at import.
"""
from __future__ import annotations

import asyncio
import faulthandler
import os
import sys
import threading
import time

from backend.core.config import LOGS_DIR
from backend.core.error_tracker import error_tracker

_crash_file = None                 # kept open for the life of the process (faulthandler writes to it)
CRASH_LOG_PATH = LOGS_DIR / "crash_tracebacks.log"
_CRASH_MARK = "=== RapidAlert backend started"


def _report_previous_native_crash() -> None:
    """If the previous run left a dump in crash_tracebacks.log (it died below Python), log it as an error now."""
    try:
        with open(CRASH_LOG_PATH, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 256 * 1024))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return
    head, mark, after = text.rpartition(_CRASH_MARK)
    if not mark:
        return
    started_line, _, dump = after.partition("\n")
    dump = dump.strip()
    if not dump:
        return
    first = dump.splitlines()[0]
    error_tracker.capture_error(
        message=f"The previous run ({started_line.strip(' =')}) died below Python: {first}. "
                f"Where each thread was: {' | '.join(l.strip() for l in dump.splitlines()[1:14])}"[:1800],
        component="Process",
        effect=f"The backend was killed by a fault in native code and was restarted; full dump in {CRASH_LOG_PATH}",
        severity="ERROR",
        error_type="NativeCrash",
    )


def install_crash_logging(shutdown) -> None:
    """
    Route failures that would otherwise only reach the console (or nowhere) into the error log:
    the dashboard's error list, logs/errors.log, logs/errors.jsonl and the error_logs table.

      - a background thread dying on an uncaught exception
      - an asyncio task or callback failing with nobody awaiting it (a background loop that
        stops silently is the "it just stopped and we don't know why" case)
      - an exception nobody caught on the main thread, and one raised where Python cannot
        raise it (inside a destructor or a garbage-collection callback)
      - a crash below Python (segmentation fault, abort, bus error in a video or maths
        library): no exception exists, so where every thread was is dumped to
        logs/crash_tracebacks.log, and the next start logs it as an error
    Unhandled errors inside API requests are covered by _unhandled_api_error in backend/main.py.
    """
    global _crash_file
    try:
        _report_previous_native_crash()
        _crash_file = open(CRASH_LOG_PATH, "a", encoding="utf-8")
        _crash_file.write(f"\n{_CRASH_MARK} {time.strftime('%Y-%m-%d %H:%M:%S')} pid {os.getpid()} ===\n")
        _crash_file.flush()
        faulthandler.enable(file=_crash_file, all_threads=True)
    except Exception as e:
        print(f"[CrashLog] ⚠️ native-crash dumps are not being recorded: {type(e).__name__}: {e}")

    def _main_hook(exc_type, exc, tb):
        if not issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            try:
                error_tracker.capture_exception(
                    exc if exc is not None else exc_type(), component="Process",
                    effect="An exception nobody caught reached the top of the main thread; the backend is going down",
                    severity="ERROR",
                )
            except Exception:
                pass
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = _main_hook

    def _unraisable_hook(unraisable):
        try:
            if unraisable.exc_value is not None and not shutdown.is_shutting_down:
                error_tracker.capture_exception(
                    unraisable.exc_value, component="Process",
                    effect=f"Exception where Python could not raise it ({unraisable.err_msg or 'in a destructor or callback'}: "
                           f"{str(unraisable.object)[:120]}); it was ignored",
                    severity="WARNING",
                )
        except Exception:
            pass
        sys.__unraisablehook__(unraisable)

    sys.unraisablehook = _unraisable_hook

    def _thread_hook(args):
        if args.exc_type is SystemExit:
            return
        try:
            error_tracker.capture_exception(
                args.exc_value or args.exc_type(),
                component="Thread",
                effect=f"Background thread '{getattr(args.thread, 'name', '?')}' died on an uncaught exception",
                severity="ERROR",
            )
        except Exception:
            pass
        threading.__excepthook__(args)

    threading.excepthook = _thread_hook

    def _loop_hook(loop, context):
        exc = context.get("exception")
        msg = context.get("message", "asyncio error")
        if isinstance(exc, asyncio.CancelledError) or shutdown.is_shutting_down:
            return
        try:
            task = context.get("task") or context.get("future")
            name = task.get_name() if hasattr(task, "get_name") else ""
            effect = f"Background task {name + ' ' if name else ''}failed with nobody handling it: {msg}"
            if exc is not None:
                error_tracker.capture_exception(exc, component="AsyncLoop", effect=effect, severity="ERROR")
            else:
                error_tracker.capture_error(message=msg, component="AsyncLoop", effect=effect, severity="WARNING")
        except Exception:
            pass
        loop.default_exception_handler(context)

    asyncio.get_running_loop().set_exception_handler(_loop_hook)
