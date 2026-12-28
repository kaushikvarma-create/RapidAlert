"""The start list and the stop list of each profile, written out in order.

Moved here from the lifespan function of backend/main.py (step 10 of the restructure). The lists are
literal on purpose: the stop list is NOT the reverse of the start list (the clean-shutdown mark comes
first, the camera streams last), so neither may be derived from the other. tests/golden/lifecycle.json
pins the production lists; tools/contract/routes_from_ast.py reads them from this file (functions
`start_<profile>` and `stop_<profile>`, the services as their first parameter).

`s` is the Services object of backend/app/container.py. The lifespan in backend/main.py calls
start_all() before it yields and stop_all() after, and writes the shutdown record itself.

Nothing happens at import.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, List, Tuple

PRODUCTION = "production"
SELFTEST = "selftest"
PROFILE_VARIABLE = "RAPIDALERT_PROFILE"


class ShutdownState:
    """The one shutdown flag: set first in the stop list, read by the crash hooks and the MJPEG loop."""

    def __init__(self) -> None:
        self.is_shutting_down = False


# ── production ────────────────────────────────────────────────────

async def start_production(s: Any, shutdown: ShutdownState, bg_tasks: List[asyncio.Task],
                           config_sync_loop: Callable) -> float:
    shutdown.is_shutting_down = False
    # ── Startup ─────────────────────────────────────────────────
    t_start = time.monotonic()
    s.install_crash_logging(shutdown)
    # Heat-and-power flight recorder: first thing, so even a start that dies early leaves readings.
    s.blackbox.start()
    # Audit prior crash / unexpected power outage state
    s.watchdog_emailer.check_and_alert_prior_crash()
    s.camera_manager.sync()
    await s.vlm_pool.start()
    await s.scheduler.start()
    s.scene_trigger.start()
    s.watchdog.start()
    s.reporting_service.start()
    s.diagnostics.start()          # machine status mails (boot report, AnyDesk, heat and supply)
    s.mediamtx_service.start(s.camera_manager.get_config())
    bg_tasks.append(asyncio.create_task(s.prompt_manager.watch_loop()))
    bg_tasks.append(asyncio.create_task(config_sync_loop()))
    bg_tasks.append(asyncio.create_task(s.metrics_loop(s.ws_manager.broadcast)))
    await s.network_service.start_watchdog(interval_sec=10.0)
    s.time_server.start()          # the recorders' clocks follow this machine's

    port = s.config_manager.get().dashboard_port
    print(f"\n[RapidAlert] ✅ Dashboard → http://localhost:{port}\n")
    return t_start


async def stop_production(s: Any, shutdown: ShutdownState, bg_tasks: List[asyncio.Task],
                          t_start: float) -> Tuple[float, dict]:
    # ── Shutdown ────────────────────────────────────────────────
    shutdown.is_shutting_down = True
    s.watchdog_emailer.mark_clean_shutdown(reason="Application Shutdown Triggered (Ctrl+C / SIGINT / SIGTERM)")
    await s.ws_manager.close_all()
    uptime = time.monotonic() - t_start
    summary = s.watchdog.get_summary()
    s.watchdog.stop()
    s.reporting_service.stop()
    s.mediamtx_service.stop()
    s.network_service.stop_watchdog()
    s.time_server.stop()
    for task in bg_tasks:
        task.cancel()
    s.scene_trigger.stop()
    await s.scheduler.stop()
    await s.vlm_pool.stop()
    s.camera_manager.stop_all()
    return uptime, summary


# ── selftest (backend/app/profiles.py) ────────────────────────────
# Only what the selftest builds: no black box, watchdog, report schedule, diagnostics, MediaMTX,
# network service, time server or GPU metrics. Nothing here touches the host.

async def start_selftest(s: Any, shutdown: ShutdownState, bg_tasks: List[asyncio.Task],
                         config_sync_loop: Callable) -> float:
    shutdown.is_shutting_down = False
    t_start = time.monotonic()
    s.install_crash_logging(shutdown)
    s.watchdog_emailer.check_and_alert_prior_crash()     # the file mailer: run state in the temporary home
    s.camera_manager.sync()
    await s.vlm_pool.start()
    await s.scheduler.start()
    s.scene_trigger.start()
    bg_tasks.append(asyncio.create_task(s.prompt_manager.watch_loop()))
    bg_tasks.append(asyncio.create_task(config_sync_loop()))
    print(f"\n[RapidAlert] Selftest profile started (home {s.home})\n")
    return t_start


async def stop_selftest(s: Any, shutdown: ShutdownState, bg_tasks: List[asyncio.Task],
                        t_start: float) -> Tuple[float, dict]:
    shutdown.is_shutting_down = True
    s.watchdog_emailer.mark_clean_shutdown(reason="Selftest finished")
    await s.ws_manager.close_all()
    uptime = time.monotonic() - t_start
    summary: dict = {}
    for task in bg_tasks:
        task.cancel()
    s.scene_trigger.stop()
    await s.scheduler.stop()
    await s.vlm_pool.stop()
    s.camera_manager.stop_all()
    return uptime, summary


# ── the lists of the profile the services were built for ──────────

def lists_for(profile: str) -> Tuple[Callable, Callable]:
    if profile == PRODUCTION:
        return start_production, stop_production
    if profile == SELFTEST:
        return start_selftest, stop_selftest
    raise ValueError(f"unknown profile {profile!r}")


async def start_all(s: Any, shutdown: ShutdownState, bg_tasks: List[asyncio.Task], config_sync_loop: Callable) -> float:
    start, _stop = lists_for(s.profile)
    return await start(s, shutdown, bg_tasks, config_sync_loop)


async def stop_all(s: Any, shutdown: ShutdownState, bg_tasks: List[asyncio.Task], t_start: float) -> Tuple[float, dict]:
    _start, stop = lists_for(s.profile)
    return await stop(s, shutdown, bg_tasks, t_start)
