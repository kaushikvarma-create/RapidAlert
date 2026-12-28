"""
ClipRecorder: Asynchronously records and encodes incident video clips (MP4).
Stitches temporal multi-frame sequences into web-optimized H.264 video clips
with pruning to maintain the storage limit.
"""
from __future__ import annotations

import asyncio
import base64
import os
import shutil
import tempfile
import threading
import time
from fractions import Fraction
from pathlib import Path
from typing import List, Optional, Union

import numpy as np

from backend.core.config import CLIPS_DIR
from backend.core.error_tracker import error_tracker
from backend.services.video_encoder import FRAME_NAME, encode_jpegs

BITRATE_KBPS = 2000
PRUNE_EVERY_SEC = 60
ENCODE_TIMEOUT_SEC = 10          # the alert waits for its clip; encoding normally takes about 0.1 s


class ClipRecorder:
    def __init__(
        self,
        clips_dir: Path = CLIPS_DIR,
        max_total_mb: int = 5120,
        default_fps: float = 2.0,
    ):
        self.clips_dir = Path(clips_dir)          # made by create_clip, not when the recorder is built
        self.max_total_mb = max_total_mb
        self.default_fps = default_fps
        self._lock = threading.Lock()
        self._next_prune = 0.0

    def create_clip(
        self,
        cam_name: str,
        event_id: str,
        frames: Union[List[np.ndarray], List[str]],
        fps: Optional[float] = None,
    ) -> Optional[str]:
        """
        Synchronously (or inside thread worker) stitches frames into an MP4 clip.
        Returns the web-accessible relative URL (e.g. '/clips/<event_id>.mp4') or None.
        """
        import cv2      # loaded on first use, so importing this module stays light
        if not frames or len(frames) < 2:
            return None

        clean_event_id = "".join(c for c in event_id if c.isalnum() or c in ("-", "_"))
        if not clean_event_id:
            clean_event_id = f"clip_{int(time.time() * 1000)}"

        target_file = self.clips_dir / f"{clean_event_id}.mp4"
        fps_val = fps or self.default_fps

        try:
            self.clips_dir.mkdir(parents=True, exist_ok=True)
            # 1. Decode / prepare numpy frames
            np_frames: List[np.ndarray] = []
            for item in frames:
                if isinstance(item, np.ndarray):
                    np_frames.append(item)
                elif isinstance(item, str) and item:
                    # Base64 JPEG string
                    try:
                        b64_str = item.split(",")[-1] if "," in item else item
                        img_bytes = base64.b64decode(b64_str)
                        nparr = np.frombuffer(img_bytes, np.uint8)
                        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
                        if img is not None:
                            np_frames.append(img)
                    except Exception:
                        continue

            if len(np_frames) < 2:
                return None

            # Standardize resolution (match first frame)
            h, w = np_frames[0].shape[:2]
            # Ensure dimensions are even numbers for H.264 encoder compatibility
            if w % 2 != 0:
                w -= 1
            if h % 2 != 0:
                h -= 1

            resized_frames = []
            for f in np_frames:
                if f.shape[0] != h or f.shape[1] != w:
                    resized_frames.append(cv2.resize(f, (w, h), interpolation=cv2.INTER_AREA))
                else:
                    resized_frames.append(f)

            # 2. Encode as H.264, each picture shown for two frame times so a short clip is easy to follow.
            # The finished file is moved into place, so a clip that failed never leaves a broken video.
            work = Path(tempfile.mkdtemp(prefix="clip_", dir=str(self.clips_dir)))
            try:
                for i, f in enumerate(resized_frames):
                    cv2.imwrite(str(work / FRAME_NAME.format(i)), f, [cv2.IMWRITE_JPEG_QUALITY, 92])
                rate = Fraction(fps_val).limit_denominator(1000) / 2
                problem = encode_jpegs(work, work / "out.mp4", rate, BITRATE_KBPS, ENCODE_TIMEOUT_SEC)
                if problem:
                    raise RuntimeError(f"the video encoder failed: {problem}")
                os.replace(work / "out.mp4", target_file)
            finally:
                shutil.rmtree(work, ignore_errors=True)

            # 3. Prune old clips asynchronously
            self.prune()

            return f"/clips/{clean_event_id}.mp4"

        except Exception as exc:
            error_tracker.capture_exception(
                exc,
                component="ClipRecorder",
                camera=cam_name,
                effect=f"Failed to render incident video clip for {event_id}",
                severity="WARNING",
            )
            return None

    async def async_create_clip(
        self,
        cam_name: str,
        event_id: str,
        frames: Union[List[np.ndarray], List[str]],
        fps: Optional[float] = None,
    ) -> Optional[str]:
        """Runs create_clip in background thread pool."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            self.create_clip,
            cam_name,
            event_id,
            frames,
            fps,
        )

    def prune(self) -> None:
        """Keeps the folder below max_total_mb, oldest clips first; looks at most once a minute.
        Clips past `clip_retention_hours` are removed by StorageManager.prune_expired_clips."""
        try:
            with self._lock:
                if time.monotonic() < self._next_prune:
                    return
                self._next_prune = time.monotonic() + PRUNE_EVERY_SEC
                files = []
                for path in self.clips_dir.glob("*.mp4"):
                    try:
                        info = path.stat()
                    except FileNotFoundError:
                        continue                # just removed for its age
                    files.append((info.st_mtime, info.st_size, path))
                files.sort()

                total_bytes = sum(size for _, size, _ in files)
                max_bytes = self.max_total_mb * 1024 * 1024
                for _, size, path in files:
                    if total_bytes <= max_bytes:
                        break
                    try:
                        path.unlink(missing_ok=True)
                        total_bytes -= size
                    except OSError:
                        pass
        except Exception as exc:
            error_tracker.capture_exception(
                exc,
                component="ClipRecorder",
                effect="Failed to prune old incident video clips",
                severity="WARNING",
            )


# Global singleton instance
clip_recorder = ClipRecorder()
