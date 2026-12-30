"""Composition root: builds the services of the application.

Step 10 of the restructure moved the construction block of backend/main.py here verbatim:
same constructors, same arguments, same order, and each back-wiring call exactly once
(alert_engine.set_broadcaster, alert_engine.set_notifier, error_tracker.set_broadcaster,
error_tracker.set_watchdog_emailer, error_tracker.set_context_provider, and the two scheduler
attributes). backend/main.py still calls build_services() at import and gives the results the
module names they always had, so every route keeps working.

The profile comes from RAPIDALERT_PROFILE: `production` (the default, today's wiring) or
`selftest` (backend/app/profiles.py: synthetic cameras, a local fake model server, nothing that
touches the host). The four probes are functions of backend/main.py that read its module names
when they are called; the production wiring hands them to the diagnostics and the error log.

Everything is imported inside the functions: importing this module builds and loads nothing.
"""
from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Callable, Mapping, Optional

from backend.app.lifecycle import PRODUCTION, PROFILE_VARIABLE, SELFTEST

PROFILES = (PRODUCTION, SELFTEST)


class Services(SimpleNamespace):
    """What build_services() built, under the names backend/main.py gives them. `profile` says which wiring."""


def profile_from_environment(environ: Optional[Mapping[str, str]] = None) -> str:
    """RAPIDALERT_PROFILE, `production` when it is not set. An unknown name is refused, not guessed."""
    environ = os.environ if environ is None else environ
    profile = environ.get(PROFILE_VARIABLE) or PRODUCTION
    if profile not in PROFILES:
        raise SystemExit(f"[RapidAlert] Not starting: unknown {PROFILE_VARIABLE}={profile!r} "
                         f"(known: {', '.join(PROFILES)}). No camera was opened.")
    return profile


def build_services(profile: Optional[str] = None, *, cameras_online: Callable[[], str],
                   shards_healthy: Callable[[], str], app_state: Callable[[], dict],
                   error_context: Callable[[], dict]) -> Services:
    """The services of `profile` (default: RAPIDALERT_PROFILE, else production)."""
    profile = profile or profile_from_environment()
    if profile == SELFTEST:
        from backend.app.profiles import build_selftest
        return build_selftest()
    if profile != PRODUCTION:
        raise ValueError(f"unknown profile {profile!r}")
    return _build_production(cameras_online, shards_healthy, app_state, error_context)


def _build_production(_diag_cameras_online: Callable[[], str], _diag_shards_healthy: Callable[[], str],
                      _app_state: Callable[[], dict], _error_context: Callable[[], dict]) -> Services:
    """The construction block that stood in backend/main.py, unchanged."""
    from backend.core.config import (
        CAMERAS_CONFIG_PATH,
        DATA_DIR,
        DATABASE_PATH,
        PROMPTS_CONFIG_PATH,
        SYSTEM_CONFIG_PATH,
        config_manager,
    )
    from backend.core.error_tracker import error_tracker
    from backend.app.crash_logging import install_crash_logging

    # Services
    from backend.services.camera_manager import CameraManager
    from backend.services.frame_store import FrameStore
    from backend.services.vlm_client import VLMPool
    from backend.services.prompt_manager import PromptManager
    from backend.services.result_store import ResultStore
    from backend.services.alert_engine import AlertEngine
    from backend.services.scheduler import DeadlineScheduler
    from backend.services.ws_manager import WSManager
    from backend.services.storage import StorageManager
    from backend.services.auth_service import AuthService
    from backend.services.reporting_service import ReportingService
    from backend.services.metrics_monitor import metrics_loop
    from backend.services.scene_trigger import SceneTriggerEngine
    from backend.services.watchdog import SystemWatchdog
    from backend.services.watchdog_emailer import WatchdogEmailer
    from backend.services.whatsapp_notifier import whatsapp_notifier
    from backend.services.blackbox import blackbox
    from backend.services.diagnostics import Diagnostics
    from backend.services.container_manager import container_manager
    from backend.services.mediamtx_service import mediamtx_service
    from backend.services.network_service import NetworkService
    from backend.app.time_sync import build_time_sync
    from backend.app.mail_logs import add_host_records

    sys_cfg = config_manager.get()
    config_manager.finish_start()       # last good copy of config/system.json; a bad file is recorded

    frame_store = FrameStore(sys_cfg.frame_width, sys_cfg.jpeg_quality)
    camera_manager = CameraManager(CAMERAS_CONFIG_PATH, frame_store)
    vlm_pool = VLMPool([ep.model_dump() for ep in sys_cfg.vllm_endpoints])
    result_store = ResultStore()
    alert_engine = AlertEngine()
    ws_manager = WSManager()
    storage = StorageManager(DATABASE_PATH)
    auth_service = AuthService(DATABASE_PATH)
    reporting_service = ReportingService(DATABASE_PATH, SYSTEM_CONFIG_PATH, vlm_pool, frame_store)
    watchdog_emailer = WatchdogEmailer(
        db_path=DATABASE_PATH,
        config_path=SYSTEM_CONFIG_PATH,
        camera_manager=camera_manager,
        frame_store=frame_store,
        vlm_pool=vlm_pool,
    )
    add_host_records(watchdog_emailer)      # the recent logs and programs in the mails
    prompt_manager = PromptManager(
        PROMPTS_CONFIG_PATH,
        cameras_config_provider=camera_manager.get_config,
    )
    network_service = NetworkService(
        config_manager=config_manager,
        broadcaster=ws_manager.broadcast,
        dashboard_port=sys_cfg.dashboard_port,
    )

    scheduler = DeadlineScheduler(
        camera_manager=camera_manager,
        frame_store=frame_store,
        vlm_pool=vlm_pool,
        prompt_manager=prompt_manager,
        result_store=result_store,
        alert_engine=alert_engine,
        initial_concurrency=sys_cfg.initial_concurrency,
        max_concurrency=sys_cfg.max_concurrency,
        broadcast_fn=ws_manager.broadcast,
        storage=storage,
        default_heartbeat_sec=sys_cfg.default_heartbeat_sec,
    )
    scheduler.incident_frames_max_sets = getattr(sys_cfg, "incident_frames_max_sets", 100000)
    scheduler.incident_frames_max_gb = getattr(sys_cfg, "incident_frames_max_gb", 11.5)
    alert_engine.set_broadcaster(ws_manager.broadcast)

    diagnostics = Diagnostics(watchdog_emailer, cameras_online=_diag_cameras_online, shards_healthy=_diag_shards_healthy,
                              app_state=_app_state, log_error=error_tracker.capture_error)
    time_sync = build_time_sync(camera_manager)           # the recorders' clocks follow this machine's
    alert_engine.set_notifier(whatsapp_notifier.notify)   # HIGH alerts to WhatsApp, if config/whatsapp.json enables it
    error_tracker.set_broadcaster(ws_manager.broadcast)
    error_tracker.set_watchdog_emailer(watchdog_emailer)
    error_tracker.set_context_provider(_error_context)

    scene_trigger = SceneTriggerEngine(
        frame_store=frame_store,
        camera_manager=camera_manager,
        on_incident_callback=scheduler.queue_incident,
        broadcast_fn=ws_manager.broadcast,
        alert_engine=alert_engine,
        model_name=sys_cfg.dinov2_model,
        device="auto",
        default_threshold=sys_cfg.scene_threshold,
        major_threshold=sys_cfg.dino_major_threshold,
        minor_threshold=sys_cfg.dino_minor_threshold,
        semantic_interval=sys_cfg.semantic_interval,
        event_cooldown=sys_cfg.event_cooldown,
    )

    watchdog = SystemWatchdog(
        camera_manager=camera_manager,
        frame_store=frame_store,
        vlm_pool=vlm_pool,
        ws_manager=ws_manager,
        storage=storage,
        watchdog_emailer=watchdog_emailer,
        container_mgr=container_manager,
        interval_sec=15.0,
        broadcast_fn=ws_manager.broadcast,
        incident_state_path=DATA_DIR / "watchdog_incidents.json",
    )

    return Services(
        profile=PRODUCTION,
        sys_cfg=sys_cfg,
        frame_store=frame_store,
        camera_manager=camera_manager,
        vlm_pool=vlm_pool,
        result_store=result_store,
        alert_engine=alert_engine,
        ws_manager=ws_manager,
        storage=storage,
        auth_service=auth_service,
        reporting_service=reporting_service,
        watchdog_emailer=watchdog_emailer,
        prompt_manager=prompt_manager,
        network_service=network_service,
        time_sync=time_sync,
        scheduler=scheduler,
        diagnostics=diagnostics,
        scene_trigger=scene_trigger,
        watchdog=watchdog,
        # module singletons, so that the lifecycle lists and backend/main.py reach them through one object
        blackbox=blackbox,
        container_manager=container_manager,
        mediamtx_service=mediamtx_service,
        metrics_loop=metrics_loop,
        config_manager=config_manager,
        install_crash_logging=install_crash_logging,
    )
