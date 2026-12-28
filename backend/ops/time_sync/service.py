"""Starts and stops the two parts of the time sync, each in a thread of its own, so neither can hold up the other."""
from __future__ import annotations

import threading
import time
from typing import Callable, Iterable, Optional

from backend.ops.time_sync import settings as options
from backend.ops.time_sync.recorders import Device, Recorders
from backend.ops.time_sync.server import TimeServer

FIRST_LOOK_AFTER_SEC = 90.0     # the cameras connect first
TICK_SEC = 30.0


class TimeSync:
    def __init__(self, devices: Callable[[], Iterable[Device]], log_error: Callable[..., object],
                 settings: Callable[[], options.Settings] = options.read):
        self._settings, self._log_error = settings, log_error
        self.server = TimeServer(log_error=log_error, settings=settings)
        self.recorders = Recorders(devices, log_error)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self.server.start()
        self._thread = threading.Thread(target=self._run, name="time-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.server.stop()

    def _run(self) -> None:
        looked, basis, faulty = 0.0, None, False
        wait = FIRST_LOOK_AFTER_SEC
        while not self._stop.wait(wait):
            wait = TICK_SEC
            try:
                s = self._settings()
                if not s.enabled:
                    basis = None
                    continue
                now_basis = (s, self.recorders.ways())
                if now_basis != basis or time.monotonic() - looked >= s.check_every_min * 60:
                    basis, looked = now_basis, time.monotonic()
                    self.recorders.look(s)
                faulty = False
            except Exception as e:
                if not faulty:
                    faulty = True
                    self._log_error(message=f"{type(e).__name__}: {e}", component="TimeSync", severity="WARNING",
                                    effect="The recorders' clocks are not being checked")
