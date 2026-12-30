"""Joins the fault mails to the machine's own records: without this step they carry only the application's own log files."""
from __future__ import annotations

from typing import Any

from backend.platform.thor.host_records import HostRecords
from backend.platform.thor.runner import HostRunner


def add_host_records(watchdog_emailer: Any) -> None:
    watchdog_emailer.machine_log.host = HostRecords(HostRunner())
