"""
Step 10 of the restructure: the construction block of backend/main.py moved to
backend/app/container.py, the start and stop lists to backend/app/lifecycle.py.

Proved here with recording stand-ins, never with the real services (nothing is built, nothing
starts, backend.main is not imported):

* the wiring manifest: build_services("production") calls the same constructors with the same
  arguments in the same order, sets the same two scheduler attributes, and makes each back-wiring
  call exactly once (pinned below as recorded from the block as it stood in backend/main.py);
* the lifecycle order: start_all/stop_all of the production profile call the services in the order
  of tests/golden/lifecycle.json (stop is not the reverse of start);
* the profile switch reads RAPIDALERT_PROFILE and refuses an unknown name.
The route table is pinned from source by tests/test_contract_goldens.py and checked on the running
selftest app by tests/test_selftest.py.
"""
from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest

from backend.app import container, lifecycle

ROOT = Path(__file__).resolve().parents[1]

CLASS_TO_INSTANCE = {
    "FrameStore": "frame_store", "CameraManager": "camera_manager", "VLMPool": "vlm_pool", "ResultStore": "result_store",
    "AlertEngine": "alert_engine", "WSManager": "ws_manager", "StorageManager": "storage", "AuthService": "auth_service",
    "ReportingService": "reporting_service", "WatchdogEmailer": "watchdog_emailer", "PromptManager": "prompt_manager",
    "NetworkService": "network_service", "DeadlineScheduler": "scheduler", "Diagnostics": "diagnostics",
    "SceneTriggerEngine": "scene_trigger", "SystemWatchdog": "watchdog",
}

# Module -> names that _build_production imports from it.
IMPORTED = {
    "backend.core.config": ["CAMERAS_CONFIG_PATH", "DATA_DIR", "DATABASE_PATH", "PROMPTS_CONFIG_PATH",
                            "SYSTEM_CONFIG_PATH", "config_manager"],
    "backend.core.error_tracker": ["error_tracker"],
    "backend.app.crash_logging": ["install_crash_logging"],
    "backend.services.camera_manager": ["CameraManager"],
    "backend.services.frame_store": ["FrameStore"],
    "backend.services.vlm_client": ["VLMPool"],
    "backend.services.prompt_manager": ["PromptManager"],
    "backend.services.result_store": ["ResultStore"],
    "backend.services.alert_engine": ["AlertEngine"],
    "backend.services.scheduler": ["DeadlineScheduler"],
    "backend.services.ws_manager": ["WSManager"],
    "backend.services.storage": ["StorageManager"],
    "backend.services.auth_service": ["AuthService"],
    "backend.services.reporting_service": ["ReportingService"],
    "backend.services.metrics_monitor": ["metrics_loop"],
    "backend.services.scene_trigger": ["SceneTriggerEngine"],
    "backend.services.watchdog": ["SystemWatchdog"],
    "backend.services.watchdog_emailer": ["WatchdogEmailer"],
    "backend.services.whatsapp_notifier": ["whatsapp_notifier"],
    "backend.services.blackbox": ["blackbox"],
    "backend.services.diagnostics": ["Diagnostics"],
    "backend.services.container_manager": ["container_manager"],
    "backend.services.mediamtx_service": ["mediamtx_service"],
    "backend.services.network_service": ["NetworkService"],
    "backend.app.time_sync": ["build_time_sync"],
    "backend.app.mail_logs": ["add_host_records"],
}


def _show(value: Any) -> Any:
    if isinstance(value, Rec):
        return value._name
    if isinstance(value, (list, tuple)):
        return [_show(v) for v in value]
    if callable(value) and hasattr(value, "__name__"):
        return f"<{value.__name__}>"
    return value


class Rec:
    """Stands in for a class, an object or a value: records calls and attribute sets, in one ordered log."""

    def __init__(self, log: list, name: str, returns: str = ""):
        object.__setattr__(self, "_log", log)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_returns", returns)

    def __getattr__(self, attr: str) -> "Rec":
        if attr.startswith("__"):
            raise AttributeError(attr)
        if self._name == "config_manager" and attr == "get":
            return Rec(self._log, "config_manager.get", returns="sys_cfg")
        return Rec(self._log, f"{self._name}.{attr}")

    def __setattr__(self, attr: str, value: Any) -> None:
        self._log.append(["set", f"{self._name}.{attr}", _show(value)])

    def __call__(self, *args: Any, **kwargs: Any) -> "Rec":
        self._log.append(["call", self._name, [_show(a) for a in args], {k: _show(v) for k, v in sorted(kwargs.items())}])
        return Rec(self._log, self._returns or f"{self._name}()")

    def __iter__(self):
        return iter([Rec(self._log, f"{self._name}[0]")])

    def __truediv__(self, other: Any) -> "Rec":
        return Rec(self._log, f"{self._name} / {other!r}")


# Recorded from the construction block as it stood in backend/main.py (lines 126-308 of commit 6470c29),
# run against the same stand-ins. Order, arguments and back-wiring must not change.
EXPECTED_MANIFEST = [
    ["call", "config_manager.get", [], {}],
    ["call", "config_manager.finish_start", [], {}],
    ["call", "FrameStore", ["sys_cfg.frame_width", "sys_cfg.jpeg_quality"], {}],
    ["call", "CameraManager", ["CAMERAS_CONFIG_PATH", "frame_store"], {}],
    ["call", "sys_cfg.vllm_endpoints[0].model_dump", [], {}],
    ["call", "VLMPool", [["sys_cfg.vllm_endpoints[0].model_dump()"]], {}],
    ["call", "ResultStore", [], {}],
    ["call", "AlertEngine", [], {}],
    ["call", "WSManager", [], {}],
    ["call", "StorageManager", ["DATABASE_PATH"], {}],
    ["call", "AuthService", ["DATABASE_PATH"], {}],
    ["call", "ReportingService", ["DATABASE_PATH", "SYSTEM_CONFIG_PATH", "vlm_pool", "frame_store"], {}],
    ["call", "WatchdogEmailer", [], {"camera_manager": "camera_manager", "config_path": "SYSTEM_CONFIG_PATH",
                                     "db_path": "DATABASE_PATH", "frame_store": "frame_store", "vlm_pool": "vlm_pool"}],
    ["call", "add_host_records", ["watchdog_emailer"], {}],
    ["call", "PromptManager", ["PROMPTS_CONFIG_PATH"], {"cameras_config_provider": "camera_manager.get_config"}],
    ["call", "NetworkService", [], {"broadcaster": "ws_manager.broadcast", "config_manager": "config_manager",
                                    "dashboard_port": "sys_cfg.dashboard_port"}],
    ["call", "DeadlineScheduler", [], {
        "alert_engine": "alert_engine", "broadcast_fn": "ws_manager.broadcast", "camera_manager": "camera_manager",
        "default_heartbeat_sec": "sys_cfg.default_heartbeat_sec", "frame_store": "frame_store",
        "initial_concurrency": "sys_cfg.initial_concurrency", "max_concurrency": "sys_cfg.max_concurrency",
        "prompt_manager": "prompt_manager", "result_store": "result_store", "storage": "storage", "vlm_pool": "vlm_pool"}],
    ["set", "scheduler.incident_frames_max_sets", "sys_cfg.incident_frames_max_sets"],
    ["set", "scheduler.incident_frames_max_gb", "sys_cfg.incident_frames_max_gb"],
    ["call", "alert_engine.set_broadcaster", ["ws_manager.broadcast"], {}],
    ["call", "Diagnostics", ["watchdog_emailer"], {"app_state": "<_app_state>", "cameras_online": "<_diag_cameras_online>",
                                                   "log_error": "error_tracker.capture_error",
                                                   "shards_healthy": "<_diag_shards_healthy>"}],
    ["call", "build_time_sync", ["camera_manager"], {}],
    ["call", "alert_engine.set_notifier", ["whatsapp_notifier.notify"], {}],
    ["call", "error_tracker.set_broadcaster", ["ws_manager.broadcast"], {}],
    ["call", "error_tracker.set_watchdog_emailer", ["watchdog_emailer"], {}],
    ["call", "error_tracker.set_context_provider", ["<_error_context>"], {}],
    ["call", "SceneTriggerEngine", [], {
        "alert_engine": "alert_engine", "broadcast_fn": "ws_manager.broadcast", "camera_manager": "camera_manager",
        "default_threshold": "sys_cfg.scene_threshold", "device": "auto", "event_cooldown": "sys_cfg.event_cooldown",
        "frame_store": "frame_store", "major_threshold": "sys_cfg.dino_major_threshold",
        "minor_threshold": "sys_cfg.dino_minor_threshold", "model_name": "sys_cfg.dinov2_model",
        "on_incident_callback": "scheduler.queue_incident", "semantic_interval": "sys_cfg.semantic_interval"}],
    ["call", "SystemWatchdog", [], {
        "broadcast_fn": "ws_manager.broadcast", "camera_manager": "camera_manager", "container_mgr": "container_manager",
        "frame_store": "frame_store", "incident_state_path": "DATA_DIR / 'watchdog_incidents.json'", "interval_sec": 15.0,
        "storage": "storage", "vlm_pool": "vlm_pool", "watchdog_emailer": "watchdog_emailer", "ws_manager": "ws_manager"}],
]

BACK_WIRING = ["alert_engine.set_broadcaster", "alert_engine.set_notifier", "error_tracker.set_broadcaster",
               "error_tracker.set_watchdog_emailer", "error_tracker.set_context_provider"]


def _probe(name: str):
    def probe():
        raise AssertionError("a probe must not be called while the services are built")
    probe.__name__ = name
    return probe


def _build_with_stand_ins(monkeypatch) -> tuple:
    log: List[list] = []
    for module_name, names in IMPORTED.items():
        fake = types.ModuleType(module_name)
        for name in names:
            setattr(fake, name, Rec(log, name, returns=CLASS_TO_INSTANCE.get(name, "")))
        monkeypatch.setitem(sys.modules, module_name, fake)
    services = container.build_services(
        "production", cameras_online=_probe("_diag_cameras_online"), shards_healthy=_probe("_diag_shards_healthy"),
        app_state=_probe("_app_state"), error_context=_probe("_error_context"))
    return log, services


def test_wiring_manifest_is_the_block_of_backend_main(monkeypatch):
    log, _services = _build_with_stand_ins(monkeypatch)
    assert json.loads(json.dumps(log)) == EXPECTED_MANIFEST


def test_each_back_wiring_call_happens_exactly_once(monkeypatch):
    log, _services = _build_with_stand_ins(monkeypatch)
    calls = [entry[1] for entry in log if entry[0] == "call"]
    for name in BACK_WIRING:
        assert calls.count(name) == 1, name
    assert calls.count("config_manager.finish_start") == 1


def test_services_carry_the_names_backend_main_assigns(monkeypatch):
    _log, services = _build_with_stand_ins(monkeypatch)
    assert services.profile == lifecycle.PRODUCTION
    for cls, name in CLASS_TO_INSTANCE.items():
        assert getattr(services, name)._name == name
    assert services.sys_cfg._name == "sys_cfg"
    for name in ("blackbox", "container_manager", "mediamtx_service", "metrics_loop", "config_manager",
                 "install_crash_logging"):
        assert getattr(services, name)._name == name
    main = (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    for name in list(CLASS_TO_INSTANCE.values()) + ["sys_cfg", "blackbox", "container_manager", "mediamtx_service"]:
        assert f"\n{name} = services.{name}\n" in main, name


def test_profile_comes_from_the_environment():
    assert container.profile_from_environment({}) == "production"
    assert container.profile_from_environment({"RAPIDALERT_PROFILE": "selftest"}) == "selftest"
    with pytest.raises(SystemExit):
        container.profile_from_environment({"RAPIDALERT_PROFILE": "productoin"})


def test_importing_the_composition_root_builds_nothing():
    """container, lifecycle and crash_logging import the services only inside their functions."""
    import ast
    for name in ("container", "lifecycle", "crash_logging"):
        tree = ast.parse((ROOT / "backend" / "app" / f"{name}.py").read_text(encoding="utf-8"))
        top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        assert not [n for n in top if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("backend.services")]


# ── lifecycle order ───────────────────────────────────────────────

async def _nothing() -> None:
    return None


class Svc:
    """A service stand-in: every method records its name when it is called (before it is awaited or run as a task)."""

    def __init__(self, log: list, name: str):
        self._log, self._name = log, name

    def __getattr__(self, attr: str):
        full = f"{self._name}.{attr}"

        def method(*args: Any, **kwargs: Any):
            self._log.append((full, args, kwargs))
            return _nothing() if attr in ASYNC_METHODS else Svc(self._log, f"{full}()")
        return method


ASYNC_METHODS = {"start", "stop", "watch_loop", "start_watchdog", "close_all"}
SYNC_START_STOP = {"blackbox", "scene_trigger", "watchdog", "reporting_service", "diagnostics", "mediamtx_service",
                   "camera_manager", "time_sync"}


class _SyncStartStop(Svc):
    def __getattr__(self, attr: str):
        full = f"{self._name}.{attr}"

        def method(*args: Any, **kwargs: Any):
            self._log.append((full, args, kwargs))
            return Svc(self._log, f"{full}()")
        return method


def _services(log: list, profile: str) -> types.SimpleNamespace:
    names = ["blackbox", "watchdog_emailer", "camera_manager", "vlm_pool", "scheduler", "scene_trigger", "watchdog",
             "reporting_service", "diagnostics", "mediamtx_service", "prompt_manager", "ws_manager", "network_service",
             "config_manager", "time_sync"]
    s = types.SimpleNamespace(profile=profile, home="<home>")
    for name in names:
        setattr(s, name, (_SyncStartStop if name in SYNC_START_STOP else Svc)(log, name))

    def install_crash_logging(shutdown):
        log.append(("install_crash_logging", (shutdown,), {}))

    def metrics_loop(broadcast):
        log.append(("metrics_loop", (broadcast,), {}))
        return _nothing()
    s.install_crash_logging, s.metrics_loop = install_crash_logging, metrics_loop
    return s


class _Task:
    def __init__(self, log: list):
        self._log = log

    def cancel(self) -> None:
        self._log.append(("task.cancel", (), {}))


def _golden_calls(part: str) -> List[str]:
    golden = json.loads((ROOT / "tests" / "golden" / "lifecycle.json").read_text(encoding="utf-8"))
    # time.monotonic and print are not services; log_system_event is written by backend/main.py after stop_all.
    names: List[str] = []
    for e in golden[part]:
        if "call" in e and e["call"] not in ("time.monotonic", "print", "log_system_event"):
            names += e.get("calls_in_arguments", []) + [e["call"]]       # arguments are evaluated first
    renamed = {"_install_crash_logging": "install_crash_logging", "_config_sync_loop": "config_sync_loop"}
    return [renamed.get(n, n) for n in names]


def _run_start(log: list, profile: str):
    s, shutdown, bg_tasks = _services(log, profile), lifecycle.ShutdownState(), []
    shutdown.is_shutting_down = True

    def config_sync_loop():
        log.append(("config_sync_loop", (), {}))
        return _nothing()

    async def go():
        t_start = await lifecycle.start_all(s, shutdown, bg_tasks, config_sync_loop)
        await asyncio.gather(*bg_tasks)
        return t_start
    t_start = asyncio.run(go())
    return s, shutdown, bg_tasks, t_start


def test_start_list_order_equals_the_golden():
    log: list = []
    _s, shutdown, bg_tasks, t_start = _run_start(log, "production")
    assert [name for name, _a, _k in log] == _golden_calls("start")
    assert shutdown.is_shutting_down is False and len(bg_tasks) == 3 and isinstance(t_start, float)
    args = {name: (a, k) for name, a, k in log}
    assert args["network_service.start_watchdog"] == ((), {"interval_sec": 10.0})
    assert args["mediamtx_service.start"][0][0]._name == "camera_manager.get_config()"


def test_stop_list_order_equals_the_golden_and_is_not_the_reverse():
    log: list = []
    s, shutdown = _services(log, "production"), lifecycle.ShutdownState()
    uptime, summary = asyncio.run(lifecycle.stop_all(s, shutdown, [_Task(log)], 0.0))
    assert [name for name, _a, _k in log] == _golden_calls("stop")
    assert shutdown.is_shutting_down is True
    assert log[0][0] == "watchdog_emailer.mark_clean_shutdown" and log[-1][0] == "camera_manager.stop_all"
    assert summary._name == "watchdog.get_summary()" and uptime > 0


def test_selftest_lists_touch_no_host_component():
    host = {"blackbox", "watchdog", "reporting_service", "diagnostics", "mediamtx_service", "network_service",
            "metrics_loop", "time_sync"}
    log: list = []
    _run_start(log, "selftest")
    asyncio.run(lifecycle.stop_all(_services(log, "selftest"), lifecycle.ShutdownState(), [_Task(log)], 0.0))
    owners = {name.split(".")[0] for name, _a, _k in log}
    assert not owners & host, owners & host
    assert {"watchdog_emailer", "camera_manager", "vlm_pool", "scheduler", "scene_trigger"} <= owners
