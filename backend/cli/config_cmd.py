"""`python3 -m backend.cli paths` and `python3 -m backend.cli config ...`: read-only looks at the layout and
the settings file. Nothing here writes a file, reads .env or starts anything.

  paths                          every location of the path resolver (backend/core/paths.py), one per line
  config get <key> [--file F]    the value of one setting as the backend would use it (defaults filled in),
                                 as JSON; dotted keys reach inside (network.hotspot_mode). The hotspot
                                 password is never printed. Exit 1 when the file would be refused.
  config validate [--file F]     whether the settings file would be used or refused, and why. Exit 0 or 1.

F defaults to system.json in the resolver's settings folder.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, List, Optional, Tuple

HIDDEN = (("network", "hotspot_password"),)      # never printed by `config get`
LOCATIONS = ("code_root", "config_dir", "data_dir", "log_dir", "env_file", "run_dir", "mediamtx_bin",
             "backend_dir", "frontend_dir", "scripts_dir", "templates_dir", "clips_dir", "database_path",
             "mediamtx_yml")


def paths_main(argv: List[str]) -> int:
    from backend.core import paths

    argparse.ArgumentParser(prog="python3 -m backend.cli paths").parse_args(argv)
    layout = paths.layout()
    width = max(len(name) for name in LOCATIONS)
    for name in LOCATIONS:
        print(f"{name:<{width}}  {getattr(layout, name)}")
    print(f"{'installed':<{width}}  {layout.installed}" + (f" (instance {layout.instance})" if layout.installed else ""))
    print(f"{'legacy_roots':<{width}}  {', '.join(str(p) for p in layout.legacy_roots) or '-'}")
    return 0


def settings_file(given: Optional[Path]) -> Path:
    from backend.core import paths

    return Path(given) if given is not None else paths.config_dir() / "system.json"


def check_file(path: Path) -> Tuple[Optional[Any], Optional[str]]:
    """(settings, None) when the store would use the file, (None, why not) otherwise. A missing file is
    used as the defaults, as the store does."""
    from backend.core.settings import store

    if not path.exists():
        return store.check_text("{}")[0], None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"cannot be read ({exc})"
    return store.check_text(text)


def public_view(settings: Any) -> dict:
    data = settings.model_dump()
    for outer, inner in HIDDEN:
        if isinstance(data.get(outer), dict):
            data[outer].pop(inner, None)
    return data


def lookup(data: Any, key: str) -> Tuple[bool, Any]:
    for part in key.split("."):
        if isinstance(data, dict) and part in data:
            data = data[part]
        elif isinstance(data, list) and part.isdigit() and int(part) < len(data):
            data = data[int(part)]
        else:
            return False, None
    return True, data


def config_main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m backend.cli config")
    sub = parser.add_subparsers(dest="action", required=True)
    get = sub.add_parser("get", help="print one setting as JSON")
    get.add_argument("key")
    get.add_argument("--file", type=Path, default=None)
    validate = sub.add_parser("validate", help="would the backend use this settings file?")
    validate.add_argument("--file", type=Path, default=None)
    args = parser.parse_args(argv)

    path = settings_file(args.file)
    settings, why = check_file(path)
    if args.action == "validate":
        if settings is None:
            print(f"INVALID  {path}: {why}")
            return 1
        print(f"OK  {path}" + ("" if path.exists() else " (missing: the defaults are used)"))
        return 0
    if settings is None:
        print(f"{path} would be refused: {why}", file=sys.stderr)
        return 1
    if any(args.key == f"{outer}.{inner}" for outer, inner in HIDDEN):
        print(f"{args.key} is not printed", file=sys.stderr)
        return 2
    found, value = lookup(public_view(settings), args.key)
    if not found:
        print(f"no setting {args.key!r}", file=sys.stderr)
        return 2
    print(json.dumps(value, ensure_ascii=False))
    return 0
