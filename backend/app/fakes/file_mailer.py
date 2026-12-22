"""The selftest's mailer: WatchdogEmailer with every mail written to a file instead of sent.

It keeps the run-state file (system_state.json in the temporary data directory: the RUNNING
record at start, the clean-shutdown mark at stop) exactly as production does. No mail server is
contacted and the clock check runs no host command. Nothing happens at import.
"""
from __future__ import annotations

import itertools
import time
from email.message import EmailMessage
from pathlib import Path

from backend.services.watchdog_emailer import WatchdogEmailer


class FileMailer(WatchdogEmailer):
    def __init__(self, outbox: Path, **kwargs):
        super().__init__(**kwargs)
        self.outbox = Path(outbox)
        self._numbers = itertools.count(1)

    @staticmethod
    def _clock_synced() -> bool:
        return True                   # the real check runs a host command; the selftest's clock does not matter

    def _smtp_send(self, msg: EmailMessage, sender_email: str, sender_password: str,
                   ok_msg: str, fail_msg: str, timeout: int = 25) -> bool:
        self.outbox.mkdir(parents=True, exist_ok=True)
        path = self.outbox / f"{time.strftime('%Y%m%d-%H%M%S')}-{next(self._numbers):03d}.eml"
        path.write_bytes(msg.as_bytes())
        print(f"[FileMailer] mail written to {path.name}: {ok_msg}")
        return True
