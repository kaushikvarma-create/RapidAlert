"""The selftest profile: the only second backend process allowed on the production machine.

build_selftest() builds only what the pipeline from a camera frame to a stored, broadcast alert needs:
a synthetic camera source (CameraManager's capture factory), the real model pool pointed at the fake
model server on the loopback address (backend/app/fakes/fake_vlm.py, started by the selftest), the
drift trigger on device 'cpu', a file mailer, and the stores, all under a temporary RAPIDALERT_HOME
that the selftest made itself. It builds no watchdog, diagnostics, network service, MediaMTX, black box,
container manager or report schedule; WhatsApp is not wired and the ticket sender stays off because
its settings file is absent. backend/app/lifecycle.py holds its start and stop lists.

Refuses to build (SystemExit) when the home is not a marked selftest home, when any location of the
path resolver lies outside it, when a model endpoint is not a loopback address or uses a port of the
live system, or when the trigger is told to use anything but the CPU.

Everything is imported inside the function; nothing happens at import.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from backend.app.guard import HOME_VARIABLE, LIVE_PORTS, SELFTEST_MARKER
from backend.app.lifecycle import SELFTEST

DINO_DEVICE_VARIABLE = "RAPIDALERT_DINO_DEVICE"
_BUILT: Dict[str, Any] = {}          # what build_selftest() built, for the selftest's own checks (same process)


def built() -> Optional[Any]:
    """The Services of the selftest profile built in this process, or None."""
    return _BUILT.get("services")


def _refuse(why: str) -> None:
    raise SystemExit(f"[RapidAlert] Selftest refused: {why}. Nothing was built.")


def check_home(environ: Optional[Dict[str, str]] = None) -> Path:
    """The marked selftest home; every location of the path resolver and the working directory lie inside it."""
    from backend.core import paths

    environ = dict(os.environ if environ is None else environ)
    home = Path(environ.get(HOME_VARIABLE) or "")
    if not str(home) or not (home / SELFTEST_MARKER).is_file():
        _refuse(f"{HOME_VARIABLE} is not a home the selftest made (no {SELFTEST_MARKER})")
    for name in ("config_dir", "data_dir", "log_dir", "env_file", "run_dir", "clips_dir", "database_path"):
        if not paths.is_inside(getattr(paths, name)(), home):
            _refuse(f"{name} resolves outside the selftest home")
    if not paths.is_inside(paths.working_dir(), home):
        _refuse("the working directory is not the selftest home")
    return home


def check_endpoints(endpoints: list) -> None:
    """Every model endpoint is a loopback address on a port that is not one of the live system's."""
    import ipaddress

    if not endpoints:
        _refuse("no model endpoint is configured")
    for ep in endpoints:
        url = urlsplit(str(ep.get("url", "")))
        try:
            loopback = ipaddress.ip_address(url.hostname or "").is_loopback
        except ValueError:
            loopback = False
        if not loopback or url.port is None or url.port in LIVE_PORTS:
            _refuse("a model endpoint is not the local fake model server")


def build_selftest() -> Any:
    from backend.app.container import Services
    from backend.app.crash_logging import install_crash_logging
    from backend.app.fakes import synthetic_camera
    from backend.app.fakes.file_mailer import FileMailer
    from backend.core.config import (
        CAMERAS_CONFIG_PATH,
        DATA_DIR,
        DATABASE_PATH,
        PROMPTS_CONFIG_PATH,
        SYSTEM_CONFIG_PATH,
        config_manager,
    )
    from backend.core.error_tracker import error_tracker
    from backend.services.alert_engine import AlertEngine
    from backend.services.auth_service import AuthService
    from backend.services.camera_manager import CameraManager
    from backend.services.frame_store import FrameStore
    from backend.services.prompt_manager import PromptManager
    from backend.services.result_store import ResultStore
    from backend.services.scene_trigger import SceneTriggerEngine
    from backend.services.scheduler import DeadlineScheduler
    from backend.services.storage import StorageManager
    from backend.services.vlm_client import VLMPool
    from backend.services.ws_manager import WSManager

    home = check_home()
    if (os.environ.get(DINO_DEVICE_VARIABLE) or "cpu").lower() != "cpu":
        _refuse(f"{DINO_DEVICE_VARIABLE} must be cpu (or unset) for the selftest")

    sys_cfg = config_manager.get()
    config_manager.finish_start()
    endpoints = [ep.model_dump() for ep in sys_cfg.vllm_endpoints]
    check_endpoints(endpoints)

    # Same constructors and arguments as the production wiring (backend/app/container.py) where a part is built.
    frame_store = FrameStore(sys_cfg.frame_width, sys_cfg.jpeg_quality)
    camera_manager = CameraManager(CAMERAS_CONFIG_PATH, frame_store, capture_factory=synthetic_camera.capture_factory)
    vlm_pool = VLMPool(endpoints)
    result_store = ResultStore()
    alert_engine = AlertEngine()
    ws_manager = WSManager()
    storage = StorageManager(DATABASE_PATH)
    auth_service = AuthService(DATABASE_PATH)
    watchdog_emailer = FileMailer(
        DATA_DIR / "outbox",
        db_path=DATABASE_PATH,
        config_path=SYSTEM_CONFIG_PATH,
        camera_manager=camera_manager,
        frame_store=frame_store,
        vlm_pool=vlm_pool,
    )
    prompt_manager = PromptManager(
        PROMPTS_CONFIG_PATH,
        cameras_config_provider=camera_manager.get_config,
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
    error_tracker.set_broadcaster(ws_manager.broadcast)
    error_tracker.set_watchdog_emailer(watchdog_emailer)

    scene_trigger = SceneTriggerEngine(
        frame_store=frame_store,
        camera_manager=camera_manager,
        on_incident_callback=scheduler.queue_incident,
        broadcast_fn=ws_manager.broadcast,
        alert_engine=alert_engine,
        model_name=sys_cfg.dinov2_model,
        device="cpu",
        default_threshold=sys_cfg.scene_threshold,
        major_threshold=sys_cfg.dino_major_threshold,
        minor_threshold=sys_cfg.dino_minor_threshold,
        semantic_interval=sys_cfg.semantic_interval,
        event_cooldown=sys_cfg.event_cooldown,
    )

    services = Services(
        profile=SELFTEST,
        home=home,
        sys_cfg=sys_cfg,
        frame_store=frame_store,
        camera_manager=camera_manager,
        vlm_pool=vlm_pool,
        result_store=result_store,
        alert_engine=alert_engine,
        ws_manager=ws_manager,
        storage=storage,
        auth_service=auth_service,
        watchdog_emailer=watchdog_emailer,
        prompt_manager=prompt_manager,
        scheduler=scheduler,
        scene_trigger=scene_trigger,
        config_manager=config_manager,
        install_crash_logging=install_crash_logging,
        # not built in this profile (routes that need them answer with an error)
        reporting_service=None,
        network_service=None,
        time_server=None,
        diagnostics=None,
        watchdog=None,
        blackbox=None,
        container_manager=None,
        mediamtx_service=None,
        metrics_loop=None,
    )
    _BUILT["services"] = services
    return services
