#!/usr/bin/env python3
"""
RapidAlert — video clips: list them, export them, prune them

  python3 scripts/clip_tool.py list                    stored clips, newest first
  python3 scripts/clip_tool.py export NAME [NAME ...]  copy these clips to the configured destination
  python3 scripts/clip_tool.py export --since-hours 24 copy every clip made in the last 24 hours
  python3 scripts/clip_tool.py export --pending        copy every clip that has not been exported yet
  python3 scripts/clip_tool.py prune                   apply retention_days / max_gb now

The destination (S3 bucket, folder or HTTP endpoint) is the "export" section of
config/clips.json; its credentials are in .env. This tool works on the stored files, so the
backend need not be running.
"""
import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.clip_service import clip_service  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    ex = sub.add_parser("export")
    ex.add_argument("names", nargs="*")
    ex.add_argument("--since-hours", type=float)
    ex.add_argument("--pending", action="store_true")
    sub.add_parser("prune")
    args = ap.parse_args()

    if args.cmd == "list":
        clips = clip_service.list_clips(1000)
        for c in clips:
            exported = f"exported x{len(c.get('exports') or [])}" if c.get("exports") else "local only"
            print(f"{c['name']:<58} {c.get('severity', '-'):<7} {c.get('duration_sec', '?'):>5} s "
                  f"{c.get('size_bytes', 0) // 1024:>6} KB  {exported}")
        print(f"{len(clips)} clip(s)")
        return 0

    if args.cmd == "prune":
        print(f"removed {clip_service.prune()} clip(s)")
        return 0

    names = list(args.names)
    if args.since_hours or args.pending:
        cutoff = time.time() - (args.since_hours or 1e9) * 3600
        for c in clip_service.list_clips(100000):
            if c.get("event_ts", 0) >= cutoff and not (args.pending and c.get("exports")):
                names.append(c["name"])
    if not names:
        print("nothing to export")
        return 0
    failed = 0
    for name in dict.fromkeys(names):
        result = clip_service.export_clip(name)
        print(f"{name}: {'-> ' + result['destination'] if result['ok'] else 'FAILED: ' + result['error']}")
        failed += 0 if result["ok"] else 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
