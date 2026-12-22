"""python3 -m backend.cli <command> ...

  selftest [--serve] [--port N] [--timeout S] [--report FILE] [--keep-home]
      Builds the selftest profile in this process (temporary home, synthetic camera, local fake
      model server, nothing that touches the host), pushes a scene change through trigger,
      scheduler, model reply, alert, database and WebSocket, checks, stops and exits.
      --serve keeps it up on 127.0.0.1 for a look at the dashboard instead.

  models ensure [--dry-run] [--replace-mismatched]
      The model-container decisions of run.sh, one line per instance; a running container is
      left alone. --dry-run reads and prints, and changes nothing (backend/cli/models.py).

  serve [--print-exec] [--reload]
      The backend start of run.sh: read-only checks, CUDA_VISIBLE_DEVICES and PYTHONWARNINGS as
      run.sh sets them, then replaces itself with run.sh's uvicorn command line. --print-exec
      prints that command line and environment and exits (backend/cli/serve.py).

  version
      The version of the code. Loads nothing but the package's version string.

  paths
      Every location of the path resolver (backend/cli/config_cmd.py).

  config get <key> [--file F] | config validate [--file F]
      One setting as the backend would use it (never the hotspot password), or whether the
      settings file would be used or refused. Reads only (backend/cli/config_cmd.py).

  status [--port N]
      The service unit's state and GET /api/health/ready of the backend (backend/cli/status.py).

  doctor --offline [--site DIR]
      Read-only checks that need neither root nor a running backend (backend/cli/doctor.py).
"""
from __future__ import annotations

import sys
from typing import List, Optional


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv else 2
    command, rest = argv[0], argv[1:]
    if command == "selftest":
        from backend.cli import selftest
        return selftest.main(rest)
    if command == "models":
        from backend.cli import models
        return models.main(rest)
    if command == "serve":
        from backend.cli import serve
        return serve.main(rest)
    if command == "version":
        from backend import __version__
        print(f"RapidAlert {__version__}")
        return 0
    if command == "paths":
        from backend.cli import config_cmd
        return config_cmd.paths_main(rest)
    if command == "config":
        from backend.cli import config_cmd
        return config_cmd.config_main(rest)
    if command == "status":
        from backend.cli import status
        return status.main(rest)
    if command == "doctor":
        from backend.cli import doctor
        return doctor.main(rest)
    print(f"unknown command {command!r}\n{__doc__}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
