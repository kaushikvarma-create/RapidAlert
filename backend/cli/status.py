"""`python3 -m backend.cli status [--port N]`: the service unit's state and the backend's readiness.

Reads the unit (`systemctl show`, through the runner) and GET /api/health/ready on the dashboard port
(dashboard_port of the settings file, else 7000; --port overrides). The readiness route asks no model
server and changes nothing; this command never calls /api/health/vlm, /api/vlm/health or /api/vlm/probe.
Exit 0 when the backend answers ready, 1 otherwise.
"""
from __future__ import annotations

import argparse
import json
from typing import Any, List, Optional

READY_PATH = "/api/health/ready"
DEFAULT_PORT = 7000
HTTP_TIMEOUT_SEC = 5.0


def dashboard_port() -> int:
    from backend.cli.config_cmd import check_file, settings_file

    settings, _why = check_file(settings_file(None))
    try:
        return int(getattr(settings, "dashboard_port", DEFAULT_PORT) or DEFAULT_PORT)
    except (TypeError, ValueError):
        return DEFAULT_PORT


def run(port: int, runner: Any) -> int:
    from backend.platform.thor import host_facts

    unit = host_facts.unit_state(runner)
    if unit:
        print(f"unit {host_facts.UNIT}: {unit.get('ActiveState', '?')} ({unit.get('SubState', '?')}), "
              f"main pid {unit.get('MainPID', '?')}, folder {unit.get('WorkingDirectory') or '-'}")
    else:
        print(f"unit {host_facts.UNIT}: no answer from systemctl")
    status, body = runner.http_get_status(port, READY_PATH, timeout=HTTP_TIMEOUT_SEC)
    if status is None:
        print(f"backend on port {port}: no answer ({body})")
        return 1
    try:
        ready = json.loads(body)
    except ValueError:
        print(f"backend on port {port}: HTTP {status}, not a readiness answer")
        return 1
    print(f"backend on port {port}: {'READY' if ready.get('ready') else 'NOT READY'} (HTTP {status}), "
          f"version {ready.get('version')}, profile {ready.get('profile')}")
    print(f"  cameras live {ready.get('cameras_live')} of {ready.get('cameras')}, model servers healthy "
          f"{ready.get('shards_ok')} of {ready.get('shards')}, newest check {ready.get('last_check_age_s')} s ago")
    for reason in ready.get("reasons") or []:
        print(f"  not ready: {reason}")
    return 0 if status == 200 and ready.get("ready") else 1


def main(argv: Optional[List[str]] = None, runner: Any = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m backend.cli status")
    parser.add_argument("--port", type=int, default=None, help="dashboard port (default: the settings file's)")
    args = parser.parse_args(argv)
    if runner is None:
        from backend.platform.thor.runner import HostRunner
        runner = HostRunner()
    return run(args.port if args.port is not None else dashboard_port(), runner)
