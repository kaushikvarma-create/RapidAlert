"""
WatchdogEmailer: Real-Time Severe Incident Alerting & Automated 24-Hour System Health Digest.
Sends immediate executive email alerts for severe system events, crashes, and camera blackouts.
Compiles and delivers comprehensive 24-hour diagnostic reports covering uptime, errors, and AI health.
"""
from __future__ import annotations

import os
import sys
import json
import time
import sqlite3
import smtplib
import asyncio
import threading
from email.message import EmailMessage
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List, Tuple

from backend.core import env as env_file
from backend.core.config import DATABASE_PATH, DEFAULT_DASHBOARD_PORT, SYSTEM_CONFIG_PATH
from backend.core.net import dashboard_url
from backend.core.settings import store as settings_store
from backend.core.error_tracker import error_tracker
from backend.outputs.mail.machine_log import MachineLog, as_html, as_text


class WatchdogEmailer:
    """
    Automated watchdog email dispatcher with rate-limiting, deduplication,
    and 24-hour system health diagnostic compilation.
    """
    REPEAT_QUIET_RESET_SEC = 3600.0     # a fault not seen for this long counts as new again
    REPEAT_MAX_WAIT_SEC = 6 * 3600.0    # longest wait between two mails about the same repeating fault
    # Mails about a start also show the last lines of the run before it.
    ABOUT_A_START = ("POWER_OUTAGE_RECOVERY", "UNEXPECTED_CRASH_RECOVERY", "THOR_SYSTEM_REBOOT", "SYSTEM_RESTART", "DIAG_BOOT_REPORT")

    def __init__(
        self,
        db_path: Path = DATABASE_PATH,
        config_path: Path = SYSTEM_CONFIG_PATH,
        camera_manager=None,
        frame_store=None,
        vlm_pool=None,
    ):
        self.db_path = db_path
        self.config_path = config_path
        self.camera_manager = camera_manager
        self.frame_store = frame_store
        self.vlm_pool = vlm_pool
        self._local = threading.local()
        self._lock = threading.Lock()
        
        self.state_file = self.db_path.parent / "system_state.json"
        # Deduplication state: {incident_key: last_sent_timestamp}
        self._sent_alerts: dict[str, float] = {}
        # Active incident states for resolution alerts: {incident_key: bool}
        self._active_incidents: dict[str, bool] = {}
        self._last_daily_digest_date: Optional[str] = None
        # Repeat bookkeeping per alert key, for the growing wait between mails of the same fault.
        self._repeat_state: dict[str, dict] = {}
        self._start_time = time.monotonic()
        self._boot_wall_time = time.time()
        self.prior_state_snapshot: dict = {}
        self.machine_log = MachineLog()

    @staticmethod
    def get_host_boot_time() -> float:
        """Retrieves exact Linux system/OS boot timestamp from /proc/uptime."""
        try:
            with open("/proc/uptime", "r") as f:
                uptime_seconds = float(f.readline().split()[0])
                return time.time() - uptime_seconds
        except Exception:
            return time.time()

    @staticmethod
    def get_boot_id() -> str:
        """The kernel's id for the current boot (new on every boot, independent of the clock)."""
        try:
            return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except Exception:
            return ""

    def check_and_alert_prior_crash(self) -> None:
        """
        Audits the previous system run state on startup.
        Dispatches executive notifications whenever:
          1. Physical Thor hardware rebooted / power outage occurred
          2. RapidAlert process crashed or was terminated unexpectedly
          3. RapidAlert or Thor underwent a planned/graceful restart

        The previous state is read here, at once (the heartbeat overwrites the file within
        seconds). The mail itself is composed in a background thread once the system clock has been
        set from a time server: the Thor has no battery-backed clock, so after a power loss it
        starts with the time of the last shutdown, and a mail composed then reported the outage as
        a 9-second downtime stamped with Saturday's date (2026-11-23).
        """
        prior_state = {}
        try:
            if self.state_file.exists():
                with open(self.state_file, "r") as f:
                    prior_state = json.load(f)
        except Exception as exc:
            print(f"[WatchdogEmailer] ⚠️ Could not read the previous run state: {exc}")
        self.prior_state_snapshot = dict(prior_state)     # for the boot report (diagnostics.py)
        try:
            now_ts = time.time()
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.state_file, "w") as f:
                json.dump({
                    "status": "RUNNING",
                    "pid": os.getpid(),
                    "boot_wall_time": self._boot_wall_time,
                    "boot_time_str": datetime.fromtimestamp(self._boot_wall_time).strftime("%d %b %Y %H:%M:%S IST"),
                    "last_heartbeat": now_ts,
                    "last_heartbeat_str": datetime.fromtimestamp(now_ts).strftime("%d %b %Y %H:%M:%S IST"),
                    "host_boot_ts": self.get_host_boot_time(),
                    "boot_id": self.get_boot_id(),
                }, f, indent=2)
        except Exception as exc:
            print(f"[WatchdogEmailer] ⚠️ Error recording the running state: {exc}")
        threading.Thread(target=self._startup_audit, args=(prior_state,), daemon=True,
                         name="watchdog-startup-audit").start()

    CLOCK_SYNC_MAX_WAIT_SEC = 600.0    # how long the startup mail waits for the clock to be set

    @staticmethod
    def _blackbox_details(host_rebooted: bool) -> dict:
        """
        The heat and power readings from just before the machine stopped (see blackbox.py), for
        the outage mail: they are what tells an overheat from a supply problem from neither.
        """
        if not host_rebooted:
            return {}
        kernel: list = []
        try:
            from backend.services.blackbox import blackbox
            text = blackbox.describe_previous_run_end()
            kernel = (blackbox.previous_run_end() or {}).get("kernel") or []
        except Exception as e:
            text = f"could not be read ({type(e).__name__})"
        out = {"Heat and power before the stop": text or "no readings on record (the recorder was not running yet)"}
        if kernel:
            out["Kernel messages in the final 5 minutes"] = " | ".join(k[:200] for k in kernel[-12:])
        return out

    def _startup_audit(self, prior_state: dict) -> None:
        clock_ok = self._clock_synced()
        if not clock_ok:
            print("[WatchdogEmailer] ⏳ System clock not yet set from a time server; holding the startup mail until it is")
            t_wait = time.monotonic()
            while not clock_ok and time.monotonic() - t_wait < self.CLOCK_SYNC_MAX_WAIT_SEC:
                time.sleep(5)
                clock_ok = self._clock_synced()
            print(f"[WatchdogEmailer] {'✅ Clock set' if clock_ok else '⚠️ Clock still not set'} after {time.monotonic() - t_wait:.0f}s; composing the startup mail")
        clock_note = "" if clock_ok else " NOTE: the system clock could not be set from a time server, so the times in this mail may be wrong."
        try:
            host_boot_ts = self.get_host_boot_time()
            now_ts = time.time()
            prior_hb = prior_state.get("last_heartbeat", prior_state.get("boot_wall_time", now_ts))
            prior_hb_str = prior_state.get("last_heartbeat_str", "Unknown")
            downtime_sec = max(0.0, now_ts - prior_hb)
            downtime_str = f"{int(downtime_sec // 3600)}h {int((downtime_sec % 3600) // 60)}m {int(downtime_sec % 60)}s" if downtime_sec > 60 else f"{int(downtime_sec)}s"

            # Check if host rebooted
            prior_host_boot = prior_state.get("host_boot_ts", 0)
            # The kernel's boot id changes on every boot and does not depend on the clock. Comparing
            # boot TIMES misfires after a power loss: the previous run recorded its boot time with
            # the stale clock, so a plain service restart later looked like a host reboot.
            prior_boot_id = prior_state.get("boot_id")
            if prior_boot_id:
                host_rebooted = prior_boot_id != self.get_boot_id()
            else:
                host_rebooted = (prior_host_boot > 0 and abs(host_boot_ts - prior_host_boot) > 15.0) or (host_boot_ts > (prior_hb - 10.0))

            if prior_state.get("status") == "RUNNING":
                # Abrupt termination without clean shutdown
                if host_rebooted:
                    event_type = "POWER_OUTAGE_RECOVERY"
                    title = "⚡ Power Outage Recovery: RapidAlert Re-established"
                    msg = (
                        f"RapidAlert detected an abrupt physical host power outage / system reboot. "
                        f"The host restarted at {datetime.fromtimestamp(host_boot_ts).strftime('%d %b %Y %H:%M:%S IST')}. "
                        f"Estimated offline downtime: {downtime_str}. The service has started again; separate mails report any part that does not come back.{clock_note}"
                    )
                    remed = "Check facility UPS battery backup and main power circuit. Ensure uninterrupted power supply."
                    severity = "CRITICAL"
                else:
                    event_type = "UNEXPECTED_CRASH_RECOVERY"
                    title = "⚠️ Crash Recovery: RapidAlert Restarted After Unexpected Termination"
                    msg = (
                        f"RapidAlert recovered after an unexpected process crash or sudden termination. "
                        f"Last recorded heartbeat: {prior_hb_str}. Offline duration: {downtime_str}. "
                        f"Camera feeds and inference pipelines have been re-initialized."
                    )
                    remed = "Review Linux dmesg, system logs, or GPU memory utilization for OOM / kernel signals."
                    severity = "CRITICAL"

                print(f"[WatchdogEmailer] 🚨 Detected prior ungraceful shutdown ({event_type}). Dispatching alert...")
                # Audit any rogue processes purged on boot
                sanitation_str = "Zero rogue processes detected (Clean Boot)"
                try:
                    conn = self._conn()
                    s_rows = conn.execute(
                        "SELECT pid, name, rss_mb, reason FROM watchdog_sanitation_log WHERE ts >= ? ORDER BY ts DESC LIMIT 5",
                        (now_ts - 600.0,)
                    ).fetchall()
                    if s_rows:
                        sanitation_str = f"{len(s_rows)} stale process(es) terminated: " + ", ".join(
                            f"{r['name']} (PID {r['pid']}: {r['reason']})" for r in s_rows[:3]
                        )
                except Exception:
                    pass

                self.send_critical_alert(
                    event_type=event_type,
                    title=title,
                    message=msg,
                    details={
                        "Incident Reason": "Hardware Power Loss / Host Reboot" if host_rebooted else "Process Crash / Abrupt Termination",
                        "Last Heartbeat": prior_hb_str,
                        "Estimated Downtime": downtime_str,
                        "Host Boot Time": datetime.fromtimestamp(host_boot_ts).strftime("%d %b %Y %H:%M:%S IST"),
                        "Current Recovery Time": datetime.fromtimestamp(now_ts).strftime("%d %b %Y %H:%M:%S IST"),
                        "Previous Process PID": prior_state.get("pid", "Unknown"),
                        "Current Process PID": os.getpid(),
                        "Watchdog Process Sanitation": sanitation_str,
                        **self._blackbox_details(host_rebooted),
                    },
                    severity=severity,
                    remediation=remed,
                    cooldown_sec=0.0,
                )
            elif prior_state:
                # Planned or graceful restart
                if host_rebooted:
                    event_type = "THOR_SYSTEM_REBOOT"
                    title = "⚡ NVIDIA Thor Host Rebooted & Online"
                    msg = (
                        f"NVIDIA Thor system was rebooted and is now fully online. "
                        f"RapidAlert surveillance pipelines, camera streams, and vLLM inference instances have initialized cleanly."
                    )
                    remed = "System reboot was clean and normal. All feeds active."
                else:
                    event_type = "SYSTEM_RESTART"
                    title = "🔄 RapidAlert Surveillance Engine Restarted & Online"
                    msg = (
                        f"RapidAlert surveillance service was restarted (PID {os.getpid()}). "
                        f"Previous shutdown was graceful ({prior_state.get('reason', 'Clean Shutdown')}). "
                        f"All feeds and AI models are running normally."
                    )
                    remed = "Service is healthy and active. No action needed."

                print(f"[WatchdogEmailer] 🔄 System restart detected ({event_type}). Dispatching restart notification...")
                # Audit any rogue processes purged on boot
                sanitation_str = "Zero rogue processes detected (Clean Boot)"
                try:
                    conn = self._conn()
                    s_rows = conn.execute(
                        "SELECT pid, name, rss_mb, reason FROM watchdog_sanitation_log WHERE ts >= ? ORDER BY ts DESC LIMIT 5",
                        (now_ts - 600.0,)
                    ).fetchall()
                    if s_rows:
                        sanitation_str = f"{len(s_rows)} stale process(es) terminated: " + ", ".join(
                            f"{r['name']} (PID {r['pid']}: {r['reason']})" for r in s_rows[:3]
                        )
                except Exception:
                    pass

                self.send_critical_alert(
                    event_type=event_type,
                    title=title,
                    message=msg,
                    details={
                        "Startup Event": "Host Reboot" if host_rebooted else "Service Restart",
                        "Host Boot Time": datetime.fromtimestamp(host_boot_ts).strftime("%d %b %Y %H:%M:%S IST"),
                        "Startup Timestamp": datetime.fromtimestamp(now_ts).strftime("%d %b %Y %H:%M:%S IST"),
                        "Process PID": os.getpid(),
                        "Status": "Healthy & Streaming",
                        "Watchdog Process Sanitation": sanitation_str,
                    },
                    severity="INFO",
                    remediation=remed,
                    cooldown_sec=0.0,
                )

        except Exception as exc:
            print(f"[WatchdogEmailer] ⚠️ Error auditing startup / crash state: {exc}")

    def heartbeat_tick(self) -> None:
        """Periodically records heartbeat timestamp to sentinel file."""
        try:
            now_ts = time.time()
            if self.state_file.exists():
                with open(self.state_file, "r") as f:
                    state = json.load(f)
            else:
                state = {"status": "RUNNING", "pid": os.getpid(), "boot_wall_time": self._boot_wall_time}

            state["last_heartbeat"] = now_ts
            state["last_heartbeat_str"] = datetime.fromtimestamp(now_ts).strftime("%d %b %Y %H:%M:%S IST")
            state["status"] = "RUNNING"
            
            with open(self.state_file, "w") as f:
                json.dump(state, f, indent=2)
        except Exception:
            pass

    def mark_clean_shutdown(self, reason: str = "Clean Shutdown") -> None:
        """Records graceful shutdown to sentinel file to prevent false positive crash alerts on next boot."""
        try:
            now_ts = time.time()
            state = {
                "status": "CLEAN_SHUTDOWN",
                "shutdown_at": now_ts,
                "shutdown_at_str": datetime.fromtimestamp(now_ts).strftime("%d %b %Y %H:%M:%S IST"),
                "reason": reason,
                "pid": os.getpid(),
            }
            with open(self.state_file, "w") as f:
                json.dump(state, f, indent=2)
            print(f"[WatchdogEmailer] 🛡️ Sentinel state recorded: CLEAN_SHUTDOWN ({reason})")
        except Exception as exc:
            print(f"[WatchdogEmailer] ⚠️ Error recording clean shutdown state: {exc}")

    def _conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn") or self._local.conn is None:
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS watchdog_sanitation_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    timestamp TEXT NOT NULL,
                    pid INTEGER,
                    name TEXT,
                    cmd TEXT,
                    rss_mb REAL,
                    cpu_pct REAL,
                    reason TEXT
                );
                """
            )
            self._local.conn = conn
        return self._local.conn

    def _get_sys_config(self) -> dict:
        # The file as written; a file that cannot be used gives its last good copy, else {} (as before).
        return settings_store.read_fresh(self.config_path)

    def _dashboard_url(self) -> str:
        """The dashboard's address on the site's network, as it is now: "localhost" would be the reader's own device."""
        return dashboard_url(self._get_sys_config().get("dashboard_port") or DEFAULT_DASHBOARD_PORT)

    def get_diagnostic_recipients(self) -> list[str]:
        """Who gets the machine's status and diagnostic mails (boot report, AnyDesk, heat and power)."""
        return list(self._get_sys_config().get("diagnostic_email_recipients", ["pandalavacarji@gmail.com"]))

    def _get_recipients(self) -> list[str]:
        cfg = self._get_sys_config()
        return cfg.get(
            "watchdog_email_recipients",
            cfg.get("report_email_recipients", ["pandalavacarji@gmail.com", "reportsclove@gmail.com"])
        )

    def _recent_logs(self, event_type: str = "") -> Tuple[str, str]:
        """The recent logs, crashes and programs for a mail: the part shown in it, and the attached text."""
        try:
            sections = self.machine_log.collect(self.prior_state_snapshot if event_type in self.ABOUT_A_START else None)
            return as_html(sections), as_text(sections)
        except Exception as exc:                       # the mail itself matters more
            print(f"[WatchdogEmailer] ⚠️ The recent logs could not be added to the mail: {type(exc).__name__}: {exc}")
            return "", ""

    @staticmethod
    def _attach_logs(msg: EmailMessage, text: str) -> None:
        if text:
            msg.add_attachment(text.encode("utf-8"), maintype="text", subtype="plain",
                               filename=f"rapidalert-logs-{datetime.now().strftime('%Y%m%d-%H%M')}.txt")

    # Seconds to wait before each further attempt when a mail cannot be sent (about 33 minutes in
    # all). On 2026-11-23 the power-outage mail was tried once, 50 s after power-up, before the
    # network switch had finished starting, and was never tried again - so nobody was told.
    _SEND_RETRY_DELAYS = (20, 60, 120, 300, 600, 900)

    def _smtp_send(self, msg: EmailMessage, sender_email: str, sender_password: str,
                   ok_msg: str, fail_msg: str, timeout: int = 25) -> bool:
        """Send one mail, retrying while the network or the mail server is unreachable.
        Runs in the caller's background thread, so the waits block nothing else."""
        delays = self._SEND_RETRY_DELAYS
        for attempt in range(len(delays) + 1):
            try:
                with smtplib.SMTP("smtp.gmail.com", 587, timeout=timeout) as smtp:
                    smtp.ehlo()
                    smtp.starttls()
                    smtp.ehlo()
                    smtp.login(sender_email, sender_password)
                    smtp.send_message(msg)
                print(f"[WatchdogEmailer] {ok_msg}" + (f" (after {attempt} retr{'y' if attempt == 1 else 'ies'})" if attempt else ""))
                return True
            except Exception as exc:
                if attempt >= len(delays):
                    print(f"[WatchdogEmailer] ❌ {fail_msg}: {exc} (gave up after {attempt + 1} attempts)")
                    return False
                print(f"[WatchdogEmailer] ❌ {fail_msg}: {exc} (attempt {attempt + 1}; retrying in {delays[attempt]}s)")
                time.sleep(delays[attempt])
        return False

    @staticmethod
    def _clock_synced() -> bool:
        """True when the system clock has been set from a time server (or this cannot be checked)."""
        try:
            import subprocess
            out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                 capture_output=True, text=True, timeout=4).stdout.strip().lower()
            return out != "no"
        except Exception:
            return True

    # ════════════════════════════════════════════════════════════
    #  1. Real-Time Severe Incident Alerting
    # ════════════════════════════════════════════════════════════

    @staticmethod
    def _event_key(event_type: str, title: str) -> str:
        """
        Dedup / resolution key for an incident.

        Stateful incidents (camera blackout, storage, container crash, maintenance) are keyed by
        event type alone: their titles carry live counts ("3/18 Streams Frozen") and differ
        between the alert and its resolution, so a title-based key never matched on resolve and
        no [RESOLVED] email was ever sent. One-shot fault reports keep the title so that two
        different faults inside the cooldown window are not collapsed into one email.
        """
        if event_type in ("FATAL_EXCEPTION", "CRITICAL_FAULT"):
            return f"{event_type}_{title}"
        return event_type

    def send_critical_alert(
        self,
        event_type: str,
        title: str,
        message: str,
        details: Optional[dict] = None,
        severity: str = "CRITICAL",
        stack_trace: Optional[str] = None,
        remediation: Optional[str] = None,
        cooldown_sec: float = 600.0,  # 10 minute deduplication per event key
        recipients: Optional[list] = None,   # None = the usual fault-mail recipients
    ) -> bool:
        """
        Dispatches an immediate high-priority alert email for severe system events.
        Applies cooldown throttling to avoid email floods during persistent failures.
        """
        now = time.monotonic()
        event_key = self._event_key(event_type, title)

        with self._lock:
            # A fault that keeps repeating is mailed less and less often: the wait doubles each time
            # (10 min, 20, 40 ... up to 6 h) and starts over after an hour without it. A fixed
            # 10-minute cooldown meant one mail every 10 minutes for as long as a fault lasted.
            rep = self._repeat_state.setdefault(event_key, {"mails": 0, "last_seen": now, "suppressed": 0})
            if now - rep["last_seen"] > self.REPEAT_QUIET_RESET_SEC:
                rep["mails"] = 0
                rep["suppressed"] = 0
            rep["last_seen"] = now
            escalating = event_type in ("FATAL_EXCEPTION", "CRITICAL_FAULT")
            wait_sec = min(cooldown_sec * (2 ** max(0, rep["mails"] - 1)), self.REPEAT_MAX_WAIT_SEC) if escalating else cooldown_sec

            # None (not 0.0) for "never sent": time.monotonic() counts from boot, so comparing
            # against 0.0 suppressed every first alert for `cooldown_sec` after a host reboot.
            last_sent = self._sent_alerts.get(event_key)
            if last_sent is not None and now - last_sent < wait_sec:
                rep["suppressed"] += 1
                print(f"[WatchdogEmailer] ⏳ Suppressed duplicate alert '{event_key}' (cooldown: {int(wait_sec - (now - last_sent))}s remaining)")
                return False
            self._sent_alerts[event_key] = now
            self._active_incidents[event_key] = True
            if escalating and rep["suppressed"]:
                details = dict(details or {})
                details["Repeats since the last mail"] = f"{rep['suppressed']} more occurrence(s) of this fault were not mailed"
            rep["mails"] += 1
            rep["suppressed"] = 0

        # Dispatch in background thread
        threading.Thread(
            target=self._send_critical_alert_sync,
            args=(event_type, title, message, details, severity, stack_trace, remediation, recipients),
            daemon=True,
            name=f"watchdog-alert-{event_type}"
        ).start()
        return True

    def send_resolution_alert(
        self,
        event_type: str,
        title: str,
        message: str,
        details: Optional[dict] = None,
        force: bool = False,
    ) -> bool:
        """Sends a green [RESOLVED] email when a critical incident condition clears.
        `force` sends it even if this process did not send the alert itself (the caller keeps its
        own record of the open incident, which survives a backend restart; this one does not)."""
        event_key = self._event_key(event_type, title)
        with self._lock:
            if not force and not self._active_incidents.get(event_key, False):
                return False  # Was not actively alerted
            self._active_incidents[event_key] = False
            self._sent_alerts.pop(event_key, None)

        threading.Thread(
            target=self._send_resolution_alert_sync,
            args=(event_type, title, message, details),
            daemon=True,
            name=f"watchdog-resolve-{event_type}"
        ).start()
        return True

    def send_container_crash_alert(
        self,
        container_name: str,
        port: int,
        crash_reason: str,
        action_taken: str,
        details: Optional[dict] = None,
        container_logs: Optional[str] = None,
        solving_tools: Optional[dict] = None,
        cooldown_sec: float = 300.0,
        stage: str = "down",
        diagnosis: Optional[dict] = None,
    ) -> bool:
        """
        Mail about a model container that is down. The watchdog decides WHEN (once when it goes
        down, once if it cannot be recovered automatically, a reminder every few hours while it
        stays down); this builds and sends the mail for that `stage`:
          "down"        - the container stopped; a restart was started (not yet a recovery)
          "unrecovered" - several restarts did not bring it back; someone has to act
          "reminder"    - still down
        `diagnosis` is ContainerManager.diagnose_crash(): the cause read from the container's log.
        """
        now = time.monotonic()
        event_key = f"CONTAINER_CRASH_{container_name}" if stage == "down" else f"CONTAINER_CRASH_{container_name}_{stage}"

        with self._lock:
            last_sent = self._sent_alerts.get(event_key)
            if last_sent is not None and now - last_sent < cooldown_sec:
                print(f"[WatchdogEmailer] ⏳ Suppressed duplicate container alert '{event_key}' (cooldown: {int(cooldown_sec - (now - last_sent))}s remaining)")
                return False
            self._sent_alerts[event_key] = now
            self._active_incidents[event_key] = True

        threading.Thread(
            target=self._send_container_crash_alert_sync,
            args=(container_name, port, crash_reason, action_taken, details, container_logs, solving_tools, stage, diagnosis),
            daemon=True,
            name=f"watchdog-container-crash-{container_name}"
        ).start()
        return True

    def _send_container_crash_alert_sync(
        self,
        container_name: str,
        port: int,
        crash_reason: str,
        action_taken: str,
        details: Optional[dict],
        container_logs: Optional[str],
        solving_tools: Optional[dict],
        stage: str = "down",
        diagnosis: Optional[dict] = None,
    ) -> None:
        import html as _html
        diagnosis = diagnosis if isinstance(diagnosis, dict) else {}
        cause = str(diagnosis.get("cause") or "Not identified from the container log.")
        advice = str(diagnosis.get("advice") or "")
        evidence = str(diagnosis.get("evidence") or "")
        kernel_faults = str(diagnosis.get("kernel_gpu_faults") or "")
        stage_text = {
            "down": ("🚨 MODEL CONTAINER DOWN", f"Model container down: {container_name}",
                     "is DOWN",
                     "This mail is sent once for this incident. You will get one more mail when the container is "
                     "serving again, or if it cannot be brought back automatically."),
            "unrecovered": ("⛔ NOT RECOVERED — ACTION NEEDED", f"Model container NOT recovered: {container_name}",
                            "could NOT be recovered automatically — action needed",
                            "Automatic restarts have not brought it back. It will be retried slowly (about every "
                            "30 minutes) and you will get a mail when it is serving again, plus a reminder every "
                            "few hours while it stays down."),
            "reminder": ("⏰ STILL DOWN", f"Model container still down: {container_name}",
                         "is STILL down",
                         "Reminder: this container has not served since the incident began. You will get a mail "
                         "when it is serving again."),
        }.get(stage)
        if stage_text is None:
            stage_text = ("🚨 MODEL CONTAINER DOWN", f"Model container down: {container_name}", "is DOWN", "")
        badge_text, heading_text, subject_tail, footer_note = stage_text

        recipients = self._get_recipients()
        if not recipients:
            return

        cfg = self._get_sys_config()
        sender_email = cfg.get("report_sender_email", "reportsclove@gmail.com")
        sender_password = env_file.get("MAIL_SENDER_PASSWORD")
        if not sender_password:
            print("[WatchdogEmailer] ❌ Mail not sent: MAIL_SENDER_PASSWORD is not set in .env")
            return

        ts_str = datetime.now().strftime("%d %b %Y %H:%M:%S IST")
        uptime_sec = round(time.monotonic() - self._start_time, 1)
        uptime_str = f"{int(uptime_sec // 3600)}h {int((uptime_sec % 3600) // 60)}m {int(uptime_sec % 60)}s"

        table_rows = [
            f"<tr><td style='padding: 6px 10px; font-weight: 700; color: #475569; width: 35%; border-bottom: 1px solid #e2e8f0;'>Container</td><td style='padding: 6px 10px; color: #0f172a; font-family: monospace; font-weight: 700; border-bottom: 1px solid #e2e8f0;'>{container_name}</td></tr>",
            f"<tr><td style='padding: 6px 10px; font-weight: 700; color: #475569; border-bottom: 1px solid #e2e8f0;'>Service Port</td><td style='padding: 6px 10px; color: #0f172a; font-family: monospace; border-bottom: 1px solid #e2e8f0;'>http://localhost:{port}</td></tr>",
            f"<tr><td style='padding: 6px 10px; font-weight: 700; color: #475569; border-bottom: 1px solid #e2e8f0;'>What happened</td><td style='padding: 6px 10px; color: #b91c1c; font-weight: 700; font-family: monospace; border-bottom: 1px solid #e2e8f0;'>{_html.escape(str(crash_reason))}</td></tr>",
            f"<tr><td style='padding: 6px 10px; font-weight: 700; color: #475569; border-bottom: 1px solid #e2e8f0;'>Diagnosed cause</td><td style='padding: 6px 10px; color: #b91c1c; font-weight: 700; border-bottom: 1px solid #e2e8f0;'>{_html.escape(cause)}</td></tr>",
        ]
        if evidence:
            table_rows.append(f"<tr><td style='padding: 6px 10px; font-weight: 700; color: #475569; border-bottom: 1px solid #e2e8f0;'>Evidence (container log)</td><td style='padding: 6px 10px; color: #0f172a; font-family: monospace; font-size: 10.5px; border-bottom: 1px solid #e2e8f0;'>{_html.escape(evidence)}</td></tr>")
        if kernel_faults:
            table_rows.append(f"<tr><td style='padding: 6px 10px; font-weight: 700; color: #475569; border-bottom: 1px solid #e2e8f0;'>Evidence (kernel)</td><td style='padding: 6px 10px; color: #0f172a; font-family: monospace; font-size: 10.5px; border-bottom: 1px solid #e2e8f0;'>{_html.escape(kernel_faults)}</td></tr>")
        if advice:
            table_rows.append(f"<tr><td style='padding: 6px 10px; font-weight: 700; color: #475569; border-bottom: 1px solid #e2e8f0;'>What to do</td><td style='padding: 6px 10px; color: #9a3412; font-weight: 700; border-bottom: 1px solid #e2e8f0;'>{_html.escape(advice)}</td></tr>")
        table_rows += [
            f"<tr><td style='padding: 6px 10px; font-weight: 700; color: #475569; border-bottom: 1px solid #e2e8f0;'>Action taken</td><td style='padding: 6px 10px; color: #0f172a; font-weight: 700; border-bottom: 1px solid #e2e8f0;'>{_html.escape(str(action_taken))}</td></tr>",
            f"<tr><td style='padding: 6px 10px; font-weight: 700; color: #475569; border-bottom: 1px solid #e2e8f0;'>System Uptime</td><td style='padding: 6px 10px; color: #0f172a; font-family: monospace; border-bottom: 1px solid #e2e8f0;'>{uptime_str}</td></tr>",
        ]
        if details:
            for k, v in details.items():
                table_rows.append(
                    f"<tr><td style='padding: 6px 10px; font-weight: 700; color: #475569; border-bottom: 1px solid #e2e8f0;'>{k}</td>"
                    f"<td style='padding: 6px 10px; color: #0f172a; font-family: monospace; border-bottom: 1px solid #e2e8f0;'>{v}</td></tr>"
                )
        details_html = "".join(table_rows)

        # Solving tools card
        tools_html = ""
        if solving_tools:
            tools_items = "".join(
                f"<div style='margin-bottom: 8px;'>"
                f"<div style='font-size: 11px; font-weight: 700; color: #9a3412;'>🔧 {tool_name}</div>"
                f"<div style='background: #1e293b; color: #38bdf8; font-family: monospace; font-size: 10.5px; padding: 6px 10px; border-radius: 4px; margin-top: 2px; user-select: all;'>{cmd}</div>"
                f"</div>"
                for tool_name, cmd in solving_tools.items()
            )
            tools_html = f"""
            <div style='margin-top: 16px; background: #fff7ed; border-left: 4px solid #ea580c; border: 1px solid #fed7aa; border-left-width: 4px; padding: 12px 14px; border-radius: 6px;'>
                <div style='font-size: 12px; font-weight: 800; color: #9a3412; text-transform: uppercase; margin-bottom: 8px;'>
                    🛠️ Diagnostic & Solving Tools for Operators
                </div>
                {tools_items}
            </div>
            """

        # Container logs card
        logs_html = ""
        if container_logs:
            trimmed_logs = container_logs[-2500:]  # Last 2500 chars
            logs_html = f"""
            <div style='margin-top: 16px;'>
                <div style='display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;'>
                    <span style='font-size: 11px; font-weight: 800; color: #b91c1c; text-transform: uppercase;'>
                        📋 Last lines of the container log (docker logs --tail 40 {container_name})
                    </span>
                </div>
                <pre style='background: #09090b; color: #f87171; padding: 12px; border-radius: 6px; font-size: 10px; line-height: 1.4; overflow-x: auto; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; border: 1px solid #27272a; max-height: 320px;'>{_html.escape(trimmed_logs)}</pre>
            </div>
            """

        logs_part, logs_text = self._recent_logs()
        html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset='utf-8'></head>
<body style='margin: 0; padding: 20px 0; background-color: #0f172a; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;'>
    <div style='max-width: 640px; margin: 0 auto; background-color: #ffffff; border-radius: 10px; overflow: hidden; border: 1px solid #dc2626;'>
        <!-- Header -->
        <div style='background: linear-gradient(135deg, #7f1d1d 0%, #991b1b 50%, #450a0a 100%); padding: 22px 24px; color: #ffffff;'>
            <div style='display: flex; justify-content: space-between; align-items: center;'>
                <span style='font-size: 10px; font-weight: 800; background: #fee2e2; color: #991b1b; padding: 3px 8px; border-radius: 4px; letter-spacing: 0.5px;'>{badge_text}</span>
                <span style='font-size: 11px; color: #fca5a5;'>{ts_str}</span>
            </div>
            <h1 style='margin: 10px 0 4px 0; font-size: 19px; font-weight: 800; color: #ffffff;'>{heading_text}</h1>
            <div style='font-size: 12px; color: #fecaca;'>Target Port: <strong>{port}</strong> • Platform: NVIDIA Thor MIG Cluster</div>
        </div>

        <!-- Body -->
        <div style='padding: 22px 24px;'>
            <div style='font-size: 13px; color: #1e293b; line-height: 1.5; margin-bottom: 16px;'>
                Model container <strong>{container_name}</strong> {_html.escape(subject_tail)}.
                <strong>Cause:</strong> {_html.escape(cause)}<br><br>
                {_html.escape(footer_note)}
            </div>

            <!-- Details Table -->
            <table width='100%' cellspacing='0' cellpadding='0' style='background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; font-size: 11.5px; border-collapse: collapse;'>
                {details_html}
            </table>

            {tools_html}
            {logs_html}

            {logs_part}

            <div style='margin-top: 20px; text-align: center;'>
                <a href='{self._dashboard_url()}' style='background: #0f172a; color: #ffffff; text-decoration: none; padding: 10px 20px; border-radius: 6px; font-size: 12px; font-weight: 700; display: inline-block;'>
                    🖥️ Open The Sentry Dashboard
                </a>
            </div>
        </div>

        <!-- Footer -->
        <div style='background: #f8fafc; padding: 12px 24px; border-top: 1px solid #e2e8f0; font-size: 10px; color: #94a3b8; text-align: center;'>
            Automated Watchdog Alert & Container Self-Healing Engine • Clove Technologies
        </div>
    </div>
</body>
</html>"""

        msg = EmailMessage()
        msg["Subject"] = f"{badge_text.split(' ')[0]} [THE SENTRY] Container {container_name} {subject_tail} — {ts_str}"
        msg["From"] = sender_email
        msg["To"] = ", ".join(recipients)
        msg.set_content(
            f"The Sentry: container {container_name} {subject_tail}\n"
            f"Time: {ts_str}\n"
            f"What happened: {crash_reason}\n"
            f"Diagnosed cause: {cause}\n"
            + (f"Evidence: {evidence}\n" if evidence else "")
            + (f"What to do: {advice}\n" if advice else "")
            + f"Action taken: {action_taken}\n"
            f"{footer_note}\n"
            f"Port: {port}\n"
            f"Uptime: {uptime_str}\n\n"
            f"Review dashboard at {self._dashboard_url()}"
        )
        msg.add_alternative(html_body, subtype="html")
        self._attach_logs(msg, logs_text)

        self._smtp_send(msg, sender_email, sender_password,
                        ok_msg=f"📨 Container crash alert email dispatched successfully to: {recipients}", fail_msg="Failed to dispatch container crash email", timeout=25)

    def _send_critical_alert_sync(
        self,
        event_type: str,
        title: str,
        message: str,
        details: Optional[dict],
        severity: str,
        stack_trace: Optional[str],
        remediation: Optional[str],
        recipients: Optional[list] = None,
    ) -> None:
        recipients = recipients or self._get_recipients()
        if not recipients:
            return

        cfg = self._get_sys_config()
        sender_email = cfg.get("report_sender_email", "reportsclove@gmail.com")
        sender_password = env_file.get("MAIL_SENDER_PASSWORD")
        if not sender_password:
            print("[WatchdogEmailer] ❌ Mail not sent: MAIL_SENDER_PASSWORD is not set in .env")
            return

        ts_str = datetime.now().strftime("%d %b %Y %H:%M:%S IST")
        uptime_sec = round(time.monotonic() - self._start_time, 1)
        uptime_str = f"{int(uptime_sec // 3600)}h {int((uptime_sec % 3600) // 60)}m {int(uptime_sec % 60)}s"

        details_rows = ""
        if details:
            details_rows = "".join(
                f"<tr><td style='padding: 6px 10px; font-weight: 700; color: #475569; width: 35%; border-bottom: 1px solid #e2e8f0;'>{k}</td>"
                f"<td style='padding: 6px 10px; color: #0f172a; font-family: monospace; border-bottom: 1px solid #e2e8f0;'>{v}</td></tr>"
                for k, v in details.items()
            )

        stack_html = ""
        if stack_trace:
            stack_html = f"""
            <div style='margin-top: 14px;'>
                <div style='font-size: 11px; font-weight: 700; color: #b91c1c; text-transform: uppercase; margin-bottom: 4px;'>Technical Diagnostics & Stack Trace</div>
                <pre style='background: #1e1e1e; color: #f87171; padding: 12px; border-radius: 6px; font-size: 10px; overflow-x: auto; font-family: monospace;'>{stack_trace[:1500]}</pre>
            </div>
            """

        is_restart = severity.upper() in ("INFO", "RESTART", "STARTUP")
        
        if is_restart:
            border_color = "#0284c7"
            hdr_bg = "linear-gradient(135deg, #0f172a 0%, #1e3a8a 50%, #0369a1 100%)"
            badge_html = "<span style='font-size: 10px; font-weight: 800; background: #e0f2fe; color: #0369a1; padding: 3px 8px; border-radius: 4px; letter-spacing: 0.5px;'>🔄 SYSTEM ONLINE / RESTARTED</span>"
            action_box_style = "background: #f0fdf4; border-left: 4px solid #16a34a; padding: 10px 14px; border-radius: 0 6px 6px 0;"
            action_box_title = "<strong style='color: #15803d;'>✅ Status & Operation:</strong>"
            action_box_text_style = "color: #166534; font-size: 11.5px; margin-top: 3px;"
            subject_prefix = "⚡ [THE SENTRY]" if "THOR" in event_type or "POWER" in event_type else "🔄 [THE SENTRY]"
        else:
            border_color = "#dc2626"
            hdr_bg = "linear-gradient(135deg, #7f1d1d 0%, #991b1b 100%)"
            badge_html = f"<span style='font-size: 10px; font-weight: 800; background: #fee2e2; color: #991b1b; padding: 3px 8px; border-radius: 4px; letter-spacing: 0.5px;'>🚨 {severity.upper()} INCIDENT</span>"
            action_box_style = "background: #fff7ed; border-left: 4px solid #ea580c; padding: 10px 14px; border-radius: 0 6px 6px 0;"
            action_box_title = "<strong style='color: #9a3412;'>🛠️ Recommended Action:</strong>"
            action_box_text_style = "color: #c2410c; font-size: 11.5px; margin-top: 3px;"
            subject_prefix = "🚨 [THE SENTRY CRITICAL]"

        action_html = f"""
        <div style='margin-top: 14px; {action_box_style}'>
            {action_box_title}
            <div style='{action_box_text_style}'>{remediation or 'Review system status or inspect the dashboard at ' + self._dashboard_url() + '.'}</div>
        </div>
        """

        logs_part, logs_text = self._recent_logs(event_type)
        html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset='utf-8'></head>
<body style='margin: 0; padding: 20px 0; background-color: #0f172a; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;'>
    <div style='max-width: 640px; margin: 0 auto; background-color: #ffffff; border-radius: 10px; overflow: hidden; border: 1px solid {border_color};'>
        <!-- Header -->
        <div style='background: {hdr_bg}; padding: 22px 24px; color: #ffffff;'>
            <div style='display: flex; justify-content: space-between; align-items: center;'>
                {badge_html}
                <span style='font-size: 11px; color: #bae6fd if is_restart else #fca5a5;'>{ts_str}</span>
            </div>
            <h1 style='margin: 10px 0 4px 0; font-size: 19px; font-weight: 800; color: #ffffff;'>{title}</h1>
            <div style='font-size: 12px; color: #e2e8f0;'>Event Type: <strong>{event_type}</strong> • Platform: NVIDIA Thor</div>
        </div>

        <!-- Body -->
        <div style='padding: 22px 24px;'>
            <div style='font-size: 13px; color: #1e293b; line-height: 1.5; margin-bottom: 16px;'>
                {message}
            </div>

            <!-- Context Details Table -->
            <table width='100%' cellspacing='0' cellpadding='0' style='background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; font-size: 11.5px; border-collapse: collapse;'>
                <tr><td style='padding: 6px 10px; font-weight: 700; color: #475569; width: 35%; border-bottom: 1px solid #e2e8f0;'>System Uptime</td><td style='padding: 6px 10px; color: #0f172a; font-family: monospace; border-bottom: 1px solid #e2e8f0;'>{uptime_str}</td></tr>
                {details_rows}
            </table>

            {action_html}
            {stack_html}

            {logs_part}

            <div style='margin-top: 20px; text-align: center;'>
                <a href='{self._dashboard_url()}' style='background: #0f172a; color: #ffffff; text-decoration: none; padding: 10px 20px; border-radius: 6px; font-size: 12px; font-weight: 700; display: inline-block;'>
                    🖥️ Open The Sentry Dashboard
                </a>
            </div>
        </div>

        <!-- Footer -->
        <div style='background: #f8fafc; padding: 12px 24px; border-top: 1px solid #e2e8f0; font-size: 10px; color: #94a3b8; text-align: center;'>
            Automated Alert from The Sentry Continuous Health Watchdog • Clove Technologies
        </div>
    </div>
</body>
</html>"""

        msg = EmailMessage()
        if event_type.startswith("DIAG_"):               # machine status mails (diagnostics.py)
            subject_prefix = "🩺 [THOR STATUS]" if is_restart else "🚨 [THOR STATUS]"
        msg["Subject"] = f"{subject_prefix} {title} — {ts_str}"
        msg["From"] = sender_email
        msg["To"] = ", ".join(recipients)
        msg.set_content(f"The Sentry System Event: {title}\nTime: {ts_str}\n\n{message}\n\nUptime: {uptime_str}")
        msg.add_alternative(html_body, subtype="html")
        self._attach_logs(msg, logs_text)

        self._smtp_send(msg, sender_email, sender_password,
                        ok_msg=f"📨 System event email dispatched successfully to: {recipients}", fail_msg="Failed to dispatch email", timeout=25)

    def _send_resolution_alert_sync(
        self,
        event_type: str,
        title: str,
        message: str,
        details: Optional[dict],
    ) -> None:
        recipients = self._get_recipients()
        if not recipients:
            return
        cfg = self._get_sys_config()
        sender_email = cfg.get("report_sender_email", "reportsclove@gmail.com")
        sender_password = env_file.get("MAIL_SENDER_PASSWORD")
        if not sender_password:
            print("[WatchdogEmailer] ❌ Mail not sent: MAIL_SENDER_PASSWORD is not set in .env")
            return

        ts_str = datetime.now().strftime("%d %b %Y %H:%M:%S IST")
        logs_part, logs_text = self._recent_logs()
        html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset='utf-8'></head>
<body style='margin: 0; padding: 20px 0; background-color: #0f172a; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;'>
    <div style='max-width: 640px; margin: 0 auto; background-color: #ffffff; border-radius: 10px; overflow: hidden; border: 1px solid #10b981;'>
        <div style='background: linear-gradient(135deg, #064e3b 0%, #047857 100%); padding: 20px 24px; color: #ffffff;'>
            <span style='font-size: 10px; font-weight: 800; background: #d1fae5; color: #065f46; padding: 3px 8px; border-radius: 4px; letter-spacing: 0.5px;'>✅ RESOLVED</span>
            <h1 style='margin: 8px 0 4px 0; font-size: 18px; font-weight: 800; color: #ffffff;'>RESOLVED: {title}</h1>
            <div style='font-size: 11px; color: #a7f3d0;'>Timestamp: {ts_str}</div>
        </div>
        <div style='padding: 20px 24px; font-size: 13px; color: #334155; line-height: 1.5;'>
            {message}
            {logs_part}
            <div style='margin-top: 16px; text-align: center;'>
                <a href='{self._dashboard_url()}' style='background: #047857; color: #ffffff; text-decoration: none; padding: 8px 18px; border-radius: 6px; font-size: 12px; font-weight: 700; display: inline-block;'>
                    🖥️ Check System Status
                </a>
            </div>
        </div>
    </div>
</body>
</html>"""
        msg = EmailMessage()
        msg["Subject"] = f"✅ [RESOLVED] RapidAlert: {title} — {ts_str}"
        msg["From"] = sender_email
        msg["To"] = ", ".join(recipients)
        msg.set_content(f"Resolved: {title}\nTime: {ts_str}\n\n{message}")
        msg.add_alternative(html_body, subtype="html")
        self._attach_logs(msg, logs_text)

        self._smtp_send(msg, sender_email, sender_password,
                        ok_msg=f"✅ Incident resolution email sent to: {recipients}", fail_msg="Resolution email dispatch failed", timeout=20)

    # ════════════════════════════════════════════════════════════
    #  2. Automated 24-Hour System Health & Diagnostics Digest
    # ════════════════════════════════════════════════════════════

    def compile_daily_health_summary(self) -> dict:
        """
        Gathers complete diagnostics from SQLite error_logs, analyses, and system services for the last 24h.
        """
        now_ts = time.time()
        past_24h_ts = now_ts - 86400.0
        conn = self._conn()

        # 1. Error counts in last 24h
        err_rows = conn.execute("""
            SELECT severity, component, message, timestamp
            FROM error_logs
            WHERE ts >= ?
            ORDER BY ts DESC
        """, (past_24h_ts,)).fetchall()

        total_errs = len(err_rows)
        crit_cnt = sum(1 for r in err_rows if (r["severity"] or "").upper() == "CRITICAL")
        err_cnt = sum(1 for r in err_rows if (r["severity"] or "").upper() == "ERROR")
        warn_cnt = sum(1 for r in err_rows if (r["severity"] or "").upper() == "WARNING")

        recent_err_samples = [
            f"[{r['timestamp']}] ({r['severity']}) [{r['component']}]: {r['message'][:120]}"
            for r in err_rows[:5]
        ]

        # 2. Analyses count in last 24h
        analysis_row = conn.execute("""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN severity = 'HIGH' THEN 1 ELSE 0 END) AS high_cnt,
                   SUM(CASE WHEN severity = 'MEDIUM' THEN 1 ELSE 0 END) AS med_cnt
            FROM analyses
            WHERE ts >= ?
        """, (past_24h_ts,)).fetchone()

        total_analyses_24h = analysis_row["total"] if analysis_row else 0
        high_incidents_24h = analysis_row["high_cnt"] if analysis_row and analysis_row["high_cnt"] else 0
        med_incidents_24h = analysis_row["med_cnt"] if analysis_row and analysis_row["med_cnt"] else 0

        # 3. Reports count in last 24h
        reports_row = conn.execute("""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN email_status = 'SENT' THEN 1 ELSE 0 END) AS sent_cnt
            FROM reports
            WHERE generated_at >= ?
        """, (past_24h_ts,)).fetchone()

        total_reports_24h = reports_row["total"] if reports_row else 0
        sent_reports_24h = reports_row["sent_cnt"] if reports_row and reports_row["sent_cnt"] else 0

        # 4. Camera & Hardware telemetry
        active_cams = self.camera_manager.get_active_cameras() if self.camera_manager else []
        modes = self.camera_manager.get_camera_modes() if self.camera_manager else {}
        nvdec_count = sum(1 for m in modes.values() if "NVDEC" in m)
        cpu_count = sum(1 for m in modes.values() if "CPU" in m)

        # 5. vLLM Shards
        shards = self.vlm_pool.get_stats() if self.vlm_pool else []
        healthy_shards = sum(1 for s in shards if s.get("healthy", False))

        uptime_sec = round(time.monotonic() - self._start_time, 1)
        uptime_str = f"{int(uptime_sec // 3600)}h {int((uptime_sec % 3600) // 60)}m"

        # 6. Process sanitation & background cleanup in last 24h
        sanitation_rows = []
        try:
            sanitation_rows = conn.execute("""
                SELECT pid, name, cmd, rss_mb, cpu_pct, reason, timestamp
                FROM watchdog_sanitation_log
                WHERE ts >= ?
                ORDER BY ts DESC
            """, (past_24h_ts,)).fetchall()
        except Exception:
            pass

        total_sanitized_24h = len(sanitation_rows)
        mem_reclaimed_24h = sum(r["rss_mb"] or 0.0 for r in sanitation_rows)
        sanitation_samples = [
            f"[{r['timestamp']}] PID {r['pid']} ({r['name']}): {r['reason']} ({r['rss_mb']:.1f} MB RAM)"
            for r in sanitation_rows[:6]
        ]

        # 7. Container crashes & self-healing restarts in last 24h
        container_recovery_rows = [
            r for r in sanitation_rows
            if "Container" in (r["reason"] or "") or "rapidalert_vllm" in (r["name"] or "")
        ]
        total_container_restarts_24h = len(container_recovery_rows)
        container_recovery_samples = [
            f"[{r['timestamp']}] {r['name']}: {r['reason']}"
            for r in container_recovery_rows[:5]
        ]

        return {
            "period": "Last 24 Hours",
            "date_str": datetime.now().strftime("%d %b %Y"),
            "time_str": datetime.now().strftime("%H:%M IST"),
            "uptime": uptime_str,
            "total_errors": total_errs,
            "critical_errors": crit_cnt,
            "standard_errors": err_cnt,
            "warnings": warn_cnt,
            "recent_errors": recent_err_samples,
            "total_analyses_24h": total_analyses_24h,
            "high_incidents_24h": high_incidents_24h,
            "med_incidents_24h": med_incidents_24h,
            "reports_generated_24h": total_reports_24h,
            "reports_sent_24h": sent_reports_24h,
            "active_cameras_count": len(active_cams),
            "nvdec_hardware_count": nvdec_count,
            "cpu_fallback_count": cpu_count,
            "vllm_shards_healthy": f"{healthy_shards}/{len(shards)}",
            "camera_modes": modes,
            "total_sanitized_24h": total_sanitized_24h,
            "mem_reclaimed_24h": round(mem_reclaimed_24h, 1),
            "sanitation_samples": sanitation_samples,
            "total_container_restarts_24h": total_container_restarts_24h,
            "container_recovery_samples": container_recovery_samples,
        }

    def send_daily_health_digest(self) -> bool:
        """Compiles and emails the 24-hour health and diagnostic digest."""
        summary = self.compile_daily_health_summary()
        threading.Thread(
            target=self._send_daily_digest_sync,
            args=(summary,),
            daemon=True,
            name="watchdog-daily-digest"
        ).start()
        return True

    def _send_daily_digest_sync(self, summary: dict) -> None:
        recipients = self._get_recipients()
        if not recipients:
            return

        cfg = self._get_sys_config()
        sender_email = cfg.get("report_sender_email", "reportsclove@gmail.com")
        sender_password = env_file.get("MAIL_SENDER_PASSWORD")
        if not sender_password:
            print("[WatchdogEmailer] ❌ Mail not sent: MAIL_SENDER_PASSWORD is not set in .env")
            return

        date_str = summary["date_str"]
        time_str = summary["time_str"]
        crit_cnt = summary["critical_errors"]
        err_cnt = summary["standard_errors"]
        total_errs = summary["total_errors"]

        health_badge = "<span style='background: #dcfce7; color: #16a34a; padding: 4px 10px; border-radius: 4px; font-weight: 700; font-size: 11px;'>🟢 ALL SYSTEMS HEALTHY</span>"
        if crit_cnt > 0:
            health_badge = f"<span style='background: #fee2e2; color: #dc2626; padding: 4px 10px; border-radius: 4px; font-weight: 700; font-size: 11px;'>🚨 {crit_cnt} CRITICAL ISSUE(S)</span>"
        elif err_cnt > 0:
            health_badge = f"<span style='background: #fef3c7; color: #d97706; padding: 4px 10px; border-radius: 4px; font-weight: 700; font-size: 11px;'>⚠️ {err_cnt} ERROR(S) LOGGED</span>"

        err_list_html = "".join(
            f"<li style='margin-bottom: 6px; font-family: monospace; font-size: 10.5px; color: #475569;'>{e}</li>"
            for e in summary["recent_errors"]
        ) or "<li style='color: #16a34a; font-weight: 600;'>✔ Zero unresolved system errors logged in the last 24 hours.</li>"

        sanitation_items_html = "".join(
            f"<li style='margin-bottom: 6px; font-family: monospace; font-size: 10.5px; color: #475569;'>{s}</li>"
            for s in summary.get("sanitation_samples", [])
        ) or "<li style='color: #16a34a; font-weight: 600;'>✔ Zero rogue or zombie processes detected; process table remained clean.</li>"

        container_items_html = "".join(
            f"<li style='margin-bottom: 6px; font-family: monospace; font-size: 10.5px; color: #475569;'>{s}</li>"
            for s in summary.get("container_recovery_samples", [])
        ) or "<li style='color: #16a34a; font-weight: 600;'>✔ Zero container crashes detected; all vLLM shards maintained continuous runtime.</li>"

        cam_modes_html = "".join(
            f"<span style='background: #f1f5f9; border: 1px solid #cbd5e1; padding: 3px 8px; border-radius: 4px; font-size: 10px; margin: 3px; display: inline-block;'><strong>{cam}:</strong> <span style='color: {'#16a34a' if 'NVDEC' in mode else '#d97706'}; font-weight: 700;'>{mode}</span></span>"
            for cam, mode in summary["camera_modes"].items()
        ) or "<span>All 7 cameras active</span>"

        logs_part, logs_text = self._recent_logs()
        html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset='utf-8'></head>
<body style='margin: 0; padding: 20px 0; background-color: #f1f5f9; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;'>
    <div style='max-width: 640px; margin: 0 auto; background-color: #ffffff; border-radius: 10px; overflow: hidden; border: 1px solid #cbd5e1;'>
        <!-- Header -->
        <div style='background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%); padding: 24px 24px; color: #ffffff;'>
            <div style='display: flex; justify-content: space-between; align-items: center;'>
                <span style='font-size: 10px; font-weight: 700; color: #38bdf8; text-transform: uppercase; letter-spacing: 1px;'>RAPIDALERT WATCHDOG • DAILY DIAGNOSTICS</span>
                <span style='font-size: 11px; color: #94a3b8;'>{date_str} {time_str}</span>
            </div>
            <h1 style='margin: 8px 0 6px 0; font-size: 20px; font-weight: 800; color: #ffffff;'>24-Hour System Health Digest</h1>
            <div style='margin-top: 8px;'>{health_badge}</div>
        </div>

        <!-- KPI Grid -->
        <div style='padding: 20px 24px;'>
            <table width='100%' cellspacing='0' cellpadding='0' style='margin-bottom: 20px;'>
                <tr>
                    <td align='center' style='padding: 10px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; width: 25%;'>
                        <div style='font-size: 18px; font-weight: 800; color: #0f172a;'>{summary['uptime']}</div>
                        <div style='font-size: 9px; font-weight: 700; color: #64748b; margin-top: 2px;'>CURRENT UPTIME</div>
                    </td>
                    <td style='width: 6px;'></td>
                    <td align='center' style='padding: 10px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; width: 25%;'>
                        <div style='font-size: 18px; font-weight: 800; color: {"#dc2626" if total_errs > 0 else "#16a34a"};'>{total_errs}</div>
                        <div style='font-size: 9px; font-weight: 700; color: #64748b; margin-top: 2px;'>ERRORS (24H)</div>
                    </td>
                    <td style='width: 6px;'></td>
                    <td align='center' style='padding: 10px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; width: 25%;'>
                        <div style='font-size: 18px; font-weight: 800; color: #0f172a;'>{summary['total_analyses_24h']}</div>
                        <div style='font-size: 9px; font-weight: 700; color: #64748b; margin-top: 2px;'>AI ANALYSES</div>
                    </td>
                    <td style='width: 6px;'></td>
                    <td align='center' style='padding: 10px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; width: 25%;'>
                        <div style='font-size: 18px; font-weight: 800; color: #16a34a;'>{summary['vllm_shards_healthy']}</div>
                        <div style='font-size: 9px; font-weight: 700; color: #64748b; margin-top: 2px;'>vLLM SHARDS</div>
                    </td>
                </tr>
            </table>

            <!-- Camera Hardware Status -->
            <div style='margin-bottom: 18px;'>
                <div style='font-size: 11px; font-weight: 700; color: #0f172a; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 8px; border-bottom: 2px solid #3b82f6; padding-bottom: 4px; display: inline-block;'>
                    📹 Camera Ingestion & NVDEC Decoder Status ({summary['active_cameras_count']} Active)
                </div>
                <div>{cam_modes_html}</div>
            </div>

            <!-- Error Log Breakdown -->
            <div style='margin-bottom: 18px;'>
                <div style='font-size: 11px; font-weight: 700; color: #0f172a; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 8px; border-bottom: 2px solid #ea580c; padding-bottom: 4px; display: inline-block;'>
                    🛠️ 24-Hour Error & Diagnostics Log ({total_errs} Total: {crit_cnt} Crit, {err_cnt} Err, {summary['warnings']} Warn)
                </div>
                <ul style='margin: 0; padding-left: 18px;'>
                    {err_list_html}
                </ul>
            </div>

            <!-- Background Process Watchdog & Sanitation -->
            <div style='margin-bottom: 18px;'>
                <div style='font-size: 11px; font-weight: 700; color: #0f172a; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 8px; border-bottom: 2px solid #06b6d4; padding-bottom: 4px; display: inline-block;'>
                    🛡️ Background Process & Memory Sanitation ({summary.get('total_sanitized_24h', 0)} Cleaned • {summary.get('mem_reclaimed_24h', 0.0):.1f} MB Freed)
                </div>
                <ul style='margin: 0; padding-left: 18px;'>
                    {sanitation_items_html}
                </ul>
            </div>

            <!-- Docker Container & Inference Shard Reliability -->
            <div style='margin-bottom: 18px;'>
                <div style='font-size: 11px; font-weight: 700; color: #0f172a; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 8px; border-bottom: 2px solid #8b5cf6; padding-bottom: 4px; display: inline-block;'>
                    🐳 Docker Container & Inference Shard Reliability ({summary.get('total_container_restarts_24h', 0)} Self-Healing Restarts)
                </div>
                <ul style='margin: 0; padding-left: 18px;'>
                    {container_items_html}
                </ul>
            </div>

            <!-- Shift Reports Performance -->
            <div style='padding: 10px 14px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; font-size: 11px; color: #475569;'>
                📑 <strong>Shift Reporting Activity:</strong> {summary['reports_generated_24h']} executive shift reports generated and {summary['reports_sent_24h']} dispatched to executive recipients in the past 24 hours.
            </div>

            {logs_part}

            <div style='margin-top: 20px; text-align: center;'>
                <a href='{self._dashboard_url()}' style='background: #0f172a; color: #ffffff; text-decoration: none; padding: 10px 20px; border-radius: 6px; font-size: 12px; font-weight: 700; display: inline-block;'>
                    🖥️ Open The Sentry Dashboard
                </a>
            </div>
        </div>

        <!-- Footer -->
        <div style='background: #f8fafc; padding: 12px 24px; border-top: 1px solid #e2e8f0; font-size: 10px; color: #94a3b8; text-align: center;'>
            The Sentry Autonomous Surveillance Watchdog • Jetson Thor Platform • Clove Technologies
        </div>
    </div>
</body>
</html>"""

        msg = EmailMessage()
        msg["Subject"] = f"📊 [The Sentry] 24-Hour System Health & Diagnostics Digest — {date_str}"
        msg["From"] = sender_email
        msg["To"] = ", ".join(recipients)
        msg.set_content(f"The Sentry 24-Hour System Health Digest for {date_str}\nUptime: {summary['uptime']}\nTotal Errors: {total_errs}\nAI Analyses: {summary['total_analyses_24h']}")
        msg.add_alternative(html_body, subtype="html")
        self._attach_logs(msg, logs_text)

        self._smtp_send(msg, sender_email, sender_password,
                        ok_msg=f"📊 Daily health digest email dispatched to: {recipients}", fail_msg="Daily digest email dispatch failed", timeout=25)
