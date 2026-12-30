"""What the machine and the application did just now, for the fault, status and daily mails.

collect() reads, and changes nothing:

  - crashes and restarts: starts of the machine (and whether the stop before was abrupt), crash
    dumps of the backend, crash files of the system, serious kernel messages
  - the last lines the PREVIOUS run wrote, when the mail is about a restart
  - the errors of the last 24 hours, equal ones counted together
  - the latest lines of RapidAlert's own log, and the latest system events
  - the model containers, the busiest programs and the ones started within the last hour

A mail shows the short form (as_html); the longer form goes with it as a text file (as_text).

The backend's lines are read from the system log file, by process number, and only then from the
journal: after a power loss the journal of the lost run can be gone (29 December 2026), and the
clock starts in the past, so neither the journal's boots nor the times tell the runs apart.

Nothing here raises: a part that cannot be read says so and the mail still goes. Values from .env
and logins inside addresses are taken out; of a program only its name is shown, never its arguments.
"""
from __future__ import annotations

import html
import os
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.core import env as env_file
from backend.core.config import LOGS_DIR
from backend.core.error_tracker import error_tracker

CRASH_MARK = "=== RapidAlert backend started"       # written by backend/app/crash_logging.py

READ_BYTES = 24 * 1024 * 1024       # of the system log, from its end: about 10 minutes at its busiest
LINE_MAX = 300
ATTACHED_LOG_LINES = 400
DAY_SEC = 86400.0

# Lines that repeat all day and say nothing about a fault.
_NOISE = re.compile(r"VIDEOIO|Protocol set: |socket\.send\(\) raised|/api/blackbox/app-state|/api/health")
_KERNEL_FAULT = re.compile(r"out of memory|oom-kill|segfault|kernel panic|NVRM: Xid|I/O error|watchdog: BUG|"
                           r"blocked for more than|over-?current|critical temperature", re.I)
_COLOUR = re.compile(r"(?:\x1b|#033)\[[0-9;]*m")       # the system log writes the escape character as #033
_LOGIN = re.compile(r"(\w+://)[^\s/@]+:[^\s@]*@")
_VARYING = re.compile(r"0x[0-9a-f]+|\d+(?:\.\d+)?|\b[A-Z][A-Z0-9_-]{5,}\b")     # numbers and camera names


@dataclass
class Section:
    title: str
    lines: List[str]                                   # shown in the mail
    full: List[str] = field(default_factory=list)      # in the attached file; empty = the same lines


# ── reading ──────────────────────────────────────────────────────────

def _tail(path: Path, size: int) -> List[str]:
    try:
        with open(path, "rb") as f:
            end = f.seek(0, os.SEEK_END)
            f.seek(max(0, end - size))
            # an abrupt stop leaves a run of zero bytes in a log
            lines = f.read().replace(b"\0", b"").decode("utf-8", "replace").splitlines()
        return lines[1:] if end > size else lines      # the first line may be cut
    except OSError:
        return []


def scrubber() -> Callable[[str], str]:
    """A function that takes the values kept in .env, and any login inside an address, out of a line."""
    secrets = set()
    for value in env_file.load().values():
        if len(value) >= 6:
            secrets.update({value, urllib.parse.unquote(value), urllib.parse.quote(value, safe="")})
    ordered = sorted(secrets, key=len, reverse=True)

    def scrub(line: str) -> str:
        for secret in ordered:
            line = line.replace(secret, "***")
        return _LOGIN.sub(r"\1***@", line)
    return scrub


def grouped(lines: List[str]) -> List[str]:
    """Lines that differ only in numbers and camera names become one: the newest, with how often."""
    seen: Dict[str, List[Any]] = {}
    for line in lines:
        key = _VARYING.sub("#", line)
        count = seen.pop(key, [0, ""])[0] + 1
        seen[key] = [count, line]                      # newest last
    return [text + (f"   (x{count})" if count > 1 else "") for count, text in seen.values()]


def _when(stamp: str) -> Optional[float]:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


# ── the parts ────────────────────────────────────────────────────────

class MachineLog:
    def __init__(self, logs_dir: Path = LOGS_DIR, tracker=error_tracker, host=None):
        """`host` gives the machine's own records (backend/platform/thor/host_records.py). Without it
        only the application's own files are read (selftest)."""
        self.logs_dir, self.tracker, self.host = Path(logs_dir), tracker, host

    def collect(self, prior: Optional[Dict[str, Any]] = None) -> List[Section]:
        """`prior` is the previous run's state record when the mail is about a restart."""
        parts: List[Tuple[str, Callable[[], Section]]] = [("Crashes and restarts", self.crashes)]
        if self.host and prior and prior.get("pid"):
            parts.append(("Last log lines before the stop", lambda: self.backend_log(int(prior["pid"]), "Last log lines before the stop")))
        parts.append(("Errors, last 24 hours", self.errors))
        if self.host:
            parts.append(("RapidAlert log, latest lines", lambda: self.backend_log(os.getpid(), "RapidAlert log, latest lines")))
        parts.append(("System events, latest", self.events))
        if self.host:
            parts.append(("Programs running", self.processes))
        scrub = scrubber()
        out = []
        for title, part in parts:
            try:
                section = part()
            except Exception as e:
                section = Section(title, [f"could not be read ({type(e).__name__}: {e})"])
            clean = lambda lines: [scrub(line)[:LINE_MAX] for line in lines]
            out.append(Section(section.title, clean(section.lines), clean(section.full)))
        return out

    def crashes(self) -> Section:
        lines: List[str] = []
        now = time.time()
        if self.host:
            kernel = _tail(self.host.kernel_log, READ_BYTES)
            starts: List[List[Any]] = []
            faults = []
            for line in kernel:
                stamp, _, text = line.strip().partition(" ")
                if "kernel: Linux version " in text:
                    starts.append([stamp, False])
                elif starts and "EXT4-fs" in text and "recovery complete" in text:
                    starts[-1][1] = True               # the file system was not closed: power lost or switched off
                elif _KERNEL_FAULT.search(text):
                    at = _when(stamp)
                    if at is None or now - at < DAY_SEC:
                        faults.append(line)
            recent = [(s, abrupt) for s, abrupt in starts if now - (_when(s) or now) < 3 * DAY_SEC]
            lines += [f"Machine started {s[:19].replace('T', ' ')}, " + ("after an ABRUPT stop" if abrupt else "after a clean stop")
                      for s, abrupt in recent[-6:]] or ["Machine: no restart in the last 3 days"]
            lines += grouped(faults)[-6:] or ["Kernel: no serious fault in the last 24 hours"]

        runs = "\n".join(_tail(self.logs_dir / "crash_tracebacks.log", 256 * 1024)).split(CRASH_MARK)[1:]
        dumps = [(head.strip(" ="), body.strip()) for head, _, body in (r.partition("\n") for r in runs) if body.strip()]
        lines += [f"Backend started {r.partition(chr(10))[0].strip(' =')}" for r in runs[-3:]]
        full = list(lines)
        if dumps:
            head, body = dumps[-1]
            lines += [f"Backend crash dump of the run started {head}:"] + body.splitlines()[:8]
            full += [f"Backend crash dump of the run started {head}:"] + body.splitlines()[:80]
        else:
            lines.append(f"Backend: no crash dump in the last {len(runs)} starts")
            full = []
        if self.host:
            try:
                files = sorted(p.name for p in self.host.crash_dir.iterdir() if p.is_file())
            except OSError:
                files = []
            found = "Crash files of the system: " + (", ".join(files[-5:]) if files else "none")
            lines.append(found)
            if full:
                full.append(found)
        return Section("Crashes and restarts", lines, full)

    def backend_log(self, pid: int, title: str) -> Section:
        mark = f"[{pid}]: "
        found = [line for line in _tail(self.host.system_log, READ_BYTES) if mark in line]
        if not found:
            found = [line for line in self.host.journal(pid) if mark in line]
        lines = []
        for line in found:
            head, _, text = _COLOUR.sub("", line).partition(mark)
            if re.search(r"[A-Za-z]", text) and not _NOISE.search(text):      # no empty lines and rulers
                lines.append(f"{head[11:19]} {text.strip()}")
        if not lines:
            return Section(title, ["no lines on record"])
        return Section(title, grouped(lines[-2000:])[-15:], lines[-ATTACHED_LOG_LINES:])

    def errors(self) -> Section:
        since = time.time() - DAY_SEC
        groups: Dict[Tuple[str, ...], List[Any]] = {}
        for r in self.tracker.read_journal(limit=20000):
            if (r.get("ts") or 0) < since:
                continue
            message = str(r.get("message") or "")
            key = (str(r.get("component")), str(r.get("severity")), str(r.get("error_type")), _VARYING.sub("#", message)[:80])
            count = groups.pop(key, [0, None])[0] + 1
            groups[key] = [count, r]
        lines = [f"{str(r.get('timestamp'))[5:]} {r.get('severity')} {r.get('component')}"
                 + (f" [{r['camera']}]" if r.get("camera") else "") + f": {str(r.get('message') or '')[:200]}"
                 + (f"   (x{count})" if count > 1 else "") for count, r in groups.values()]
        return Section("Errors, last 24 hours", lines[-12:] or ["none"], lines[-60:])

    def events(self) -> Section:
        blocks = "\n".join(_tail(self.logs_dir / "system_events.log", 64 * 1024)).split("\n\n")
        lines = []
        for block in blocks:
            rows = [row.strip() for row in block.strip().splitlines()]
            if not rows or not rows[0].startswith("["):
                continue
            reason = next((row.partition(":")[2].strip() for row in rows if row.startswith("Reason")), "")
            lines.append(f"{re.sub(r"\[SYSTEM_EVENT: |[\[\]]", "", rows[0])}: {reason}")
        return Section("System events, latest", lines[-5:] or ["none"], lines[-30:])

    def processes(self) -> Section:
        lines = [f"Container {name}: {state}" for name, state in self.host.containers()]
        table = []
        for row in self.host.programs():
            f = row.split(None, 6)
            if len(f) < 6 or "2" in (f[0], f[1]):
                continue                               # kernel threads
            table.append((int(f[0]), int(f[2]), float(f[3]), int(f[4]) / 1024.0, _program(f[5], f[6] if len(f) > 6 else "")))
        show = lambda p: f"{p[4]} (process {p[0]}): {p[2]:.0f}% processor on average, {p[3]:.0f} MB, running {_span(p[1])}"
        busiest = sorted(table, key=lambda p: p[2], reverse=True)
        largest = sorted(table, key=lambda p: p[3], reverse=True)
        young: Dict[str, List[int]] = {}               # name -> how long ago each was started
        for p in table:
            if 5 <= p[1] < 3600:
                young.setdefault(p[4], []).append(p[1])
        top = busiest[:6] + [p for p in largest[:5] if p not in busiest[:6]]
        full = lines + ["Busiest and largest:"] + [show(p) for p in busiest[:20] + [p for p in largest[:20] if p not in busiest[:20]]]
        lines += [show(p) for p in top]
        started = [f"{name}" + (f" (x{len(ages)})" if len(ages) > 1 else "") + f", {_span(min(ages))} ago"
                   for name, ages in sorted(young.items(), key=lambda item: min(item[1]))]
        if started:
            lines += ["Started within the last hour: " + "; ".join(started[:8])
                      + (f"; and {len(started) - 8} more, see the attached file" if len(started) > 8 else "")]
            full += ["Started within the last hour:"] + started[:40]
        return Section("Programs running", lines or ["the list could not be read"], full if table else [])


def _program(name: str, args: str) -> str:
    """The program's name; for an interpreter also the script it runs. Never its other arguments."""
    if re.match(r"(python|bash|sh|node|perl)", name):
        script = next((a for a in args.split()[1:] if not a.startswith("-") and re.search(r"\.(py|sh|js|pl)$", a)), "")
        if script:
            return f"{name} {os.path.basename(script)}"
    return name


def _span(seconds: int) -> str:
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h" if seconds < 2 * DAY_SEC else f"{int(seconds // DAY_SEC)} days"


# ── writing ──────────────────────────────────────────────────────────

def as_html(sections: List[Section]) -> str:
    out = ["<div style='margin-top: 20px; font-size: 13px; font-weight: 700; color: #0f172a;'>Recent logs and programs"
           "<span style='font-weight: 400; color: #64748b;'> (more in the attached file)</span></div>"]
    for s in sections:
        out.append(f"<div style='margin-top: 12px; font-size: 11.5px; font-weight: 700; color: #475569;'>{html.escape(s.title)}</div>"
                   "<pre style='margin: 4px 0 0 0; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 8px 10px; "
                   "font-size: 10.5px; line-height: 1.45; color: #0f172a; font-family: Menlo, Consolas, monospace; "
                   f"white-space: pre-wrap; word-break: break-word;'>{html.escape(chr(10).join(s.lines))}</pre>")
    return "".join(out)


def as_text(sections: List[Section]) -> str:
    return "\n\n".join(f"{s.title}\n{'-' * len(s.title)}\n" + "\n".join(s.full or s.lines) for s in sections) + "\n"
