"""
Child process of test_import_side_effects.py. Not a test and never imported by one.

    python3 import_probe.py <checkout root> <module name>

Imports ONE module of the product under sys.addaudithook and prints one line that starts with
REPORT and holds JSON: what the import did (files opened for writing, directories made, files
changed, databases opened, sockets, processes, signals, threads) and which heavy libraries it
loaded. Each event carries the file under backend/ whose code was running.

Recorded and allowed to happen: file and directory events (the caller points every temporary
and cache location at a temporary directory).
Recorded and REFUSED (the hook raises, so the call never happens): every socket call, every
signal, every thread start and every new process except the read-only library look-up that
importing torch runs (HARMLESS_PROGRAMS). An import that needs one of them fails and is
reported as such.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import traceback

REPORT = "IMPORT-PROBE-REPORT "
HEAVY = ("torch", "transformers", "cv2")

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

_KINDS = {
    "os.mkdir": "mkdir",
    "tempfile.mkdtemp": "mkdir",
    "tempfile.mkstemp": "open-for-write",
    "os.remove": "file-change", "os.rename": "file-change", "os.rmdir": "file-change", "os.truncate": "file-change",
    "os.chmod": "file-change", "os.chown": "file-change", "os.symlink": "file-change", "os.link": "file-change",
    "shutil.rmtree": "file-change", "shutil.move": "file-change", "shutil.copyfile": "file-change",
    "shutil.copytree": "file-change",
    "sqlite3.connect": "database",
    "_thread.start_new_thread": "thread",
    "socket.connect": "socket", "socket.bind": "socket", "socket.sendto": "socket", "socket.sendmsg": "socket",
    "socket.getaddrinfo": "socket", "socket.gethostbyname": "socket", "socket.gethostbyaddr": "socket",
    "urllib.Request": "socket", "http.client.connect": "socket", "smtplib.connect": "socket",
    "ftplib.connect": "socket", "imaplib.open": "socket", "poplib.connect": "socket", "telnetlib.Telnet.open": "socket",
    "subprocess.Popen": "process", "os.system": "process", "os.exec": "process", "os.posix_spawn": "process",
    "os.spawn": "process", "os.fork": "process", "os.forkpty": "process", "pty.spawn": "process",
    "os.kill": "signal", "os.killpg": "signal", "signal.pthread_kill": "signal",
}
REFUSED = ("socket", "process", "signal", "thread")
# Read-only helpers that ctypes.util.find_library runs when a library such as torch is imported.
# They are recorded like every process and allowed to run; every other program is refused.
HARMLESS_PROGRAMS = ("ldconfig", "gcc", "cc", "ld", "objdump", "uname")


def main() -> int:
    root, module = os.path.abspath(sys.argv[1]), sys.argv[2]
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.getcwd()) != here]
    sys.path.insert(0, root)
    backend_dir = os.path.join(root, "backend") + os.sep
    events = []
    ignored = []
    state = {"on": False}

    def library_probe(event: str) -> str:
        """The effects of a library's own working that are not the product's doing; they are
        listed under `ignored`.
        - urllib3 (loaded by requests) binds a socket to the loopback address to learn whether
          IPv6 works. It is refused like every socket call.
        - The first use of tempfile in a process writes and deletes a small file to learn whether
          the temporary directory is writable (tempfile._get_default_tempdir). Which module is
          first to use tempfile is chance; what the product then does with it is recorded."""
        frame = sys._getframe(2)
        code = frame.f_code
        if event == "socket.bind":
            if code.co_name == "_has_ipv6" \
                    and code.co_filename.replace(os.sep, "/").endswith("urllib3/util/connection.py"):
                return "urllib3 IPv6 check"
            return ""
        if event in ("open", "os.remove"):
            while frame is not None:
                code = frame.f_code
                if code.co_name == "_get_default_tempdir" and os.path.basename(code.co_filename) == "tempfile.py":
                    return "tempfile's check that the temporary directory is writable"
                frame = frame.f_back
        return ""

    def origin() -> str:
        frame = sys._getframe(2)
        while frame is not None:
            name = frame.f_code.co_filename
            if name.startswith(backend_dir):
                return os.path.relpath(name, root).replace(os.sep, "/")
            frame = frame.f_back
        return "(not under backend/)"

    def hook(event: str, args: tuple) -> None:
        if not state["on"]:
            return
        kind = _KINDS.get(event)
        detail = ""
        if event == "open":
            path, mode, flags = (tuple(args) + (None, None, None))[:3]
            writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) \
                or (mode is None and isinstance(flags, int) and flags & _WRITE_FLAGS)
            if not writes or isinstance(path, int):
                return
            kind = "open-for-write"
            detail = os.fsdecode(path) if isinstance(path, (str, bytes, os.PathLike)) else repr(path)
            if detail == os.devnull:
                return
        elif kind is None:
            return
        else:
            first = args[0] if args else ""
            detail = os.fsdecode(first) if isinstance(first, (str, bytes, os.PathLike)) else type(first).__name__
        state["on"] = False                          # what this hook does itself is not an event
        try:
            entry = {"kind": kind, "event": event, "origin": origin(), "detail": detail[:200]}
            reason = library_probe(event)
            if reason:
                entry["reason"] = reason
                ignored.append(entry)
            else:
                events.append(entry)
        finally:
            state["on"] = True
        if kind == "process" and os.path.basename(detail) in HARMLESS_PROGRAMS:
            return
        if kind in REFUSED:
            raise RuntimeError(f"refused by the import probe: {event} while importing {module}")

    sys.addaudithook(hook)
    before = set(sys.modules)
    error = ""
    state["on"] = True
    try:
        importlib.import_module(module)
    except BaseException as exc:                     # the report is the result, also for SystemExit
        error = f"{type(exc).__name__}: {exc}"
        tail = traceback.extract_tb(exc.__traceback__)[-1]
        error += f" (at {os.path.basename(tail.filename)}:{tail.lineno})"
    state["on"] = False
    heavy = sorted(name for name in HEAVY if name in sys.modules and name not in before)
    sys.stdout.flush()
    print(REPORT + json.dumps({"module": module, "events": events, "ignored": ignored, "heavy": heavy,
                               "error": error}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
