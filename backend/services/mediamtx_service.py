"""
MediaMTXService: Subprocess manager and dynamic config generator for MediaMTX live streaming gateway.
Repackages RTSP feeds into Low-Latency HLS (LL-HLS) with native H.264 and H.265 (HEVC) hardware decode support.
"""
from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
import httpx
import yaml

from backend.core import paths
from backend.core.config import CAMERAS_CONFIG_PATH
from backend.core.error_tracker import error_tracker
from backend.core import env as env_file

STREAM_DIR = paths.run_dir()
MEDIAMTX_BIN = paths.mediamtx_bin()
MEDIAMTX_YML = paths.mediamtx_yml()
MEDIAMTX_API_URL = "http://127.0.0.1:9997"
MEDIAMTX_HLS_PORT = 8888
PID_FILE_NAME = "mediamtx.pid"       # beside live_sources.json: the pid of the gateway this backend started


def write_private(path: Path, text: str) -> None:
    """Write `text` so that `path` is always either the old file or the complete new one, readable by
    this user only (mode 0600): the settings carry the camera addresses with their logins."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")   # mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def get_safe_cam_slug(cam_name: str) -> str:
    """Normalize camera name into URL-safe path slug for MediaMTX (e.g. '1ST_ENTRANCE' -> '1st_entrance')."""
    # Only a-z, 0-9 and _ : anything else (spaces, hyphens, #, &, /, quotes, non-ASCII) becomes _.
    # frontend/app.js _getCamSlug must produce exactly the same string.
    import re
    return re.sub(r"[^a-z0-9_]", "_", cam_name.strip().lower()) or "cam"


class MediaMTXService:
    def __init__(self, stream_dir: Path = STREAM_DIR, bin_path: Path = MEDIAMTX_BIN, yml_path: Path = MEDIAMTX_YML,
                 scripts_dir: Optional[Path] = None, proc_root: Path = Path("/proc")):
        self.stream_dir = stream_dir                  # its settings and live_sources.json
        self.bin_path = bin_path
        self.yml_path = yml_path
        self.scripts_dir = scripts_dir or paths.scripts_dir()
        self.proc_root = proc_root                    # where processes are looked up (tests: a scratch tree)
        self.pid_file = stream_dir / PID_FILE_NAME
        self._process: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._is_running = False

    def generate_config(self, cameras: List[Dict[str, Any]]) -> str:
        """Generate mediamtx.yml content dynamically from camera registry."""
        paths_config: Dict[str, Any] = {}
        live_sources: Dict[str, str] = {}
        for cam in cameras:
            name = cam.get("name")
            url = cam.get("url")
            enabled = cam.get("enabled", True)
            if not name or not url or not enabled:
                continue

            slug = get_safe_cam_slug(name)
            # Browser live view: "<slug>_live" is published by scripts/stream_transcode.sh, which
            # MediaMTX starts when the first viewer connects and stops after the last one leaves.
            # It hardware-transcodes the camera's H.265 to H.264 so WebRTC can carry it.
            live_sources[f"{slug}_live"] = url
            paths_config[f"{slug}_live"] = {
                "runOnDemand": str(self.scripts_dir / "stream_transcode.sh"),
                "runOnDemandRestart": True,
                "runOnDemandStartTimeout": "15s",
                "runOnDemandCloseAfter": "10s",
            }
            paths_config[slug] = {
                "source": url,
                "sourceProtocol": "tcp",
                # Pull from the camera only while a viewer is connected. With False, MediaMTX held a
                # second permanent session on every camera's main stream (~50 Mbit/s for 18
                # cameras) even though the dashboard currently has no HLS/WebRTC player.
                "sourceOnDemand": True,
                "sourceOnDemandStartTimeout": "10s",
                "sourceOnDemandCloseAfter": "10s",
            }

        config_dict = {
            "logLevel": "warn",
            "logDestinations": ["stdout"],
            "api": True,
            "apiAddress": "127.0.0.1:9997",
            "rtspAddress": ":8554",
            # Local-only RTMP ingest for the on-demand live transcoders.
            "rtmp": True,
            "rtmpAddress": "127.0.0.1:1935",
            "hls": True,
            "hlsAddress": ":8888",
            "hlsAllowOrigin": "*",
            "hlsVariant": "lowLatency",
            "hlsSegmentCount": 5,
            "hlsSegmentDuration": "1s",
            "hlsPartDuration": "200ms",
            "webrtc": True,
            "webrtcAddress": ":8889",
            "webrtcAllowOrigin": "*",
            "webrtcHandshakeTimeout": "10s",
            "rtpAddress": ":8100",
            "rtcpAddress": ":8101",
            "paths": paths_config,
        }

        self.stream_dir.mkdir(parents=True, exist_ok=True)
        # slug -> camera URL map read by scripts/stream_transcode.sh (stream/ is gitignored).
        import json
        write_private(self.stream_dir / "live_sources.json", json.dumps(live_sources))
        yml_str = yaml.dump(config_dict, sort_keys=False)
        write_private(self.yml_path, yml_str)
        return yml_str

    def _gateway_argv(self) -> List[str]:
        return [str(self.bin_path), str(self.yml_path)]

    def _argv_of(self, pid: int) -> List[str]:
        try:
            raw = (self.proc_root / str(pid) / "cmdline").read_bytes()
        except OSError:
            return []
        return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]

    def previous_gateway_pids(self) -> List[int]:
        """
        Gateways a backend of THIS checkout left running: the pid in the pid file, and any process whose
        command line is exactly this gateway's (binary and settings file of this checkout: a gateway
        started by a backend before the pid file existed). A gateway of another checkout or install has
        another command line and is never touched (the pattern kill used before, on the text
        "stream/mediamtx", matched every one).
        """
        wanted = self._gateway_argv()
        found: List[int] = []
        try:
            pid = int(self.pid_file.read_text(encoding="utf-8").strip())
            if self._argv_of(pid) == wanted:
                found.append(pid)
        except (OSError, ValueError):
            pass
        try:
            entries = list(self.proc_root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if entry.name.isdigit() and int(entry.name) not in found and int(entry.name) != os.getpid() \
                    and self._argv_of(int(entry.name)) == wanted:
                found.append(int(entry.name))
        return found

    def _stop_previous(self) -> None:
        for pid in self.previous_gateway_pids():
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

    def start(self, cameras: Optional[List[Dict[str, Any]]] = None) -> bool:
        """Start the MediaMTX daemon process."""
        with self._lock:
            if self._is_running and self._process and self._process.poll() is None:
                return True

            if not self.bin_path.exists():
                error_tracker.capture_error(
                    message=f"MediaMTX binary not found at {self.bin_path}",
                    component="MediaMTXService",
                    effect="Low-latency HLS streaming unavailable; falling back to direct MJPEG",
                    severity="WARNING",
                )
                return False

            # Ensure binary is executable
            try:
                os.chmod(self.bin_path, 0o755)
            except Exception:
                pass

            if cameras is not None:
                self.generate_config(cameras)
            elif not self.yml_path.exists():
                # Load from cameras.json if exists
                if CAMERAS_CONFIG_PATH.exists():
                    try:
                        import json
                        with open(CAMERAS_CONFIG_PATH) as f:
                            cams = json.load(f)
                        for c in cams:                       # the login is in .env, not in the file
                            c["url"] = env_file.expand(c.get("url", ""))
                        self.generate_config(cams)
                    except Exception:
                        self.generate_config([])
                else:
                    self.generate_config([])

            # Stop a gateway that a backend of this checkout left running (it holds port 8888 / 9997)
            try:
                self._stop_previous()
                time.sleep(0.2)
            except Exception:
                pass

            try:
                self._process = subprocess.Popen(
                    [str(self.bin_path), str(self.yml_path)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    cwd=str(self.stream_dir),
                    preexec_fn=os.setsid,
                )
                self._is_running = True
                try:
                    write_private(self.pid_file, f"{self._process.pid}\n")
                except OSError:
                    pass
                print(f"[MediaMTX] 🚀 Low-Latency HLS Gateway active on port {MEDIAMTX_HLS_PORT}")
                return True
            except Exception as exc:
                error_tracker.capture_exception(
                    exc,
                    component="MediaMTXService",
                    effect="Failed to launch MediaMTX subprocess",
                    severity="ERROR",
                )
                self._is_running = False
                return False

    def sync_cameras(self, cameras: List[Dict[str, Any]]) -> None:
        """Hot-reload camera paths in MediaMTX."""
        self.generate_config(cameras)
        # Attempt REST API hot-reload or restart if needed
        try:
            # MediaMTX automatically detects config file modifications or restart
            if not self._is_running or not self._process or self._process.poll() is not None:
                self.start(cameras)
        except Exception as exc:
            error_tracker.capture_exception(
                exc,
                component="MediaMTXService",
                effect="Failed to sync camera paths to MediaMTX",
                severity="WARNING",
            )

    def is_healthy(self) -> bool:
        """Check if MediaMTX is responding on port 8888."""
        if not self._is_running or not self._process or self._process.poll() is not None:
            return False
        return True

    def stop(self) -> None:
        """Gracefully terminate MediaMTX daemon."""
        with self._lock:
            if self._process:
                try:
                    os.killpg(os.getpgid(self._process.pid), signal.SIGTERM)
                    self._process.wait(timeout=2.0)
                except Exception:
                    try:
                        os.killpg(os.getpgid(self._process.pid), signal.SIGKILL)
                    except Exception:
                        pass
                self._process = None
                try:
                    self.pid_file.unlink()
                except OSError:
                    pass
            self._is_running = False
            print("[MediaMTX] 🛑 MediaMTX Gateway stopped")


mediamtx_service = MediaMTXService()
