"""`python3 -m backend.cli serve [--print-exec] [--reload]`

What the unit runs (packaging/units/rapidalert.service). The backend start of run.sh, without its
process kills, package install and system audit:

  1. Cheap read-only checks: the settings file can be read (otherwise run.sh's default port 7000 is
     used, as run.sh does), uvicorn can be imported, backend/main.py exists.
  2. The environment of run.sh: PYTHONWARNINGS=ignore:resource_tracker:UserWarning and
     CUDA_VISIBLE_DEVICES chosen by the rule of run.sh (backend/platform/thor/gpu.py; pinned in
     tests/golden/serve_argv.json). Everything else is inherited.
  3. The working directory becomes the code root (run.sh: cd to its own directory) and the process
     replaces itself (os.execve) with the command line of run.sh:
        <this python> -m uvicorn backend.main:app --host 0.0.0.0 --port <dashboard_port>
            --loop asyncio --timeout-graceful-shutdown 2 --log-level info   [--reload]
     The program is this interpreter (sys.executable), so a virtual environment stays in use; the
     arguments after it are run.sh's, so watchdog rule B and the black-box needle keep matching.

--print-exec prints the working directory, the two variables and the command line, and exits 0
without replacing itself. Exit status 1 when a check fails.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import shlex
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from backend.cli import models
from backend.core import paths
from backend.platform.thor import gpu

ASGI_TARGET = "backend.main:app"
DEFAULT_PORT = 7000
PYTHONWARNINGS = "ignore:resource_tracker:UserWarning"


def uvicorn_argv(python: str, port: str, reload: bool = False) -> List[str]:
    """The command line of run.sh (UVICORN_CMD), with `python` as the program."""
    argv = [python, "-m", "uvicorn", ASGI_TARGET, "--host", "0.0.0.0", "--port", port,
            "--loop", "asyncio", "--timeout-graceful-shutdown", "2", "--log-level", "info"]
    if reload:
        argv.append("--reload")
    return argv


def plan(runner: Any, settings_file: Path, main_file: Path, python: str,
         base_env: Mapping[str, str], reload: bool = False) -> Tuple[List[str], Dict[str, str], List[str], List[str]]:
    """(argv, environment, notes, problems) for the exec. Reads only; the one command it may run
    is `nvidia-smi -L` through the runner."""
    notes: List[str] = []
    problems: List[str] = []
    settings = models.read_settings(settings_file)
    if settings is None:
        notes.append(f"settings {settings_file} cannot be read; dashboard port {DEFAULT_PORT} (run.sh's default)")
    port = models.setting(settings, "dashboard_port", DEFAULT_PORT)
    if importlib.util.find_spec("uvicorn") is None:
        problems.append(f"uvicorn cannot be imported by {python}")
    if not main_file.is_file():
        problems.append(f"{main_file} is missing")
    device, note = gpu.visible_devices(settings, runner)
    notes.append(note)
    env = dict(base_env)
    env["PYTHONWARNINGS"] = PYTHONWARNINGS
    env["CUDA_VISIBLE_DEVICES"] = device
    return uvicorn_argv(python, port, reload), env, notes, problems


def main(argv: Optional[List[str]] = None, runner: Any = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m backend.cli serve", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--print-exec", action="store_true",
                        help="print the working directory, environment and command line; do not start")
    parser.add_argument("--reload", "--dev", dest="reload", action="store_true",
                        help="development mode, as run.sh --reload: uvicorn --reload")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if runner is None:
        from backend.platform.thor.runner import HostRunner
        runner = HostRunner()
    code_root = paths.code_root()
    exec_argv, env, notes, problems = plan(runner, models.settings_path(), paths.backend_dir() / "main.py", sys.executable,
                                           os.environ, args.reload)
    for line in notes:
        print(f"serve: {line}", file=sys.stderr)
    for line in problems:
        print(f"serve: refused: {line}", file=sys.stderr)
    if args.print_exec:
        print(f"cwd: {code_root}")
        print(f"env: PYTHONWARNINGS={env['PYTHONWARNINGS']}")
        print(f"env: CUDA_VISIBLE_DEVICES={env['CUDA_VISIBLE_DEVICES']}")
        print(f"exec: {shlex.join(exec_argv)}")
        return 1 if problems else 0
    if problems:
        return 1
    sys.stdout.flush()
    sys.stderr.flush()
    paths.enter(code_root)
    os.execve(exec_argv[0], exec_argv, env)
    return 1        # not reached
