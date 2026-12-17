"""
Machine status and diagnostic mails.

These go ONLY to "diagnostic_email_recipients" in config/system.json (default: the main
address), not to the report or fault-mail lists. They are about the Thor itself, not the site:

  1. Boot report, once per start of the machine, a few minutes after RapidAlert is up:
     when it started, how the previous run ended and how long it was off, the heat and power
     readings from just before the stop (black box), and whether everything that must come up
     did: GPU slices, desktop session, AnyDesk, internet, model containers, cameras, the
     restart-after-crash setting, and what the boot guard had to repair.
  2. AnyDesk unreachable (5 minutes not "online") and reachable again.
  3. Heat warning (hottest sensor at or above HOT_WARN_C for a minute) and supply warning
     (input voltage more than SUPPLY_DROP_FRACTION below its usual value for 10 seconds).
     Both come before a shutdown, while the machine can still send mail.
  4. Routine checks stopped: cameras are sending video but none has been checked for three
     check intervals (15 minutes at the usual 5), and running again. A single camera that
     falls behind while the others are checked is written to the error log, without a mail.

Runs in its own thread; every check is read-only; nothing here raises.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from backend.core.config import DATA_DIR
from backend.services import blackbox as bb

STATE_PATH = DATA_DIR / "diagnostics_state.json"
BOOT_GUARD_STATUS = Path("/run/rapidalert-boot-guard.status")
BOOT_GUARD_LOG = Path("/var/log/rapidalert-boot-guard.log")
MIG_LOG = Path("/var/log/nvidia-thor-mig.log")

BOOT_REPORT_AFTER_SEC = 330         # after the boot guard's first check (it runs at 4 minutes)
ANYDESK_DOWN_AFTER_SEC = 300
HOT_WARN_C = 95.0                   # the board switches off at 114
HOT_HOLD_SEC = 60
SUPPLY_DROP_FRACTION = 0.10
SUPPLY_HOLD_SEC = 10
WARN_REPEAT_SEC = 3600
CHECKS_POLL_SEC = 60
CHECKS_CONFIRM_POLLS = 2            # overdue on this many polls in a row before it is reported


def _run(cmd: List[str], timeout: float = 12.0) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception:
        return ""


def _read(path: Path, tail_lines: int = 0) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        return "\n".join(text.splitlines()[-tail_lines:]) if tail_lines else text
    except Exception:
        return ""


def anydesk_status() -> str:
    """'online', 'offline', 'not running', or '' when it could not be read.

    Read from the connection table (blackbox.anydesk_state), not with `anydesk --get-status`:
    that command leaks file handles in AnyDesk's service until it stops working.
    """
    return bb.anydesk_state()


def gpu_slice_count() -> int:
    return sum(1 for line in _run(["nvidia-smi", "-L"]).splitlines() if "MIG " in line)


def desktop_session_ok(user: str = "clove") -> bool:
    for line in _run(["loginctl", "list-sessions", "--no-legend"]).splitlines():
        sid = line.split()[0] if line.split() else ""
        if not sid:
            continue
        props = dict(p.split("=", 1) for p in _run(
            ["loginctl", "show-session", sid, "-p", "Name", "-p", "Type", "-p", "State"]).splitlines() if "=" in p)
        if props.get("Name") == user and props.get("Type") == "x11" and props.get("State") == "active":
            return True
    return False


def internet_ok() -> bool:
    for host in ("1.1.1.1", "8.8.8.8"):
        if "1 received" in _run(["ping", "-c", "1", "-W", "3", host], timeout=6):
            return True
    return False


class Diagnostics:
    def __init__(self, emailer, state_path: Path = STATE_PATH,
                 cameras_online: Optional[Callable[[], str]] = None,
                 shards_healthy: Optional[Callable[[], str]] = None,
                 app_state: Optional[Callable[[], Dict[str, Any]]] = None,
                 log_error: Optional[Callable[..., Any]] = None):
        self.emailer = emailer
        self.state_path = Path(state_path)
        self.cameras_online = cameras_online
        self.shards_healthy = shards_healthy
        self.app_state = app_state              # main._app_state: cameras, queue, routine checks
        self.log_error = log_error              # error_tracker.capture_error
        self._overdue_polls: Dict[str, int] = {}     # camera -> polls in a row it has been overdue
        self._overdue_logged: set = set()
        self._stalled_polls = 0
        self._stalled_since: Optional[float] = None
        self._stalled_mailed = False
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._started = time.monotonic()
        self._anydesk_bad_since: Optional[float] = None
        self._anydesk_down_mailed = False
        self._hot_since: Optional[float] = None
        self._sag_since: Optional[float] = None
        self._last_warn: Dict[str, float] = {}
        self._usual_supply: List[float] = []

    # ── plumbing ─────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="diagnostics", daemon=True)
        self._thread.start()
        print(f"[Diagnostics] 🩺 Machine status mails go to: {self.emailer.get_diagnostic_recipients()}")

    def stop(self) -> None:
        self._stop.set()

    def _state(self) -> Dict[str, Any]:
        try:
            return json.loads(self.state_path.read_text())
        except Exception:
            return {}

    def _save_state(self, state: Dict[str, Any]) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=2))
            tmp.replace(self.state_path)
        except Exception as e:
            print(f"[Diagnostics] ⚠️ Could not save state: {e}")

    def _mail(self, event: str, title: str, message: str, details: Dict[str, Any], warning: bool, remediation: str) -> None:
        self.emailer.send_critical_alert(
            event_type=f"DIAG_{event}", title=title, message=message, details=details,
            severity="WARNING" if warning else "INFO", remediation=remediation,
            cooldown_sec=0.0, recipients=self.emailer.get_diagnostic_recipients(),
        )

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.check_boot_report()
                self.check_anydesk()
                self.check_heat_and_supply()
                self.check_routine_checks()
            except Exception as e:
                print(f"[Diagnostics] ⚠️ {type(e).__name__}: {e}")
            self._stop.wait(5.0)

    # ── 1. boot report ───────────────────────────────────────────────

    def machine_checks(self) -> Dict[str, str]:
        """Everything that must be up after a start, as short verdicts."""
        slices = gpu_slice_count()
        desk = desktop_session_ok()
        any_state = anydesk_status() or "not answering"
        net = internet_ok()
        panic = _read(Path("/proc/sys/kernel/panic")).strip()
        hook = _read(Path("/etc/gdm3/PostSession/Default"))
        cool = _read(Path("/run/rapidalert-thermal-guard.status")).strip()
        checks = {
            "GPU slices": f"{'OK' if slices >= 2 else 'PROBLEM'}: {slices} of 2",
            "Desktop session": "OK" if desk else "PROBLEM: no desktop session (AnyDesk cannot start without it)",
            "AnyDesk": f"{'OK' if any_state == 'online' else 'PROBLEM'}: {any_state}",
            "Internet": "OK" if net else "PROBLEM: no reply from 1.1.1.1",
            "After a kernel crash": "restart after " + panic + " s" if panic not in ("", "0") else "STOPS FOREVER (kernel.panic=0): run scripts/setup_always_on.sh",
            "Cool-down guard (stops RapidAlert at 98°C, restarts it when cool)": (
                "OK: " + cool if cool else "PROBLEM: not running: run scripts/setup_always_on.sh"),
            "Login hook": ("PROBLEM: /etc/gdm3/PostSession/Default still kills RapidAlert and AnyDesk when a desktop session ends: run scripts/setup_always_on.sh"
                           if any("killall" in line and not line.lstrip().startswith("#") for line in hook.splitlines())
                           else "OK: harmless"),
        }
        if self.shards_healthy:
            try:
                checks["Model containers"] = self.shards_healthy()
            except Exception:
                pass
        if self.cameras_online:
            try:
                checks["Cameras"] = self.cameras_online()
            except Exception:
                pass
        return checks

    def check_boot_report(self) -> None:
        if time.monotonic() - self._started < BOOT_REPORT_AFTER_SEC:
            return
        boot = bb.boot_id()
        state = self._state()
        if state.get("boot_report_for") == boot:
            return
        if not self.emailer._clock_synced():           # times in the mail would be wrong
            return
        state["boot_report_for"] = boot
        self._save_state(state)

        prior = getattr(self.emailer, "prior_state_snapshot", {}) or {}
        boot_ts = self.emailer.get_host_boot_time()
        end = bb.blackbox.previous_run_end()
        clean = prior.get("status") not in (None, "RUNNING")
        last_alive = (end or {}).get("last_sample", {}).get("t") or prior.get("last_heartbeat")
        off_txt = "unknown"
        if last_alive:
            off = max(0, boot_ts - float(last_alive))
            off_txt = f"{int(off // 3600)} h {int(off % 3600 // 60)} min" if off >= 3600 else f"{int(off // 60)} min {int(off % 60)} s"
        checks = self.machine_checks()
        problems = [k for k, v in checks.items() if v.startswith(("PROBLEM", "STOPS"))]
        now = bb.read_sample()
        guard = _read(BOOT_GUARD_STATUS).strip()
        guard_actions = ""
        try:
            guard_actions = json.loads(guard).get("actions", "") if guard else ""
        except ValueError:
            pass
        mig_tail = [l for l in _read(MIG_LOG, 40).splitlines() if "In use" in l or "ERROR" in l or "attempt" in l]

        details: Dict[str, Any] = {
            "Machine started": datetime.fromtimestamp(boot_ts).strftime("%d %b %Y %H:%M:%S"),
            "Previous run ended": ("cleanly (restart or shutdown was requested)" if clean else
                                   "ABRUPTLY: no shutdown was recorded (power lost or the board switched itself off)"),
            "Last sign of life before that": datetime.fromtimestamp(float(last_alive)).strftime("%d %b %Y %H:%M:%S") if last_alive else "unknown",
            "Time it was off": off_txt,
            "Heat and power before the stop": bb.blackbox.describe_previous_run_end() or "no readings on record (the recorder was not running yet)",
            "Heat and power now": (f"hottest sensor {now.get('hot', '?')}°C, supply {now.get('pwr', {}).get('in_v', '?')} V, "
                                   f"{now.get('pwr', {}).get('in_w', '?')} W, fan {now.get('fan_rpm', '?')} rpm"),
        }
        details.update(checks)
        details["Boot guard"] = guard_actions or ("no repair was needed" if guard else "not installed or has not checked yet")
        if mig_tail:
            details["GPU slicing notes"] = " | ".join(mig_tail[-4:])

        ok = not problems
        self._mail(
            "BOOT_REPORT",
            "Thor started: everything is up" if ok else f"Thor started with {len(problems)} problem(s): {', '.join(problems)}",
            ("The Thor has started and every part that must come up is up." if ok else
             "The Thor has started but not everything came up. The lines marked PROBLEM need attention; "
             "the boot guard, if installed, has already tried the repairs listed below."),
            details, warning=not ok,
            remediation=("Nothing to do." if ok else
                         "If AnyDesk is the problem and it stays down, the boot guard restarts the desktop and then the machine. "
                         "If that does not help, the machine needs someone on site."),
        )
        print(f"[Diagnostics] 📨 Boot report queued ({'all up' if ok else 'problems: ' + ', '.join(problems)})")

    # ── 2. AnyDesk ───────────────────────────────────────────────────

    def check_anydesk(self) -> None:
        now = time.monotonic()
        if now - self._started < 180 or now - self._last_warn.get("anydesk_poll", 0) < 60:
            return
        self._last_warn["anydesk_poll"] = now
        status = anydesk_status()
        if status == "online":
            if self._anydesk_down_mailed and self._anydesk_bad_since is not None:
                mins = int((now - self._anydesk_bad_since) // 60)
                self._mail("ANYDESK_BACK", "AnyDesk is reachable again",
                           f"AnyDesk on the Thor is online again after about {mins} minutes.",
                           {"Was unreachable for": f"{mins} min", "Boot guard": _read(BOOT_GUARD_LOG, 3) or "no log"},
                           warning=False, remediation="Nothing to do.")
            self._anydesk_bad_since, self._anydesk_down_mailed = None, False
            return
        if self._anydesk_bad_since is None:
            self._anydesk_bad_since = now
        if not self._anydesk_down_mailed and now - self._anydesk_bad_since >= ANYDESK_DOWN_AFTER_SEC:
            self._anydesk_down_mailed = True
            net = internet_ok()
            self._mail("ANYDESK_DOWN", "AnyDesk on the Thor is NOT reachable",
                       "AnyDesk has not been online for 5 minutes. This mail could still be sent, so the machine and its internet are up.",
                       {"AnyDesk is": status or "unknown (the connection table could not be read)",
                        "Desktop session": "present" if desktop_session_ok() else "MISSING (AnyDesk starts from it)",
                        "GPU slices": f"{gpu_slice_count()} of 2",
                        "Internet": "up" if net else "DOWN",
                        "Boot guard log": _read(BOOT_GUARD_LOG, 4) or "boot guard not installed"},
                       warning=True,
                       remediation="The boot guard restarts the desktop after 10 minutes offline. If it is not installed: sudo systemctl restart gdm3")

    # ── 3. heat and supply ───────────────────────────────────────────

    def check_heat_and_supply(self) -> None:
        now = time.monotonic()
        s = bb.read_sample()
        hot = s.get("hot")
        volts = s.get("pwr", {}).get("in_v")

        if hot is not None and hot >= HOT_WARN_C:
            self._hot_since = self._hot_since or now
            if now - self._hot_since >= HOT_HOLD_SEC and now - self._last_warn.get("hot", -1e9) >= WARN_REPEAT_SEC:
                self._last_warn["hot"] = now
                self._mail("HEAT", f"Thor is running hot: {hot:.0f}°C",
                           f"The hottest sensor has been at or above {HOT_WARN_C:.0f}°C for a minute. The board switches itself off at 114°C.",
                           {"Temperatures (°C)": ", ".join(f"{k} {v:.0f}" for k, v in s.get("temp", {}).items()),
                            "Fan": f"{s.get('fan_rpm', '?')} rpm, drive {round(s.get('fan_pwm', 0) * 100 / 255)}%",
                            "Power": f"{s.get('pwr', {}).get('in_w', '?')} W", "Load": s.get("load1", "?")},
                           warning=True, remediation="Check the fan, the air intake and where the box sits (closed cabinet, sun, dust).")
        else:
            self._hot_since = None

        if volts is None:
            return
        if len(self._usual_supply) < 30:                # learn the usual voltage over the first minutes
            self._usual_supply.append(volts)
            return
        usual = sorted(self._usual_supply)[len(self._usual_supply) // 2]
        if volts < usual * (1 - SUPPLY_DROP_FRACTION):
            self._sag_since = self._sag_since or now
            if now - self._sag_since >= SUPPLY_HOLD_SEC and now - self._last_warn.get("sag", -1e9) >= WARN_REPEAT_SEC:
                self._last_warn["sag"] = now
                self._mail("SUPPLY", f"Thor supply voltage is low: {volts:.1f} V (usually {usual:.1f} V)",
                           "The input voltage from the power adapter has dropped. A sagging supply can switch the board off.",
                           {"Supply now": f"{volts:.1f} V, {s.get('pwr', {}).get('in_a', '?')} A, {s.get('pwr', {}).get('in_w', '?')} W",
                            "Usual supply": f"{usual:.1f} V"},
                           warning=True, remediation="Check the power adapter, its cable and the socket or extension board it is plugged into.")
        else:
            self._sag_since = None

    # ── 4. routine checks ────────────────────────────────────────────

    def check_routine_checks(self) -> None:
        """Every camera that sends video must be checked at least once per check interval."""
        now = time.monotonic()
        if not self.app_state or now - self._started < 300 or now - self._last_warn.get("checks_poll", 0) < CHECKS_POLL_SEC:
            return
        self._last_warn["checks_poll"] = now
        st = self.app_state()
        overdue = set(st.get("overdue") or [])
        interval = st.get("check_interval_s") or 0
        facts = {"Cameras sending video": f"{st.get('cams_live')} of {st.get('cams')}",
                 "Newest check of any camera": f"{st.get('last_check_age_s')} s ago",
                 "Check interval": f"{interval:.0f} s",
                 "Queue": f"{st.get('queue')} waiting, {st.get('in_flight')} in progress, {st.get('workers')} workers",
                 "Model containers": f"{st.get('shards_ok')} of {st.get('shards')} healthy",
                 "Checks done since the start": st.get("checked_total")}

        # Everything stopped: nothing that sends video has been checked.
        if st.get("checks_stalled"):
            self._stalled_polls += 1
            self._stalled_since = self._stalled_since or now
            if self._stalled_polls >= CHECKS_CONFIRM_POLLS and not self._stalled_mailed:
                self._stalled_mailed = True
                if self.log_error:
                    self.log_error(
                        message=f"Routine checks have stopped: {st.get('cams_live')} cameras are sending video and none has been "
                                f"checked for {st.get('last_check_age_s')} s (interval {interval:.0f} s)",
                        component="Scheduler", severity="ERROR", error_type="ChecksStalled",
                        effect="No camera is being analysed; nothing on site is being watched until checks resume")
                self._mail("CHECKS_STOPPED", "RapidAlert has stopped checking the cameras",
                           "Cameras are sending video, but no camera has been checked for three check intervals. "
                           "Triggers and routine checks both count, so nothing is being analysed.",
                           facts, warning=True,
                           remediation="Look at the model containers and the error list on the dashboard. "
                                       "Restarting RapidAlert (sudo systemctl restart rapidalert) clears a stuck queue.")
        else:
            if self._stalled_mailed and self._stalled_since is not None:
                mins = int((now - self._stalled_since) // 60)
                self._mail("CHECKS_RESUMED", "RapidAlert is checking the cameras again",
                           f"Checks are running again after about {mins} minutes.", facts, warning=False, remediation="Nothing to do.")
            self._stalled_polls, self._stalled_since, self._stalled_mailed = 0, None, False

        # One camera left behind while others are checked: error log only.
        for cam in list(self._overdue_polls):
            if cam not in overdue:
                self._overdue_polls.pop(cam, None)
                self._overdue_logged.discard(cam)
        if st.get("checks_stalled"):
            return                                   # already reported as a whole
        for cam in overdue:
            self._overdue_polls[cam] = self._overdue_polls.get(cam, 0) + 1
            if self._overdue_polls[cam] >= CHECKS_CONFIRM_POLLS and cam not in self._overdue_logged:
                self._overdue_logged.add(cam)
                if self.log_error:
                    self.log_error(
                        message=f"Camera is sending video but has not been checked for more than three check intervals "
                                f"(interval {interval:.0f} s; the camera waiting longest: {st.get('oldest_check_age_s')} s)",
                        component="Scheduler", camera=cam, severity="WARNING", error_type="CheckOverdue",
                        effect="This camera is not being analysed while others are; logged once until it is checked again")
