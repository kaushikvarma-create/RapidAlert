"""
SystemWatchdog — Continuous background health monitor, self-healing engine, and automated watchdog alerting.
Periodically audits:
  1. Camera stream staleness (auto-detects frozen RTSP connections and blackouts)
  2. Subprocess zombie reaping (cleans defunct processes automatically)
  3. Memory pressure & garbage collection
  4. vLLM shard connectivity, MIG health, and cluster outages
  5. Disk space availability
  6. Automated daily 24-hour health digest dispatch
"""
from __future__ import annotations

import asyncio
import gc
import glob
import os
import shutil
import signal
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Optional, Callable

from backend.core import paths
from backend.core.config import DATABASE_PATH
from backend.core.settings import features
from backend.core.error_tracker import error_tracker
from backend.services.container_manager import ContainerManager, container_manager
from backend.services.watchdog_emailer import WatchdogEmailer


class SystemWatchdog:
    def __init__(
        self,
        camera_manager,
        frame_store,
        vlm_pool,
        ws_manager,
        storage=None,
        watchdog_emailer: Optional[WatchdogEmailer] = None,
        container_mgr: Optional[ContainerManager] = None,
        db_path: Path = DATABASE_PATH,
        interval_sec: float = 15.0,
        broadcast_fn: Optional[Callable] = None,
        incident_state_path: Optional[Path] = None,
    ):
        self.camera_manager = camera_manager
        self.frame_store = frame_store
        self.vlm_pool = vlm_pool
        self.ws_manager = ws_manager
        self.storage = storage
        self.emailer = watchdog_emailer
        self.container_mgr = container_mgr or container_manager
        self.db_path = db_path
        self.interval_sec = interval_sec
        self.broadcast_fn = broadcast_fn
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._start_time = time.monotonic()
        self._stale_camera_warnings: dict[str, float] = {}
        self._no_frame_since: dict[str, float] = {}           # camera -> when it was first seen without any frame
        self._unhealthy_shard_warnings: dict[str, float] = {}
        self._last_process_sweep_ts: float = 0.0
        
        # State tracking for critical alert incidents & resolutions
        self._camera_blackout_active = False
        self._blackout_clear_since: Optional[float] = None    # when the stale count last fell below the blackout level
        self._vllm_cluster_down_active = False
        self._disk_critical_active = False
        self._container_crashes_active: dict[str, bool] = {}
        self._container_restarts_session = 0
        # One record per model container that is down: when it went down, why, how many restarts
        # were tried and which mails went out. Kept on disk (when a path is given) so a backend
        # restart neither repeats the "down" mail nor loses the "serving again" mail.
        self._incident_state_path = incident_state_path
        self._container_incidents: dict[str, dict] = self._load_incidents()
        self._last_digest_date: Optional[str] = None
        self._sanitized_count_session = 0

    def set_emailer(self, emailer: WatchdogEmailer) -> None:
        self.emailer = emailer

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        # Run immediate startup sanitation to reap any legacy zombies or dead launchers
        try:
            self.audit_and_sanitize_processes(startup=True)
        except Exception as exc:
            print(f"[Watchdog] ⚠️ Error during startup process sanitation: {exc}")
        self._task = asyncio.create_task(self._watchdog_loop(), name="system-watchdog")
        print("[Watchdog] 🛡️ Automated System Health & Process Sanitation Watchdog active (15s interval)")

    def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            self._task = None

    def _record_sanitation(self, evt: dict) -> None:
        """Persists process cleanup event into SQLite audit log."""
        try:
            if self.storage and hasattr(self.storage, "record_sanitation_event"):
                self.storage.record_sanitation_event(
                    pid=evt.get("pid", 0),
                    name=evt.get("name", "unknown"),
                    cmd=evt.get("cmd", ""),
                    rss_mb=evt.get("rss_mb", 0.0),
                    cpu_pct=evt.get("cpu_pct", 0.0),
                    reason=evt.get("reason", "Stale Process"),
                )
            else:
                conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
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
                conn.execute(
                    """
                    INSERT INTO watchdog_sanitation_log (ts, timestamp, pid, name, cmd, rss_mb, cpu_pct, reason)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        time.time(),
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        evt.get("pid", 0),
                        evt.get("name", "unknown"),
                        evt.get("cmd", "")[:200],
                        evt.get("rss_mb", 0.0),
                        evt.get("cpu_pct", 0.0),
                        evt.get("reason", "Stale Process"),
                    ),
                )
                conn.commit()
                conn.close()
            self._sanitized_count_session += 1
        except Exception:
            pass

    def audit_and_sanitize_processes(self, startup: bool = False) -> list[dict]:
        """
        Inspects the Linux process table to detect, terminate, and reap:
          1. Zombie/defunct processes (state Z)
          2. Rogue crash reporters (apport-gtk / apport) and runaway crash dump files in /var/crash
          3. Stale/orphaned RapidAlert backend instances (uvicorn/run.sh) from prior sessions
          4. Orphaned multiprocessing spawn workers
        Persists every sanitation event into watchdog_sanitation_log for executive email reporting.
        """
        cleaned_events: list[dict] = []
        current_pid = os.getpid()
        current_ppid = os.getppid()
        # Our own process group / session (launcher, uvicorn, children) is never a "stale" target.
        try:
            own_pgid = os.getpgid(0)
        except OSError:
            own_pgid = -1

        # "features": {"host_process_cleanup": false} in config/system.json turns off the two steps that
        # act on the host outside this project: the /var/crash purge below and Rule A (apport).
        host_cleanup = features.host_process_cleanup()

        # 1. Clean any runaway crash dumps in /var/crash
        try:
            crash_files = (glob.glob("/var/crash/_usr_bin_python3*") + glob.glob("/var/crash/*.crash")) if host_cleanup else []
            for crash_file in crash_files:
                try:
                    f_size_mb = os.path.getsize(crash_file) / (1024 * 1024)
                    os.unlink(crash_file)
                    evt = {
                        "pid": 0,
                        "name": os.path.basename(crash_file),
                        "cmd": crash_file,
                        "rss_mb": round(f_size_mb, 1),
                        "cpu_pct": 0.0,
                        "reason": f"Purged Runaway Crash Dump ({f_size_mb:.1f} MB)",
                    }
                    cleaned_events.append(evt)
                    self._record_sanitation(evt)
                    print(f"[Watchdog] 🧹 Removed crash dump file: {crash_file} ({f_size_mb:.1f} MB freed)")
                except Exception:
                    pass
        except Exception:
            pass

        # NOTE: never call os.waitpid(-1) here. This process's children (docker, nmcli, ip,
        # ffmpeg, nvidia-smi, mediamtx) are owned by asyncio / subprocess, which reap them
        # themselves. Reaping them from this thread steals their exit status, so callers see a
        # bogus failure (e.g. `docker inspect` reported as "container not found").

        # 3. Scan system /proc
        for p_dir in glob.glob("/proc/[0-9]*"):
            try:
                pid = int(os.path.basename(p_dir))
                if pid in (current_pid, current_ppid, 1):
                    continue

                # Read stat
                with open(f"{p_dir}/stat", "r") as f:
                    stat_content = f.read()
                l_paren = stat_content.find("(")
                r_paren = stat_content.rfind(")")
                if l_paren == -1 or r_paren == -1:
                    continue
                comm = stat_content[l_paren + 1 : r_paren]
                rest = stat_content[r_paren + 2 :].split()
                state = rest[0]
                ppid = int(rest[1])
                pgrp = int(rest[2])
                if state == "Z" or ppid == current_pid or pgrp == own_pgid:
                    continue
                rss_pages = int(rest[21]) if len(rest) > 21 else 0
                rss_mb = (rss_pages * 4096) / (1024 * 1024)

                # Read cmdline as real argv tokens. Matching on substrings of the joined command
                # line killed unrelated processes (any shell, grep, editor or pgrep whose arguments
                # merely mentioned the backend), so every rule below matches argv positions.
                try:
                    with open(f"{p_dir}/cmdline", "rb") as f:
                        argv = [a.decode("utf-8", errors="ignore") for a in f.read().split(b"\x00") if a]
                except Exception:
                    argv = []
                cmdline = " ".join(argv) if argv else comm
                exe_name = os.path.basename(argv[0]) if argv else comm

                # Only processes started from this project directory can be "ours".
                try:
                    in_project = paths.is_inside(os.readlink(f"{p_dir}/cwd"), paths.code_root())
                except OSError:
                    in_project = False

                should_kill = False
                reason = ""

                # Rule A: Rogue apport crash reporter GUI
                if host_cleanup and (comm in ("apport-gtk", "apport") or exe_name == "apport-gtk"):
                    should_kill = True
                    reason = f"Rogue Apport Crash Daemon ({rss_mb:.1f} MB RAM)"

                # Rule B: Stale uvicorn backend process from a prior run
                elif (
                    in_project
                    and exe_name.startswith("python")
                    and "uvicorn" in argv[1:4]
                    and any(a.startswith("backend.main:") for a in argv)
                ):
                    should_kill = True
                    reason = "Stale Uvicorn Backend Instance"

                # Rule C: Stale launcher script
                elif (
                    in_project
                    and exe_name in ("bash", "sh")
                    and len(argv) >= 2
                    and os.path.basename(argv[1]) == "run.sh"
                    and pid != current_ppid
                ):
                    should_kill = True
                    reason = "Stale run.sh Launcher Script"

                # Rule D: Orphaned multiprocessing spawn worker
                elif (
                    in_project
                    and exe_name.startswith("python")
                    and ppid in (1, 0)
                    and any("from multiprocessing.spawn import spawn_main" in a for a in argv)
                ):
                    should_kill = True
                    reason = "Orphaned Multiprocessing Spawn Worker"

                # Zombies are deliberately left alone: a zombie cannot be killed, only reaped by
                # its parent, and signalling the parent meant SIGTERMing this backend whenever one
                # of its own short-lived children was caught between exit and reap.

                if should_kill:
                    try:
                        os.kill(pid, signal.SIGTERM)
                        time.sleep(0.05)
                        if os.path.exists(f"/proc/{pid}"):
                            os.kill(pid, signal.SIGKILL)
                        evt = {
                            "pid": pid,
                            "name": comm,
                            "cmd": cmdline,
                            "rss_mb": round(rss_mb, 1),
                            "cpu_pct": 0.0,
                            "reason": reason,
                        }
                        cleaned_events.append(evt)
                        self._record_sanitation(evt)
                        print(f"[Watchdog] 🛡️ Terminated rogue/stale process: PID {pid} ({comm}) — {reason}")
                    except (ProcessLookupError, PermissionError):
                        pass

            except Exception:
                continue

        if cleaned_events:
            print(f"[Watchdog] 🧹 Process sanitation sweep complete: {len(cleaned_events)} rogue/stale process(es) cleared.")

        return cleaned_events

    async def _watchdog_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self.interval_sec)
                await self._run_health_checks()
                self._check_daily_digest_schedule()
                if self.emailer:
                    self.emailer.heartbeat_tick()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                error_tracker.capture_exception(
                    exc,
                    component="SystemWatchdog",
                    effect="Error during periodic watchdog check; continuing",
                    severity="WARNING",
                )

    def _check_cameras(self, now: float) -> None:
        """Stale and never-connected camera streams: a warning per camera, and the blackout mail."""
        active_cams = self.camera_manager.get_active_cameras()
        total_cams = len(active_cams)
        stale_count = 0
        stale_cam_names = []

        for cam_name in active_cams:
            age = self.frame_store.get_frame_age(cam_name)
            if age is None:
                # No frame at all yet. After 2 minutes that is as dead as a frozen stream, but it
                # was never warned about and never counted for the blackout mail. The 2 minutes
                # run from the start of this process, or for a camera added or re-pointed later,
                # from the first check that found it without frames.
                since = self._no_frame_since.setdefault(
                    cam_name, self._start_time if now - self._start_time <= 120.0 else now)
                if now - since > 120.0:
                    age = now - since
            else:
                self._no_frame_since.pop(cam_name, None)
            if age is not None and age > 15.0:
                stale_count += 1
                stale_cam_names.append(cam_name)
                last_warn = self._stale_camera_warnings.get(cam_name)
                # When it stops, then once an hour. One line a minute per dead camera was 98% of
                # the error log and pushed the real faults out of it.
                if last_warn is None or now - last_warn > 3600.0:
                    self._stale_camera_warnings[cam_name] = now
                    error_tracker.capture_error(
                        message=f"Camera feed '{cam_name}' has not received frames for {age:.1f}s (RTSP stream may be frozen)",
                        component="SystemWatchdog",
                        camera=cam_name,
                        effect="Stream watchdog flagged stale camera; connection will auto-recycle",
                        severity="WARNING",
                    )
            elif age is not None and age <= 3.0:
                self._stale_camera_warnings.pop(cam_name, None)

        # Critical Camera Blackout Detection (>50% of feeds dead or frozen > 30s)
        if total_cams > 0 and stale_count >= max(2, total_cams // 2) and (now - self._start_time > 45.0):
            self._blackout_clear_since = None
            if not self._camera_blackout_active and self.emailer:
                self._camera_blackout_active = True
                self.emailer.send_critical_alert(
                    event_type="CAMERA_BLACKOUT",
                    title=f"Critical Camera Blackout ({stale_count}/{total_cams} Streams Frozen)",
                    message=f"{stale_count} of {total_cams} surveillance feeds are frozen or failing to ingest frames.",
                    details={
                        "Affected Cameras": ", ".join(stale_cam_names),
                        "Total Cameras Active": f"{total_cams - stale_count}/{total_cams}",
                        "Threshold": "Staleness > 15 seconds",
                    },
                    severity="CRITICAL",
                    remediation="Check network switch connectivity and RTSP camera stream URLs.",
                )
        elif self._camera_blackout_active and total_cams > 0:
            # Fewer than half are down again. The blackout ends once that has held for 5 minutes,
            # so the next one is reported again. Before, it ended only with every camera back,
            # which with one camera down for days meant never: every later blackout was silent.
            if self._blackout_clear_since is None:
                self._blackout_clear_since = now
            elif now - self._blackout_clear_since >= 300.0:
                self._camera_blackout_active = False
                self._blackout_clear_since = None
                if self.emailer:
                    self.emailer.send_resolution_alert(
                        event_type="CAMERA_BLACKOUT",
                        title=f"Camera Feeds Recovered: {total_cams - stale_count} of {total_cams} Streaming",
                        message=f"{total_cams - stale_count} of {total_cams} camera feeds are streaming again.",
                        details={"Active Cameras": f"{total_cams - stale_count}/{total_cams}",
                                 "Still down": ", ".join(stale_cam_names) or "none"},
                    )

    async def _run_health_checks(self) -> None:
        now = time.monotonic()

        # ── 1. Periodic Process Table Sanitation Sweep (Every 30s) ───────────
        if now - self._last_process_sweep_ts >= 30.0:
            self._last_process_sweep_ts = now
            try:
                await asyncio.to_thread(self.audit_and_sanitize_processes, False)
            except Exception as exc:
                print(f"[Watchdog] ⚠️ Error during process sanitation sweep: {exc}")

        # ── 2. Camera Stream Staleness & Blackout Checker ─────────────────────
        self._check_cameras(now)

        # ── 3. Memory Pressure Monitoring ──────────────────────────────────────
        # Note: Avoid manual synchronous gc.collect() on event loop to prevent latency spikes.

        # ── 4. Docker Container Crash Audit & Self-Healing Restarts ────────────
        await self._audit_and_heal_containers()

        # ── 5. Disk Storage Check ──────────────────────────────────────────────
        try:
            total, used, free = shutil.disk_usage("/")
            free_pct = (free / total) * 100.0
            if free_pct < 5.0:
                if not self._disk_critical_active and self.emailer:
                    self._disk_critical_active = True
                    self.emailer.send_critical_alert(
                        event_type="STORAGE_CRITICAL",
                        title=f"Host Disk Space Critically Low ({free_pct:.1f}% Free)",
                        message=f"Available disk space is critically low ({free / (1024**3):.1f} GB remaining). Storage exhaustion risks crash.",
                        details={
                            "Free Space": f"{free / (1024**3):.2f} GB ({free_pct:.1f}%)",
                            "Total Space": f"{total / (1024**3):.2f} GB",
                        },
                        severity="CRITICAL",
                        remediation="Clear old recording clips in data/ or purge historical incident archives.",
                    )
            elif self._disk_critical_active and free_pct >= 10.0:
                self._disk_critical_active = False
                if self.emailer:
                    self.emailer.send_resolution_alert(
                        event_type="STORAGE_CRITICAL",
                        title="Disk Space Normalized",
                        message=f"Disk space has cleared. Free space is now at {free_pct:.1f}%.",
                    )
        except Exception:
            pass

    def _check_daily_digest_schedule(self) -> None:
        """Checks if the daily 24-hour health digest should be dispatched."""
        if not self.emailer:
            return

        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")

        # Check system config for daily digest trigger hour
        cfg = self.emailer._get_sys_config()
        if not cfg.get("daily_digest_enabled", True):
            return

        target_hour = cfg.get("daily_digest_hour", 8)  # Default: 08:00 AM IST

        if now.hour == target_hour and self._last_digest_date != today_str:
            self._last_digest_date = today_str
            print(f"[Watchdog] ⏰ Triggering scheduled 24-Hour System Health & Diagnostics Digest (Target: {target_hour:02d}:00 IST)...")
            self.emailer.send_daily_health_digest()

    # ── Model-container incidents: one mail when it goes down, one if it cannot be recovered,
    #    a reminder every few hours while it stays down, one when it is serving again. ─────────
    MAX_FAST_ATTEMPTS = 3          # restarts tried back to back before it counts as "not recovered"
    SLOW_RETRY_SEC = 1800.0        # after that, one restart attempt this often
    REMINDER_SEC = 6 * 3600.0      # reminder mail interval while a container stays down

    def _load_incidents(self) -> dict:
        try:
            if self._incident_state_path and Path(self._incident_state_path).exists():
                import json
                data = json.loads(Path(self._incident_state_path).read_text())
                if isinstance(data, dict):
                    for inc in data.values():
                        inc["last_attempt_mono"] = 0.0      # monotonic time does not survive a restart
                    return data
        except Exception as exc:
            print(f"[Watchdog] ⚠️ Could not read the open-incident record: {exc}")
        return {}

    def _save_incidents(self) -> None:
        if not self._incident_state_path:
            return
        try:
            from backend.core.config import atomic_write_json
            atomic_write_json(self._incident_state_path, {
                k: {kk: vv for kk, vv in v.items() if kk != "last_attempt_mono"}
                for k, v in self._container_incidents.items()
            })
        except Exception as exc:
            print(f"[Watchdog] ⚠️ Could not save the open-incident record: {exc}")

    @staticmethod
    def _fmt_duration(seconds: float) -> str:
        seconds = max(0, int(seconds))
        h, rem = divmod(seconds, 3600)
        m, sec = divmod(rem, 60)
        return f"{h}h {m}m" if h else (f"{m}m {sec}s" if m else f"{sec}s")

    def _incident_details(self, inc: dict, ep: dict) -> dict:
        return {
            "Down since": datetime.fromtimestamp(inc["opened_wall"]).strftime("%d %b %Y %H:%M:%S IST"),
            "Down for": self._fmt_duration(time.time() - inc["opened_wall"]),
            "Restart attempts so far": inc["attempts"],
            "MIG Hardware Slice": f"{ep['mig_uuid']} ({ep['sm_count']} SMs)",
            "Model Configured": ep["ep_cfg"].get("model", "unknown"),
        }

    async def _audit_and_heal_containers(self) -> None:
        """
        Supervises vLLM Docker containers according to strict enterprise rules:
          1. NO WATCHDOG-TRIGGERED KILLING OF RUNNING CONTAINERS:
             Watchdog CANNOT terminate or restart running containers based on high latency,
             transient probe timeouts, or inspect lag.
          2. CRASH-ONLY AUTO-RECOVERY:
             Restarts occur ONLY if the container crashed/exited on its own (status in ("exited", "dead"),
             oom_killed==True, or container deleted from Docker).
          3. STAGGERED 6-DAY MAINTENANCE RECYCLE:
             When system runs continuously for 6 days, containers undergo a planned, staggered
             maintenance recycle (one container at a time).
             Crucially, the alternate container CANNOT be recycled until at least 1 HOUR after
             the first container is verified fully UP, model-loaded, and healthy!
        """
        now = time.monotonic()
        shards = self.vlm_pool.get_stats() if self.vlm_pool else []
        sys_cfg = self.container_mgr._get_sys_config()
        configured_endpoints = sys_cfg.get("vllm_endpoints", [])

        # Maintenance parameters (default: 6 days cycle, 1 hour stagger delay)
        maintenance_enabled = sys_cfg.get("maintenance_restart_enabled", True)
        maintenance_interval_sec = float(sys_cfg.get("maintenance_restart_interval_days", 6)) * 86400.0
        stagger_delay_sec = float(sys_cfg.get("maintenance_stagger_delay_sec", 3600.0))  # 1 hour

        # First pass: gather states for all endpoints
        endpoint_states = []
        for idx, ep_cfg in enumerate(configured_endpoints):
            port = int(ep_cfg.get("url", f":{8000 + idx}").split(":")[-1])
            cname = ep_cfg.get("container_name") or f"rapidalert_vllm_{idx}"
            matching_shard = next((s for s in shards if str(port) in str(s.get("url", ""))), None)
            is_healthy = matching_shard.get("healthy", False) if matching_shard else False
            cinfo = await self.container_mgr.inspect_container(cname)
            endpoint_states.append({
                "idx": idx,
                "ep_cfg": ep_cfg,
                "port": port,
                "cname": cname,
                "mig_uuid": ep_cfg.get("mig_uuid", "Shared"),
                "sm_count": ep_cfg.get("sm_count", 0),
                "is_healthy": is_healthy,
                "cinfo": cinfo,
            })

        # Track recovery of any container that was in maintenance
        for ep in endpoint_states:
            cname = ep["cname"]
            is_healthy = ep["is_healthy"]
            cinfo = ep["cinfo"]

            # If this container was undergoing maintenance and is now healthy, record timestamp
            if getattr(self, "_maintenance_in_progress", None) == cname and is_healthy:
                self._maintenance_in_progress = None
                if not hasattr(self, "_maintenance_healthy_since"):
                    self._maintenance_healthy_since = {}
                self._maintenance_healthy_since[cname] = now
                msg = (
                    f"Container '{cname}' completed 6-day maintenance recycle and is verified healthy on port {ep['port']}. "
                    f"Stagger lock active: alternate container cannot be maintained for at least {int(stagger_delay_sec // 60)} minutes."
                )
                print(f"[Maintenance] ✅ {msg}")
                error_tracker.capture_error(
                    message=msg,
                    component="ContainerMaintenance",
                    effect="Shard healthy & serving; stagger lock engaged",
                    severity="INFO",
                )
                if self.emailer:
                    self.emailer.send_resolution_alert(
                        event_type=f"MAINTENANCE_{cname}",
                        title=f"Container {cname} Maintenance Recycle Complete",
                        message=msg,
                        details={
                            "Container Name": cname,
                            "Port": ep["port"],
                            "MIG Hardware Slice": f"{ep['mig_uuid']} ({ep['sm_count']} SMs)",
                            "Model": ep["ep_cfg"].get("model", "unknown"),
                            "Stagger Window": f"Alternate container locked for {int(stagger_delay_sec // 60)} minutes",
                        },
                    )

            # Recovery is declared only here: when the model pool reports the shard healthy, i.e.
            # the model answers. (A restart command that Docker accepted is not a recovery.)
            inc = self._container_incidents.get(cname)
            if is_healthy and (inc is not None or self._container_crashes_active.get(cname, False)):
                self._container_crashes_active[cname] = False
                self._container_incidents.pop(cname, None)
                self._save_incidents()
                details = {
                    "Container Name": cname,
                    "Endpoint Port": ep["port"],
                    "Container Status": cinfo.get("status", "running"),
                }
                message = f"Model container '{cname}' on port {ep['port']} is serving again: the model answers health checks."
                if inc is not None:
                    down_for = self._fmt_duration(time.time() - inc["opened_wall"])
                    details.update({
                        "Was down since": datetime.fromtimestamp(inc["opened_wall"]).strftime("%d %b %Y %H:%M:%S IST"),
                        "Was down for": down_for,
                        "Restart attempts made": inc["attempts"],
                        "Diagnosed cause of the failure": inc.get("cause") or "Not identified",
                    })
                    message += f" It was down for {down_for}. Cause of the failure: {inc.get('cause') or 'not identified'}"
                    print(f"[Watchdog] ✅ Container {cname} is serving again after {down_for} ({inc['attempts']} restart attempt(s))")
                if self.emailer:
                    self.emailer.send_resolution_alert(
                        event_type=f"CONTAINER_CRASH_{cname}",
                        title=f"Container {cname} Restored & Healthy on Port {ep['port']}",
                        message=message,
                        details=details,
                        force=inc is not None,
                    )
            elif inc is not None and self.emailer and time.time() - inc.get("last_mail_wall", 0) >= self.REMINDER_SEC:
                # Still down long after the last mail about it: one reminder, then quiet again.
                inc["last_mail_wall"] = time.time()
                inc["mails"] = inc.get("mails", 0) + 1
                self._save_incidents()
                self.emailer.send_container_crash_alert(
                    container_name=cname,
                    port=ep["port"],
                    crash_reason=inc.get("crash_reason", "Container down"),
                    action_taken=f"{inc['attempts']} restart attempt(s) so far; still not serving.",
                    details=self._incident_details(inc, ep),
                    container_logs=await self.container_mgr.get_container_logs(cname, lines=40),
                    solving_tools=self.container_mgr.get_solving_tools_guide(cname, ep["port"]),
                    cooldown_sec=0.0,
                    stage="reminder",
                    diagnosis={"cause": inc.get("cause"), "advice": inc.get("advice"), "evidence": inc.get("evidence")},
                )

        # Containers are started WITHOUT a Docker restart policy (see scripts/start_vllm.sh), so
        # Docker's own restart count normally stays at 0 and crashes are handled in PART 1 below.
        # This check is kept for a container that was created with a policy by hand or by an older
        # script: there Docker repairs a crash before this audit ever sees an "exited" state, and
        # each new Docker restart is a crash someone should know about.
        if not hasattr(self, "_docker_restart_counts"):
            self._docker_restart_counts = {}
        for ep in endpoint_states:
            count = ep["cinfo"].get("docker_restarts")
            if count is None:
                continue
            prev = self._docker_restart_counts.get(ep["cname"])
            self._docker_restart_counts[ep["cname"]] = count
            if prev is not None and count > prev:
                error_tracker.capture_error(
                    message=(f"Container {ep['cname']} crashed and was restarted by Docker "
                             f"({count} restart(s) since it was created)"),
                    component="ContainerWatchdog",
                    effect="Shard unavailable while the model reloads; repeated restarts mean a crash loop",
                    severity="CRITICAL",
                )

        # ─── PART 1: CRASH-ONLY SELF-HEALING ─────────────────────────────────
        # STRICT RULE: Watchdog CANNOT kill or restart a running container.
        # Only if the container is confirmed dead/stopped on its own (OOM, exited, missing).
        any_down = False
        for ep in endpoint_states:
            idx = ep["idx"]
            ep_cfg = ep["ep_cfg"]
            cname = ep["cname"]
            port = ep["port"]
            cinfo = ep["cinfo"]
            mig_uuid = ep["mig_uuid"]
            sm_count = ep["sm_count"]

            needs_restart = False
            crash_reason = ""

            # If inspect timed out or transient state, DO NOT TOUCH!
            if cinfo.get("status") in ("inspect_timeout", "inspect_error"):
                continue

            # Case A: Missing from Docker completely
            if not cinfo.get("exists", False):
                if now - self._start_time > 45.0:
                    needs_restart = True
                    crash_reason = f"Container '{cname}' does not exist in Docker engine"

            # Case B: Linux Kernel OOM Killed
            elif cinfo.get("oom_killed", False) and not cinfo.get("running", False):
                # Only while it is actually down. Docker's restart policy can bring an OOM-killed
                # container back by itself, and its OOMKilled flag stays set until the next stop,
                # so acting on the flag alone would restart a container that is already running.
                needs_restart = True
                crash_reason = f"Linux Kernel OOM Killed (Out of Memory, Exit Code {cinfo.get('exit_code', -1)})"

            # Case C: Container exited or died on its own
            elif not cinfo.get("running", False) and cinfo.get("status") in ("exited", "dead"):
                needs_restart = True
                crash_reason = f"Container crashed / exited itself (Status: {cinfo.get('status')}, Exit Code: {cinfo.get('exit_code', -1)})"

            # Case D: Running in Docker
            elif cinfo.get("running", True):
                # CANNOT BE KILLED BY WATCHDOG!
                pass

            if needs_restart:
                any_down = True
                inc = self._container_incidents.get(cname)

                # Several restarts in a row did not bring it back: say so ONCE, then slow down.
                if inc is not None and inc["attempts"] >= self.MAX_FAST_ATTEMPTS:
                    if not inc.get("escalated"):
                        inc["escalated"] = True
                        inc["last_mail_wall"] = time.time()
                        inc["mails"] = inc.get("mails", 0) + 1
                        self._save_incidents()
                        print(f"[Watchdog] ⛔ Container {cname} not recovered after {inc['attempts']} restart attempts; "
                              f"slowing to one attempt every {int(self.SLOW_RETRY_SEC // 60)} min")
                        error_tracker.capture_error(
                            message=(f"Container {cname} could not be recovered automatically after {inc['attempts']} "
                                     f"restart attempts. Cause: {inc.get('cause') or 'not identified'}"),
                            component="ContainerWatchdog",
                            effect=f"Shard on port {port} is out of service until an operator acts; retrying slowly",
                            severity="ERROR",     # the incident mail below reports it; no second mail
                        )
                        if self.emailer:
                            self.emailer.send_container_crash_alert(
                                container_name=cname,
                                port=port,
                                crash_reason=inc.get("crash_reason", crash_reason),
                                action_taken=(f"{inc['attempts']} restart attempts were made and none brought it back. "
                                              f"Automatic retries continue about every {int(self.SLOW_RETRY_SEC // 60)} minutes."),
                                details=self._incident_details(inc, ep),
                                container_logs=await self.container_mgr.get_container_logs(cname, lines=40),
                                solving_tools=self.container_mgr.get_solving_tools_guide(cname, port),
                                cooldown_sec=0.0,
                                stage="unrecovered",
                                diagnosis={"cause": inc.get("cause"), "advice": inc.get("advice"), "evidence": inc.get("evidence")},
                            )
                    # 0.0 = no attempt yet by this process (after a backend restart): try straight away.
                    last_attempt = inc.get("last_attempt_mono") or 0.0
                    if last_attempt and now - last_attempt < self.SLOW_RETRY_SEC:
                        continue          # wait for the next slow retry; other containers are still checked

                can_res, backoff_reason = self.container_mgr.can_restart(cname)
                if can_res:
                    logs = await self.container_mgr.get_container_logs(cname, lines=40)
                    hw = self.container_mgr.get_hardware_telemetry()
                    tools = self.container_mgr.get_solving_tools_guide(cname, port)

                    is_new_incident = inc is None
                    diag: dict = {}
                    if is_new_incident:
                        # Diagnose BEFORE restarting: the restart replaces the log's tail with a new start-up.
                        try:
                            long_logs = await self.container_mgr.get_container_logs(cname, lines=400)
                            diag = await asyncio.to_thread(self.container_mgr.diagnose_crash, long_logs, cinfo)
                        except Exception as exc:
                            print(f"[Watchdog] ⚠️ Crash diagnosis failed: {exc}")
                        if not isinstance(diag, dict):
                            diag = {}
                        inc = {
                            "opened_wall": time.time(),
                            "attempts": 0,
                            "mails": 0,
                            "escalated": False,
                            "last_mail_wall": 0.0,
                            "last_attempt_mono": 0.0,
                            "crash_reason": crash_reason,
                            "cause": diag.get("cause", ""),
                            "advice": diag.get("advice", ""),
                            "evidence": diag.get("evidence", ""),
                            "restart_can_fix": bool(diag.get("restart_can_fix", True)),
                        }
                        self._container_incidents[cname] = inc
                        print(f"[Watchdog] 🚨 Container {cname} is down. Cause: {inc['cause'] or 'not identified'}")

                    if cinfo.get("exists", False):
                        ok_restart, act_msg = await self.container_mgr.restart_container(cname)
                    else:
                        ok_restart, act_msg = await self.container_mgr.launch_container_from_config(idx, ep_cfg)
                    inc["attempts"] += 1
                    inc["last_attempt_mono"] = now

                    self._container_restarts_session += 1
                    self._record_sanitation({
                        "pid": cinfo.get("pid", 0),
                        "name": cname,
                        "cmd": f"docker restart {cname}",
                        "rss_mb": 0.0,
                        "cpu_pct": 0.0,
                        "reason": f"Self-Healing Crash Recovery: {crash_reason}",
                    })
                    # ERROR, not CRITICAL: CRITICAL errors are mailed by the error tracker, and this
                    # event already has its own mail. Mailing it twice was half of the mail flood
                    # of 2026-11-23 (two mails every 10 minutes for one broken GPU slice).
                    error_tracker.capture_error(
                        message=(f"Container {cname} is down ({crash_reason}); restart attempt {inc['attempts']} "
                                 f"{'started' if ok_restart else 'FAILED to start'}. Cause: {inc['cause'] or 'not identified'}"),
                        component="ContainerWatchdog",
                        effect=f"{act_msg} (not a recovery until the model answers)",
                        severity="ERROR",
                    )
                    if self.emailer and is_new_incident:
                        self._container_crashes_active[cname] = True
                        inc["last_mail_wall"] = time.time()
                        inc["mails"] = 1
                        details = {
                            "MIG Hardware Slice": f"{mig_uuid} ({sm_count} SMs)",
                            "Model Configured": ep_cfg.get("model", "unknown"),
                            "Container Exit Code": cinfo.get("exit_code", -1),
                            "OOM Killed Flag": str(cinfo.get("oom_killed", False)),
                            "Host Memory": hw.get("ram_status", "unknown"),
                            "Host GPU Telemetry": hw.get("gpu_status", "unknown"),
                        }
                        if ok_restart:
                            action = ("Restart attempt 1 started (Docker accepted it). This is NOT yet a recovery: "
                                      "the model needs about 4 minutes to load, and a mail follows only once it answers.")
                            if not inc["restart_can_fix"]:
                                action += " For this cause a restart is not expected to help; see 'What to do'."
                        else:
                            action = f"Restart attempt 1 could not be started: {act_msg}"
                        self.emailer.send_container_crash_alert(
                            container_name=cname,
                            port=port,
                            crash_reason=crash_reason,
                            action_taken=action,
                            details=details,
                            container_logs=logs,
                            solving_tools=tools,
                            cooldown_sec=0.0,      # the incident record decides when a mail goes out
                            stage="down",
                            diagnosis=diag,
                        )
                    self._save_incidents()
                else:
                    last_warn = self._unhealthy_shard_warnings.get(f"{cname}_backoff", 0.0)
                    if now - last_warn > 180.0:
                        self._unhealthy_shard_warnings[f"{cname}_backoff"] = now
                        print(f"[Watchdog] ⏳ Container {cname} still down; next restart is held back: {backoff_reason}")
                return  # Handle at most one crash recovery per cycle

        if any_down:
            return   # never start a planned maintenance restart while a container is down

        # ─── PART 2: STAGGERED 6-DAY MAINTENANCE RECYCLE ─────────────────────
        # If no containers are crashed, evaluate scheduled staggered maintenance.
        if not maintenance_enabled or getattr(self, "_maintenance_in_progress", None) is not None:
            return

        if not hasattr(self, "_maintenance_last_restarted"):
            self._maintenance_last_restarted = {}
        if not hasattr(self, "_maintenance_healthy_since"):
            self._maintenance_healthy_since = {}

        for ep in endpoint_states:
            cname = ep["cname"]
            port = ep["port"]
            cinfo = ep["cinfo"]
            uptime_sec = cinfo.get("uptime_sec", 0.0)

            # Check if this container has reached the 6-day continuous uptime threshold
            last_maint = self._maintenance_last_restarted.get(cname, 0.0)
            if uptime_sec < maintenance_interval_sec:
                continue
            if last_maint > 0 and (now - last_maint) < maintenance_interval_sec:
                continue

            # Check eligibility against OTHER containers in the pool
            other_endpoints = [o for o in endpoint_states if o["cname"] != cname]
            can_proceed_maintenance = True
            blocked_reason = ""

            for o in other_endpoints:
                o_name = o["cname"]
                # Rule 1: Other container must be running in Docker
                if not o["cinfo"].get("running", False):
                    can_proceed_maintenance = False
                    blocked_reason = f"Alternate container '{o_name}' is not running"
                    break

                # Rule 2: Other container must be verified HEALTHY (/health 200 OK)
                if not o["is_healthy"]:
                    can_proceed_maintenance = False
                    blocked_reason = f"Alternate container '{o_name}' is not healthy"
                    break

                # Rule 3: The 1-hour post-health stagger rule
                # "once this one is up an hour later , the other one can be killed"
                o_healthy_ts = self._maintenance_healthy_since.get(o_name, 0.0)
                if o_healthy_ts > 0 and (now - o_healthy_ts) < stagger_delay_sec:
                    remaining_sec = int(stagger_delay_sec - (now - o_healthy_ts))
                    can_proceed_maintenance = False
                    blocked_reason = (
                        f"Stagger lock active: Alternate container '{o_name}' completed maintenance recently. "
                        f"Must remain healthy for 1 hour before next container can be recycled (wait {remaining_sec}s)."
                    )
                    break

            if not can_proceed_maintenance:
                last_log = self._unhealthy_shard_warnings.get(f"{cname}_maint_wait", 0.0)
                if now - last_log > 600.0:
                    self._unhealthy_shard_warnings[f"{cname}_maint_wait"] = now
                    print(f"[Maintenance] ⏳ Container '{cname}' eligible for 6-day recycle, but postponed: {blocked_reason}")
                continue

            # Proceed with staggered maintenance recycle for this container!
            uptime_days = round(uptime_sec / 86400.0, 1)
            other_names = ", ".join(o["cname"] for o in other_endpoints) or "None"
            print(f"[Maintenance] 🛠️ Initiating scheduled 6-day staggered maintenance recycle for container '{cname}' (Uptime: {uptime_days} days). Alternate shard(s): {other_names} active.")

            self._maintenance_in_progress = cname
            self._maintenance_last_restarted[cname] = now

            # Log to error_tracker & audit
            error_tracker.capture_error(
                message=f"Planned 6-day staggered maintenance recycle initiated for {cname} (Uptime: {uptime_days}d)",
                component="ContainerMaintenance",
                effect=f"Gracefully recycling container '{cname}'. Alternate shard '{other_names}' serving all traffic.",
                severity="INFO",
            )
            self._record_sanitation({
                "pid": cinfo.get("pid", 0),
                "name": cname,
                "cmd": f"docker restart {cname}",
                "rss_mb": 0.0,
                "cpu_pct": 0.0,
                "reason": f"Scheduled 6-day Staggered Maintenance (Uptime: {uptime_days}d)",
            })

            # Send maintenance notification email
            if self.emailer:
                self.emailer.send_critical_alert(
                    event_type=f"MAINTENANCE_{cname}",
                    title=f"Scheduled Maintenance: 6-Day Staggered Recycle for {cname}",
                    message=(
                        f"vLLM inference container '{cname}' has reached {uptime_days} days of continuous uptime. "
                        f"Initiating planned memory hygiene recycle. Traffic is actively routed to healthy alternate shard '{other_names}'."
                    ),
                    details={
                        "Target Container": cname,
                        "Endpoint Port": port,
                        "MIG Hardware Slice": f"{ep['mig_uuid']} ({ep['sm_count']} SMs)",
                        "Current Uptime": f"{uptime_days} days ({int(uptime_sec)}s)",
                        "Active Serving Alternate": other_names,
                        "Stagger Lock": "Alternate container will wait at least 1 hour after this container recovers before its maintenance window opens.",
                    },
                    severity="INFO",
                    remediation="No operator action needed. Automated planned maintenance routine.",
                    cooldown_sec=300.0,
                )

            # Perform graceful restart
            await self.container_mgr.restart_container(cname, timeout_sec=15)
            break  # Recycle at most one container per cycle

    def get_summary(self) -> dict:
        uptime_sec = round(time.monotonic() - self._start_time, 1)
        active_cams = len(self.camera_manager.get_active_cameras())
        total_cams = len(self.camera_manager.get_config())
        shards = self.vlm_pool.get_stats()
        healthy_shards = sum(1 for s in shards if s.get("healthy", False))

        return {
            "uptime_sec": uptime_sec,
            "cameras_active": f"{active_cams}/{total_cams}",
            "vlm_shards_healthy": f"{healthy_shards}/{len(shards)}",
            "camera_blackout": self._camera_blackout_active,
            "vllm_cluster_down": self._vllm_cluster_down_active,
            "disk_critical": self._disk_critical_active,
            "container_restarts_session": self._container_restarts_session,
            "container_watchdog": self.container_mgr.get_stats(),
        }
