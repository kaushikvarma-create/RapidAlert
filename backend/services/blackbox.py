"""
Black box — a flight recorder for heat and power.

The Thor has switched itself off several times with nothing in the logs: the system log is
buffered, so the last seconds before a sudden power-down never reach the disk, and nothing
recorded temperatures or supply voltage at all. This recorder writes one small line every
INTERVAL_SEC seconds with every temperature, the fan drive, the supply voltage/current/power
and the load, and forces each line onto the disk (fsync) so the last reading before a sudden
stop survives. After the next stop, the final minutes show whether heat was climbing, the
supply voltage sagged, the current spiked, or everything was normal until the instant it died.

Every line also carries what the board says about itself: the alarm flags of the power and
temperature chips, the over-current event counters, whether the processor or graphics chip
is being slowed down for heat, processor use and speed, memory, disk, and the state of the
network links. Every SLOW_SEC seconds a line also carries a "sys" block with slower readings:
model containers, graphics power, GPU slices, which key programs are alive, whether RapidAlert
answers and what it reports (cameras sending video, queue, routine checks), the gateway and
the internet, AnyDesk and the two guards.

Kernel messages are copied as they arrive to data/blackbox/kernel_YYYYMMDD.log and forced to
disk line by line, because the system's own log loses its last minutes in a sudden stop.

Files: data/blackbox/YYYYMMDD.jsonl and kernel_YYYYMMDD.log, kept RETENTION_DAYS days.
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
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.core.config import DATA_DIR, SYSTEM_CONFIG_PATH
from backend.core.settings import store as settings_store

BLACKBOX_DIR = DATA_DIR / "blackbox"
INTERVAL_SEC = 2.0
FAST_SUPPLY_SEC = 0.1        # the supply voltage is also read this often between lines, to catch short dips
SLOW_SEC = 10.0              # readings that start a program or use the network
ANYDESK_SEC = 60.0
RETENTION_DAYS = 21
HOT_WARN_C = 95.0            # log a warning when the hottest sensor passes this (critical is 114)

# Programs whose presence is recorded: short name -> text to find in the command line.
WATCHED_PROGRAMS = {
    "backend": "uvicorn backend.main:app",
    "anydesk": "anydesk",
    "xorg": "/Xorg",
    "gnome": "gnome-shell",
    "dockerd": "dockerd",
    "fanctl": "nvfancontrol",
    "cool_guard": "rapidalert-thermal-guard",
    "boot_guard": "rapidalert-boot-guard",
    "remote_keeper": "rapidalert-remote-keeper",
}
GUARD_STATUS_FILES = {
    "cool_guard": "/run/rapidalert-thermal-guard.status",
    "boot_guard": "/run/rapidalert-boot-guard.status",
    # AnyDesk's keeper (a user service): AnyDesk's state, restarts done, and the file handles open
    # in AnyDesk's own service (it stops working at 16,384; about 200 is healthy).
    "remote_keeper": f"/run/user/{os.getuid()}/rapidalert-remote-keeper.status",
}

_cpu_prev: Optional[tuple] = None     # processor time counters at the previous reading (for use %)
_net_seen: set = set()                # network links that have been up since this process started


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


def _int(path: str) -> Optional[int]:
    raw = _read(path)
    try:
        return int(raw) if raw not in (None, "") else None
    except ValueError:
        return None


def _cmd(args: List[str], timeout: float = 4.0) -> Optional[str]:
    """Output of a short command, or None if it failed, is missing or took too long."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else None
    except Exception:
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
    alarms: List[str] = []                       # every alarm flag a chip is raising right now
    for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        chip = _read(f"{hw}/name") or ""
        for f in glob.glob(f"{hw}/*_alarm") + glob.glob(f"{hw}/alarms"):
            if _int(f):
                alarms.append(f"{chip}.{os.path.basename(f).replace('_alarm', '')}")
        if chip == "soctherm_oc":                     # over-current events counted by the board itself
            oc = {os.path.basename(f)[:3]: _int(f) for f in sorted(glob.glob(f"{hw}/oc*_event_cnt"))}
            oc = {k: v for k, v in oc.items() if v is not None}
            if oc:
                s["oc"] = oc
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

    s["alarms"] = sorted(alarms)

    # Slowed down for heat? Each "cooling device" is 0 when it is not holding anything back.
    cool: Dict[str, int] = {}
    for dev in glob.glob("/sys/class/thermal/cooling_device*"):
        kind, state = _read(f"{dev}/type") or "", _int(f"{dev}/cur_state")
        if state is None:
            continue
        key = ("cpu" if kind.startswith("cpufreq") else "gpu" if kind.startswith("devfreq-gpu") else
               "fan" if kind == "pwm-fan" else kind.replace("-throttle-alert", "_alert"))
        cool[key] = max(cool.get(key, 0), state)
    if cool:
        s["cool"] = cool

    cpu = _cpu_reading()
    if cpu:
        s["cpu"] = cpu
    gpu_mhz = {os.path.basename(d)[4:7]: _num(f"{d}/cur_freq", 1e6, 0) for d in glob.glob("/sys/class/devfreq/gpu-*")}
    gpu_mhz = {k: int(v) for k, v in gpu_mhz.items() if v is not None}
    if gpu_mhz:
        s["gpu_mhz"] = gpu_mhz

    load = _read("/proc/loadavg")
    if load:
        parts = load.split()
        s["load1"] = float(parts[0])
        if len(parts) > 3 and "/" in parts[3]:
            s["procs"] = int(parts[3].split("/")[1])
    mem = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        key = line.split(":")[0]
        if key in ("MemAvailable", "SwapTotal", "SwapFree"):
            mem[key] = int(line.split()[1])
    if "MemAvailable" in mem:
        s["mem_avail_gb"] = round(mem["MemAvailable"] / 1048576, 1)
    if mem.get("SwapTotal"):
        s["swap_used_gb"] = round((mem["SwapTotal"] - mem.get("SwapFree", 0)) / 1048576, 1)
    try:
        st = os.statvfs(str(DATA_DIR))
        s["disk_free_gb"] = round(st.f_bavail * st.f_frsize / 1e9, 1)
    except OSError:
        pass
    net = _net_reading()
    if net:
        s["net"] = net
    return s


def _cpu_reading() -> Dict[str, Any]:
    """Processor use since the previous reading (%), and how fast the cores run and may run (MHz)."""
    global _cpu_prev
    out: Dict[str, Any] = {}
    first = ((_read("/proc/stat") or "").splitlines() or [""])[0].split()
    if len(first) > 5 and first[0] == "cpu":
        try:
            vals = [int(x) for x in first[1:9]]
            cur = (sum(vals), vals[3] + vals[4], vals[4])          # total, idle + waiting on disk, waiting on disk
            if _cpu_prev and cur[0] > _cpu_prev[0]:
                span = cur[0] - _cpu_prev[0]
                out["use"] = round(100 * (1 - (cur[1] - _cpu_prev[1]) / span), 1)
                out["iowait"] = round(100 * (cur[2] - _cpu_prev[2]) / span, 1)
            _cpu_prev = cur
        except ValueError:
            pass
    now_mhz, cap_mhz = [], []
    for pol in glob.glob("/sys/devices/system/cpu/cpufreq/policy*"):
        a, b = _num(f"{pol}/scaling_cur_freq", 1000.0, 0), _num(f"{pol}/scaling_max_freq", 1000.0, 0)
        if a is not None:
            now_mhz.append(int(a))
        if b is not None:
            cap_mhz.append(int(b))
    if now_mhz:
        out["mhz_min"], out["mhz_max"] = min(now_mhz), max(now_mhz)
    if cap_mhz:
        out["cap_mhz"] = min(cap_mhz)                 # drops below the maximum when cores are held back
    return out


def _net_reading() -> Dict[str, Dict[str, Any]]:
    """Each real network link that is, or has been, up: is it up now, speed, error and drop counts."""
    out: Dict[str, Dict[str, Any]] = {}
    for dev in sorted(glob.glob("/sys/class/net/*")):
        name = os.path.basename(dev)
        if not os.path.exists(f"{dev}/device"):       # lo, docker0, bridges
            continue
        up = (_read(f"{dev}/operstate") == "up")
        if up:
            _net_seen.add(name)
        if name not in _net_seen:
            continue
        row: Dict[str, Any] = {"up": int(up)}
        speed = _int(f"{dev}/speed")
        if up and speed and speed > 0:
            row["mbps"] = speed
        err = [_int(f"{dev}/statistics/{f}") for f in ("rx_errors", "tx_errors")]
        drop = [_int(f"{dev}/statistics/{f}") for f in ("rx_dropped", "tx_dropped")]
        row["err"] = sum(x for x in err if x)
        row["drop"] = sum(x for x in drop if x)
        changes = _int(f"{dev}/carrier_changes")
        if changes is not None:
            row["link_changes"] = changes             # goes up each time the cable or the switch drops
        out[name] = row
    return out


# ── Slower readings ──────────────────────────────────────────────────

def dashboard_port() -> int:
    try:
        return int(settings_store.read_fresh(SYSTEM_CONFIG_PATH).get("dashboard_port", 7000))
    except Exception:
        return 7000


def _programs() -> Dict[str, Any]:
    """Which of the WATCHED_PROGRAMS are alive (1/0), and the memory RapidAlert's backend holds."""
    found = {name: 0 for name in WATCHED_PROGRAMS}
    backend_pid = None
    for pid_dir in glob.glob("/proc/[0-9]*"):
        try:
            with open(f"{pid_dir}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if not cmd:
            continue
        for name, needle in WATCHED_PROGRAMS.items():
            if needle in cmd:
                found[name] = 1
                if name == "backend" and backend_pid is None:
                    backend_pid = pid_dir
    out: Dict[str, Any] = dict(found)
    if backend_pid:
        statm = (_read(f"{backend_pid}/statm") or "").split()
        if len(statm) > 1:
            out["backend_rss_mb"] = int(int(statm[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576)
        fds = None
        try:
            fds = len(os.listdir(f"{backend_pid}/fd"))
        except OSError:
            pass
        if fds is not None:
            out["backend_open_files"] = fds
    return out


def _app_reading(port: int) -> Dict[str, Any]:
    """What RapidAlert reports about itself, and how long it took to answer. ok=0: it did not answer."""
    started = time.monotonic()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/blackbox/app-state", timeout=3) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        out = {"ok": 1, "ms": int((time.monotonic() - started) * 1000)}
        if isinstance(data, dict):
            out.update(data)
        return out
    except Exception as e:
        return {"ok": 0, "why": type(e).__name__, "ms": int((time.monotonic() - started) * 1000)}


def _gateway_reading() -> Dict[str, Any]:
    """The site's router: its address, and whether this machine currently has its hardware address."""
    gw = None
    for line in (_read("/proc/net/route") or "").splitlines()[1:]:
        f = line.split()
        if len(f) > 3 and f[1] == "00000000" and int(f[3], 16) & 2:
            gw = socket.inet_ntoa(bytes.fromhex(f[2])[::-1])
            break
    if not gw:
        return {"gw": None}
    known = 0
    for line in (_read("/proc/net/arp") or "").splitlines()[1:]:
        f = line.split()
        if len(f) > 3 and f[0] == gw and f[2] != "0x0" and f[3] != "00:00:00:00:00:00":
            known = 1
    return {"gw": gw, "gw_seen": known}


def _internet_reading() -> int:
    for host in ("1.1.1.1", "8.8.8.8"):
        try:
            socket.create_connection((host, 53), timeout=1.5).close()
            return 1
        except OSError:
            continue
    return 0


def anydesk_state() -> str:
    """'online', 'offline', 'not running', or '' when the connection table could not be read.

    Online = a program named anydesk holds an open connection to a server outside this machine;
    AnyDesk keeps one to its relay for as long as it can be reached from outside.

    This is read from the machine's connection table and NEVER by asking AnyDesk. Every
    `anydesk --get-status` (or --get-id) leaves file handles open in AnyDesk's own service.
    At four calls a minute it reached its limit of 16,384 after about 17 hours, on 27 and
    again on 28 Nov 2026, and could no longer be reached; the command still answered
    "online" while the service was stuck. Do not call it from anything that repeats.
    """
    table = _cmd(["ss", "-H", "-tnp", "state", "established"])
    if table is None:
        return ""
    for line in table.splitlines():
        f = line.split()                               # Recv-Q Send-Q Local Peer Process
        if len(f) > 4 and '("anydesk"' in line and not f[3].startswith(("127.", "[::1]", "[::ffff:127.")):
            return "online"
    for comm in glob.glob("/proc/[0-9]*/comm"):
        if _read(comm) == "anydesk":
            return "offline"
    return "not running"


def read_slow(port: Optional[int] = None, with_anydesk: bool = False) -> Dict[str, Any]:
    """The slower readings. Every part is on its own: one that fails or hangs is simply absent."""
    out: Dict[str, Any] = {"t": round(time.time(), 1)}
    try:
        ps = _cmd(["docker", "ps", "-a", "--format", "{{.Names}}|{{.State}}"])
        if ps is not None:
            out["containers"] = {n.replace("rapidalert_", ""): st for n, _, st in
                                 (line.partition("|") for line in ps.splitlines()) if n.startswith("rapidalert_")}
        else:
            out["containers"] = None                  # docker did not answer
    except Exception:
        pass
    try:
        q = _cmd(["nvidia-smi", "--query-gpu=temperature.gpu,power.draw", "--format=csv,noheader,nounits"])
        if q:
            f = [x.strip() for x in q.splitlines()[0].split(",")]
            gpu: Dict[str, Any] = {}
            for key, val in zip(("c", "w"), f):
                try:
                    gpu[key] = float(val)
                except ValueError:
                    pass
            listing = _cmd(["nvidia-smi", "-L"])
            if listing is not None:
                gpu["slices"] = sum(1 for line in listing.splitlines() if "MIG " in line)
            out["gpu"] = gpu
        else:
            out["gpu"] = None                         # the graphics driver did not answer
    except Exception:
        pass
    for key, fn in (("alive", _programs), ("app", lambda: _app_reading(port or dashboard_port())),
                    ("net", lambda: {**_gateway_reading(), "internet": _internet_reading()})):
        try:
            out[key] = fn()
        except Exception:
            pass
    for key, path in GUARD_STATUS_FILES.items():
        try:
            status = json.loads(_read(path) or "")
            out[key] = {k: v for k, v in status.items() if k != "checked_at"}
        except ValueError:
            pass
    if with_anydesk:
        out["anydesk"] = anydesk_state() or "no answer"
    return out


class BlackBox:
    def __init__(self, directory: Path = BLACKBOX_DIR, interval_sec: float = INTERVAL_SEC, helpers: bool = True):
        self.directory = Path(directory)
        self.interval_sec = interval_sec
        self.helpers = helpers                       # False: heat-and-power lines only (tests)
        self._kernel_proc = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._last_warn = 0.0
        self._lock_file = None
        self._slow: Optional[Dict[str, Any]] = None      # newest slow reading not yet written
        self._slow_lock = threading.Lock()
        self._helpers_started = False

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
        proc = self._kernel_proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    def _start_helpers(self) -> None:
        """The slow readings and the kernel-message copy run beside the 2-second loop, so a
        command that hangs can never delay a heat-and-power line."""
        if self._helpers_started or not self.helpers:
            return
        self._helpers_started = True
        threading.Thread(target=self._slow_loop, name="blackbox-slow", daemon=True).start()
        threading.Thread(target=self._kernel_loop, name="blackbox-kernel", daemon=True).start()

    def _slow_loop(self) -> None:
        port = dashboard_port()
        last_anydesk = -ANYDESK_SEC
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                with_anydesk = started - last_anydesk >= ANYDESK_SEC
                if with_anydesk:
                    last_anydesk = started
                reading = read_slow(port, with_anydesk=with_anydesk)
                with self._slow_lock:
                    self._slow = reading
            except Exception as e:
                print(f"[BlackBox] ⚠️ slow reading failed: {type(e).__name__}: {e}")
            self._stop.wait(max(1.0, SLOW_SEC - (time.monotonic() - started)))

    def _kernel_loop(self) -> None:
        """Copy every kernel message to kernel_YYYYMMDD.log as it arrives, forced to disk."""
        def die_with_parent():                       # do not leave journalctl behind if we are killed
            try:
                import ctypes
                import signal
                ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM)
            except Exception:
                pass

        while not self._stop.is_set():
            proc = None
            try:
                proc = subprocess.Popen(["journalctl", "-k", "-f", "-n", "0", "-o", "short-iso", "--no-pager"],
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                        errors="replace", bufsize=1, preexec_fn=die_with_parent)
                self._kernel_proc = proc
                self._kernel_write(f"-- kernel messages are being recorded from here (boot {boot_id()})")
                for line in proc.stdout:
                    if self._stop.is_set():
                        break
                    if line.strip():
                        self._kernel_write(line.rstrip("\n"))
            except Exception as e:
                print(f"[BlackBox] ⚠️ kernel messages: {type(e).__name__}: {e}")
            finally:
                if proc is not None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            self._stop.wait(10.0)                    # journalctl ended or is missing: try again

    def _kernel_write(self, text: str) -> None:
        now = time.time()
        path = self.directory / time.strftime("kernel_%Y%m%d.log", time.localtime(now))
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{now:.1f}\t{text}\n")          # our own receive time first: easy to line up with the readings
            f.flush()
            os.fsync(f.fileno())

    def _run(self) -> None:
        last_prune = 0.0
        vpath = supply_voltage_path()
        fast: List[float] = []              # supply voltage read every FAST_SUPPLY_SEC since the last line
        self._start_helpers()
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                sample = read_sample()
                if fast and "pwr" in sample:
                    # A dip shorter than the 2 s between lines still shows up here.
                    sample["pwr"]["in_v_min"] = round(min(fast), 2)
                    sample["pwr"]["in_v_max"] = round(max(fast), 2)
                fast = []
                with self._slow_lock:
                    slow, self._slow = self._slow, None
                if slow:
                    sample["sys"] = slow             # present on the lines where a new slow reading arrived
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
        for p in list(self.directory.glob("*.jsonl")) + list(self.directory.glob("kernel_*.log")):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass

    # ── Reading back ─────────────────────────────────────────────────

    def load(self, since_ts: float = 0.0, max_files: int = 4) -> List[Dict[str, Any]]:
        samples: List[Dict[str, Any]] = []
        for p in sorted(self.directory.glob("[0-9]*.jsonl"))[-max_files:]:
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

    def kernel_lines(self, start_ts: float, end_ts: float, limit: int = 40) -> List[str]:
        """Kernel messages received between two times (newest `limit`), each with its clock time."""
        out: List[str] = []
        for p in sorted(self.directory.glob("kernel_*.log"))[-4:]:
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        stamp, _, text = line.rstrip("\n").partition("\t")
                        try:
                            ts = float(stamp)
                        except ValueError:
                            continue
                        if start_ts <= ts <= end_ts and not text.startswith("-- "):
                            # journalctl puts its own date and host first; keep the message itself
                            msg = text.split(" kernel: ", 1)[1] if " kernel: " in text else text
                            out.append(f"{time.strftime('%H:%M:%S', time.localtime(ts))} {msg}")
            except OSError:
                pass
        return out[-limit:]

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
            # What the board itself flagged in those five minutes (absent in readings from older versions).
            "alarms": sorted({a for s in window for a in s.get("alarms", [])}),
            "oc_events": {k: (last.get("oc") or {}).get(k, 0) - (window[0].get("oc") or {}).get(k, 0)
                          for k in (last.get("oc") or {})},
            "throttled": sorted({k for s in window for k, v in (s.get("cool") or {}).items() if v and k != "fan"}),
            "links_down": sorted({n for s in window for n, row in (s.get("net") or {}).items() if not row.get("up")}),
            "last_sys": next((s["sys"] for s in reversed(window) if s.get("sys")), None),
            "kernel": self.kernel_lines(last["t"] - 300, last["t"] + 5),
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
        if end.get("alarms"):
            parts.append("chip alarms raised: " + ", ".join(end["alarms"]))
        if any((end.get("oc_events") or {}).values()):
            parts.append("over-current events: " + ", ".join(f"{k} +{v}" for k, v in end["oc_events"].items() if v))
        if end.get("throttled"):
            parts.append("slowed down for heat: " + ", ".join(end["throttled"]))
        if end.get("links_down"):
            parts.append("network link down: " + ", ".join(end["links_down"]))
        app = (end.get("last_sys") or {}).get("app") or {}
        if app:
            parts.append("RapidAlert was answering" if app.get("ok") else "RapidAlert was NOT answering")
        if end.get("kernel"):
            parts.append(f"{len(end['kernel'])} kernel message(s) in the final 5 minutes, last: {end['kernel'][-1][:160]}")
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
