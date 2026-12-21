"""
RapidAlert — FastAPI Backend Application
Serves REST API + WebSocket + Live Telemetry + Static Dashboard Frontend.
"""
from __future__ import annotations

import asyncio
import base64
import faulthandler
import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

import cv2
import numpy as np
import warnings

# Suppress harmless PyTorch/Python 3.12 POSIX semaphore cleanup notice at exit
warnings.filterwarnings("ignore", message=".*resource_tracker.*", category=UserWarning)
os.environ.setdefault("PYTHONWARNINGS", "ignore:resource_tracker:UserWarning")

from pydantic import BaseModel
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Query, Request, Depends, Body
from fastapi.responses import Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from starlette.types import ASGIApp, Receive, Scope, Send

# Stop here, before any service is built, when another backend already runs or a test run imports this
# module: building the services opens every camera stream (see backend/app/guard.py).
from backend.app.guard import ensure_single_instance
ensure_single_instance()

# ── Path setup ─────────────────────────────────────────────────────
# Ensure both backend root and rapidalert root are in python path; the folders come from the
# resolver (backend/core/paths.py, re-exported by config). The runtime folders are made here, now
# that this is the only backend: importing a module no longer makes them.
from backend.core.config import paths
sys.path.insert(0, str(paths.backend_dir()))
sys.path.insert(0, str(paths.code_root()))
paths.ensure_runtime_dirs()

# Centralized configuration & error tracking
from backend.core.config import (
    atomic_write_json,
    CONFIG_DIR,
    DATA_DIR,
    FRONTEND_DIR,
    LOGS_DIR,
    DATABASE_PATH,
    CLIPS_DIR,
    SYSTEM_CONFIG_PATH,
    CAMERAS_CONFIG_PATH,
    PROMPTS_CONFIG_PATH,
    DEFAULT_DASHBOARD_PORT,
    PREVIEW_FRAME_WIDTH,
    PREVIEW_JPEG_QUALITY,
    HIGH_RES_FRAME_WIDTH,
    HIGH_RES_JPEG_QUALITY,
    TEMPORAL_THUMB_WIDTH,
    TEMPORAL_THUMB_QUALITY,
    config_manager,
)
from backend.core.error_tracker import error_tracker
error_tracker.init()        # log handlers, folders and the error_logs table, as importing the package did before
from backend.core import env as env_file
from backend.core.config import load_scanner_config

# Schemas (Request and Response models)
from backend.schemas.requests import (
    CameraBody,
    SystemConfigBody,
    PromptBody,
    TestAlertBody,
    LoginBody,
    SetupAdminBody,
    ChangePasswordBody,
    NetworkConfigBody,
    WifiConnectBody,
)
from backend.schemas.responses import (
    StandardStatusResponse,
    SystemConfigResponse,
    ErrorListResponse,
    ErrorSummaryResponse,
)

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
from backend.services.clip_service import clip_service
from backend.services.blackbox import blackbox, read_sample as blackbox_read_sample
from backend.services.diagnostics import Diagnostics
from backend.services.container_manager import container_manager
from backend.services.mediamtx_service import mediamtx_service, get_safe_cam_slug
from backend.services.network_service import NetworkService
from backend.core.shutdown_logger import log_system_event
from backend.scanner import Login as ScanLogin, ScanService, ScannerDeps, build_router as build_scanner_router
from backend.scanner.api import add_scanned_cameras, known_cameras as scanner_known_cameras


# ══════════════════════════════════════════════════════════════════
#  Singletons Initialization & Security
# ══════════════════════════════════════════════════════════════════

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
prompt_manager = PromptManager(
    PROMPTS_CONFIG_PATH,
    cameras_config_provider=camera_manager.get_config,
)
network_service = NetworkService(
    config_manager=config_manager,
    broadcaster=ws_manager.broadcast,
    dashboard_port=sys_cfg.dashboard_port,
)

security = HTTPBearer(auto_error=False)


async def require_admin(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    request: Request = None,
) -> str:
    """Security guard verifying valid PBKDF2 authenticated session token."""
    token = None
    if credentials:
        token = credentials.credentials
    elif request and "authorization" in request.headers:
        hdr = request.headers.get("authorization", "")
        if hdr.startswith("Bearer "):
            token = hdr[7:]
    elif request and "x-admin-token" in request.headers:
        token = request.headers.get("x-admin-token")

    username = auth_service.validate_session(token) if token else None
    if not username:
        raise HTTPException(
            status_code=401,
            detail="Admin authentication required to access settings and modify configuration",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return username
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


def _diag_cameras_online() -> str:
    cams = [c["name"] for c in camera_manager.get_config() if c.get("enabled", True) and c.get("name")]
    live = [c for c in cams if (lambda age: age is not None and age < 30)(frame_store.get_frame_age(c))]
    dead = [c for c in cams if c not in live]
    return f"{'OK' if not dead else 'PROBLEM'}: {len(live)} of {len(cams)} sending video" + (f" (none from: {', '.join(dead[:8])})" if dead else "")


def _diag_shards_healthy() -> str:
    shards = getattr(vlm_pool, "_shards", [])
    good = sum(1 for s in shards if getattr(s, "healthy", False))
    return f"{'OK' if shards and good == len(shards) else 'PROBLEM'}: {good} of {len(shards)} healthy"


_APP_STARTED_MONO = time.monotonic()
CHECK_OVERDUE_FACTOR = 3.0        # a camera sending video is overdue after this many check intervals...
CHECK_OVERDUE_MIN_EXTRA_SEC = 600.0   # ...and at least this long past one interval


def _app_state() -> dict:
    """
    The application in a dozen numbers: cameras sending video, queue, model containers, and
    whether the routine checks are keeping up. Read by the black box every few seconds (so the
    record of a stop shows what RapidAlert was doing), stored with every logged error, and
    watched by the diagnostics thread, which reports when routine checks stop.
    """
    cams = [c["name"] for c in camera_manager.get_config() if c.get("enabled", True) and c.get("name")]
    live = [c for c in cams if (lambda age: age is not None and age < 30)(frame_store.get_frame_age(c))]
    shards = getattr(vlm_pool, "_shards", [])
    now = time.monotonic()
    intervals = scheduler._heartbeat_intervals()
    default_hb = float(scheduler.default_heartbeat_sec)
    last = scheduler._last_analyzed
    # A camera never checked since the start counts from the start (and the start itself is not a stall).
    age = {c: now - max(last.get(c, 0.0), _APP_STARTED_MONO) for c in live}
    limit = {c: max(CHECK_OVERDUE_FACTOR * intervals.get(c, default_hb),
                    intervals.get(c, default_hb) + CHECK_OVERDUE_MIN_EXTRA_SEC) for c in live}
    overdue = sorted(c for c in live if age[c] > limit[c])
    return {
        "cams": len(cams),
        "cams_live": len(live),
        "cams_dead": [c for c in cams if c not in live][:12],
        "shards": len(shards),
        "shards_ok": sum(1 for sh in shards if getattr(sh, "healthy", False)),
        "workers": scheduler.concurrency,
        "queue": scheduler.queue_depth,
        "in_flight": scheduler.in_flight_count,
        "checked_total": scheduler._total_analyzed,
        "check_interval_s": default_hb,
        "last_check_age_s": int(min(age.values())) if age else None,       # newest check of any live camera
        "oldest_check_age_s": int(max(age.values())) if age else None,     # the live camera waiting longest
        "overdue": overdue[:12],
        "overdue_n": len(overdue),
        "checks_stalled": bool(live) and len(overdue) == len(live),
        "errors_listed": error_tracker.count(),
    }


def _error_context() -> dict:
    """Stored with every logged error (logs/errors.jsonl): the machine and the application at that moment."""
    ctx: dict = {}
    try:
        s = blackbox_read_sample()
        machine = {k: s[k] for k in ("hot", "temp", "fan_rpm", "fan_pwm", "alarms", "oc", "cool", "cpu", "load1",
                                     "procs", "mem_avail_gb", "swap_used_gb", "disk_free_gb", "net", "up", "boot") if k in s}
        machine["supply_v"] = s.get("pwr", {}).get("in_v")
        machine["power_w"] = s.get("pwr", {}).get("in_w")
        ctx["machine"] = machine
    except Exception as e:
        ctx["machine"] = {"error": f"{type(e).__name__}: {e}"}
    try:
        ctx["app"] = _app_state()
    except Exception as e:
        ctx["app"] = {"error": f"{type(e).__name__}: {e}"}
    return ctx


diagnostics = Diagnostics(watchdog_emailer, cameras_online=_diag_cameras_online, shards_healthy=_diag_shards_healthy,
                          app_state=_app_state, log_error=error_tracker.capture_error)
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


# ══════════════════════════════════════════════════════════════════
#  Application Lifespan
# ══════════════════════════════════════════════════════════════════

_bg_tasks = []
_is_shutting_down = False
_crash_file = None                 # kept open for the life of the process (faulthandler writes to it)
CRASH_LOG_PATH = LOGS_DIR / "crash_tracebacks.log"
_CRASH_MARK = "=== RapidAlert backend started"


def _report_previous_native_crash() -> None:
    """If the previous run left a dump in crash_tracebacks.log (it died below Python), log it as an error now."""
    try:
        with open(CRASH_LOG_PATH, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 256 * 1024))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return
    head, mark, after = text.rpartition(_CRASH_MARK)
    if not mark:
        return
    started_line, _, dump = after.partition("\n")
    dump = dump.strip()
    if not dump:
        return
    first = dump.splitlines()[0]
    error_tracker.capture_error(
        message=f"The previous run ({started_line.strip(' =')}) died below Python: {first}. "
                f"Where each thread was: {' | '.join(l.strip() for l in dump.splitlines()[1:14])}"[:1800],
        component="Process",
        effect=f"The backend was killed by a fault in native code and was restarted; full dump in {CRASH_LOG_PATH}",
        severity="ERROR",
        error_type="NativeCrash",
    )


def _install_crash_logging() -> None:
    """
    Route failures that would otherwise only reach the console (or nowhere) into the error log:
    the dashboard's error list, logs/errors.log, logs/errors.jsonl and the error_logs table.

      - a background thread dying on an uncaught exception
      - an asyncio task or callback failing with nobody awaiting it (a background loop that
        stops silently is the "it just stopped and we don't know why" case)
      - an exception nobody caught on the main thread, and one raised where Python cannot
        raise it (inside a destructor or a garbage-collection callback)
      - a crash below Python (segmentation fault, abort, bus error in a video or maths
        library): no exception exists, so where every thread was is dumped to
        logs/crash_tracebacks.log, and the next start logs it as an error
    Unhandled errors inside API requests are covered by _unhandled_api_error below.
    """
    global _crash_file
    try:
        _report_previous_native_crash()
        _crash_file = open(CRASH_LOG_PATH, "a", encoding="utf-8")
        _crash_file.write(f"\n{_CRASH_MARK} {time.strftime('%Y-%m-%d %H:%M:%S')} pid {os.getpid()} ===\n")
        _crash_file.flush()
        faulthandler.enable(file=_crash_file, all_threads=True)
    except Exception as e:
        print(f"[CrashLog] ⚠️ native-crash dumps are not being recorded: {type(e).__name__}: {e}")

    def _main_hook(exc_type, exc, tb):
        if not issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            try:
                error_tracker.capture_exception(
                    exc if exc is not None else exc_type(), component="Process",
                    effect="An exception nobody caught reached the top of the main thread; the backend is going down",
                    severity="ERROR",
                )
            except Exception:
                pass
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = _main_hook

    def _unraisable_hook(unraisable):
        try:
            if unraisable.exc_value is not None and not _is_shutting_down:
                error_tracker.capture_exception(
                    unraisable.exc_value, component="Process",
                    effect=f"Exception where Python could not raise it ({unraisable.err_msg or 'in a destructor or callback'}: "
                           f"{str(unraisable.object)[:120]}); it was ignored",
                    severity="WARNING",
                )
        except Exception:
            pass
        sys.__unraisablehook__(unraisable)

    sys.unraisablehook = _unraisable_hook

    def _thread_hook(args):
        if args.exc_type is SystemExit:
            return
        try:
            error_tracker.capture_exception(
                args.exc_value or args.exc_type(),
                component="Thread",
                effect=f"Background thread '{getattr(args.thread, 'name', '?')}' died on an uncaught exception",
                severity="ERROR",
            )
        except Exception:
            pass
        threading.__excepthook__(args)

    threading.excepthook = _thread_hook

    def _loop_hook(loop, context):
        exc = context.get("exception")
        msg = context.get("message", "asyncio error")
        if isinstance(exc, asyncio.CancelledError) or _is_shutting_down:
            return
        try:
            task = context.get("task") or context.get("future")
            name = task.get_name() if hasattr(task, "get_name") else ""
            effect = f"Background task {name + ' ' if name else ''}failed with nobody handling it: {msg}"
            if exc is not None:
                error_tracker.capture_exception(exc, component="AsyncLoop", effect=effect, severity="ERROR")
            else:
                error_tracker.capture_error(message=msg, component="AsyncLoop", effect=effect, severity="WARNING")
        except Exception:
            pass
        loop.default_exception_handler(context)

    asyncio.get_running_loop().set_exception_handler(_loop_hook)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _is_shutting_down
    _is_shutting_down = False
    # ── Startup ─────────────────────────────────────────────────
    t_start = time.monotonic()
    _install_crash_logging()
    # Heat-and-power flight recorder: first thing, so even a start that dies early leaves readings.
    blackbox.start()
    # Audit prior crash / unexpected power outage state
    watchdog_emailer.check_and_alert_prior_crash()
    camera_manager.sync()
    await vlm_pool.start()
    await scheduler.start()
    scene_trigger.start()
    watchdog.start()
    reporting_service.start()
    diagnostics.start()          # machine status mails (boot report, AnyDesk, heat and supply)
    mediamtx_service.start(camera_manager.get_config())
    _bg_tasks.append(asyncio.create_task(prompt_manager.watch_loop()))
    _bg_tasks.append(asyncio.create_task(_config_sync_loop()))
    _bg_tasks.append(asyncio.create_task(metrics_loop(ws_manager.broadcast)))
    await network_service.start_watchdog(interval_sec=10.0)
    
    port = config_manager.get().dashboard_port
    print(f"\n[RapidAlert] ✅ Dashboard → http://localhost:{port}\n")
    yield
    # ── Shutdown ────────────────────────────────────────────────
    _is_shutting_down = True
    watchdog_emailer.mark_clean_shutdown(reason="Application Shutdown Triggered (Ctrl+C / SIGINT / SIGTERM)")
    await ws_manager.close_all()
    uptime = time.monotonic() - t_start
    summary = watchdog.get_summary()
    watchdog.stop()
    reporting_service.stop()
    mediamtx_service.stop()
    network_service.stop_watchdog()
    for task in _bg_tasks:
        task.cancel()
    scene_trigger.stop()
    await scheduler.stop()
    await vlm_pool.stop()
    camera_manager.stop_all()

    log_system_event(
        event_type="Shutdown",
        reason="Application Shutdown Triggered (Ctrl+C / SIGINT / SIGTERM)",
        uptime_sec=uptime,
        details={
            "Active Feeds": summary.get("cameras_active"),
            "vLLM Shards": summary.get("vlm_shards_healthy"),
            "Analyses Done": scheduler._total_analyzed,
            "Logged Errors": len(error_tracker.get_errors()),
        },
        action_required="None. All streams, models, and workers released cleanly. To resume: ./run.sh",
    )


async def _config_sync_loop() -> None:
    """Poll cameras.json and system.json for changes, hot-apply to engines, and notify WS clients."""
    sys_path = SYSTEM_CONFIG_PATH
    last_sys_mtime = 0.0
    try:
        if sys_path.exists():
            last_sys_mtime = os.path.getmtime(sys_path)
    except Exception as exc:
        error_tracker.capture_exception(
            exc,
            component="ConfigManager",
            effect="Could not check initial system.json timestamp",
            severity="WARNING",
        )

    while True:
        try:
            await asyncio.sleep(2)
            # 1. Camera changes
            if camera_manager.sync():
                await ws_manager.broadcast({
                    "type": "cameras",
                    "data": camera_manager.get_config(),
                })

            # 2. System config changes
            if sys_path.exists():
                mtime = os.path.getmtime(sys_path)
                if mtime > last_sys_mtime:
                    last_sys_mtime = mtime
                    cfg = config_manager.load()
                    
                    scene_trigger.set_default_threshold(cfg.default_threshold)
                    scene_trigger.set_thresholds(cfg.dino_major_threshold, cfg.dino_minor_threshold)
                    scheduler.default_heartbeat_sec = cfg.default_heartbeat_sec
                    scene_trigger.event_cooldown = cfg.event_cooldown
                    scene_trigger.semantic_interval = cfg.semantic_interval
                    scheduler.followup_interval_sec = cfg.followup_interval_sec
                    scheduler.persistent_followup = cfg.persistent_followup

                    print(
                        f"[Main] 🔄 Hot-reloaded system.json (major_thresh: {cfg.dino_major_threshold}, "
                        f"minor_thresh: {cfg.dino_minor_threshold}, hb: {cfg.default_heartbeat_sec}s, "
                        f"followup: {scheduler.followup_interval_sec}s, persistent: {scheduler.persistent_followup})"
                    )
                    await ws_manager.broadcast({
                        "type": "config_updated",
                        "system": config_manager.as_dict(),
                        "cameras": camera_manager.get_config(),
                    })
        except asyncio.CancelledError:
            break
        except Exception as e:
            error_tracker.capture_exception(
                e,
                component="ConfigManager",
                effect="Error during periodic config sync loop; pausing 2s",
                severity="WARNING",
            )
            await asyncio.sleep(2.0)





# ══════════════════════════════════════════════════════════════════
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

app = FastAPI(
    title="The Sentry — CLOVE HQ Site Intelligence",
    version="2.0.0",
    description="High-Speed Hybrid VLM Surveillance & Incident Detection Engine (Clove Technologies)",
    lifespan=lifespan,
)

@app.exception_handler(Exception)
async def _unhandled_api_error(request: Request, exc: Exception):
    """
    Any error an API route did not handle itself. Before this, the browser got a bare
    "Internal Server Error" and the cause existed only as a traceback in the service journal.
    Now it is recorded like every other error (dashboard list, errors.log, error_logs table)
    and the response says what failed.
    """
    try:
        error_tracker.capture_exception(
            exc,
            component="API",
            effect=f"{request.method} {request.url.path} failed with an unhandled error",
            severity="ERROR",
        )
    except Exception:
        pass
    from fastapi.responses import JSONResponse
    return JSONResponse(
        status_code=500,
        content={"detail": f"Server error in {request.url.path}: {type(exc).__name__}: {str(exc)[:200]}"},
    )


class GracefulShutdownMiddleware:
    """Catches CancelledError when uvicorn cancels streaming connections on graceful shutdown timeout."""
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        try:
            await self.app(scope, receive, send)
        except (asyncio.CancelledError, GeneratorExit):
            pass

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(GracefulShutdownMiddleware)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(status_code=204)


# ══════════════════════════════════════════════════════════════════
#  WebSocket Endpoint
# ══════════════════════════════════════════════════════════════════

_init_thumbs_cache: dict = {"ts": 0.0, "data": {}}
_init_thumbs_lock = asyncio.Lock()
_INIT_THUMBS_TTL = 3.0


def _build_init_thumbs() -> dict:
    thumbs = {}
    for c in camera_manager.get_active_cameras():
        snap = frame_store.get_snapshot_b64(
            c, max_w=PREVIEW_FRAME_WIDTH, quality=PREVIEW_JPEG_QUALITY
        )
        if snap:
            thumbs[c] = [snap]
    return thumbs


async def _get_init_thumbs() -> dict:
    now = time.monotonic()
    if now - _init_thumbs_cache["ts"] < _INIT_THUMBS_TTL:
        return _init_thumbs_cache["data"]
    async with _init_thumbs_lock:
        now = time.monotonic()
        if now - _init_thumbs_cache["ts"] < _INIT_THUMBS_TTL:
            return _init_thumbs_cache["data"]
        data = await asyncio.to_thread(_build_init_thumbs)
        _init_thumbs_cache["data"] = data
        _init_thumbs_cache["ts"] = time.monotonic()
        return data


async def _get_network_status_safe() -> dict:
    try:
        return await asyncio.wait_for(network_service.get_status(), timeout=2.0)
    except Exception:
        return {}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws_manager.connect(ws)
    try:
        # Live snapshots for all active cameras (built off-loop and cached briefly,
        # so reconnect storms can't saturate the event loop)
        live_thumbs = await _get_init_thumbs()

        # Send full initial state so the dashboard can render immediately
        await ws.send_json({
            "type": "init",
            "cameras": camera_manager.get_config(),
            "results": result_store.get_all_latest(),
            "concurrent_results": result_store.get_all_latest_concurrent(),
            "thumbnails": live_thumbs,
            "drifts": scene_trigger.latest_drifts,
            "alerts": alert_engine.get_recent(25, summary=True),
            "system": config_manager.as_dict(),
            "metrics": {
                **result_store.get_metrics(),
                "concurrency": scheduler.concurrency,
                "queue_depth": scheduler.queue_depth,
                "in_flight": scheduler.in_flight_count,
                "vlm_shards": vlm_pool.get_stats(),
                "vlm_mode": "mig" if vlm_pool.is_mig() else "shared",
                "is_mig": vlm_pool.is_mig(),
            },
            "prompts": {
                "master": prompt_manager.get_master(),
                "master_scene_context": prompt_manager.get_master_scene_context(),
                "followup": prompt_manager._followup,
                "cameras": prompt_manager.get_cam_overrides(),
            },
            "network": await _get_network_status_safe(),
            "recent_errors": error_tracker.get_recent(limit=10),
        })

        with _stream_tracker_lock:
            total_active = sum(_active_display_streams.values())
            cams_active = list(_active_display_streams.keys())
            counts_active = dict(_active_display_streams)
        await ws.send_json({
            "type": "active_streams_count",
            "active_streams": total_active,
            "active_cams": cams_active,
            "stream_counts": counts_active,
        })

        # Keep connection alive with periodic pings
        while True:
            await asyncio.sleep(25)
            await ws.send_json({"type": "ping"})
    except (WebSocketDisconnect, RuntimeError):
        pass
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        error_tracker.capture_exception(
            exc,
            component="WebSocketManager",
            effect="Unhandled exception in WebSocket client loop; closing socket",
            severity="WARNING",
        )
    finally:
        await ws_manager.disconnect(ws)


# ══════════════════════════════════════════════════════════════════
#  REST — Admin Authentication & Security
# ══════════════════════════════════════════════════════════════════

@app.get("/api/auth/status")
def api_auth_status(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)):
    token = None
    if credentials:
        token = credentials.credentials
    elif "authorization" in request.headers:
        hdr = request.headers.get("authorization", "")
        if hdr.startswith("Bearer "):
            token = hdr[7:]
    elif "x-admin-token" in request.headers:
        token = request.headers.get("x-admin-token")

    username = auth_service.validate_session(token) if token else None
    return {
        "configured": auth_service.is_configured(),
        "authenticated": username is not None,
        "username": username,
    }


@app.post("/api/auth/login")
def api_auth_login(body: LoginBody, request: Request):
    client_ip = request.client.host if request.client else "unknown"
    ok, token, err = auth_service.authenticate(body.username, body.password, client_ip=client_ip)
    if not ok:
        raise HTTPException(status_code=401, detail=err or "Invalid credentials")
    return {
        "status": "ok",
        "token": token,
        "username": body.username,
    }


@app.post("/api/auth/setup")
def api_auth_setup(body: SetupAdminBody):
    if auth_service.is_configured():
        raise HTTPException(status_code=400, detail="Admin credentials already configured")
    ok = auth_service.create_or_update_user(body.username, body.password)
    if not ok:
        raise HTTPException(status_code=400, detail="Password must be at least 4 characters")
    ok, token, _ = auth_service.authenticate(body.username, body.password)
    return {
        "status": "ok",
        "token": token,
        "username": body.username,
    }


@app.post("/api/auth/logout")
def api_auth_logout(request: Request, credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)):
    token = None
    if credentials:
        token = credentials.credentials
    elif "authorization" in request.headers:
        hdr = request.headers.get("authorization", "")
        if hdr.startswith("Bearer "):
            token = hdr[7:]
    elif "x-admin-token" in request.headers:
        token = request.headers.get("x-admin-token")
    if token:
        auth_service.revoke_session(token)
    return {"status": "ok"}


@app.post("/api/auth/change-password")
def api_auth_change_password(body: ChangePasswordBody, admin_user: str = Depends(require_admin)):
    ok, err = auth_service.change_password(admin_user, body.old_password, body.new_password)
    if not ok:
        raise HTTPException(status_code=400, detail=err or "Failed to change password")
    return {"status": "ok", "message": "Password successfully updated"}


# ══════════════════════════════════════════════════════════════════
#  REST — Cameras
# ══════════════════════════════════════════════════════════════════

@app.get("/api/cameras")
def api_get_cameras():
    return camera_manager.get_config()


@app.get("/api/drifts")
def api_get_drifts():
    return scene_trigger.latest_drifts


@app.post("/api/cameras", dependencies=[Depends(require_admin)])
async def api_upsert_camera(cam: CameraBody):
    camera_manager.update_camera(cam.model_dump())
    _persist_cameras()
    await ws_manager.broadcast({
        "type": "cameras",
        "data": camera_manager.get_config(),
    })
    return {"status": "ok", "cameras": camera_manager.get_config()}

# AI/VLM validation endpoint for camera context & watchlist overlaps/contradictions
@app.post("/api/cameras/validate-context", dependencies=[Depends(require_admin)])
async def api_validate_camera_context(payload: dict = Body(...)):
    """
    Validate non-overlapping, non-contradictory definitions among:
    - Severe Threat Watchlist (Checklist A)
    - Routine Whitelist (Checklist B)
    - Routine Baseline Context
    Compares against old camera config if name is specified.
    """
    name = payload.get("name", "")
    normal = payload.get("normal_context", "")
    night_enabled = payload.get("night_context_enabled", False)
    night = payload.get("night_context", "") if night_enabled else ""
    severe = payload.get("severe_text", payload.get("severe_incidents", ""))
    low = payload.get("low_text", payload.get("low_incidents", ""))

    res = await vlm_pool.validate_camera_prompts(
        cam_name=name or "Camera",
        severe_text=severe,
        low_text=low,
        normal_context=normal,
        night_context=night,
        night_context_enabled=night_enabled,
    )
    # This endpoint is admin-protected; expose the exact model response so
    # validation behavior can be inspected instead of inferred.
    if "_raw_vlm_response" in res:
        res["raw_vlm_response"] = res.pop("_raw_vlm_response")
    return res






@app.post("/api/cameras/batch", dependencies=[Depends(require_admin)])
async def api_batch_update_cameras(cams: List[CameraBody]):
    for cam in cams:
        camera_manager.update_camera(cam.model_dump())
    _persist_cameras()
    await ws_manager.broadcast({
        "type": "cameras",
        "data": camera_manager.get_config(),
    })
    return {"status": "ok", "cameras": camera_manager.get_config()}


@app.delete("/api/cameras/{name}", dependencies=[Depends(require_admin)])
async def api_delete_camera(name: str):
    camera_manager.remove_camera(name)
    _persist_cameras()
    await ws_manager.broadcast({
        "type": "cameras",
        "data": camera_manager.get_config(),
    })
    return {"status": "ok"}


def _persist_cameras() -> None:
    try:
        atomic_write_json(CAMERAS_CONFIG_PATH, camera_manager.config_for_file())
        camera_manager._config_mtime = os.path.getmtime(CAMERAS_CONFIG_PATH)
        # Keep MediaMTX's stream paths in step with the camera list; it reloads its config file
        # on change, so cameras added or removed in the dashboard get a live view without a restart.
        mediamtx_service.generate_config(camera_manager.get_config())
    except Exception as e:
        error_tracker.capture_exception(
            e,
            component="CameraManager",
            effect=f"Failed to persist camera config to {CAMERAS_CONFIG_PATH}",
            severity="ERROR",
        )


# ══════════════════════════════════════════════════════════════════
#  REST — Configuration
# ══════════════════════════════════════════════════════════════════

@app.get("/api/config")
def api_get_config():
    return {
        "system": config_manager.as_dict(),
        "cameras": camera_manager.get_config(),
    }


@app.post("/api/config", dependencies=[Depends(require_admin)])
@app.patch("/api/config", dependencies=[Depends(require_admin)])
@app.post("/api/config/system", dependencies=[Depends(require_admin)])
@app.patch("/api/config/system", dependencies=[Depends(require_admin)])
async def api_update_system_config(body: SystemConfigBody):
    updates = body.model_dump(exclude_none=True)
    if not updates:
        return {"status": "ok", "system": config_manager.as_dict()}

    try:
        cfg = config_manager.update(updates)
        if "dino_major_threshold" in updates or "dino_minor_threshold" in updates:
            scene_trigger.set_thresholds(
                float(cfg.dino_major_threshold),
                float(cfg.dino_minor_threshold),
            )
        if "default_threshold" in updates or "scene_threshold" in updates:
            scene_trigger.set_default_threshold(cfg.default_threshold)
        if "default_heartbeat_sec" in updates:
            scheduler.default_heartbeat_sec = float(cfg.default_heartbeat_sec)
        if "event_cooldown" in updates:
            scene_trigger.event_cooldown = float(cfg.event_cooldown)
        if "semantic_interval" in updates:
            scene_trigger.semantic_interval = float(cfg.semantic_interval)
        if "followup_interval_sec" in updates:
            scheduler.followup_interval_sec = float(cfg.followup_interval_sec)
        if "persistent_followup" in updates:
            scheduler.persistent_followup = bool(cfg.persistent_followup)
        if "clip_retention_hours" in updates:
            scheduler.clip_retention_hours = float(cfg.clip_retention_hours)
        if "clip_rolling_buffer_enabled" in updates:
            scheduler.clip_rolling_buffer_enabled = bool(cfg.clip_rolling_buffer_enabled)
        if "clip_recording_enabled" in updates:
            if hasattr(alert_engine, "clip_recorder") and alert_engine.clip_recorder:
                alert_engine.clip_recorder.enabled = bool(cfg.clip_recording_enabled)
        if "network" in updates and isinstance(updates["network"], dict):
            net_u = updates["network"]
            await network_service.update_config(
                hotspot_ssid=net_u.get("hotspot_ssid"),
                hotspot_password=net_u.get("hotspot_password"),
                hotspot_mode=net_u.get("hotspot_mode"),
            )

        await ws_manager.broadcast({
            "type": "config_updated",
            "system": config_manager.as_dict(),
            "cameras": camera_manager.get_config(),
        })
        return {"status": "ok", "system": config_manager.as_dict()}
    except Exception as e:
        error_tracker.capture_exception(
            e,
            component="ConfigManager",
            effect="Failed to update and persist system configuration",
            severity="ERROR",
        )
        raise HTTPException(status_code=500, detail=str(e))


# ══════════════════════════════════════════════════════════════════
#  REST — Frames & MJPEG Stream
# ══════════════════════════════════════════════════════════════════

def _get_placeholder_jpeg(name: str, width: int = 640, height: int = 360) -> bytes:
    img = np.zeros((height, width, 3), dtype=np.uint8)
    img[:] = (18, 18, 24)
    cv2.putText(img, f"Connecting to {name}...", (30, height // 2), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (120, 140, 160), 2, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 70])
    return buf.tobytes() if ok else b""


@app.get("/api/cameras/{name}/frame")
async def api_get_frame(name: str, width: int = 640, quality: int = 80):
    for _ in range(12):
        b64 = frame_store.get_snapshot_b64(name, max_w=width, quality=quality)
        if b64 is not None:
            return Response(
                content=base64.b64decode(b64),
                media_type="image/jpeg",
                headers={"Cache-Control": "no-cache"},
            )
        await asyncio.sleep(0.1)

    ph_bytes = _get_placeholder_jpeg(name, width=width)
    return Response(
        content=ph_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-cache"},
    )


# ── Live Active Stream Tracker ─────────────────────────────────────
_active_display_streams: dict[str, int] = {}
_stream_tracker_lock = threading.Lock()

def _register_stream_start(cam_name: str) -> None:
    with _stream_tracker_lock:
        _active_display_streams[cam_name] = _active_display_streams.get(cam_name, 0) + 1
        total = sum(_active_display_streams.values())
        active_cams = [f"{k}({v})" if v > 1 else k for k, v in sorted(_active_display_streams.items())]
    print(f"\033[1;32m[StreamMgr] 🟢 Stream connected: '{cam_name}' → Actively pulled: {total} feed(s) [{', '.join(active_cams)}]\033[0m")
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_broadcast_active_streams())
    except RuntimeError:
        pass

def _register_stream_stop(cam_name: str) -> None:
    with _stream_tracker_lock:
        if cam_name in _active_display_streams:
            _active_display_streams[cam_name] -= 1
            if _active_display_streams[cam_name] <= 0:
                del _active_display_streams[cam_name]
        total = sum(_active_display_streams.values())
        active_cams = [f"{k}({v})" if v > 1 else k for k, v in sorted(_active_display_streams.items())]
    print(f"\033[1;33m[StreamMgr] 🔴 Stream closed: '{cam_name}' → Actively pulled: {total} feed(s) [{', '.join(active_cams) if active_cams else 'None'}]\033[0m")
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_broadcast_active_streams())
    except RuntimeError:
        pass

async def _broadcast_active_streams() -> None:
    with _stream_tracker_lock:
        total = sum(_active_display_streams.values())
        cams = list(_active_display_streams.keys())
        counts = dict(_active_display_streams)
    await ws_manager.broadcast({
        "type": "active_streams_count",
        "active_streams": total,
        "active_cams": cams,
        "stream_counts": counts,
    })


@app.get("/api/cameras/active-streams")
async def api_get_active_streams():
    """Returns exact real-time count and names of video streams actively pulled right now."""
    with _stream_tracker_lock:
        total = sum(_active_display_streams.values())
        cams = list(_active_display_streams.keys())
        counts = dict(_active_display_streams)
    return {
        "active_streams": total,
        "active_cams": cams,
        "stream_counts": counts,
    }


@app.get("/api/cameras/{name}/stream")
async def api_camera_stream(request: Request, name: str, width: int = 640, quality: int = 70):
    """Direct zero-latency continuous MJPEG live stream with rapid disconnect detection."""
    async def frame_generator():
        _register_stream_start(name)
        last_seq = -1
        try:
            while not _is_shutting_down:
                if await request.is_disconnected():
                    break
                frame_data = await asyncio.to_thread(frame_store.get_frame_since, name, last_seq, 0.5, width, quality)
                if frame_data is not None:
                    seq, jpeg_bytes = frame_data
                    last_seq = seq
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n\r\n" + jpeg_bytes + b"\r\n"
                    )
                else:
                    if _is_shutting_down or await request.is_disconnected():
                        break
                    await asyncio.sleep(0.02)
        except (asyncio.CancelledError, GeneratorExit):
            pass
        finally:
            _register_stream_stop(name)

    return StreamingResponse(
        frame_generator(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Connection": "close",
        },
    )


@app.get("/api/cameras/{name}/stream-urls")
def api_camera_stream_urls(name: str, request: Request):
    """Returns direct ultra-low latency WebRTC, WHEP, and LL-HLS stream endpoints."""
    host = request.headers.get("host", "localhost:7000").split(":")[0]
    slug = get_safe_cam_slug(name)
    return {
        "slug": slug,
        "webrtc_player": f"http://{host}:8889/{slug}",
        "hls_player": f"http://{host}:8888/{slug}/",
        "hls_m3u8": f"http://{host}:8888/{slug}/index.m3u8",
        "whep_url": f"http://{host}:8889/{slug}/whep",
        "mjpeg_url": f"/api/cameras/{name}/stream",
    }


# ══════════════════════════════════════════════════════════════════
#  REST — Results / Status
# ══════════════════════════════════════════════════════════════════

@app.get("/api/status")
async def api_get_status():
    return result_store.get_all_latest()


@app.get("/api/cameras/{name}/history")
async def api_get_history(name: str, limit: int = 50, offset: int = 0):
    """Persistent history from SQLite (survives restarts)."""
    return await asyncio.to_thread(storage.query, cam=name, limit=limit, offset=offset)


@app.get("/api/history")
async def api_get_all_history(
    cam: Optional[str] = None,
    severity: Optional[str] = None,
    safety: Optional[str] = None,
    search: Optional[str] = None,
    incident_id: Optional[str] = None,
    trigger_mode: Optional[str] = None,
    since: Optional[float] = None,
    until: Optional[float] = None,
    limit: int = 100,
    offset: int = 0,
):
    """Filtered history query across all cameras with full-text keyword and metadata search."""
    return await asyncio.to_thread(
        storage.query,
        cam=cam,
        since_ts=since,
        until_ts=until,
        severity=severity,
        safety=safety,
        search=search,
        incident_id=incident_id,
        trigger_mode=trigger_mode,
        limit=limit,
        offset=offset,
    )


@app.get("/api/storage/stats")
async def api_storage_stats():
    return await asyncio.to_thread(storage.get_stats)


@app.get("/api/archive/stats")
async def api_archive_stats():
    """Archive summary metrics: total stored alert sets, total frames, and timestamp span."""
    return await asyncio.to_thread(storage.get_archive_stats)


@app.get("/api/incidents/{incident_id}/frames")
async def api_get_incident_frames(incident_id: str):
    """Retrieve the sequence of stored frames (base64) for an incident or event ID."""
    frames = await asyncio.to_thread(storage.get_incident_frames, incident_id)
    if not frames:
        raise HTTPException(status_code=404, detail=f"No stored frames found for incident {incident_id}")
    return {"incident_id": incident_id, "count": len(frames), "frames": frames}


@app.get("/api/incidents/{incident_id}/frame/{frame_idx}")
async def api_get_incident_frame_raw(incident_id: str, frame_idx: int = 0):
    """Retrieve a single raw JPEG binary image for an incident frame index (0..3)."""
    raw_jpeg = await asyncio.to_thread(storage.get_incident_frame_raw, incident_id, frame_idx=frame_idx)
    if not raw_jpeg:
        raise HTTPException(status_code=404, detail=f"Frame #{frame_idx} not found for incident {incident_id}")
    return Response(content=raw_jpeg, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/cameras/{name}/stats")
async def api_cam_stats(name: str, hours: float = 24):
    return await asyncio.to_thread(storage.get_camera_summary, name, hours=hours)


# ══════════════════════════════════════════════════════════════════
#  REST — Prompts
# ══════════════════════════════════════════════════════════════════

@app.get("/api/prompts")
def api_get_prompts():
    return {
        "master": prompt_manager.get_master(),
        "master_scene_context": prompt_manager.get_master_scene_context(),
        "followup": prompt_manager._followup,
        "cameras": prompt_manager.get_cam_overrides(),
    }


@app.post("/api/prompts", dependencies=[Depends(require_admin)])
async def api_update_prompts(body: PromptBody):
    prompt_manager.save(
        master=body.master,
        master_scene_context=body.master_scene_context,
        followup=body.followup,
        cam_name=body.cam_name,
        cam_prompt=body.cam_prompt,
    )
    await ws_manager.broadcast({
        "type": "prompts",
        "data": {
            "master": prompt_manager.get_master(),
            "master_scene_context": prompt_manager.get_master_scene_context(),
            "followup": prompt_manager._followup,
            "cameras": prompt_manager.get_cam_overrides(),
        },
    })
    return {"status": "ok"}


# ══════════════════════════════════════════════════════════════════
#  REST — Alerts
# ══════════════════════════════════════════════════════════════════

@app.get("/api/alerts")
def api_get_alerts(n: int = 50):
    return alert_engine.get_recent(n)


# ── Video clips (backend/services/clip_service.py) ──────────────────

@app.get("/api/clips")
async def api_list_clips(limit: int = 200):
    """Stored video clips, newest first, each with its description and where it has been exported."""
    return await asyncio.to_thread(clip_service.list_clips, limit)


@app.post("/api/clips/{name}/export", dependencies=[Depends(require_admin)])
async def api_export_clip(name: str):
    """Copies one stored clip to the destination set in config/clips.json (S3, folder or HTTP)."""
    result = await asyncio.to_thread(clip_service.export_clip, name)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "export failed"))
    return result


@app.post("/api/cameras/{name}/clip", dependencies=[Depends(require_admin)])
async def api_cut_clip_now(name: str, export: bool = False):
    """Cuts a clip of the camera's most recent seconds (seconds_before + seconds_after) right now."""
    if not frame_store.has_frames(name):
        raise HTTPException(status_code=404, detail=f"No frames buffered for camera {name}")
    cfg = clip_service.load_config()
    center = time.monotonic() - cfg["seconds_after"]
    snapshot = await asyncio.to_thread(clip_service.take_snapshot, frame_store, name, center)
    clip_name = clip_service.clip_name(name, snapshot.center_wall, "MANUAL")
    info = await asyncio.to_thread(clip_service.write_clip, snapshot, clip_name, {"source": "manual"})
    if info is None:
        raise HTTPException(status_code=500, detail="The clip could not be made (see the backend log)")
    info["url"] = clip_service.url_for(clip_name)
    if export:
        info["export"] = await asyncio.to_thread(clip_service.export_clip, clip_name)
    return info


@app.get("/api/alerts/{alert_id}")
def api_get_single_alert(alert_id: str):
    alert = alert_engine.get_alert(alert_id)
    if alert:
        return alert
    raise HTTPException(status_code=404, detail="Alert not found")


@app.delete("/api/alerts", dependencies=[Depends(require_admin)])
async def api_clear_alerts():
    alert_engine.clear()
    return {"status": "ok"}


@app.post("/api/alerts/test", dependencies=[Depends(require_admin)])
async def api_trigger_test_alert(cam: Optional[str] = None, severity: str = "HIGH", followup: bool = True):
    """Trigger an immediate test alert for a specific camera to verify notification feed and inspector."""
    active = camera_manager.get_active_cameras()
    cam_name = cam if (cam and cam in active) else (active[0] if active else "TEST_CAM")
    target_sev = (severity or "HIGH").upper()
    if target_sev not in ("HIGH", "MEDIUM", "LOW"):
        target_sev = "HIGH"

    snap = frame_store.get_snapshot_b64(
        cam_name, max_w=HIGH_RES_FRAME_WIDTH, quality=HIGH_RES_JPEG_QUALITY
    )
    temporal_snaps = frame_store.get_temporal_snapshots_b64(
        cam_name, count=4, span_sec=10.0, max_w=TEMPORAL_THUMB_WIDTH, quality=TEMPORAL_THUMB_QUALITY
    )
    # Must match FrameStore._select_temporal(count=4, span_sec=10.0), which picks these frames.
    labels = ["t -10.0s", "t -6.7s", "t -3.3s", "t 0.0s (Trigger)"]
    alert = await alert_engine.process(
        cam_name=cam_name,
        result={
            "severity": target_sev,
            "safety": "WARNING" if target_sev == "HIGH" else "CAUTION",
            "activity": "MANUAL_TEST",
            "workers": "2",
            "machinery": "None",
            "observation": f"Manual Test Incident: Detected active movement and safety inspection trigger on {cam_name}. Verified alert delivery pipeline.",
            "latency": 1.15,
            "e2e_latency": 1.35,
        },
        thumbnail_b64=snap,
        thumbnails_b64=temporal_snaps if temporal_snaps else ([snap] if snap else []),
        is_incident=True,
        labels=labels,
        drift=0.0482,
        e2e_latency=1.35,
        latency=1.15,
    )
    if alert and followup:
        asyncio.create_task(
            scheduler._schedule_followup(
                cam_name=cam_name,
                incident_id=alert["incident_id"],
                parent_id=alert["id"],
                drift_score=0.0482,
                delay_sec=scheduler.followup_interval_sec,
                prev_observation=alert.get("observation", ""),
                prev_severity=alert.get("severity", target_sev),
                cycle=1,
            )
        )
    return {"status": "ok", "alert": alert}


# ══════════════════════════════════════════════════════════════════
#  REST — System Diagnostics & Error Tracking
# ══════════════════════════════════════════════════════════════════

@app.get("/api/errors", response_model=ErrorListResponse)
def api_get_errors(
    limit: int = Query(50, ge=1, le=500),
    component: Optional[str] = None,
    camera: Optional[str] = None,
    severity: Optional[str] = None,
):
    """Retrieve recorded system exceptions and operational impact records."""
    records = error_tracker.get_recent(
        limit=limit,
        component=component,
        camera=camera,
        severity=severity,
    )
    return {"count": len(records), "errors": records}


@app.get("/api/errors/summary", response_model=ErrorSummaryResponse)
def api_get_errors_summary():
    """Retrieve aggregate statistics on system errors grouped by component and effect."""
    return error_tracker.get_summary()


@app.delete("/api/errors", response_model=StandardStatusResponse, dependencies=[Depends(require_admin)])
def api_clear_errors():
    """Clear error history from memory and SQLite log."""
    error_tracker.clear()
    return {"status": "ok", "message": "Error log cleared successfully"}


# ══════════════════════════════════════════════════════════════════
#  REST — Metrics & Health
# ══════════════════════════════════════════════════════════════════

@app.get("/api/metrics")
def api_get_metrics():
    m = result_store.get_metrics()
    shards = vlm_pool.get_stats()
    is_mig = any(s.get("is_mig") for s in shards)
    m.update({
        "concurrency": scheduler.concurrency,
        "queue_depth": scheduler.queue_depth,
        "in_flight": scheduler.in_flight_count,
        "vlm_shards": shards,
        "vlm_mode": "mig" if is_mig else "shared",
        "is_mig": is_mig,
    })
    return m


@app.get("/api/blackbox/app-state")
async def api_blackbox_app_state():
    """What the black box recorder asks every few seconds. Deliberately on the event loop: if
    the loop is stuck this does not answer, and the recorder writes that down."""
    return _app_state()


@app.get("/api/errors/journal", dependencies=[Depends(require_admin)])
async def api_errors_journal(limit: int = Query(100, ge=1, le=1000)):
    """The newest complete error records (stack trace and machine/application state) from logs/errors.jsonl."""
    return {"errors": await asyncio.to_thread(error_tracker.read_journal, limit)}


@app.get("/api/health/vlm")
async def api_vlm_health():
    return await vlm_pool.health_check()


# ══════════════════════════════════════════════════════════════
#  REST — RTSP / ONVIF Scanner
# ══════════════════════════════════════════════════════════════

# The scan runs in the scanner's own thread (backend/scanner); the routes are in
# backend/scanner/api.py. Here it is only joined to the rest: where the settings, the stored
# logins and the camera list come from, and how a scanned camera becomes a camera of the system.

def _scanner_logins() -> List[ScanLogin]:
    return [ScanLogin(label, user, password) for label, user, password in env_file.camera_logins()]


async def _scanner_add_cameras(requests: List[dict]) -> List[dict]:
    """Adds scanned cameras the way /api/cameras does; the list is saved once and sent out once."""
    outcomes, added = add_scanned_cameras(
        requests,
        camera_manager,
        env_file.login_placeholder,
        new_camera=lambda name, url: CameraBody(name=name, url=url).model_dump(),
        name_key=get_safe_cam_slug,
    )
    if added:
        _persist_cameras()
        await ws_manager.broadcast({
            "type": "cameras",
            "data": camera_manager.get_config(),
        })
    return outcomes


scan_service = ScanService(
    settings_provider=load_scanner_config,
    logins_provider=_scanner_logins,
    known_cameras_provider=lambda: scanner_known_cameras(camera_manager.get_config(), _scanner_logins()),
    hotspot_interface_provider=lambda: network_service.wifi_interface,
    # Names that give the same live-view address cannot both be cameras (see _scanner_add_cameras):
    # with the same rule the scanner never suggests such a pair.
    name_key=get_safe_cam_slug,
)
app.include_router(build_scanner_router(scan_service, require_admin, ScannerDeps(add_cameras=_scanner_add_cameras)))


# ══════════════════════════════════════════════════════════════
#  REST — Network, Wi-Fi & Hotspot ("godofthunder")
# ══════════════════════════════════════════════════════════════

@app.get("/api/network/status")
async def api_network_status():
    """Retrieve live status for Ethernet, Wi-Fi client, and Hotspot."""
    return await network_service.get_status()


@app.post("/api/network/hotspot/start", dependencies=[Depends(require_admin)])
async def api_network_hotspot_start():
    """Manually start the godofthunder hotspot."""
    return await network_service.start_hotspot(manual=True)


@app.post("/api/network/hotspot/stop", dependencies=[Depends(require_admin)])
async def api_network_hotspot_stop():
    """Manually stop the godofthunder hotspot."""
    return await network_service.stop_hotspot()


@app.post("/api/network/hotspot/config", dependencies=[Depends(require_admin)])
async def api_network_hotspot_config(body: NetworkConfigBody):
    """Update hotspot SSID, password, or failover mode."""
    return await network_service.update_config(
        hotspot_ssid=body.hotspot_ssid,
        hotspot_password=body.hotspot_password,
        hotspot_mode=body.hotspot_mode,
    )


@app.get("/api/network/wifi/scan")
async def api_network_wifi_scan():
    """Scan for surrounding Wi-Fi access points."""
    networks = await network_service.scan_wifi()
    return {"status": "ok", "networks": networks, "count": len(networks)}


@app.post("/api/network/wifi/connect", dependencies=[Depends(require_admin)])
async def api_network_wifi_connect(body: WifiConnectBody):
    """Connect to a target Wi-Fi access point as client."""
    res = await network_service.connect_wifi(ssid=body.ssid, password=body.password)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Failed to connect to Wi-Fi"))
    return res


@app.post("/api/network/wifi/disconnect", dependencies=[Depends(require_admin)])
async def api_network_wifi_disconnect():
    """Disconnect active client Wi-Fi connection."""
    return await network_service.disconnect_wifi()


@app.post("/api/network/wifi/forget", dependencies=[Depends(require_admin)])
async def api_network_wifi_forget(body: WifiConnectBody):
    """Forget saved Wi-Fi profile."""
    return await network_service.forget_wifi(ssid=body.ssid)



# ══════════════════════════════════════════════════════════════
#  VLM Pool telemetry & Container Inspector
# ══════════════════════════════════════════════════════════════

@app.get("/api/vlm/stats")
async def get_vlm_stats():
    """
    Per-MIG/shared-shard live telemetry:
    queued items, in-flight requests, completed count, error count,
    avg/p95 latency, health flag, weight, active jobs, and load_score.
    """
    shards = vlm_pool.get_stats()
    is_mig = any(s.get("is_mig") for s in shards)
    return {
        "is_mig": is_mig,
        "mode": "mig" if is_mig else "shared",
        "shards": shards,
    }


@app.get("/api/vlm/containers")
async def get_vlm_containers():
    """Detailed live telemetry for VLM docker containers and MIG shards."""
    shards_stats = vlm_pool.get_stats()
    is_mig = vlm_pool.is_mig()
    
    # Fast non-blocking Docker inspection
    docker_status = {}
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", "ps", "-a", "--filter", "name=rapidalert_vllm", "--format", "{{.Names}}\t{{.Status}}\t{{.Image}}\t{{.Ports}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
        for line in stdout.decode().strip().split("\n"):
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) >= 2:
                name = parts[0].strip()
                docker_status[name] = {
                    "name": name,
                    "status": parts[1].strip(),
                    "image": parts[2].strip() if len(parts) > 2 else "",
                    "ports": parts[3].strip() if len(parts) > 3 else "",
                    "running": parts[1].strip().lower().startswith("up"),
                }
    except Exception:
        pass

    enriched = []
    for s in shards_stats:
        cname = s.get("container_name") or f"rapidalert_vllm_{s.get('port', '')[-1]}"
        dinfo = docker_status.get(cname) or docker_status.get(f"rapidalert_vllm_{0 if s.get('port')=='8000' else 1}") or {}
        enriched.append({
            **s,
            "container": dinfo,
        })

    return {
        "mode": "mig" if is_mig else "shared",
        "is_mig": is_mig,
        "shards": enriched,
        "total_inferences": sum(s.get("completed", 0) for s in shards_stats),
        "total_errors": sum(s.get("errors", 0) for s in shards_stats),
        "container_watchdog": container_manager.get_stats(),
    }


@app.post("/api/vlm/containers/restart/{container_name}")
async def api_restart_vlm_container(container_name: str, auth_user: dict = Depends(require_admin)):
    """Admin-triggered manual container bounce and auto-recovery."""
    success, msg = await container_manager.restart_container(container_name)
    return {"status": "ok" if success else "error", "message": msg, "restarted": success}


@app.post("/api/vlm/probe")
@app.get("/api/vlm/health")
async def probe_vlm_endpoints():
    """Trigger manual ping, health check and latency probe on all vLLM shards."""
    probe_results = await vlm_pool.probe()
    return {
        "health": {r["url"]: r["healthy"] for r in probe_results},
        "probe": probe_results,
    }


# ══════════════════════════════════════════════════════════════
#  REST — Automated Shift Reporting & PDF Intelligence
# ══════════════════════════════════════════════════════════════

class GenerateReportBody(BaseModel):
    shift_type: str = "AUTO"  # "AUTO", "DAY", "NIGHT", or "CUSTOM"
    send_email: bool = True
    start_ts: Optional[float] = None
    end_ts: Optional[float] = None


@app.get("/api/reports")
def api_get_reports(limit: int = 50):
    """List generated shift reports."""
    return reporting_service.get_reports_list(limit=limit)


@app.get("/api/reports/{report_id}/pdf")
def api_get_report_pdf(report_id: int):
    """Download/view shift report PDF."""
    from fastapi.responses import FileResponse
    conn = reporting_service._conn()
    row = conn.execute("SELECT id, pdf_path FROM reports WHERE id = ?", (report_id,)).fetchone()
    if not row or not row["pdf_path"]:
        raise HTTPException(status_code=404, detail="Report record not found")
    
    pdf_p = paths.resolve_stored(row["pdf_path"])      # also finds a PDF that moved with the data folder
    if pdf_p is None:
        raise HTTPException(status_code=404, detail="Report PDF file not found on disk")
    
    return FileResponse(
        str(pdf_p),
        media_type="application/pdf",
        filename=pdf_p.name,
        headers={"Content-Disposition": f'inline; filename="{pdf_p.name}"'}
    )


@app.post("/api/reports/generate")
async def api_generate_report(body: GenerateReportBody = Body(...)):
    """Trigger on-demand shift report generation and email dispatch."""
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            None,
            reporting_service.generate_shift_report,
            body.shift_type,
            body.start_ts,
            body.end_ts,
            body.send_email,
        )
        return result
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Report generation failed: {exc}")


@app.get("/api/reports/stats")
def api_get_reporting_stats():
    """Returns reporting schedule status, buffer capacity, recipients, and next scheduled runs."""
    # Reports go out at every 6-hour slot (see ReportingService._due_reports).
    now = datetime.now()
    next_run = (now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=6 - now.hour % 6))
    next_shift = ", ".join(lbl.split(" (")[0] for lbl, _, _ in reporting_service._due_reports(next_run)) or "6-HOUR"

    sys_cfg = config_manager.get()
    buf_stats = reporting_service.get_buffer_stats()

    return {
        "enabled": getattr(sys_cfg, "reporting_enabled", True),
        "schedule_hours": [0, 6, 12, 18],
        "next_scheduled_run": next_run.strftime("%b %d, %Y %H:%M:%S IST"),
        "next_shift": next_shift,
        "recipients": getattr(sys_cfg, "report_email_recipients", ["pandalavacarji@gmail.com", "reportsclove@gmail.com"]),
        "sender_email": getattr(sys_cfg, "report_sender_email", "reportsclove@gmail.com"),
        "stored_count": buf_stats.get("stored_count", 0),
        "max_buffer": buf_stats.get("max_buffer", 69),
        "buffer_coverage_days": buf_stats.get("buffer_coverage_days", 34.5),
        "disk_usage_mb": buf_stats.get("disk_usage_mb", 0.0),
        "average_pdf_kb": buf_stats.get("average_pdf_kb", 0.0),
    }


# ══════════════════════════════════════════════════════════════
#  Watchdog Email & Diagnostics Endpoints
# ══════════════════════════════════════════════════════════════

@app.get("/api/watchdog/status")
def api_get_watchdog_status():
    """Returns real-time health watchdog telemetry and 24h health snapshot."""
    summary = watchdog.get_summary()
    daily_snapshot = watchdog_emailer.compile_daily_health_summary()
    sys_cfg = config_manager.get()
    return {
        "watchdog": summary,
        "daily_snapshot": daily_snapshot,
        "watchdog_alerts_enabled": getattr(sys_cfg, "watchdog_alerts_enabled", True),
        "daily_digest_enabled": getattr(sys_cfg, "daily_digest_enabled", True),
        "daily_digest_hour": getattr(sys_cfg, "daily_digest_hour", 8),
        "recipients": watchdog_emailer._get_recipients(),
    }


@app.post("/api/watchdog/test-alert", dependencies=[Depends(require_admin)])
def api_test_watchdog_alert():
    """Triggers an immediate test critical incident email to verified recipients."""
    success = watchdog_emailer.send_critical_alert(
        event_type="TEST_INCIDENT",
        title="Manual Watchdog Alert Diagnostic Test",
        message="This is a test critical watchdog notification initiated by the administrator to verify end-to-end alerting dispatch.",
        details={
            "Initiator": "Admin Dashboard",
            "Hardware Node": "NVIDIA Thor",
            "Pipeline Status": "Operational",
        },
        severity="CRITICAL",
        remediation="No action needed. Alerting pipeline is verified functional.",
        cooldown_sec=0.0,
    )
    return {"status": "ok", "dispatched": success, "message": "Test watchdog alert queued for transmission."}


@app.post("/api/watchdog/send-daily-digest", dependencies=[Depends(require_admin)])
def api_send_daily_digest():
    """Forces immediate compilation and email transmission of the 24-Hour System Health & Diagnostics Digest."""
    success = watchdog_emailer.send_daily_health_digest()
    return {"status": "ok", "dispatched": success, "message": "24-Hour System Health Digest compilation and email queued."}


@app.post("/api/watchdog/sweep-processes")
def api_sweep_processes():
    """Forces an immediate process table sanitation sweep to terminate stale or rogue processes."""
    cleaned = watchdog.audit_and_sanitize_processes(startup=False)
    return {
        "status": "ok",
        "cleaned_count": len(cleaned),
        "cleaned_processes": cleaned,
    }


@app.post("/api/watchdog/audit-containers", dependencies=[Depends(require_admin)])
async def api_audit_containers():
    """Forces an immediate container crash audit, log capture, and self-healing restart."""
    await watchdog._audit_and_heal_containers()
    return {
        "status": "ok",
        "summary": watchdog.get_summary(),
        "container_watchdog": container_manager.get_stats(),
    }



_index_html_cache: tuple[float, bytes] = (0.0, b"")

@app.get("/", include_in_schema=False)
async def serve_index_html():
    """Ultra-low-latency in-memory root handler with zero-stale Cache-Control."""
    global _index_html_cache
    index_path = FRONTEND_DIR / "index.html"
    try:
        mtime = os.path.getmtime(index_path)
        if _index_html_cache[0] != mtime or not _index_html_cache[1]:
            content = await asyncio.to_thread(index_path.read_bytes)
            _index_html_cache = (mtime, content)
        else:
            content = _index_html_cache[1]
    except Exception:
        content = await asyncio.to_thread(index_path.read_bytes)

    return Response(
        content=content,
        media_type="text/html; charset=utf-8",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


class FastStaticFiles(StaticFiles):
    """
    High-performance in-memory caching static files server.
    Completely eliminates anyio.to_thread threadpool bottlenecks,
    serving assets in sub-millisecond time even under heavy multi-camera streaming.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cache: dict[str, tuple[float, bytes, str]] = {}

    async def get_response(self, path: str, scope: Scope) -> Response:
        import mimetypes
        clean_path = path.strip("/") if path else "index.html"
        if not clean_path or clean_path == ".":
            clean_path = "index.html"

        # Only files inside the frontend folder are served from here. Without the containment
        # check a request for "/../.env" returned the file: any file the service user can read.
        base = Path(self.directory).resolve()
        file_path = (base / clean_path).resolve()
        if not file_path.is_relative_to(base) or not file_path.is_file():
            return await super().get_response(path, scope)

        try:
            mtime = os.path.getmtime(file_path)
            cached = self._cache.get(clean_path)
            if cached is not None and cached[0] == mtime:
                content, media_type = cached[1], cached[2]
            else:
                content = file_path.read_bytes()
                media_type, _ = mimetypes.guess_type(str(file_path))
                media_type = media_type or "application/octet-stream"
                self._cache[clean_path] = (mtime, content, media_type)

            headers = {}
            if clean_path.endswith(".html"):
                headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
                headers["Pragma"] = "no-cache"
                headers["Expires"] = "0"
            else:
                headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"

            return Response(content=content, media_type=media_type, headers=headers)
        except Exception:
            return await super().get_response(path, scope)

app.mount("/clips", StaticFiles(directory=str(CLIPS_DIR)), name="clips")
app.mount("/", FastStaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")

