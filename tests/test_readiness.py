"""
GET /api/version and GET /api/health/ready (step 13): read-only, open, cheap.

What it pins:
  * the readiness builder (backend/app/readiness.py) reads the camera list without a sync
    (configured_names(), never get_config(), which reads cameras.json again and can start capture
    threads), reads the model servers' health flags without asking a server, and writes no flag;
  * the two routes in backend/main.py call only that builder: no get_config(), health_check() or probe();
  * the schema version is read through a read-only connection, and a missing database is not created;
  * VLMPool.health_view() and probe_view() (what the open GET /api/health/vlm and GET /api/vlm/health
    answer since step 14) change no health flag and ask no server.

backend.main is not imported (its import builds every service); the routes are read from source.
"""
from __future__ import annotations

import ast
import sqlite3
from pathlib import Path

import pytest

from backend.app import readiness

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "backend" / "main.py"


class NoSync:
    """A camera manager whose syncing calls fail the test."""

    def __init__(self, names):
        self.names = names

    def configured_names(self):
        return list(self.names)

    def get_config(self):
        raise AssertionError("readiness called camera_manager.get_config() (it syncs cameras.json)")

    def sync(self):
        raise AssertionError("readiness synced the camera list")


class Frames:
    def __init__(self, ages):
        self.ages = ages

    def get_frame_age(self, name):
        return self.ages.get(name)


class WatchedShard:
    """A shard whose health flag may be read but never written."""

    def __init__(self, url, healthy):
        object.__setattr__(self, "url", url)
        object.__setattr__(self, "healthy", healthy)
        object.__setattr__(self, "model", "m")

    def __setattr__(self, name, value):
        raise AssertionError(f"shard.{name} was written")


class PoolView:
    def __init__(self, shards):
        self.shards = shards

    def get_stats(self):
        return [{"url": s.url, "healthy": s.healthy} for s in self.shards]

    async def health_check(self):
        raise AssertionError("readiness asked the model servers (health_check)")

    async def probe(self):
        raise AssertionError("readiness asked the model servers (probe)")


def _ready(names, ages, shards, last_checks=None):
    return readiness.ready_state(camera_manager=NoSync(names), frame_store=Frames(ages), vlm_pool=PoolView(shards),
                                 seconds_since_check=lambda live, now: {c: (last_checks or {}).get(c, 5.0) for c in live},
                                 version={"version": "x"})


def test_ready_when_a_model_server_is_healthy_and_a_camera_sends_video():
    state = _ready(["A", "B"], {"A": 1.0, "B": 100.0}, [WatchedShard("u0", True), WatchedShard("u1", False)],
                   {"A": 12.7})
    assert state == {"version": "x", "ready": True, "reasons": [], "cameras": 2, "cameras_live": 1, "shards": 2,
                     "shards_ok": 1, "last_check_age_s": 12}


def test_not_ready_without_a_healthy_model_server_or_without_video():
    state = _ready(["A"], {}, [WatchedShard("u0", False)])
    assert state["ready"] is False
    assert state["reasons"] == ["no model server is healthy", "no camera is sending video"]
    assert state["last_check_age_s"] is None


def test_no_camera_configured_is_ready_with_a_healthy_server():
    assert _ready([], {}, [WatchedShard("u0", True)])["ready"] is True


def test_version_info_names_code_settings_database_and_profile():
    from backend import __version__
    assert readiness.version_info(3, 0, "production") == {"version": __version__, "config_version": 3,
                                                           "schema_version": 0, "profile": "production"}


def test_schema_version_read_only_and_missing_database_not_created(tmp_path):
    missing = tmp_path / "none.db"
    assert readiness.read_schema_version(missing) is None
    assert not missing.exists()
    db = tmp_path / "a.db"
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA user_version = 7")
    before = db.read_bytes()
    assert readiness.read_schema_version(db) == 7
    assert db.read_bytes() == before


def _function(name: str) -> ast.AST:
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)


def _called_names(node: ast.AST) -> set:
    return {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
            for n in ast.walk(node) if isinstance(n, ast.Call)}


@pytest.mark.parametrize("handler", ["api_version", "api_health_ready", "_version_info"])
def test_the_routes_call_neither_get_config_nor_the_model_servers(handler):
    called = _called_names(_function(handler))
    assert not called & {"get_config", "sync", "health_check", "probe", "get_cam", "config_for_file"}


def test_the_ready_route_uses_the_builder():
    assert "ready_state" in _called_names(_function("api_health_ready"))


def test_configured_names_does_not_sync(monkeypatch):
    from backend.services.camera_manager import CameraManager
    manager = CameraManager(Path("/nonexistent/cameras.json"), frame_store=None)
    manager._config = [{"name": "A"}, {"name": "B", "enabled": False}, {"name": ""}, {"name": "C", "enabled": True}]
    monkeypatch.setattr(manager, "sync", lambda: (_ for _ in ()).throw(AssertionError("synced")))
    assert manager.configured_names() == ["A", "C"]


def _pool_with(shards):
    from backend.services.vlm_client import VLMPool
    pool = VLMPool.__new__(VLMPool)
    pool._shards = shards
    return pool


def test_health_view_and_probe_view_change_no_flag_and_ask_no_server():
    pool = _pool_with([WatchedShard("http://127.0.0.1:1/x:8000", True), WatchedShard("http://127.0.0.1:1:8001", False)])
    assert pool.health_view() == {"http://127.0.0.1:1/x:8000": True, "http://127.0.0.1:1:8001": False}
    view = pool.probe_view()
    assert [(v["healthy"], v["ping_ms"], v["port"]) for v in view] == [(True, None, "8000"), (False, None, "8001")]
