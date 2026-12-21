"""What GET /api/version and GET /api/health/ready answer (backend/main.py holds the two routes).

Both answers are read from what the running services already hold; nothing here asks a model server,
starts a capture thread or writes anything:

  * the camera list is the one CameraManager last loaded (configured_names(): no sync of cameras.json,
    unlike get_config(), which can start and stop capture threads);
  * the model servers are counted from the health flags the pool's own background loop keeps
    (get_stats()); nothing probes them, so nothing here can mark a server healthy or unhealthy;
  * the database is opened read-only (mode=ro) once, for its schema version, and closed.

The status and doctor commands and the installer use only these two routes, never /api/health/vlm,
/api/vlm/health or /api/vlm/probe.

Everything is imported inside the functions: importing this module builds and opens nothing.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

FRESH_FRAME_SEC = 30.0           # a camera counts as sending video when its newest frame is younger (as _app_state)

_schema_versions: Dict[str, Optional[int]] = {}


def read_schema_version(db_path: Path) -> Optional[int]:
    """PRAGMA user_version of the database, read once through a read-only connection; None when it
    cannot be read (no file yet, or locked). A missing file is not created."""
    import sqlite3

    key = str(db_path)
    if _schema_versions.get(key) is not None:
        return _schema_versions[key]
    if not Path(db_path).is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        finally:
            conn.close()
    except Exception:            # sqlite3.Error, OSError: reported as unknown, never raised to the route
        return None
    _schema_versions[key] = version
    return version


def version_info(config_version: Any, schema_version: Optional[int], profile: str) -> Dict[str, Any]:
    """The answer of GET /api/version."""
    from backend import __version__

    return {
        "version": __version__,
        "config_version": config_version,
        "schema_version": schema_version,
        "profile": profile,
    }


def ready_state(*, camera_manager: Any, frame_store: Any, vlm_pool: Any,
                seconds_since_check: Callable[[list, float], Dict[str, float]],
                version: Dict[str, Any]) -> Dict[str, Any]:
    """
    The answer of GET /api/health/ready. Ready means: at least one model server is healthy by the
    background loop's last check, and, when cameras are configured, at least one sends video.
    Reads camera_manager.configured_names(), frame_store.get_frame_age() and vlm_pool.get_stats() only.
    """
    cams = list(camera_manager.configured_names())
    live = [c for c in cams if (lambda age: age is not None and age < FRESH_FRAME_SEC)(frame_store.get_frame_age(c))]
    shards = list(vlm_pool.get_stats())
    shards_ok = sum(1 for s in shards if s.get("healthy"))
    ages = seconds_since_check(live, time.monotonic()) if live else {}
    reasons = []
    if not shards_ok:
        reasons.append("no model server is healthy")
    if cams and not live:
        reasons.append("no camera is sending video")
    return {
        **version,
        "ready": not reasons,
        "reasons": reasons,
        "cameras": len(cams),
        "cameras_live": len(live),
        "shards": len(shards),
        "shards_ok": shards_ok,
        "last_check_age_s": int(min(ages.values())) if ages else None,
    }
