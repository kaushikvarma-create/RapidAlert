"""A selftest server for the tests that need the whole application (tests/conftest.py: fixture selftest_app).

Starts `python3 -m backend.cli selftest --serve` in a child process on a free loopback port: the selftest
profile (temporary home, synthetic camera, local fake model server, nothing that touches the host, its own
tripwire). The tests talk to it over HTTP on 127.0.0.1, which the tripwire of tests/conftest.py allows.
backend.main is never imported in the test process.
"""
from __future__ import annotations

import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import httpx

ROOT = Path(__file__).resolve().parent.parent
START_LIMIT_SEC = 180.0
STOP_LIMIT_SEC = 60.0


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SelftestServer:
    def __init__(self, log_path: Path):
        self.port = free_port()
        self.password = secrets.token_urlsafe(16)        # the first admin password of the temporary home
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.log_path = log_path
        self.proc: Optional[subprocess.Popen] = None
        self.returncode: Optional[int] = None

    def start(self) -> "SelftestServer":
        env = dict(os.environ, ADMIN_INITIAL_PASSWORD=self.password)
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen([sys.executable, "-m", "backend.cli", "selftest", "--serve", "--port", str(self.port)],
                                     cwd=str(ROOT), env=env, stdout=self._log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + START_LIMIT_SEC
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"the selftest server ended early; see {self.log_path}")
            try:
                if httpx.get(f"{self.base_url}/api/auth/status", timeout=2.0).status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        self.stop()
        raise RuntimeError(f"the selftest server did not answer in {START_LIMIT_SEC:.0f}s; see {self.log_path}")

    def client(self) -> httpx.Client:
        return httpx.Client(base_url=self.base_url, timeout=30.0)

    def stop(self) -> Optional[int]:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)              # the server stops its lifecycle and then exits
            try:
                self.proc.wait(timeout=STOP_LIMIT_SEC)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                self.proc.wait(timeout=10)
        if self.proc is not None:
            self.returncode = self.proc.returncode
        self._log.close()
        return self.returncode

    def output(self) -> str:
        return self.log_path.read_text(encoding="utf-8", errors="replace")
