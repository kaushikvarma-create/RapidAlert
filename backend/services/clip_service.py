"""
Clipping — real video clips of an event, and their export to outside storage.

A clip is the camera's own frames from `seconds_before` before an event to `seconds_after`
after it (default 6 s + 6 s), encoded as H.264 MP4, with a small JSON file beside it that
says what the clip shows. Clips can be copied to an S3 bucket, a folder or an HTTP endpoint,
automatically or on request.

This module knows nothing about alerts, the model or the dashboard. It needs only a frame
buffer (anything with get_buffered_frames(cam) -> [(BGR frame, monotonic time)]) and a
description of the event, so another product can use it as it is. RapidAlert is its only
user for now: backend/services/scheduler.py asks for a clip for each HIGH/MEDIUM result.

Settings: config/clips.json, read whenever it changes (no restart). A missing file means the
defaults below: clipping on, export off. The export credentials are not in that file: they
are in .env (S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY, CLIPS_HTTP_AUTHORIZATION),
which is not in git.

How a clip is made
  1. schedule_snapshot() is called at the event. It waits until `seconds_after` has passed,
     then copies that window of frames out of the buffer as JPEGs (in a worker thread). This
     has to happen at the event, not when the model answers: the buffer holds only 20 s, and
     a motion-triggered check takes 16 s on average (up to 24 s) to come back.
  2. If the event turns out to be worth a clip, clip_name() / url_for() give its name and URL
     at once and start_clip() encodes in the background, so nothing waits for the video.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.core import env as env_file
from backend.core.config import CLIPS_DIR, CONFIG_DIR

CLIPS_CONFIG_PATH = CONFIG_DIR / "clips.json"
VIDEO_DIR = CLIPS_DIR / "video"
VIDEO_URL_PREFIX = "/clips/video"          # CLIPS_DIR is served at /clips

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "severities": ["HIGH", "MEDIUM"],     # which results get a clip
    "seconds_before": 6.0,
    "seconds_after": 6.0,
    "jpeg_quality": 85,
    "bitrate_kbps": 2000,
    "retention_days": 7,                   # local copies older than this are deleted
    "max_gb": 5.0,                         # and the oldest go first above this size
    "export": {
        "enabled": False,
        "auto_severities": [],             # e.g. ["HIGH"]: export these as soon as they are made
        "type": "s3",                      # "s3" | "directory" | "http"
        "prefix": "rapidalert/",           # folder inside the bucket / directory / URL
        # s3 (AWS or any S3-compatible store)
        "bucket": "",
        "region": "",
        "endpoint_url": "",                # only for S3-compatible stores (MinIO, Wasabi, R2 ...)
                                           # keys: S3_ACCESS_KEY_ID / S3_SECRET_ACCESS_KEY in .env
        # directory (a mounted disk or network share)
        "directory": "",
        # http: each file is sent with PUT to <url>/<prefix><file name>
        "url": "",
        "headers": {},                     # CLIPS_HTTP_AUTHORIZATION in .env is added as Authorization
    },
}

MAX_SECONDS_EACH_SIDE = 15.0               # the frame buffer holds 20 s in all
ENCODE_TIMEOUT_SEC = 60


@dataclass
class ClipSnapshot:
    """The frames of one event window, already compressed."""
    cam: str
    center_wall: float                                  # wall-clock time of the event
    frames: List[Tuple[float, bytes]] = field(default_factory=list)   # (wall time, JPEG)


def _safe(text: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(text or "")).strip("_") or "clip"


class ClipService:
    def __init__(self, config_path: Path = CLIPS_CONFIG_PATH, video_dir: Path = VIDEO_DIR, env_get=env_file.get):
        self.config_path = Path(config_path)
        self._env = env_get                           # name -> value from .env (replaced in tests)
        self.video_dir = Path(video_dir)
        self._cfg_cache: Optional[Tuple[float, Dict[str, Any]]] = None
        self._tasks: set = set()
        self._prune_lock = threading.Lock()

    # ── Settings ─────────────────────────────────────────────────────

    def load_config(self) -> Dict[str, Any]:
        try:
            mtime = self.config_path.stat().st_mtime
        except OSError:
            mtime = 0.0
        if self._cfg_cache and self._cfg_cache[0] == mtime:
            return self._cfg_cache[1]
        cfg = json.loads(json.dumps(DEFAULTS))
        if mtime:
            try:
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                export = data.pop("export", None) if isinstance(data, dict) else None
                if isinstance(data, dict):
                    cfg.update(data)
                if isinstance(export, dict):
                    cfg["export"].update(export)
            except Exception as e:
                print(f"[Clips] ⚠️ Could not read {self.config_path.name} (using defaults): {e}")
        cfg["severities"] = [str(s).upper() for s in cfg.get("severities") or []]
        cfg["export"]["auto_severities"] = [str(s).upper() for s in cfg["export"].get("auto_severities") or []]
        for key in ("seconds_before", "seconds_after"):
            try:
                cfg[key] = min(MAX_SECONDS_EACH_SIDE, max(0.0, float(cfg[key])))
            except (TypeError, ValueError):
                cfg[key] = DEFAULTS[key]
        self._cfg_cache = (mtime, cfg)
        return cfg

    def wants(self, severity: Any) -> bool:
        cfg = self.load_config()
        return bool(cfg["enabled"]) and str(severity or "").upper() in cfg["severities"]

    # ── Step 1: copy the event window out of the frame buffer ────────

    def take_snapshot(self, frame_buffer, cam: str, center_mono: float,
                      before: Optional[float] = None, after: Optional[float] = None) -> ClipSnapshot:
        """Blocking (JPEG encoding): call from a worker thread."""
        import cv2      # loaded on first use, so importing this module stays light
        cfg = self.load_config()
        before = cfg["seconds_before"] if before is None else before
        after = cfg["seconds_after"] if after is None else after
        to_wall = time.time() - time.monotonic()
        params = [cv2.IMWRITE_JPEG_QUALITY, int(cfg["jpeg_quality"])]
        snap = ClipSnapshot(cam=cam, center_wall=center_mono + to_wall)
        for frame, ts in frame_buffer.get_buffered_frames(cam):
            if ts < center_mono - before or ts > center_mono + after:
                continue
            ok, buf = cv2.imencode(".jpg", frame, params)
            if ok:
                snap.frames.append((ts + to_wall, buf.tobytes()))
        return snap

    def schedule_snapshot(self, frame_buffer, cam: str, center_mono: Optional[float] = None) -> Optional[asyncio.Task]:
        """
        Start collecting the window around `center_mono` (default: now). Returns a task that
        yields a ClipSnapshot once `seconds_after` has passed, or None when clipping is off.
        Never raises.
        """
        try:
            cfg = self.load_config()
            if not cfg["enabled"] or not cfg["severities"]:
                return None
            center = time.monotonic() if center_mono is None else center_mono

            async def run() -> ClipSnapshot:
                wait = center + cfg["seconds_after"] + 0.3 - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                return await asyncio.to_thread(self.take_snapshot, frame_buffer, cam, center)

            task = asyncio.get_running_loop().create_task(run())
            task.add_done_callback(lambda t: t.cancelled() or t.exception())   # never "exception was never retrieved"
            return task
        except Exception as e:
            print(f"[Clips] ⚠️ Could not schedule a snapshot for {cam}: {type(e).__name__}: {e}")
            return None

    # ── Step 2: encode, describe, (export) ───────────────────────────

    def clip_name(self, cam: str, center_wall: float, label: str = "") -> str:
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(center_wall))
        return "_".join(p for p in (_safe(cam), stamp, _safe(label) if label else "") if p)

    @staticmethod
    def url_for(name: str) -> str:
        """Where the dashboard will find the clip once start_clip() has finished it."""
        return f"{VIDEO_URL_PREFIX}/{name}.mp4"

    def start_clip(self, snapshot_task: Optional[asyncio.Task], name: str,
                   meta: Optional[Dict[str, Any]] = None) -> Optional[asyncio.Task]:
        """
        Makes the clip `name` (from clip_name()) in a background task: waits for the snapshot,
        encodes, writes `meta` into the clip's JSON file, and exports it if the settings say so.
        Returns at once: the task (it yields the clip's description, or None if no clip could be
        made, and never raises), or None when there is no snapshot to work from.
        """
        if snapshot_task is None:
            return None
        meta = dict(meta or {})

        async def run() -> Optional[Dict[str, Any]]:
            try:
                snapshot = await snapshot_task
                info = await asyncio.to_thread(self.write_clip, snapshot, name, meta)
                if info is None:
                    return None
                info["path"] = str(self.video_dir / f"{name}.mp4")
                export_cfg = self.load_config()["export"]
                if export_cfg["enabled"] and str(meta.get("severity") or "").upper() in export_cfg["auto_severities"]:
                    await asyncio.to_thread(self.export_clip, name)
                return info
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[Clips] ❌ Clip {name} failed: {type(e).__name__}: {e}")
                return None

        task = asyncio.get_running_loop().create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def write_clip(self, snapshot: ClipSnapshot, name: str, meta: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """Blocking. Encodes the snapshot to <video_dir>/<name>.mp4 and writes <name>.json beside it."""
        frames = sorted(snapshot.frames, key=lambda f: f[0])
        if len(frames) < 2:
            print(f"[Clips] ⚠️ No clip for {snapshot.cam}: only {len(frames)} frame(s) in the window")
            return None
        cfg = self.load_config()
        self.video_dir.mkdir(parents=True, exist_ok=True)
        target = self.video_dir / f"{name}.mp4"
        duration = frames[-1][0] - frames[0][0]
        # Play at the speed the frames were captured: frames-1 intervals over the real duration.
        rate = Fraction(len(frames) - 1, 1) / Fraction(max(duration, 0.2)).limit_denominator(1000)
        rate = rate.limit_denominator(1000)
        started = time.monotonic()
        tmp_dir = Path(tempfile.mkdtemp(prefix="clip_", dir=str(self.video_dir)))
        tmp_out = tmp_dir / "out.mp4"
        try:
            for i, (_, jpeg) in enumerate(frames):
                (tmp_dir / f"{i:05d}.jpg").write_bytes(jpeg)
            # Software H.264 (x264): no GPU session, so it cannot disturb the model slices or the
            # live-view encoder. yuv420p + faststart = plays in every browser and phone.
            cmd = [
                "gst-launch-1.0", "-q", "-e",
                "multifilesrc", f"location={tmp_dir}/%05d.jpg", "index=0",
                f"caps=image/jpeg,framerate={rate.numerator}/{rate.denominator}",
                "!", "jpegdec", "!", "videoconvert", "!", "video/x-raw,format=I420",
                "!", "x264enc", "speed-preset=veryfast", f"bitrate={int(cfg['bitrate_kbps'])}",
                f"key-int-max={max(2, round(float(rate)) * 2)}",
                "!", "video/x-h264,profile=main", "!", "h264parse",
                "!", "mp4mux", "faststart=true", "!", "filesink", f"location={tmp_out}",
            ]
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=ENCODE_TIMEOUT_SEC)
            if proc.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size < 1000:
                err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
                print(f"[Clips] ❌ Encoding {name} failed: {err[-1] if err else 'no output'}")
                return None
            os.replace(tmp_out, target)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        info = {
            "name": name,
            "file": target.name,
            "camera": snapshot.cam,
            "event_time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(snapshot.center_wall)),
            "event_ts": round(snapshot.center_wall, 3),
            "start_ts": round(frames[0][0], 3),
            "end_ts": round(frames[-1][0], 3),
            "seconds_before": round(snapshot.center_wall - frames[0][0], 2),
            "seconds_after": round(frames[-1][0] - snapshot.center_wall, 2),
            "duration_sec": round(duration, 2),
            "frames": len(frames),
            "size_bytes": target.stat().st_size,
            "exports": [],
        }
        info.update({k: v for k, v in (meta or {}).items() if k not in info})
        self._write_info(name, info)
        print(f"[Clips] 🎬 {target.name}: {info['duration_sec']} s, {len(frames)} frames, "
              f"{info['size_bytes'] // 1024} KB, encoded in {time.monotonic() - started:.1f} s")
        self.prune()
        return info

    def _write_info(self, name: str, info: Dict[str, Any]) -> None:
        path = self.video_dir / f"{name}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    # ── Looking at what is stored ────────────────────────────────────

    def get_clip(self, name: str) -> Optional[Dict[str, Any]]:
        name = _safe(name[:-4] if name.endswith(".mp4") else name)
        mp4, js = self.video_dir / f"{name}.mp4", self.video_dir / f"{name}.json"
        if not mp4.exists():
            return None
        try:
            info = json.loads(js.read_text(encoding="utf-8"))
        except Exception:
            info = {"name": name, "file": mp4.name, "size_bytes": mp4.stat().st_size, "exports": []}
        info["url"] = f"{VIDEO_URL_PREFIX}/{mp4.name}"
        return info

    def list_clips(self, limit: int = 200) -> List[Dict[str, Any]]:
        if not self.video_dir.exists():
            return []
        files = sorted(self.video_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        return [c for c in (self.get_clip(p.stem) for p in files[:limit]) if c]

    def prune(self) -> int:
        """Deletes local clips past retention_days, then the oldest while the folder is over max_gb."""
        cfg = self.load_config()
        removed = 0
        with self._prune_lock:
            try:
                files = sorted(self.video_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
                cutoff = time.time() - float(cfg["retention_days"]) * 86400
                total = sum(p.stat().st_size for p in files)
                limit = float(cfg["max_gb"]) * 1024 ** 3
                for p in files:
                    size = p.stat().st_size
                    if p.stat().st_mtime < cutoff or total > limit:
                        p.unlink(missing_ok=True)
                        p.with_suffix(".json").unlink(missing_ok=True)
                        total -= size
                        removed += 1
            except Exception as e:
                print(f"[Clips] ⚠️ Pruning failed: {type(e).__name__}: {e}")
        return removed

    # ── Export ───────────────────────────────────────────────────────

    def export_problem(self, export_cfg: Dict[str, Any]) -> Optional[str]:
        """What is missing before an export can work, or None."""
        kind = export_cfg.get("type")
        if kind == "s3":
            missing = [label for key, label in (
                ("bucket", "bucket (config/clips.json)"),
                ("access_key_id", "S3_ACCESS_KEY_ID (.env)"),
                ("secret_access_key", "S3_SECRET_ACCESS_KEY (.env)"),
            ) if not export_cfg.get(key)]
            return f"s3: not set: {', '.join(missing)}" if missing else None
        if kind == "directory":
            return None if export_cfg.get("directory") else "directory: no directory set"
        if kind == "http":
            return None if export_cfg.get("url") else "http: no url set"
        return f"unknown export type {kind!r}"

    def export_clip(self, name: str, export_cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Blocking. Copies the clip and its JSON file to the configured destination and records
        the result in the JSON file. Works whether or not "export.enabled" is true: that switch
        only governs automatic exports. Returns {"ok": bool, "destination" | "error": str}.
        """
        export_cfg = dict(export_cfg or self.load_config()["export"])
        # Credentials come from .env only, never from the settings file.
        export_cfg["access_key_id"] = self._env("S3_ACCESS_KEY_ID")
        export_cfg["secret_access_key"] = self._env("S3_SECRET_ACCESS_KEY")
        if self._env("CLIPS_HTTP_AUTHORIZATION"):
            export_cfg["headers"] = dict(export_cfg.get("headers") or {}, Authorization=self._env("CLIPS_HTTP_AUTHORIZATION"))
        info = self.get_clip(name)
        if info is None:
            return {"ok": False, "error": f"no clip named {name}"}
        name = info["name"]
        problem = self.export_problem(export_cfg)
        if problem:
            return {"ok": False, "error": problem}
        mp4, js = self.video_dir / f"{name}.mp4", self.video_dir / f"{name}.json"
        prefix = str(export_cfg.get("prefix") or "")
        try:
            sender = {"s3": self._export_s3, "directory": self._export_directory, "http": self._export_http}[export_cfg["type"]]
            destination = sender(export_cfg, prefix, [(mp4, "video/mp4"), (js, "application/json")])
        except Exception as e:
            print(f"[Clips] ❌ Export of {name} failed: {type(e).__name__}: {str(e)[:300]}")
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}
        info.pop("url", None)
        info.setdefault("exports", []).append({"to": destination, "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        self._write_info(name, info)
        print(f"[Clips] ☁️ {mp4.name} exported to {destination}")
        return {"ok": True, "destination": destination}

    @staticmethod
    def _export_s3(cfg: Dict[str, Any], prefix: str, files: List[Tuple[Path, str]]) -> str:
        try:
            import boto3
        except ImportError as e:
            raise RuntimeError("the boto3 package is not installed (pip install boto3)") from e
        client = boto3.client(
            "s3",
            aws_access_key_id=cfg["access_key_id"],
            aws_secret_access_key=cfg["secret_access_key"],
            region_name=cfg.get("region") or None,
            endpoint_url=cfg.get("endpoint_url") or None,
        )
        for path, content_type in files:
            if path.exists():
                client.upload_file(str(path), cfg["bucket"], f"{prefix}{path.name}",
                                   ExtraArgs={"ContentType": content_type})
        return f"s3://{cfg['bucket']}/{prefix}{files[0][0].name}"

    @staticmethod
    def _export_directory(cfg: Dict[str, Any], prefix: str, files: List[Tuple[Path, str]]) -> str:
        folder = Path(cfg["directory"]) / prefix
        folder.mkdir(parents=True, exist_ok=True)
        for path, _ in files:
            if path.exists():
                shutil.copy2(path, folder / path.name)
        return str(folder / files[0][0].name)

    @staticmethod
    def _export_http(cfg: Dict[str, Any], prefix: str, files: List[Tuple[Path, str]]) -> str:
        import requests
        base = str(cfg["url"]).rstrip("/")
        for path, content_type in files:
            if not path.exists():
                continue
            headers = dict(cfg.get("headers") or {})
            headers["Content-Type"] = content_type
            with open(path, "rb") as f:
                resp = requests.put(f"{base}/{prefix}{path.name}", data=f, headers=headers, timeout=120)
            if resp.status_code >= 300:
                raise RuntimeError(f"HTTP {resp.status_code} for {path.name}")
        return f"{base}/{prefix}{files[0][0].name}"


clip_service = ClipService()
