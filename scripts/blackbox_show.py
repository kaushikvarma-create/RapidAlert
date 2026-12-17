#!/usr/bin/env python3
"""
RapidAlert — read the heat-and-power black box (data/blackbox/*.jsonl)

  python3 scripts/blackbox_show.py              how every recorded run of the machine ended
  python3 scripts/blackbox_show.py --last 10    the last 10 minutes of the newest ENDED run, reading by reading
  python3 scripts/blackbox_show.py --now        the current reading (add --slow for the slower readings too)
  python3 scripts/blackbox_show.py --kernel 30  kernel messages recorded in the last 30 minutes

Each reading line ends with anything out of the ordinary at that moment: chip alarms,
over-current events, parts slowed down for heat, a network link that is down, RapidAlert
not answering.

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

from backend.services.blackbox import blackbox, boot_id, read_sample, read_slow  # noqa: E402


def fmt(ts: float) -> str:
    return time.strftime("%d %b %H:%M:%S", time.localtime(ts))


def line(s: dict) -> str:
    p = s.get("pwr", {})
    fan = f"{round(s['fan_pwm'] * 100 / 255)}%" if s.get("fan_pwm") is not None else "-"
    return (f"{fmt(s['t'])}  hottest {s.get('hot', '-'):>5}°C  supply {p.get('in_v', '-'):>5} V  "
            f"{p.get('in_a', '-'):>4} A  {p.get('in_w', '-'):>5} W  fan {fan:>4}  load {s.get('load1', '-')}"
            + "".join(f"  [{x}]" for x in unusual(s)))


def unusual(s: dict) -> list:
    """Short notes for whatever is out of the ordinary in one reading."""
    notes = []
    p = s.get("pwr") or {}
    if p.get("in_v") and p.get("in_v_min") and p["in_v_min"] < p["in_v"] - 0.5:
        notes.append(f"supply dipped to {p['in_v_min']} V")
    if s.get("alarms"):
        notes.append("ALARM " + ",".join(s["alarms"]))
    if any((s.get("oc") or {}).values()):
        notes.append("over-current count " + ",".join(f"{k}={v}" for k, v in s["oc"].items() if v))
    slowed = [k for k, v in (s.get("cool") or {}).items() if v and k != "fan"]
    if slowed:
        notes.append("slowed for heat: " + ",".join(slowed))
    cpu = s.get("cpu") or {}
    if cpu.get("cap_mhz") and cpu.get("mhz_max") and cpu["cap_mhz"] < 2000:
        notes.append(f"cores capped at {cpu['cap_mhz']} MHz")
    down = [n for n, row in (s.get("net") or {}).items() if not row.get("up")]
    if down:
        notes.append("link down: " + ",".join(down))
    sysb = s.get("sys") or {}
    app = sysb.get("app") or {}
    if app and not app.get("ok"):
        notes.append("RapidAlert not answering")
    if app.get("checks_stalled"):
        notes.append("routine checks stalled")
    bad = [n for n, st in (sysb.get("containers") or {}).items() if st != "running"]
    if bad:
        notes.append("container not running: " + ",".join(bad))
    netb = sysb.get("net") or {}
    if "internet" in netb and not netb["internet"]:
        notes.append("no internet" + ("" if netb.get("gw_seen") else ", router not seen"))
    if sysb.get("anydesk") not in (None, "online"):
        notes.append(f"AnyDesk {sysb['anydesk']}")
    handles = (sysb.get("remote_keeper") or {}).get("handles") or 0
    if handles >= 2000:
        notes.append(f"AnyDesk service holds {handles} file handles (stops working at 16384)")
    return notes


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--last", type=float, help="minutes of the newest ended run to print")
    ap.add_argument("--now", action="store_true")
    ap.add_argument("--slow", action="store_true", help="with --now: also the slower readings")
    ap.add_argument("--kernel", type=float, help="print the kernel messages recorded in the last N minutes")
    args = ap.parse_args()

    if args.now:
        read_sample()
        time.sleep(1)                                  # processor use needs two readings
        print(json.dumps(read_sample(), indent=2))
        if args.slow:
            print(json.dumps(read_slow(with_anydesk=True), indent=2))
        return 0
    if args.kernel:
        lines = blackbox.kernel_lines(time.time() - args.kernel * 60, time.time(), limit=100000)
        print("\n".join(lines) if lines else "no kernel messages recorded in that time")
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
        start = run[-1]["t"] - args.last * 60
        for s in [x for x in run if x["t"] >= start]:
            print(line(s))
        last_sys = next((x["sys"] for x in reversed(run) if x.get("sys")), None)
        if last_sys:
            print("\nlast slower reading before the stop:")
            print(json.dumps(last_sys, indent=2))
        kernel = blackbox.kernel_lines(start, run[-1]["t"] + 5, limit=100000)
        print(f"\nkernel messages in that time: {len(kernel)}")
        for k in kernel:
            print("  " + k)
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
            lows = [x["pwr"].get("in_v_min", x["pwr"]["in_v"]) for x in tail if x.get("pwr", {}).get("in_v") is not None]
            print(f"   final 5 min: supply {volts[0]:.1f} -> {volts[-1]:.1f} V (min {min(lows):.1f})")
        seen = sorted({n for x in tail for n in unusual(x)})
        if seen:
            print("   final 5 min, out of the ordinary: " + "; ".join(seen))
        kernel = blackbox.kernel_lines(last["t"] - 300, last["t"] + 5)
        if kernel and b != current:
            print(f"   final 5 min: {len(kernel)} kernel message(s), last: {kernel[-1][:150]}")
        if b != current and i + 1 < len(order):
            gap = runs[order[i + 1]][0]["t"] - last["t"]
            print(f"   then no readings for {gap / 60:.1f} min until the next boot")
    return 0


if __name__ == "__main__":
    sys.exit(main())
