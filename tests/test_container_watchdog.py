"""
Unit and integration tests for ContainerManager, SystemWatchdog container crash auditing,
and WatchdogEmailer container alert generation.
"""
import asyncio
import json
import os
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from backend.services.container_manager import ContainerManager
from backend.services.watchdog import SystemWatchdog
from backend.services.watchdog_emailer import WatchdogEmailer


class TestContainerManager(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mgr = ContainerManager()
        # Reset internal state
        self.mgr._restart_history.clear()
        self.mgr._last_restart_ts.clear()
        self.mgr._consecutive_unresponsive.clear()

    def test_can_restart_throttling_and_backoff(self):
        cname = "test_vllm_container"
        # 1. First restart allowed
        can_res, reason = self.mgr.can_restart(cname)
        self.assertTrue(can_res)
        self.assertEqual(reason, "OK")

        # Record restart
        t0 = time.monotonic()
        self.mgr._restart_history[cname].append(t0)
        self.mgr._last_restart_ts[cname] = t0

        # 2. Immediate second restart should be throttled (< 30s)
        can_res, reason = self.mgr.can_restart(cname)
        self.assertFalse(can_res)
        self.assertIn("Throttled", reason)

        # Fast forward time past 30s
        self.mgr._last_restart_ts[cname] = t0 - 35.0
        can_res, reason = self.mgr.can_restart(cname)
        self.assertTrue(can_res)

        # 3. Simulate 3 restarts in window -> trigger backoff
        self.mgr._restart_history[cname].append(t0 - 20.0)
        self.mgr._restart_history[cname].append(t0 - 10.0)
        can_res, reason = self.mgr.can_restart(cname)
        self.assertFalse(can_res)
        self.assertIn("Crash-loop backoff active", reason)

    def test_solving_tools_guide(self):
        guide = self.mgr.get_solving_tools_guide("rapidalert_vllm_0", 8000)
        self.assertIn("Container Log Inspection", guide)
        self.assertIn("docker logs --tail 100 rapidalert_vllm_0", guide["Container Log Inspection"])
        self.assertIn("Inspect Thor MIG Slices", guide)
        self.assertIn("nvidia-smi -L", guide["Inspect Thor MIG Slices"])
        self.assertIn("Re-partition MIG Driver", guide)

    @patch("asyncio.create_subprocess_exec")
    async def test_inspect_container_exited(self, mock_exec):
        fake_state = json.dumps({
            "Running": False,
            "Status": "exited",
            "ExitCode": 137,
            "OOMKilled": True,
            "Dead": False,
            "StartedAt": "2026-10-15T00:00:00Z",
            "FinishedAt": "2026-10-15T01:00:00Z",
            "Pid": 0,
        }).encode("utf-8")

        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        mock_proc.communicate.return_value = (fake_state, b"")
        mock_exec.return_value = mock_proc

        cinfo = await self.mgr.inspect_container("rapidalert_vllm_0")
        self.assertTrue(cinfo["exists"])
        self.assertFalse(cinfo["running"])
        self.assertEqual(cinfo["status"], "exited")
        self.assertEqual(cinfo["exit_code"], 137)
        self.assertTrue(cinfo["oom_killed"])

    @patch("asyncio.create_subprocess_exec")
    async def test_restart_container_success(self, mock_exec):
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        mock_proc.communicate.return_value = (b"", b"")
        mock_exec.return_value = mock_proc

        ok, msg = await self.mgr.restart_container("rapidalert_vllm_0")
        self.assertTrue(ok)
        self.assertIn("restarted successfully", msg)
        self.assertEqual(len(self.mgr._restart_history["rapidalert_vllm_0"]), 1)

    @patch("asyncio.create_subprocess_exec")
    async def test_launch_runs_the_start_script_with_the_settings_directory(self, mock_exec):
        """Step 12: the start script gets the path resolver's settings directory, as `models ensure`
        gives it, and the rest of this process's environment (nothing really runs here)."""
        from backend.core import paths
        mock_proc = AsyncMock()
        mock_proc.returncode = 0
        mock_proc.communicate.return_value = (b"stub-id\n", b"")
        mock_exec.return_value = mock_proc

        ok, _msg = await self.mgr.launch_container_from_config(1, {"url": "http://localhost:18001"})
        self.assertTrue(ok)
        args, kwargs = mock_exec.call_args
        self.assertEqual(list(args), [str(paths.scripts_dir() / "start_vllm.sh"), "1"])
        self.assertEqual(kwargs["env"]["RAPIDALERT_CONFIG_DIR"], str(paths.config_dir()))
        self.assertEqual({k: v for k, v in kwargs["env"].items() if k != "RAPIDALERT_CONFIG_DIR"},
                         {k: v for k, v in os.environ.items() if k != "RAPIDALERT_CONFIG_DIR"})


class TestWatchdogContainerSelfHealing(unittest.IsolatedAsyncioTestCase):
    async def test_audit_and_heal_crashed_container(self):
        # Mock dependencies
        camera_manager = MagicMock()
        camera_manager.get_active_cameras.return_value = []
        camera_manager.get_config.return_value = {}

        frame_store = MagicMock()
        ws_manager = MagicMock()
        storage = MagicMock()

        vlm_pool = MagicMock()
        vlm_pool.get_stats.return_value = [
            {"url": "http://localhost:8000", "healthy": True},
            {"url": "http://localhost:8001", "healthy": False},
        ]

        emailer = MagicMock()
        emailer.send_container_crash_alert.return_value = True

        container_mgr = MagicMock()
        container_mgr._get_sys_config.return_value = {
            "vllm_endpoints": [
                {"url": "http://localhost:8000", "container_name": "rapidalert_vllm_0", "mig_uuid": "MIG-0", "sm_count": 12},
                {"url": "http://localhost:8001", "container_name": "rapidalert_vllm_1", "mig_uuid": "MIG-1", "sm_count": 6},
            ]
        }
        # rapidalert_vllm_0 is running fine
        # rapidalert_vllm_1 has crashed with OOM
        async def mock_inspect(name):
            if name == "rapidalert_vllm_0":
                return {"exists": True, "running": True, "status": "running", "oom_killed": False, "exit_code": 0}
            else:
                return {"exists": True, "running": False, "status": "exited", "oom_killed": True, "exit_code": 137}

        container_mgr.inspect_container = AsyncMock(side_effect=mock_inspect)
        container_mgr.can_restart.return_value = (True, "OK")
        container_mgr.restart_container = AsyncMock(return_value=(True, "Restarted OK"))
        container_mgr.get_container_logs = AsyncMock(return_value="CUDA out of memory error in vLLM core")
        container_mgr.get_hardware_telemetry.return_value = {"ram_status": "30 GB free", "swap_status": "0 GB", "gpu_status": "Thor 58C"}
        container_mgr.get_solving_tools_guide.return_value = {"Restart": "./run.sh"}
        container_mgr.warmup_grace_seconds = 180.0
        container_mgr.get_stats.return_value = {"total_restarts": {"rapidalert_vllm_1": 1}}

        watchdog = SystemWatchdog(
            camera_manager=camera_manager,
            frame_store=frame_store,
            vlm_pool=vlm_pool,
            ws_manager=ws_manager,
            storage=storage,
            watchdog_emailer=emailer,
            container_mgr=container_mgr,
        )

        await watchdog._audit_and_heal_containers()

        # Check that restart was called for rapidalert_vllm_1
        container_mgr.restart_container.assert_awaited_once_with("rapidalert_vllm_1")
        # Check that container crash email was dispatched
        emailer.send_container_crash_alert.assert_called_once()
        call_kwargs = emailer.send_container_crash_alert.call_args[1]
        self.assertEqual(call_kwargs["container_name"], "rapidalert_vllm_1")
        self.assertEqual(call_kwargs["port"], 8001)
        self.assertIn("OOM Killed", call_kwargs["crash_reason"])
        self.assertEqual(call_kwargs["container_logs"], "CUDA out of memory error in vLLM core")
        self.assertIn("Restart", call_kwargs["solving_tools"])

    async def test_audit_resolves_when_container_recovers(self):
        camera_manager = MagicMock()
        frame_store = MagicMock()
        ws_manager = MagicMock()
        storage = MagicMock()

        vlm_pool = MagicMock()
        # Both healthy now
        vlm_pool.get_stats.return_value = [
            {"url": "http://localhost:8000", "healthy": True},
            {"url": "http://localhost:8001", "healthy": True},
        ]

        emailer = MagicMock()
        container_mgr = MagicMock()
        container_mgr._get_sys_config.return_value = {
            "vllm_endpoints": [
                {"url": "http://localhost:8001", "container_name": "rapidalert_vllm_1", "mig_uuid": "MIG-1", "sm_count": 6},
            ]
        }
        container_mgr.inspect_container = AsyncMock(return_value={
            "exists": True, "running": True, "status": "running", "oom_killed": False, "exit_code": 0
        })
        container_mgr.get_stats.return_value = {}

        watchdog = SystemWatchdog(
            camera_manager=camera_manager,
            frame_store=frame_store,
            vlm_pool=vlm_pool,
            ws_manager=ws_manager,
            storage=storage,
            watchdog_emailer=emailer,
            container_mgr=container_mgr,
        )
        # Mark as previously crashed
        watchdog._container_crashes_active["rapidalert_vllm_1"] = True

        await watchdog._audit_and_heal_containers()

        # Should be resolved
        self.assertFalse(watchdog._container_crashes_active["rapidalert_vllm_1"])
        emailer.send_resolution_alert.assert_called_once()
        self.assertIn("rapidalert_vllm_1", emailer.send_resolution_alert.call_args[1]["title"])

    async def test_watchdog_never_kills_running_or_inspect_timeout_container(self):
        """Validates that running containers and inspect_timeouts are never killed or restarted by watchdog."""
        camera_manager = MagicMock()
        frame_store = MagicMock()
        ws_manager = MagicMock()
        storage = MagicMock()
        vlm_pool = MagicMock()
        # Shard is reported temporarily unhealthy or busy
        vlm_pool.get_stats.return_value = [
            {"url": "http://localhost:8000", "healthy": False},
        ]
        emailer = MagicMock()
        container_mgr = MagicMock()
        container_mgr._get_sys_config.return_value = {
            "vllm_endpoints": [
                {"url": "http://localhost:8000", "container_name": "rapidalert_vllm_0", "mig_uuid": "MIG-0", "sm_count": 12},
            ]
        }
        # Docker says container is running, or inspect_timeout occurred
        container_mgr.inspect_container = AsyncMock(return_value={
            "exists": True, "running": True, "status": "inspect_timeout", "oom_killed": False, "exit_code": 0, "uptime_sec": 3600.0
        })
        container_mgr.restart_container = AsyncMock()

        watchdog = SystemWatchdog(
            camera_manager=camera_manager,
            frame_store=frame_store,
            vlm_pool=vlm_pool,
            ws_manager=ws_manager,
            storage=storage,
            watchdog_emailer=emailer,
            container_mgr=container_mgr,
        )

        await watchdog._audit_and_heal_containers()

        # Under no circumstance should restart_container be called on running/timeout container!
        container_mgr.restart_container.assert_not_called()

    async def test_staggered_6_day_maintenance_cycle(self):
        """Validates 6-day maintenance recycle, single-container-at-a-time, and 1-hour stagger lock."""
        camera_manager = MagicMock()
        frame_store = MagicMock()
        ws_manager = MagicMock()
        storage = MagicMock()
        vlm_pool = MagicMock()
        # Both shards currently healthy
        vlm_pool.get_stats.return_value = [
            {"url": "http://localhost:8000", "healthy": True},
            {"url": "http://localhost:8001", "healthy": True},
        ]
        emailer = MagicMock()
        container_mgr = MagicMock()
        container_mgr._get_sys_config.return_value = {
            "maintenance_restart_enabled": True,
            "maintenance_restart_interval_days": 6,
            "maintenance_stagger_delay_sec": 3600,
            "vllm_endpoints": [
                {"url": "http://localhost:8000", "container_name": "rapidalert_vllm_0", "mig_uuid": "MIG-0", "sm_count": 12},
                {"url": "http://localhost:8001", "container_name": "rapidalert_vllm_1", "mig_uuid": "MIG-1", "sm_count": 6},
            ]
        }
        # Both have 6.1 days of uptime (6.1 * 86400 = 527040s)
        async def mock_inspect(name):
            return {
                "exists": True, "running": True, "status": "running", "oom_killed": False,
                "exit_code": 0, "uptime_sec": 527040.0, "started_at": "2026-10-10T00:00:00Z"
            }

        container_mgr.inspect_container = AsyncMock(side_effect=mock_inspect)
        container_mgr.restart_container = AsyncMock(return_value=(True, "Restarted OK"))

        watchdog = SystemWatchdog(
            camera_manager=camera_manager,
            frame_store=frame_store,
            vlm_pool=vlm_pool,
            ws_manager=ws_manager,
            storage=storage,
            watchdog_emailer=emailer,
            container_mgr=container_mgr,
        )

        # 1. First cycle: Only ONE container (rapidalert_vllm_0) should be restarted for maintenance
        await watchdog._audit_and_heal_containers()
        container_mgr.restart_container.assert_awaited_once_with("rapidalert_vllm_0", timeout_sec=15)
        self.assertEqual(watchdog._maintenance_in_progress, "rapidalert_vllm_0")
        emailer.send_critical_alert.assert_called_once()
        self.assertIn("MAINTENANCE_rapidalert_vllm_0", emailer.send_critical_alert.call_args[1]["event_type"])

        # 2. Second cycle (container 0 recovers and becomes healthy)
        container_mgr.restart_container.reset_mock()
        emailer.send_critical_alert.reset_mock()
        await watchdog._audit_and_heal_containers()

        # Maintenance completed for 0; stagger lock engaged
        self.assertIsNone(watchdog._maintenance_in_progress)
        self.assertIn("rapidalert_vllm_0", watchdog._maintenance_healthy_since)

        # 3. Third cycle (simulating 10 minutes later: container 1 is still locked because < 1 hour has elapsed)
        container_mgr.restart_container.reset_mock()
        await watchdog._audit_and_heal_containers()
        # Container 1 should NOT be restarted yet
        container_mgr.restart_container.assert_not_called()

        # 4. Fourth cycle (fast forward 3605s past the 1-hour stagger delay)
        watchdog._maintenance_healthy_since["rapidalert_vllm_0"] -= 3605.0
        await watchdog._audit_and_heal_containers()
        # Now container 1 can safely undergo maintenance!
        container_mgr.restart_container.assert_awaited_once_with("rapidalert_vllm_1", timeout_sec=15)
        self.assertEqual(watchdog._maintenance_in_progress, "rapidalert_vllm_1")


# ══════════════════════════════════════════════════════════════════════════════
#  Incident mails: one when a container goes down, one if it cannot be recovered,
#  one when it is serving again - and nothing in between.
# ══════════════════════════════════════════════════════════════════════════════

SLICE_FAULT_LOG = (
    "(EngineCore pid=83) ERROR 11-23 05:13:42 [core.py:1108] EngineCore failed to start.\n"
    "(EngineCore pid=83) torch.AcceleratorError: CUDA error: CUDA-capable device(s) is/are busy or unavailable\n"
    "(APIServer pid=43) RuntimeError: Engine core initialization failed. See root cause above. Failed core proc(s): {}\n"
)


def _make_watchdog(healthy_ref, inspect_ref, state_path=None, diagnose=None):
    """A watchdog with one configured container whose health / docker state the test controls."""
    vlm_pool = MagicMock()
    vlm_pool.get_stats.side_effect = lambda: [{"url": "http://localhost:8001", "healthy": healthy_ref["v"]}]
    emailer = MagicMock()
    container_mgr = MagicMock()
    container_mgr._get_sys_config.return_value = {
        "vllm_endpoints": [{"url": "http://localhost:8001", "container_name": "rapidalert_vllm_1", "mig_uuid": "MIG-1", "sm_count": 6}]
    }
    container_mgr.inspect_container = AsyncMock(side_effect=lambda name: dict(inspect_ref["v"]))
    container_mgr.can_restart.return_value = (True, "OK")
    container_mgr.restart_container = AsyncMock(return_value=(True, "Container restarted successfully"))
    container_mgr.get_container_logs = AsyncMock(return_value=SLICE_FAULT_LOG)
    container_mgr.get_hardware_telemetry.return_value = {"ram_status": "60 GB free", "gpu_status": "Thor 60C"}
    container_mgr.get_solving_tools_guide.return_value = {"Logs": "docker logs rapidalert_vllm_1"}
    container_mgr.diagnose_crash = diagnose or ContainerManager().diagnose_crash
    watchdog = SystemWatchdog(
        camera_manager=MagicMock(), frame_store=MagicMock(), vlm_pool=vlm_pool, ws_manager=MagicMock(),
        storage=MagicMock(), watchdog_emailer=emailer, container_mgr=container_mgr,
        incident_state_path=state_path,
    )
    return watchdog, emailer, container_mgr


EXITED = {"exists": True, "running": False, "status": "exited", "oom_killed": False, "exit_code": 1}
RUNNING = {"exists": True, "running": True, "status": "running", "oom_killed": False, "exit_code": 0}


class TestContainerIncidentMails(unittest.IsolatedAsyncioTestCase):
    async def test_crash_loop_sends_two_mails_not_one_per_restart(self):
        healthy, inspect = {"v": False}, {"v": EXITED}
        watchdog, emailer, mgr = _make_watchdog(healthy, inspect)
        with patch("backend.services.watchdog.error_tracker") as tracker:
            for _ in range(40):                      # 10 minutes of 15-second audits, container never comes back
                await watchdog._audit_and_heal_containers()

        stages = [c.kwargs["stage"] for c in emailer.send_container_crash_alert.call_args_list]
        self.assertEqual(stages, ["down", "unrecovered"])
        self.assertEqual(mgr.restart_container.await_count, SystemWatchdog.MAX_FAST_ATTEMPTS)
        emailer.send_resolution_alert.assert_not_called()
        # The cause read from the log is in the first mail, with the right advice
        first = emailer.send_container_crash_alert.call_args_list[0].kwargs
        self.assertIn("GPU slice cannot be used", first["diagnosis"]["cause"])
        self.assertIn("recreate_gpu_slice.sh", first["diagnosis"]["advice"])
        self.assertFalse(first["diagnosis"]["restart_can_fix"])
        self.assertNotIn("success", first["action_taken"].lower())
        # Nothing is logged as CRITICAL (CRITICAL errors are mailed a second time by the error tracker)
        self.assertTrue(all(c.kwargs.get("severity") != "CRITICAL" for c in tracker.capture_error.call_args_list))

    async def test_recovery_mail_only_when_the_model_answers(self):
        healthy, inspect = {"v": False}, {"v": EXITED}
        watchdog, emailer, mgr = _make_watchdog(healthy, inspect)
        await watchdog._audit_and_heal_containers()          # goes down -> "down" mail, restart started
        inspect["v"] = RUNNING                                # container is up but still loading its model
        for _ in range(10):
            await watchdog._audit_and_heal_containers()
        emailer.send_resolution_alert.assert_not_called()     # running is not recovered
        healthy["v"] = True                                   # now the model answers
        await watchdog._audit_and_heal_containers()
        await watchdog._audit_and_heal_containers()
        emailer.send_resolution_alert.assert_called_once()
        kw = emailer.send_resolution_alert.call_args.kwargs
        self.assertTrue(kw["force"])
        self.assertIn("Was down for", kw["details"])
        self.assertIn("GPU slice cannot be used", kw["details"]["Diagnosed cause of the failure"])
        self.assertEqual(emailer.send_container_crash_alert.call_count, 1)
        self.assertEqual(watchdog._container_incidents, {})

    async def test_open_incident_survives_a_backend_restart(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "incidents.json"
            healthy, inspect = {"v": False}, {"v": EXITED}
            w1, e1, _ = _make_watchdog(healthy, inspect, state_path=path)
            await w1._audit_and_heal_containers()
            self.assertEqual(e1.send_container_crash_alert.call_count, 1)
            self.assertTrue(path.exists())

            # "Backend restart": a new watchdog reads the record; the container is still down
            w2, e2, _ = _make_watchdog(healthy, inspect, state_path=path)
            self.assertIn("rapidalert_vllm_1", w2._container_incidents)
            await w2._audit_and_heal_containers()
            self.assertEqual([c.kwargs["stage"] for c in e2.send_container_crash_alert.call_args_list], [])  # no second "down" mail

            # Another restart, and now it serves: the "serving again" mail is not lost
            healthy["v"], inspect["v"] = True, RUNNING
            w3, e3, _ = _make_watchdog(healthy, inspect, state_path=path)
            await w3._audit_and_heal_containers()
            e3.send_resolution_alert.assert_called_once()
            self.assertEqual(json.loads(path.read_text()), {})

    async def test_reminder_only_after_hours(self):
        healthy, inspect = {"v": False}, {"v": EXITED}
        watchdog, emailer, _ = _make_watchdog(healthy, inspect)
        for _ in range(8):
            await watchdog._audit_and_heal_containers()
        self.assertEqual(emailer.send_container_crash_alert.call_count, 2)
        watchdog._container_incidents["rapidalert_vllm_1"]["last_mail_wall"] -= SystemWatchdog.REMINDER_SEC + 1
        await watchdog._audit_and_heal_containers()
        await watchdog._audit_and_heal_containers()
        self.assertEqual([c.kwargs["stage"] for c in emailer.send_container_crash_alert.call_args_list],
                         ["down", "unrecovered", "reminder"])


class TestCrashDiagnosis(unittest.TestCase):
    def setUp(self):
        self.mgr = ContainerManager()

    def test_known_causes(self):
        cases = [
            (SLICE_FAULT_LOG, {}, "GPU slice cannot be used", False),
            ("RuntimeError: No CUDA GPUs are available", {}, "cannot see any GPU slice", False),
            ("INFO Available KV cache memory: -5.95 GiB\nValueError: No available memory for the cache blocks", {}, "cache", True),
            ("torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 2 GiB", {}, "ran out of GPU memory", True),
            ("anything", {"oom_killed": True, "exit_code": 137}, "ran out of memory", True),
        ]
        for log, cinfo, expect, restart_ok in cases:
            d = self.mgr.diagnose_crash(log, cinfo)
            self.assertIn(expect, d["cause"], log)
            self.assertEqual(d["restart_can_fix"], restart_ok, log)
            self.assertTrue(d["advice"])

    def test_unknown_cause_is_quoted_not_invented(self):
        d = self.mgr.diagnose_crash("INFO starting\nKeyError: 'weird thing'\nRuntimeError: Engine core initialization failed.", {"exit_code": 1})
        self.assertIn("not identified", d["cause"])
        self.assertIn("KeyError: 'weird thing'", d["evidence"])
        stopped = self.mgr.diagnose_crash("INFO: Application startup complete.", {"exit_code": 143, "exists": True})
        self.assertIn("stopped from outside", stopped["cause"])
        self.assertTrue(stopped["restart_can_fix"])
        d2 = self.mgr.diagnose_crash("INFO only", {"exit_code": 3})
        self.assertIn("not identified", d2["cause"].lower())
        self.assertEqual(d2["evidence"], "")


class TestEmailerDelivery(unittest.TestCase):
    def _emailer(self, tmp):
        from backend.services.watchdog_emailer import WatchdogEmailer
        return WatchdogEmailer(db_path=Path(tmp) / "t.db", config_path=Path(tmp) / "none.json")

    def test_mail_is_retried_until_the_network_is_up(self):
        import tempfile
        from email.message import EmailMessage
        with tempfile.TemporaryDirectory() as tmp:
            em = self._emailer(tmp)
            em._SEND_RETRY_DELAYS = (0, 0, 0)
            calls = {"n": 0}

            class FakeSMTP:
                def __init__(self, *a, **k):
                    calls["n"] += 1
                    if calls["n"] < 3:
                        raise OSError("[Errno -3] Temporary failure in name resolution")
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def ehlo(self): pass
                def starttls(self): pass
                def login(self, *a): pass
                def send_message(self, m): pass

            with patch("backend.services.watchdog_emailer.smtplib.SMTP", FakeSMTP):
                self.assertTrue(em._smtp_send(EmailMessage(), "a@b", "pw", ok_msg="ok", fail_msg="fail"))
            self.assertEqual(calls["n"], 3)

    def test_repeating_fault_mails_grow_apart(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            em = self._emailer(tmp)
            sent = []
            em._send_critical_alert_sync = lambda *a: sent.append(a)
            clock = {"t": 1000.0}
            with patch("backend.services.watchdog_emailer.time.monotonic", lambda: clock["t"]), \
                 patch("backend.services.watchdog_emailer.threading.Thread") as thread:
                thread.side_effect = lambda target, args, **k: MagicMock(start=lambda: target(*args))
                times = []
                for minute in range(0, 181):              # the same fault every minute for 3 hours
                    clock["t"] = 1000.0 + minute * 60
                    if em.send_critical_alert("CRITICAL_FAULT", "Critical Fault in X", "boom"):
                        times.append(minute)
            self.assertEqual(times, [0, 10, 30, 70, 150])   # waits of 10, 20, 40, 80 minutes
            self.assertIn("Repeats since the last mail", sent[1][3])

    def test_startup_mail_waits_for_the_clock_and_uses_boot_id(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            em = self._emailer(tmp)
            em.state_file.write_text(json.dumps({"status": "RUNNING", "pid": 1, "last_heartbeat": time.time() - 7200,
                                                 "last_heartbeat_str": "earlier", "host_boot_ts": 1.0, "boot_id": "previous-boot"}))
            sent = []
            em.send_critical_alert = lambda **kw: sent.append(kw)
            answers = iter([False, False, True])
            with patch.object(type(em), "_clock_synced", staticmethod(lambda: next(answers, True))), \
                 patch("backend.services.watchdog_emailer.time.sleep", lambda s: None), \
                 patch("backend.services.watchdog_emailer.threading.Thread") as thread:
                thread.side_effect = lambda target, args, **k: MagicMock(start=lambda: target(*args))
                em.check_and_alert_prior_crash()
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["event_type"], "POWER_OUTAGE_RECOVERY")     # different boot id = the host restarted
            self.assertIn("2h", sent[0]["details"]["Estimated Downtime"])
            self.assertEqual(json.loads(em.state_file.read_text())["boot_id"], em.get_boot_id())

            # Same boot id next time = only the service restarted, even if the stored boot TIME is nonsense
            sent.clear()
            state = json.loads(em.state_file.read_text()); state["host_boot_ts"] = 1.0
            em.state_file.write_text(json.dumps(state))
            with patch("backend.services.watchdog_emailer.threading.Thread") as thread:
                thread.side_effect = lambda target, args, **k: MagicMock(start=lambda: target(*args))
                em.check_and_alert_prior_crash()
            self.assertEqual(sent[0]["event_type"], "UNEXPECTED_CRASH_RECOVERY")




class TestCameraChecks(unittest.TestCase):
    """Stale and never-connected cameras: warnings that do not flood, and a blackout mail that fires again."""

    def setUp(self):
        self.ages = {}
        self.cams = [f"CAM{i}" for i in range(10)]
        cm, fs = MagicMock(), MagicMock()
        cm.get_active_cameras.side_effect = lambda: list(self.cams)
        fs.get_frame_age.side_effect = lambda c: self.ages.get(c, 0.5)
        self.emailer = MagicMock()
        self.w = SystemWatchdog(camera_manager=cm, frame_store=fs, vlm_pool=MagicMock(), ws_manager=MagicMock(),
                                storage=MagicMock(), watchdog_emailer=self.emailer, container_mgr=MagicMock())
        self.t0 = self.w._start_time
        patcher = patch("backend.services.watchdog.error_tracker")
        self.errors = patcher.start()
        self.addCleanup(patcher.stop)

    def warned(self):
        return [c.kwargs["camera"] for c in self.errors.capture_error.call_args_list]

    def test_stale_camera_is_warned_about_once_and_then_hourly(self):
        self.ages["CAM0"] = 40.0
        for minute in range(0, 60):      # minute 60 would sit exactly on the 3600 s edge: float rounding decides
            self.w._check_cameras(self.t0 + 1000 + 60 * minute)
        self.assertEqual(self.warned(), ["CAM0"])                       # not once a minute
        self.w._check_cameras(self.t0 + 1000 + 3601)
        self.assertEqual(self.warned(), ["CAM0", "CAM0"])
        self.ages["CAM0"] = 0.5                                         # back, then gone again: warned at once
        self.w._check_cameras(self.t0 + 5000)
        self.ages["CAM0"] = 40.0
        self.w._check_cameras(self.t0 + 5015)
        self.assertEqual(self.warned(), ["CAM0", "CAM0", "CAM0"])

    def test_camera_that_never_sent_a_frame_counts_after_two_minutes(self):
        self.ages["CAM3"] = None
        self.w._check_cameras(self.t0 + 60)
        self.assertEqual(self.warned(), [])                             # still connecting
        self.w._check_cameras(self.t0 + 130)
        self.assertEqual(self.warned(), ["CAM3"])
        self.assertIn("130.0s", self.errors.capture_error.call_args.kwargs["message"])

    def test_all_cameras_never_connected_after_a_start_sends_the_blackout_mail(self):
        for c in self.cams:
            self.ages[c] = None
        self.w._check_cameras(self.t0 + 100)
        self.emailer.send_critical_alert.assert_not_called()
        self.w._check_cameras(self.t0 + 125)
        self.emailer.send_critical_alert.assert_called_once()

    def test_blackout_ends_after_five_steady_minutes_and_is_reported_again(self):
        for c in self.cams[:6]:
            self.ages[c] = 40.0
        self.w._check_cameras(self.t0 + 1000)
        self.assertEqual(self.emailer.send_critical_alert.call_count, 1)
        for c in self.cams[1:6]:                                        # five come back, one stays down for days
            self.ages[c] = 0.5
        self.w._check_cameras(self.t0 + 1015)
        self.w._check_cameras(self.t0 + 1200)
        self.emailer.send_resolution_alert.assert_not_called()          # not yet steady for five minutes
        self.w._check_cameras(self.t0 + 1320)
        self.emailer.send_resolution_alert.assert_called_once()
        details = self.emailer.send_resolution_alert.call_args.kwargs
        self.assertIn("9 of 10", details["title"])
        self.assertEqual(details["details"]["Still down"], "CAM0")
        for c in self.cams[:6]:                                         # a second blackout is mailed again
            self.ages[c] = 40.0
        self.w._check_cameras(self.t0 + 2000)
        self.assertEqual(self.emailer.send_critical_alert.call_count, 2)

    def test_count_bouncing_around_the_level_gives_one_mail_not_a_pair_each_time(self):
        for step in range(20):                                          # 6 down, 4 down, 6 down ... every 30 s
            down = 6 if step % 2 == 0 else 4
            for i, c in enumerate(self.cams):
                self.ages[c] = 40.0 if i < down else 0.5
            self.w._check_cameras(self.t0 + 1000 + 30 * step)
        self.assertEqual(self.emailer.send_critical_alert.call_count, 1)
        self.emailer.send_resolution_alert.assert_not_called()

    def test_camera_added_later_gets_its_own_two_minutes(self):
        self.w._check_cameras(self.t0 + 100)                            # every camera has frames
        self.cams.append("NEW")                                         # added days later, still connecting
        self.ages["NEW"] = None
        self.w._check_cameras(self.t0 + 500000)
        self.w._check_cameras(self.t0 + 500100)
        self.assertEqual(self.warned(), [])
        self.w._check_cameras(self.t0 + 500125)
        self.assertEqual(self.warned(), ["NEW"])
        self.assertIn("125.0s", self.errors.capture_error.call_args.kwargs["message"])
        self.ages["NEW"] = 0.5                                          # it connects: forgotten
        self.w._check_cameras(self.t0 + 500200)
        self.assertNotIn("NEW", self.w._no_frame_since)


if __name__ == "__main__":
    unittest.main()
