"""
The one object through which the launcher (`models ensure`, `serve`) and the `status` and `doctor`
commands reach the host: it runs a program, asks a local server over HTTP, reads the clock and
sleeps. Nothing else in those commands starts a process or opens a socket, so a test replaces this
object with a fake and sees every command that would have run (tests/test_models_ensure.py,
tests/test_serve_exec.py, tests/test_cli_info.py).

Importing this module creates and opens nothing.
"""
from __future__ import annotations

import http.client
import subprocess
import time
from dataclasses import dataclass
from typing import Mapping, Optional, Sequence, Tuple


@dataclass(frozen=True)
class Completed:
    """What a program did: its exit status and what it wrote (stdout is empty when discarded)."""
    returncode: int
    stdout: str = ""
    stderr: str = ""


class HostRunner:
    """The real host. Only the launcher's main functions construct one; tests never do."""

    def run(self, argv: Sequence[str], *, timeout: Optional[float], env: Optional[Mapping[str, str]] = None,
            discard_stdout: bool = False) -> Completed:
        """Runs argv and waits. A program that cannot be started gives 127, one that runs past
        `timeout` seconds gives 124 (it is killed); neither raises."""
        try:
            proc = subprocess.run(list(argv), env=None if env is None else dict(env),
                                  stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL if discard_stdout else subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, errors="replace", timeout=timeout)
        except FileNotFoundError as exc:
            return Completed(127, "", str(exc))
        except subprocess.TimeoutExpired:
            return Completed(124, "", f"{argv[0]}: no answer within {timeout} s")
        except OSError as exc:
            return Completed(126, "", str(exc))
        return Completed(proc.returncode, proc.stdout or "", proc.stderr or "")

    def http_get(self, port: int, path: str, timeout: float) -> Optional[str]:
        """GET http://localhost:<port><path>, as `curl -sf` does it (no proxy, redirects not
        followed): the body when the status is below 400, None when there is no such answer."""
        conn = http.client.HTTPConnection("localhost", port, timeout=timeout)
        try:
            conn.request("GET", path)
            reply = conn.getresponse()
            body = reply.read()
            if reply.status >= 400:
                return None
            return body.decode("utf-8", errors="replace")
        except (OSError, http.client.HTTPException):
            return None
        finally:
            conn.close()

    def http_get_status(self, port: int, path: str, timeout: float) -> Tuple[Optional[int], str]:
        """GET http://localhost:<port><path>: (status, body) whatever the status (the readiness route
        answers 503 with a body while not ready); (None, why) when there is no answer."""
        conn = http.client.HTTPConnection("localhost", port, timeout=timeout)
        try:
            conn.request("GET", path)
            reply = conn.getresponse()
            return reply.status, reply.read().decode("utf-8", errors="replace")
        except (OSError, http.client.HTTPException) as exc:
            return None, f"{type(exc).__name__}: {exc}"
        finally:
            conn.close()

    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)
