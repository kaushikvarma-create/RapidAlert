"""`python3 -m backend.cli selftest`: the application, end to end, in a second process that cannot touch the live system.

What it does, in this order:
  1. Refuses unless the selftest port (default 7100) is free and none of the live system's ports.
  2. Makes a temporary RAPIDALERT_HOME, marks it, and moves the working directory into it (so nothing
     that matches processes by their working directory takes this one for the live backend; its command
     line does not name the ASGI target either).
  3. Installs its own tripwire: a connect to the dashboard, model server, camera or stream ports
     (7000, 8000, 8001, 554, 8554) or to any address that is not loopback is refused and recorded, and
     every process start is recorded; a refused connect, or a program outside EXPECTED_PROGRAMS, fails the run.
  4. Starts the fake model server (backend/app/fakes/fake_vlm.py) on a free loopback port, writes the
     settings of the selftest home, and serves the application on 127.0.0.1 with RAPIDALERT_PROFILE=selftest
     (backend/app/profiles.py builds the services; backend/app/lifecycle.py starts and stops them).
  5. Checks: the route table of the running app equals tests/golden/routes.json (when the checkout has it);
     GET /api/version names the selftest profile and GET /api/health/ready turns ready (one camera
     live, one model server healthy) within a minute; after the synthetic camera changes its picture, the
     drift trigger fires, the scheduler asks the fake model, an alert is made, a row is stored, a WebSocket
     `alert` message arrives; the model request has the form of tests/golden/model_request; the stop is clean and quick and leaves the clean-shutdown mark.
  6. Prints the result (and writes it as JSON with --report), removes the home unless --keep-home, and exits
     0 only when every check passed.

--serve skips step 5 and keeps serving until interrupted, for a look at the dashboard.
Only the standard library and the backend are used; backend.app is imported inside the functions.
"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import socket
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

CAMERA = "SELFTEST_CAM"
# Programs the application starts in this profile, none of which reaches outside the process's own files: the
# library lookup of ctypes (ldconfig -p), the CPU description a library reads (lscpu) and the encoder of an
# alert's short clip (alert_engine -> clip_recorder). Any other process start fails the run.
EXPECTED_PROGRAMS = frozenset({"ldconfig", "lscpu", "gst-launch-1.0"})
DEFAULT_TIMEOUT_SEC = 240.0
STOP_LIMIT_SEC = 5.0
HEARTBEAT_NEVER_SEC = 1e9          # no routine check during the run: the one analysis is the trigger's
_PROCESS_EVENTS = ("subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "os.spawn", "os.fork", "os.forkpty")


# ── the tripwire ──────────────────────────────────────────────────

class Tripwire:
    """Refuses and records connects to the live system's ports or off the machine; records process starts."""

    def __init__(self, forbidden_ports) -> None:
        self.forbidden_ports = frozenset(forbidden_ports)
        self.refused: List[str] = []
        self.processes: List[str] = []
        self.active = False

    def check(self, sock: Any, address: Any) -> None:
        if not self.active or getattr(sock, "family", None) not in (socket.AF_INET, socket.AF_INET6) \
                or not isinstance(address, tuple):
            return
        host, port = str(address[0]), int(address[1])
        try:
            loopback = ipaddress.ip_address(host.split("%")[0]).is_loopback
        except ValueError:
            loopback = host == "localhost"
        if port in self.forbidden_ports or not loopback:
            self.refused.append(f"{host}:{port}")
            raise PermissionError(f"selftest tripwire: connect to {host}:{port} refused")

    def audit(self, event: str, args: Any) -> None:
        if self.active and event in _PROCESS_EVENTS:
            self.processes.append(program_of(event, args))

    def unexpected_processes(self) -> List[str]:
        return [p for p in self.processes if p not in EXPECTED_PROGRAMS]

    def install(self) -> None:
        real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
        wire = self

        def connect(sock, address):
            wire.check(sock, address)
            return real_connect(sock, address)

        def connect_ex(sock, address):
            wire.check(sock, address)
            return real_connect_ex(sock, address)

        socket.socket.connect = connect          # type: ignore[method-assign]
        socket.socket.connect_ex = connect_ex    # type: ignore[method-assign]
        sys.addaudithook(self.audit)
        self.active = True


def program_of(event: str, args: Any) -> str:
    """The name of the program a process-start audit event runs ('fork' when none is named)."""
    try:
        if event == "subprocess.Popen":
            executable, argv = args[0], args[1]
            first = executable or (argv if isinstance(argv, (str, bytes)) else argv[0])
        elif event == "os.system":
            first = str(args[0]).split()[0]
        elif event in ("os.posix_spawn", "os.exec", "os.spawn"):
            first = args[0] if event != "os.spawn" else args[1]
        else:
            return "fork"
        if isinstance(first, bytes):
            first = first.decode("utf-8", "replace")
        return os.path.basename(str(first).split()[0]) or "?"
    except (IndexError, TypeError, ValueError):
        return "?"


def child_processes(pid: Optional[int] = None) -> List[str]:
    """Names of the processes whose parent is `pid` (this process), from /proc."""
    pid = os.getpid() if pid is None else pid
    out: List[str] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        name, rest = stat[stat.index("(") + 1:stat.rindex(")")], stat[stat.rindex(")") + 2:].split()
        if len(rest) > 1 and int(rest[1]) == pid:
            out.append(name)
    return out


# ── the selftest home ─────────────────────────────────────────────

def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def make_home(marker: str) -> Path:
    home = Path(tempfile.mkdtemp(prefix="rapidalert-selftest-"))
    (home / marker).write_text(f"selftest home made by pid {os.getpid()}\n", encoding="utf-8")
    return home


def write_settings(model_url: str, model: str, port: int) -> None:
    """The settings of the selftest home (the path resolver already points into it)."""
    from backend.core import paths
    config = paths.config_dir()
    config.mkdir(parents=True, exist_ok=True)
    paths.ensure_runtime_dirs()
    (config / "system.json").write_text(json.dumps({
        "vllm_endpoints": [{"url": model_url, "model": model}],
        "dashboard_port": port,
        "auto_start_vllm": False,
    }, indent=2), encoding="utf-8")
    (config / "cameras.json").write_text(json.dumps([
        {"name": CAMERA, "url": "synthetic://selftest", "enabled": True, "heartbeat_sec": HEARTBEAT_NEVER_SEC},
    ], indent=2), encoding="utf-8")
    (config / "clips.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")


def selftest_environment(home: Path, port: int) -> Dict[str, str]:
    from backend.app import guard
    return {
        guard.HOME_VARIABLE: str(home),
        guard.PROFILE_VARIABLE: guard.SELFTEST,
        guard.SELFTEST_PORT_VARIABLE: str(port),
        "RAPIDALERT_DINO_DEVICE": "cpu",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "PYTHONWARNINGS": "ignore:resource_tracker:UserWarning",
    }


# ── checks ────────────────────────────────────────────────────────

def _app_of(loaded: Any) -> Any:
    """The application object under the middleware the server wraps around it."""
    for _ in range(10):
        if hasattr(loaded, "routes") and hasattr(loaded, "router"):
            return loaded
        loaded = getattr(loaded, "app", None)
    raise RuntimeError("the application object was not found under the server's middleware")


def route_table(app: Any) -> List[Dict[str, Any]]:
    """The routes of the running app in registration order: kind, method, path, def or async def, admin."""
    import inspect

    def admin(dependant: Any) -> bool:
        return any(getattr(d.call, "__name__", "") == "require_admin" or admin(d) for d in dependant.dependencies)

    def flat(routes: Any, prefix: str, guarded: bool):
        for route in routes:
            inner = getattr(route, "original_router", None)          # an included router (newer FastAPI keeps it whole)
            if inner is not None:
                context = getattr(route, "include_context", None)
                extra = [getattr(d, "dependency", None) for d in (getattr(context, "dependencies", None) or [])]
                yield from flat(inner.routes, prefix + (getattr(context, "prefix", "") or ""),
                                guarded or any(getattr(f, "__name__", "") == "require_admin" for f in extra))
            else:
                yield prefix, guarded, route

    rows: List[Dict[str, Any]] = []
    for prefix, guarded, route in flat(app.routes, "", False):
        kind = type(route).__name__
        if kind == "Mount":
            rows.append({"kind": "mount", "path": prefix + route.path or "/"})
        elif kind == "APIWebSocketRoute":
            rows.append({"kind": "websocket", "path": prefix + route.path})
        elif kind == "APIRoute":
            for method in sorted(route.methods):
                rows.append({"kind": "http", "method": method, "path": prefix + route.path,
                             "def": "async def" if inspect.iscoroutinefunction(route.endpoint) else "def",
                             "admin": guarded or admin(route.dependant)})
    return rows


def golden_route_table(golden: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = []
    for route in sorted(golden["routes"], key=lambda r: r["registration_order"]):
        if route["kind"] == "http":
            rows.append({"kind": "http", "method": route["method"], "path": route["path"], "def": route["def"],
                         "admin": route["admin"]})
        elif route["kind"] in ("websocket", "mount"):
            rows.append({"kind": route["kind"], "path": route["path"]})
    return rows


def request_form(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The form of an image request: keys, roles, how many images, the fixed numbers."""
    content = payload["messages"][1]["content"]
    return {
        "keys": sorted(payload),
        "roles": [m["role"] for m in payload["messages"]],
        "images": sum(1 for part in content if isinstance(part, dict) and part.get("type") == "image_url"),
        "max_tokens": payload.get("max_tokens"),
        "temperature": payload.get("temperature"),
    }


async def _wait_for(predicate, timeout: float, what: str, step: float = 0.25) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(step)
    raise TimeoutError(f"timed out after {timeout:.0f}s waiting for {what}")


async def _checks(server: Any, port: int, fake: Any, code_root: Path, result: Dict[str, Any], deadline: float) -> None:
    import aiohttp
    from backend.app import profiles
    from backend.app.fakes import synthetic_camera
    from backend.core import paths

    services = profiles.built()
    checks = result["checks"]
    checks["profile_is_selftest"] = services is not None and services.profile == "selftest"

    golden_path = code_root / "tests" / "golden" / "routes.json"
    if golden_path.is_file():
        live = route_table(_app_of(server.config.loaded_app))
        golden = golden_route_table(json.loads(golden_path.read_text(encoding="utf-8")))
        checks["routes_equal_golden"] = live == golden
        result["routes"] = {"live": len(live), "golden": len(golden)}
        if live != golden:
            result["routes"]["only_live"] = [r for r in live if r not in golden][:10]
            result["routes"]["only_golden"] = [r for r in golden if r not in live][:10]
    else:
        result["routes"] = "not compared: this install has no tests/golden/routes.json"

    base = f"http://127.0.0.1:{port}"
    messages: List[Dict[str, Any]] = []
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{base}/api/auth/status") as resp:
            checks["http_answers"] = resp.status == 200
        async with session.get(f"{base}/api/version") as resp:
            version = await resp.json() if resp.status == 200 else {}
            checks["version_route"] = version.get("profile") == "selftest" and bool(version.get("version"))
        ready: Dict[str, Any] = {}

        async def poll_ready() -> bool:
            async with session.get(f"{base}/api/health/ready") as resp:
                ready.clear()
                ready.update(await resp.json())
                return resp.status == 200 and ready.get("ready") is True

        ready_deadline = time.monotonic() + max(1.0, min(60.0, deadline - time.monotonic()))
        while not await poll_ready() and time.monotonic() < ready_deadline:
            await asyncio.sleep(0.5)
        result["ready"] = dict(ready)
        checks["ready_route"] = ready.get("ready") is True and ready.get("cameras_live") == 1 \
            and ready.get("shards_ok") == 1
        ws = await session.ws_connect(f"{base}/ws")

        async def read() -> None:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    messages.append(json.loads(msg.data))

        reader = asyncio.create_task(read())
        try:
            left = lambda: max(1.0, deadline - time.monotonic())        # noqa: E731
            await _wait_for(lambda: any(m.get("type") == "init" for m in messages), min(30.0, left()), "the init message")
            checks["websocket_init"] = True
            # The trigger compares each picture with the one before: wait until it has a baseline for the camera.
            await _wait_for(lambda: CAMERA in services.scene_trigger.latest_drifts, left(),
                            "the drift trigger to load its model and see the camera")
            result["baseline_drift"] = services.scene_trigger.latest_drifts.get(CAMERA)
            synthetic_camera.change_scene()
            t_change = time.monotonic()
            alert = await _wait_for(lambda: next((m for m in messages if m.get("type") == "alert"
                                                  and (m.get("data") or {}).get("cam") == CAMERA), None),
                                    left(), "a WebSocket alert for the synthetic camera")
            result["seconds_change_to_alert"] = round(time.monotonic() - t_change, 1)
            result["alert"] = {k: alert["data"].get(k) for k in ("severity", "safety", "trigger_mode")}
            checks["websocket_alert"] = True
            checks["alert_in_engine"] = any(a.get("cam") == CAMERA for a in services.alert_engine.get_recent(10))

            def stored() -> list:
                uri = f"file:{paths.database_path()}?mode=ro"
                with sqlite3.connect(uri, uri=True) as db:
                    return db.execute("SELECT trigger_mode, severity FROM analyses WHERE cam = ?", (CAMERA,)).fetchall()
            rows = await _wait_for(stored, min(20.0, left()), "the stored analysis")
            result["stored_rows"] = [list(r) for r in rows]
            checks["database_row"] = any(r[0] == "TRIGGER" for r in rows)
        finally:
            reader.cancel()
            await ws.close()

    chats = fake.chat_requests()
    result["model_requests"] = len(chats)
    checks["model_was_asked"] = len(chats) >= 1
    if chats:
        form = request_form(chats[-1])
        result["model_request_form"] = form
        golden_request = code_root / "tests" / "golden" / "model_request" / "five_frames.json"
        expected_keys = sorted(json.loads(golden_request.read_text(encoding="utf-8"))) if golden_request.is_file() \
            else ["chat_template_kwargs", "max_tokens", "messages", "model", "repetition_penalty", "temperature"]
        checks["model_request_form"] = (form["keys"] == expected_keys and form["roles"] == ["system", "user"]
                                        and 1 <= form["images"] <= 5 and form["max_tokens"] == 256
                                        and form["temperature"] == 0.15)


async def _serve(args: argparse.Namespace, port: int, fake: Any, code_root: Path, wire: Tripwire,
                 result: Dict[str, Any]) -> None:
    import uvicorn

    config = uvicorn.Config("backend.main:app", host="127.0.0.1", port=port, loop="asyncio", lifespan="on",
                            log_level="warning", timeout_graceful_shutdown=2)
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())
    deadline = time.monotonic() + args.timeout
    try:
        while not server.started:
            if serving.done():
                serving.result()
                raise RuntimeError("the server stopped before it started")
            if time.monotonic() > deadline:
                raise TimeoutError("the server did not start in time")
            await asyncio.sleep(0.2)
        result["started_after_sec"] = round(args.timeout - (deadline - time.monotonic()), 1)
        if args.serve:
            print(f"[selftest] serving on http://127.0.0.1:{port}  (home {result['home']}); Ctrl+C stops it")
            await serving
            return
        try:
            await asyncio.wait_for(_checks(server, port, fake, code_root, result, deadline),
                                   timeout=max(1.0, deadline - time.monotonic()))
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if not serving.done():
            t_stop = time.monotonic()
            server.should_exit = True
            await serving
            result["stop_sec"] = round(time.monotonic() - t_stop, 2)


def _finish(result: Dict[str, Any], home: Path, wire: Tripwire) -> None:
    checks = result["checks"]
    try:
        from backend.core import paths
        state = json.loads((paths.data_dir() / "system_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    checks["clean_shutdown_mark"] = state.get("status") == "CLEAN_SHUTDOWN"
    if "stop_sec" in result:
        checks["stop_in_time"] = result["stop_sec"] <= STOP_LIMIT_SEC
    result["refused_connects"] = list(wire.refused)
    result["programs_started"] = sorted(set(wire.processes))
    result["unexpected_processes"] = wire.unexpected_processes()
    result["child_processes"] = child_processes()
    checks["no_forbidden_connect"] = not wire.refused
    checks["no_unexpected_process"] = not result["unexpected_processes"]
    checks["no_child_left_running"] = not result["child_processes"]
    result["passed"] = "error" not in result and all(checks.values())


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m backend.cli selftest")
    parser.add_argument("--serve", action="store_true", help="keep serving for a look at the dashboard")
    parser.add_argument("--port", type=int, default=None, help="selftest port (default 7100)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SEC, help="time limit of the checks")
    parser.add_argument("--report", type=Path, default=None, help="write the result as JSON to this file")
    parser.add_argument("--keep-home", action="store_true", help="leave the temporary home for a look")
    args = parser.parse_args(argv)

    from backend.app import guard
    from backend.app.fakes.fake_vlm import FakeModelServer

    port = guard.SELFTEST_DEFAULT_PORT if args.port is None else args.port
    if port in guard.LIVE_PORTS:
        print(f"[selftest] refused: port {port} belongs to the live system", file=sys.stderr)
        return 2
    if not port_is_free(port):
        print(f"[selftest] refused: 127.0.0.1:{port} is taken", file=sys.stderr)
        return 2
    report = args.report.resolve() if args.report else None

    wire = Tripwire(guard.LIVE_PORTS)
    wire.install()
    home = make_home(guard.SELFTEST_MARKER)
    for name in ("RAPIDALERT_CONFIG_DIR", "RAPIDALERT_DATA_DIR", "RAPIDALERT_LOG_DIR", "RAPIDALERT_ENV_FILE",
                 "RAPIDALERT_LEGACY_ROOTS", "RAPIDALERT_PORT"):
        os.environ.pop(name, None)
    os.environ.update(selftest_environment(home, port))
    from backend.core import paths
    paths.reset()
    code_root = paths.code_root()
    if str(code_root) not in sys.path:
        sys.path.insert(0, str(code_root))
    paths.enter(home)

    fake = FakeModelServer().start()
    result: Dict[str, Any] = {"home": str(home), "port": port, "model_server": fake.url, "checks": {}}
    try:
        if fake.port in guard.LIVE_PORTS:
            raise RuntimeError("the fake model server got a port of the live system")
        write_settings(fake.url, fake.model, port)
        asyncio.run(_serve(args, port, fake, code_root, wire, result))
    except BaseException as exc:                      # noqa: BLE001 - reported, then the run fails
        if isinstance(exc, KeyboardInterrupt) and args.serve:
            pass
        else:
            result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        fake.stop()
        _finish(result, home, wire)
        text = json.dumps(result, indent=2, default=str)
        print(text)
        if report is not None:
            report.write_text(text + "\n", encoding="utf-8")
        if not args.keep_home:
            import shutil
            paths.enter(tempfile.gettempdir())
            shutil.rmtree(home, ignore_errors=True)
    if args.serve:
        return 0 if not wire.refused and not wire.unexpected_processes() else 1
    return 0 if result["passed"] else 1
