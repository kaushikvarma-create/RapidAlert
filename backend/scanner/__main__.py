"""A scan from the command line, for a supervised check next to the running system.

    python3 -m backend.scanner --targets 10.9.8.0/24 --json
    SCAN_USERNAME=... SCAN_PASSWORD=... python3 -m backend.scanner --targets 10.9.8.20 --login-env

It uses the same ScanService as the application, and hands it nothing of the
application: no stored logins, no list of configured cameras, and it adds
nothing anywhere. Without --targets it scans the networks this machine is
attached to. A login is taken from the environment only (never from the
command line, where it would show in the process list), and only the public
form of the job is printed - that form holds no login.

One thing of the application does run, before any line of the scanner: the
scanner is a sub-package of `backend`, and Python imports a package before
its sub-packages. `backend/__init__.py` loads the application's settings
(reads config/system.json and .env, makes sure the data folders exist) and
opens the error log database. The scanner uses none of it, the web framework
and the camera pipeline are not loaded, and nothing is started; but the
command is not a process that never looked at the application's files.
(tests/test_scanner_service.py pins exactly which modules get loaded.)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, TextIO

from backend.scanner.models import JOB_CANCELLED, JOB_DONE, ScanRequest
from backend.scanner.service import ScanBusy, ScanService
from backend.scanner.settings import READ_CAMERAS_CHOICES

USERNAME_VARIABLE = "SCAN_USERNAME"
PASSWORD_VARIABLE = "SCAN_PASSWORD"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_CANCELLED = 130

# How much longer than the scan's own time limit the command waits for it to end.
_WAIT_MARGIN_SEC = 10.0
_POLL_SEC = 0.2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m backend.scanner",
        description="Find cameras and recorders and read their names and channels. Prints the result; "
                    "changes nothing.")
    parser.add_argument("--targets", nargs="*", default=[], metavar="TARGET",
                        help="networks (10.9.8.0/24), addresses (10.9.8.20) or ranges (10.9.8.10-40); "
                             "default: the networks this machine is attached to")
    parser.add_argument("--read-cameras", choices=READ_CAMERAS_CHOICES, default=None,
                        help="read single cameras with the login: auto (only when few), all, none")
    parser.add_argument("--no-read", action="store_true",
                        help="find and identify only: no device is read and no login is sent")
    parser.add_argument("--login-env", action="store_true",
                        help=f"use the login in the environment variables {USERNAME_VARIABLE} and "
                             f"{PASSWORD_VARIABLE}")
    parser.add_argument("--timeout", type=float, default=None, metavar="SECONDS",
                        help="time limit of the whole scan (default: the scanner's setting)")
    parser.add_argument("--settings", default=None, metavar="FILE",
                        help="a JSON file with scanner settings, e.g. config/scanner.json")
    parser.add_argument("--skip-interface", default=None, metavar="NAME",
                        help="an interface that is never scanned (the machine's own hotspot)")
    parser.add_argument("--json", action="store_true", help="print the job as JSON instead of a table")
    return parser


def read_settings(path: Optional[str], timeout: Optional[float]) -> Dict[str, Any]:
    """The settings file (when given) with the --timeout on top. Raises ValueError with a plain sentence."""
    values: Dict[str, Any] = {}
    if path:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
        except (OSError, ValueError) as exc:
            raise ValueError(f"The settings file {path} could not be read ({type(exc).__name__}).") from None
        if not isinstance(loaded, dict):
            raise ValueError(f"The settings file {path} does not hold a JSON object.")
        values.update(loaded)
    if timeout is not None:
        values["overall_deadline_sec"] = timeout
    return values


def request_from(args: argparse.Namespace, environ: Mapping[str, str]) -> ScanRequest:
    """The scan request the arguments ask for. Raises ValueError with a plain sentence."""
    username = password = None
    if args.login_env:
        username, password = environ.get(USERNAME_VARIABLE, ""), environ.get(PASSWORD_VARIABLE, "")
        if not username.strip() or not password:
            raise ValueError(f"--login-env needs both {USERNAME_VARIABLE} and {PASSWORD_VARIABLE} "
                             "in the environment.")
    request = ScanRequest(targets=list(args.targets), username=username, password=password,
                          read_cameras=args.read_cameras)
    request.validate()
    return request


def print_table(job: Dict[str, Any], out: TextIO) -> None:
    """The job for a person: one line per device, one per channel."""
    summary, progress = job["summary"], job["progress"]
    out.write(f"scan {job['state']} after {job['elapsed_sec']} s (limit {job['deadline_sec']:.0f} s): "
              f"{progress['hosts_swept']}/{progress['hosts_total']} addresses, "
              f"{summary['recorders']} recorders, {summary['cameras']} cameras, {summary['channels']} channels, "
              f"{summary['need_attention']} need attention\n")
    for warning in job["warnings"]:
        out.write(f"warning: {warning}\n")
    for device in job["devices"]:
        name = device["name"] or "-"
        out.write(f"{device['ip']:<15} {device['kind']:<8} {device['vendor']:<9} {device['state']:<14} "
                  f"{device['model'] or '-'}  {name}  [{', '.join(device['found_by'])}]\n")
        if device["message"]:
            out.write(f"{'':<15} {device['message']}\n")
        for channel in device["channels"]:
            online = {True: "online", False: "offline"}.get(channel["online"], "?")
            out.write(f"{'':<15} ch {channel['number']:>3}  {online:<7} {channel['name'] or '-'}  "
                      f"-> {channel['suggested_name'] or '-'}  {channel['stream_path']}\n")


def run(service: ScanService, request: ScanRequest, *, read_devices: bool = True, as_json: bool = False,
        out: Optional[TextIO] = None, err: Optional[TextIO] = None,
        sleep: Callable[[float], None] = time.sleep) -> int:
    """Run one scan to its end, print the public job, and return the exit code. Ctrl+C cancels the scan."""
    out, err = out or sys.stdout, err or sys.stderr
    try:
        job = service.start(request, read_devices=read_devices)
    except ScanBusy:
        err.write("A scan is already running in this process.\n")
        return EXIT_FAILED
    except ValueError as exc:
        err.write(f"{exc}\n")
        return EXIT_USAGE
    give_up = time.monotonic() + job.deadline_sec + _WAIT_MARGIN_SEC
    try:
        while job.running and time.monotonic() < give_up:
            sleep(_POLL_SEC)
    except KeyboardInterrupt:
        job.cancel()
        service.wait(job.job_id, _WAIT_MARGIN_SEC)
    if job.running:
        # Must not happen: the scan ends itself at its time limit. Stop it and show what there is.
        job.cancel()
        service.wait(job.job_id, _WAIT_MARGIN_SEC)
        err.write("The scan did not end at its time limit; the result is incomplete.\n")
    public = job.to_public()
    if as_json:
        out.write(json.dumps(public, indent=2, ensure_ascii=False) + "\n")
    else:
        print_table(public, out)
    out.flush()
    if public["state"] == JOB_DONE:
        return EXIT_OK
    return EXIT_CANCELLED if public["state"] == JOB_CANCELLED else EXIT_FAILED


def _log_to(stream: TextIO) -> Callable[[str], None]:
    def log(line: str) -> None:
        stream.write(line + "\n")
    return log


def main(argv: Optional[Sequence[str]] = None, environ: Optional[Mapping[str, str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = read_settings(args.settings, args.timeout)
        request = request_from(args, os.environ if environ is None else environ)
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return EXIT_USAGE
    no_logins: List[Any] = []
    # Progress lines go to stderr, so that --json leaves nothing but the job on stdout.
    service = ScanService(settings_provider=lambda: settings, logins_provider=lambda: no_logins,
                          known_cameras_provider=lambda: no_logins,
                          hotspot_interface_provider=lambda: args.skip_interface, log=_log_to(sys.stderr))
    return run(service, request, read_devices=not args.no_read, as_json=args.json)


if __name__ == "__main__":
    sys.exit(main())
