#!/usr/bin/env python3
"""
RapidAlert — read the heat-and-power black box (data/blackbox/*.jsonl)

  python3 scripts/blackbox_show.py              how every recorded run of the machine ended
  python3 scripts/blackbox_show.py --last 10    the last 10 minutes of the newest ENDED run, reading by reading
  python3 scripts/blackbox_show.py --now        the current reading

A "run" is one boot of the machine. A run whose final reading is followed by a gap and a new
boot ended in a stop; its last minutes show whether heat was rising or the supply was sagging.
"""
import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.blackbox import blackbox, boot_id, read_sample  # noqa: E402


def fmt(ts: float) -> str:
    return time.strftime("%d %b %H:%M:%S", time.localtime(ts))


def line(s: dict) -> str:
    p = s.get("pwr", {})
    fan = f"{round(s['fan_pwm'] * 100 / 255)}%" if s.get("fan_pwm") is not None else "-"
    return (f"{fmt(s['t'])}  hottest {s.get('hot', '-'):>5}°C  supply {p.get('in_v', '-'):>5} V  "
            f"{p.get('in_a', '-'):>4} A  {p.get('in_w', '-'):>5} W  fan {fan:>4}  load {s.get('load1', '-')}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--last", type=float, help="minutes of the newest ended run to print")
    ap.add_argument("--now", action="store_true")
    args = ap.parse_args()

    if args.now:
        print(json.dumps(read_sample(), indent=2))
        return 0

    samples = blackbox.load(max_files=30)
    if not samples:
        print("no readings recorded yet")
        return 0
    runs, order = {}, []
    for s in samples:
        b = s.get("boot", "?")
        if b not in runs:
            runs[b] = []
            order.append(b)
        runs[b].append(s)
    current = boot_id()

    if args.last:
        ended = [b for b in order if b != current]
        if not ended:
            print("no ended run on record yet (only the current boot)")
            return 0
        run = runs[ended[-1]]
        for s in [x for x in run if x["t"] >= run[-1]["t"] - args.last * 60]:
            print(line(s))
        return 0

    for i, b in enumerate(order):
        run = runs[b]
        first, last = run[0], run[-1]
        tail = [x for x in run if x["t"] >= last["t"] - 300]
        hots = [x["hot"] for x in tail if x.get("hot") is not None]
        volts = [x["pwr"]["in_v"] for x in tail if x.get("pwr", {}).get("in_v") is not None]
        state = "RUNNING NOW" if b == current else "ended"
        print(f"boot {b}: {fmt(first['t'])} -> {fmt(last['t'])}  ({len(run)} readings, {state})")
        if hots:
            print(f"   final 5 min: hottest sensor {hots[0]:.0f} -> {hots[-1]:.0f}°C (max {max(hots):.0f}; shutdown at 114)")
        if volts:
            print(f"   final 5 min: supply {volts[0]:.1f} -> {volts[-1]:.1f} V (min {min(volts):.1f})")
        if b != current and i + 1 < len(order):
            gap = runs[order[i + 1]][0]["t"] - last["t"]
            print(f"   then no readings for {gap / 60:.1f} min until the next boot")
    return 0


if __name__ == "__main__":
    sys.exit(main())
