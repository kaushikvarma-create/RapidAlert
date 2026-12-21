"""
Check or write the golden files of the external contracts.

    python3 -m tools.contract.write_goldens                 # check every golden; exit 1 when one differs
    python3 -m tools.contract.write_goldens --write         # write all of them again
    python3 -m tools.contract.write_goldens --write routes  # write one (routes, lifecycle, ws_shapes,
                                                            #   state_file_keys, calibration)

Run from the top of the checkout. Reads source text only: the application is not imported
and not started. A golden file may change only in a commit that carries the owner's sign-off.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List

from .calibration_from_source import extract_calibration
from .common import REPO_ROOT, golden_path, to_json
from .routes_from_ast import extract_lifecycle, extract_routes
from .state_files_from_ast import extract_state_file_keys
from .ws_shapes_from_ast import extract_ws_shapes

EXTRACTORS: Dict[str, Callable[[Path], Any]] = {
    "routes": extract_routes,
    "lifecycle": extract_lifecycle,
    "ws_shapes": extract_ws_shapes,
    "state_file_keys": extract_state_file_keys,
    "calibration": extract_calibration,
}


def differences(old: Any, new: Any, where: str = "") -> List[str]:
    """Where two JSON values differ, as short lines a person can read (paths and key names, at most the first few)."""
    if type(old) is not type(new):
        return [f"{where or '.'}: {json.dumps(old)[:80]} -> {json.dumps(new)[:80]}"]
    if isinstance(old, dict):
        lines: List[str] = []
        for key in list(old) + [k for k in new if k not in old]:
            if key not in new:
                lines.append(f"{where}.{key}: removed")
            elif key not in old:
                lines.append(f"{where}.{key}: added")
            else:
                lines.extend(differences(old[key], new[key], f"{where}.{key}"))
        return lines
    if isinstance(old, list):
        lines = [] if len(old) == len(new) else [f"{where or '.'}: {len(old)} entries -> {len(new)} entries"]
        for index, (a, b) in enumerate(zip(old, new)):
            lines.extend(differences(a, b, f"{where}[{index}]"))
        return lines
    return [] if old == new else [f"{where or '.'}: {json.dumps(old)[:80]} -> {json.dumps(new)[:80]}"]


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("names", nargs="*", choices=[*EXTRACTORS, []], help="which goldens (default: all)")
    parser.add_argument("--write", action="store_true", help="write the golden files instead of checking them")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="top of the checkout to read (default: this one)")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    changed = 0
    for name in args.names or list(EXTRACTORS):
        data = EXTRACTORS[name](root)
        path = golden_path(root, name)
        if args.write:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(to_json(data), encoding="utf-8")
            print(f"wrote {path.relative_to(root)}")
            continue
        if not path.is_file():
            print(f"{name}: no golden file yet ({path.relative_to(root)})")
            changed += 1
            continue
        lines = differences(json.loads(path.read_text(encoding="utf-8")), data)
        if lines:
            changed += 1
            print(f"{name}: the source no longer matches the golden")
            for line in lines[:20]:
                print(f"    {line}")
            if len(lines) > 20:
                print(f"    ... and {len(lines) - 20} more")
        else:
            print(f"{name}: unchanged")
    return 1 if changed else 0


if __name__ == "__main__":
    sys.exit(main())
