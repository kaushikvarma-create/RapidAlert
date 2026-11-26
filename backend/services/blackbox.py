"""
Black box — a flight recorder for heat and power.

The Thor has switched itself off several times with nothing in the logs: the system log is
buffered, so the last seconds before a sudden power-down never reach the disk, and nothing
recorded temperatures or supply voltage at all. This recorder writes one small line every
INTERVAL_SEC seconds with every temperature, the fan drive, the supply voltage/current/power
and the load, and forces each line onto the disk (fsync) so the last reading before a sudden
stop survives. After the next stop, the final minutes show whether heat was climbing, the
supply voltage sagged, the current spiked, or everything was normal until the instant it died.

Files: data/blackbox/YYYYMMDD.jsonl, kept RETENTION_DAYS days.
Read them with:  python3 scripts/blackbox_show.py

It reads only /sys and /proc and never raises. One recorder writes at a time (a lock file
decides): normally the rapidalert-blackbox service, which runs on its own so that readings
continue while RapidAlert is stopped (for instance by the cool-down guard) or restarting.
If that service is not installed, the backend records from a thread of its own.

    python3 -m backend.services.blackbox      run the recorder by itself (what the service does)
"""

from __future__ import annotations

import fcntl
import glob
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.core.config import DATA_DIR

BLACKBOX_DIR = DATA_DIR / "blackbox"
INTERVAL_SEC = 2.0
FAST_SUPPLY_SEC = 0.1        # the supply voltage is also read this often between lines, to catch short dips
RETENTION_DAYS = 21
HOT_WARN_C = 95.0            # log a warning when the hottest sensor passes this (critical is 114)


def _read(path: str) -> Optional[str]:
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except OSError:
        return None


def _num(path: str, scale: float = 1.0, digits: int = 1) -> Optional[float]:
    raw = _read(path)
    try:
        return round(float(raw) / scale, digits) if raw not in (None, "") else None
    except ValueError:
        return None


def supply_voltage_path() -> Optional[str]:
    """The sysfs file of the board's input voltage (ina238), or None."""
    for hw in glob.glob("/sys/class/hwmon/hwmon*"):
        if _read(f"{hw}/name") == "ina238" and os.path.exists(f"{hw}/in1_input"):
            return f"{hw}/in1_input"
    return None


def boot_id() -> str:
    return (_read("/proc/sys/kernel/random/boot_id") or "")[:8]


def read_sample() -> Dict[str, Any]:
    """One reading of everything that could explain a shutdown. Missing sensors are simply absent."""
    s: Dict[str, Any] = {"t": round(time.time(), 1), "boot": boot_id()}
    up = _read("/proc/uptime")
    if up:
        s["up"] = int(float(up.split()[0]))

    temps: Dict[str, float] = {}
    for zone in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        name, val = _read(f"{zone}/type"), _num(f"{zone}/temp", 1000.0)
        if name and val is not None:
            temps[name.replace("-thermal", "")] = val
    power: Dict[str, float] = {}
    for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        chip = _read(f"{hw}/name") or ""
        if chip in ("nvme", "tmp451"):
            for f in sorted(glob.glob(f"{hw}/temp*_input")):
                val = _num(f, 1000.0)
                if val is not None:
                    temps[f"{chip}{os.path.basename(f)[4:-6]}"] = val
        elif chip == "pwmfan":
            val = _num(f"{hw}/pwm1", 1.0, 0)
            if val is not None:
                s["fan_pwm"] = int(val)              # 0-255
        elif chip == "pwm_tach":
            val = _num(f"{hw}/rpm", 1.0, 0)
            if val is not None:
                s["fan_rpm"] = int(val)
        elif chip == "ina238":                        # the board's power input
            for key, f, scale, digits in (("in_v", "in1_input", 1000.0, 2), ("in_a", "curr1_input", 1000.0, 2),
                                          ("in_w", "power1_input", 1e6, 1)):
                val = _num(f"{hw}/{f}", scale, digits)
                if val is not None:
                    power[key] = val
            val = _num(f"{hw}/temp1_input", 1000.0)
            if val is not None:
                temps["ina238"] = val
        elif chip == "ina3221":                       # main rails
            for f in sorted(glob.glob(f"{hw}/in*_input")):
                label = _read(f[:-6] + "_label")
                val = _num(f, 1000.0, 2)
                if label and val is not None and "shunt" not in label:
                    power[label.lower() + "_v"] = val
            for f in sorted(glob.glob(f"{hw}/curr*_input")):
                val = _num(f, 1000.0, 2)
                if val is not None:
                    power[f"rail{os.path.basename(f)[4:-6]}_a"] = val
    if temps:
        s["temp"] = temps
        s["hot"] = max(temps.values())
    if power:
        s["pwr"] = power

    load = _read("/proc/loadavg")
    if load:
        s["load1"] = float(load.split()[0])
    for line in (_read("/proc/meminfo") or "").splitlines():
        if line.startswith("MemAvailable:"):
            s["mem_avail_gb"] = round(int(line.split()[1]) / 1048576, 1)
            break
    return s


class BlackBox:
    def __init__(self, directory: Path = BLACKBOX_DIR, interval_sec: float = INTERVAL_SEC):
        self.directory = Path(directory)
        self.interval_sec = interval_sec
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._last_warn = 0.0
        self._lock_file = None

    # ── Recording ────────────────────────────────────────────────────

    def acquire_recorder_lock(self) -> bool:
        """True if this process is now the one recorder. False: another process is recording."""
        if self._lock_file is not None:
            return True
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            f = open(self.directory / "recorder.lock", "w")
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_file = f                      # held for the life of the process
            return True
        except OSError:
            return False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.report_previous_run()
        except Exception as e:
            print(f"[BlackBox] ⚠️ {type(e).__name__}: {e}")
        if not self.acquire_recorder_lock():
            print("[BlackBox] ⏺ Heat and power are being recorded by the rapidalert-blackbox service (not by this process)")
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="blackbox", daemon=True)
        self._thread.start()
        print(f"[BlackBox] ⏺ Recording heat and power every {self.interval_sec:g}s to {self.directory}")

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        last_prune = 0.0
        vpath = supply_voltage_path()
        fast: List[float] = []              # supply voltage read every FAST_SUPPLY_SEC since the last line
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                sample = read_sample()
                if fast and "pwr" in sample:
                    # A dip shorter than the 2 s between lines still shows up here.
                    sample["pwr"]["in_v_min"] = round(min(fast), 2)
                    sample["pwr"]["in_v_max"] = round(max(fast), 2)
                fast = []
                path = self.directory / time.strftime("%Y%m%d.jsonl", time.localtime(sample["t"]))
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(sample, separators=(",", ":")) + "\n")
                    f.flush()
                    os.fsync(f.fileno())           # the whole point: this line must survive a power cut
                hot = sample.get("hot")
                if hot is not None and hot >= HOT_WARN_C and started - self._last_warn > 60:
                    self._last_warn = started
                    print(f"[BlackBox] 🌡️ Hottest sensor at {hot:.0f}°C (shutdown is at 114°C): {sample.get('temp')}")
                if started - last_prune > 3600:
                    last_prune = started
                    self._prune()
            except Exception as e:
                print(f"[BlackBox] ⚠️ sample failed: {type(e).__name__}: {e}")
            while not self._stop.is_set() and time.monotonic() - started < self.interval_sec:
                if vpath:
                    v = _num(vpath, 1000.0, 2)
                    if v is not None:
                        fast.append(v)
                self._stop.wait(FAST_SUPPLY_SEC if vpath else max(0.2, self.interval_sec - (time.monotonic() - started)))

    def _prune(self) -> None:
        cutoff = time.time() - RETENTION_DAYS * 86400
        for p in self.directory.glob("*.jsonl"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass

    # ── Reading back ─────────────────────────────────────────────────

    def load(self, since_ts: float = 0.0, max_files: int = 4) -> List[Dict[str, Any]]:
        samples: List[Dict[str, Any]] = []
        for p in sorted(self.directory.glob("*.jsonl"))[-max_files:]:
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue                # a line cut short by the power going
                        if isinstance(row, dict) and row.get("t", 0) >= since_ts:
                            samples.append(row)
            except OSError:
                pass
        return samples

    def previous_run_end(self) -> Optional[Dict[str, Any]]:
        """
        The end of the last run on an EARLIER boot of the machine: its final reading, the
        hottest and the lowest-voltage reading of its final five minutes, and how the hottest
        sensor moved over those five minutes. None if there is no earlier boot on record.
        """
        current = boot_id()
        earlier = [s for s in self.load() if s.get("boot") and s["boot"] != current]
        if not earlier:
            return None
        last_boot = earlier[-1]["boot"]
        run = [s for s in earlier if s["boot"] == last_boot]
        last = run[-1]
        window = [s for s in run if s["t"] >= last["t"] - 300]
        hots = [s["hot"] for s in window if s.get("hot") is not None]
        volts = [s["pwr"].get("in_v_min", s["pwr"]["in_v"]) for s in window if s.get("pwr", {}).get("in_v") is not None]
        watts = [s["pwr"]["in_w"] for s in window if s.get("pwr", {}).get("in_w") is not None]
        return {
            "last_sample": last,
            "last_time": time.strftime("%d %b %Y %H:%M:%S", time.localtime(last["t"])),
            "samples_in_last_5min": len(window),
            "hot_max": max(hots) if hots else None,
            "hot_first": hots[0] if hots else None,
            "hot_last": hots[-1] if hots else None,
            "in_v_min": min(volts) if volts else None,
            "in_v_last": volts[-1] if volts else None,
            "in_w_max": max(watts) if watts else None,
            "in_w_last": watts[-1] if watts else None,
            "fan_pwm_last": last.get("fan_pwm"),
        }

    def describe_previous_run_end(self) -> Optional[str]:
        end = self.previous_run_end()
        if not end:
            return None
        parts = [f"last reading {end['last_time']}"]
        if end["hot_last"] is not None:
            parts.append(f"hottest sensor {end['hot_last']:.0f}°C (5-minute range {end['hot_first']:.0f} to max {end['hot_max']:.0f}; shutdown at 114)")
        if end["in_v_last"] is not None:
            parts.append(f"supply {end['in_v_last']:.1f} V (5-minute minimum {end['in_v_min']:.1f} V)")
        if end["in_w_last"] is not None:
            parts.append(f"draw {end['in_w_last']:.0f} W (5-minute maximum {end['in_w_max']:.0f} W)")
        if end["fan_pwm_last"] is not None:
            parts.append(f"fan drive {round(end['fan_pwm_last'] * 100 / 255)}%")
        return "; ".join(parts)

    def report_previous_run(self) -> None:
        text = self.describe_previous_run_end()
        if text:
            print(f"[BlackBox] 📼 Before the previous stop of the machine: {text}")


blackbox = BlackBox()


if __name__ == "__main__":
    # Stand-alone recorder (rapidalert-blackbox.service). Waits for the lock if the backend is
    # still recording from an earlier start, then records until stopped.
    box = BlackBox()
    while not box.acquire_recorder_lock():
        time.sleep(5)
    print(f"[BlackBox] ⏺ Stand-alone recorder: heat and power every {box.interval_sec:g}s to {box.directory}", flush=True)
    try:
        box._run()
    except KeyboardInterrupt:
        pass
