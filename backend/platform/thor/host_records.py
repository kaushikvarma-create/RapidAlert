"""The host's records for the fault mails: its log files, crash files, container states and programs. Read-only."""
from __future__ import annotations

from pathlib import Path
from typing import List, Tuple

from backend.core import paths

TIMEOUT_SEC = 10.0


class HostRecords:
    def __init__(self, runner, system_log: Path = paths.SYSTEM_LOG, kernel_log: Path = paths.KERNEL_LOG,
                 crash_dir: Path = paths.SYSTEM_CRASH_DIR) -> None:
        self.runner, self.system_log, self.kernel_log, self.crash_dir = runner, system_log, kernel_log, crash_dir

    def journal(self, pid: int) -> List[str]:
        """The newest lines process `pid` wrote to the journal."""
        return self._lines(["journalctl", f"_PID={pid}", "-o", "short-iso", "-n", "2000", "--no-pager"])

    def containers(self) -> List[Tuple[str, str]]:
        """(name, state in words) of every container, stopped ones too."""
        rows = (row.partition("|") for row in self._lines(["docker", "ps", "-a", "--format", "{{.Names}}|{{.Status}}"]))
        return [(name, state) for name, _, state in rows if name]

    def programs(self) -> List[str]:
        """One line a process: pid, parent, seconds since its start, processor %, memory in kB, name, command line."""
        return self._lines(["ps", "-eo", "pid=,ppid=,etimes=,pcpu=,rss=,comm=,args="])

    def _lines(self, argv: List[str]) -> List[str]:
        return self.runner.run(argv, timeout=TIMEOUT_SEC).stdout.splitlines()
