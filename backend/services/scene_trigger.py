"""
SceneTriggerEngine: DINOv2-based lightweight real-time scene change detector.
Runs facebook/dinov2-small on CUDA at 1-2 FPS per active camera.
Computes cosine embedding drift between consecutive samples.
When drift exceeds the threshold, captures pre-trigger context, awaits post-trigger progression,
and dispatches an Incident Event to the Scheduler for evaluation by the vision-language model.
"""
from __future__ import annotations

import asyncio
import time
from typing import Callable, Dict, List, Optional
import cv2
import numpy as np
import torch
from PIL import Image
from transformers import AutoImageProcessor, AutoModel

from backend.core.config import (
    DEFAULT_DINOV2_MODEL,
    DEFAULT_SCENE_THRESHOLD,
    DEFAULT_SEMANTIC_INTERVAL,
    DEFAULT_EVENT_COOLDOWN,
    DINOV2_INPUT_WIDTH,
    HIGH_RES_FRAME_WIDTH,
    HIGH_RES_JPEG_QUALITY,
    TEMPORAL_THUMB_WIDTH,
    TEMPORAL_THUMB_QUALITY,
)
from backend.core.config import config_manager
from backend.core.error_tracker import error_tracker
from backend.services.clip_service import clip_service


# Frames sent to the model for a trigger, in seconds relative to the trigger frame: the lead-up
# from the buffer, then what followed. The last post offset is also how long the analysis waits.
#
# The total (pre + trigger + post) must not exceed the model server's image limit, which is
# `--limit-mm-per-prompt {"image": 5}` in scripts/start_vllm.sh: a request with more images is
# refused outright (HTTP 400) and the trigger is lost. To send more frames, raise that limit
# and recreate both model containers first, then change these.
PRE_TRIGGER_OFFSETS = (-5.0, -2.0)
POST_TRIGGER_OFFSETS = (2.5, 5.0)
MAX_TRIGGER_FRAMES = 5


class SceneTriggerEngine:
    LOAD_RETRY_SEC = 60.0    # after a failed model load at start-up, try again this often
    _hf_kwargs: dict = {}    # how from_pretrained is called; set by _load()

    def __init__(
        self,
        frame_store,
        camera_manager,
        on_incident_callback: Callable,
        broadcast_fn: Optional[Callable] = None,
        alert_engine = None,
        model_name: str = DEFAULT_DINOV2_MODEL,
        device: str = "cpu",
        default_threshold: float = DEFAULT_SCENE_THRESHOLD,
        major_threshold: float = 0.060,
        minor_threshold: float = 0.030,
        semantic_interval: float = DEFAULT_SEMANTIC_INTERVAL,
        event_cooldown: float = DEFAULT_EVENT_COOLDOWN,
    ):
        self.frame_store = frame_store
        self.camera_manager = camera_manager
        self.on_incident_callback = on_incident_callback
        self.broadcast_fn = broadcast_fn
        self.alert_engine = alert_engine
        self.model_name = model_name
        self.device = device  # resolved in start() ('auto' -> cuda:0 on the MIG slice, else cpu)
        self.dtype = torch.float32  # resolved in start(): fp16 on CUDA, fp32 on CPU
        self.default_threshold = default_threshold
        self.major_threshold = major_threshold
        self.minor_threshold = minor_threshold
        self.semantic_interval = semantic_interval
        self.event_cooldown = event_cooldown

        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._processor = None
        self._model = None

        # Per-camera state
        self._prev_embeddings: Dict[str, np.ndarray] = {}
        self._last_event_time: Dict[str, float] = {}
        self._last_sample_time: Dict[str, float] = {}
        self._cam_first_seen: Dict[str, float] = {}
        self._active_collectors: Dict[str, asyncio.Task] = {}
        self.latest_drifts: Dict[str, float] = {}

    @staticmethod
    def _resolve_device(requested: str) -> str:
        """
        'auto'/'cuda' -> 'cuda:0' when CUDA is available, else 'cpu'.
        With MIG, CUDA_VISIBLE_DEVICES pins this process to ONE MIG instance
        (backend_mig_uuid), so index 0 is always that slice - never address a
        MIG UUID directly via torch. Env RAPIDALERT_DINO_DEVICE overrides.
        """
        import os
        req = (os.environ.get("RAPIDALERT_DINO_DEVICE") or requested or "auto").lower()
        if req == "cpu":
            return "cpu"
        if torch.cuda.is_available() and torch.cuda.device_count() > 0:
            return "cuda:0"
        print("[SceneTrigger] ⚠️ CUDA unavailable; DINOv2 will run on CPU")
        return "cpu"

    def _resolve_dtype(self) -> torch.dtype:
        """fp16 by default on CUDA. RAPIDALERT_DINO_DTYPE=fp32|fp16|bf16 overrides."""
        import os
        if self.device == "cpu":
            return torch.float32
        choice = os.environ.get("RAPIDALERT_DINO_DTYPE", "fp16").lower()
        return {"fp32": torch.float32, "bf16": torch.bfloat16}.get(choice, torch.float16)

    def _load_model(self) -> None:
        self.dtype = self._resolve_dtype()
        self._model = AutoModel.from_pretrained(self.model_name, **self._hf_kwargs).to(self.device, dtype=self.dtype)
        self._model.eval()

    def _load(self) -> None:
        """
        Load the processor and the model, from the copy on disk first.

        The plain from_pretrained() call asks huggingface.co about the model even when a complete
        copy is in the local cache, and fails outright if the name cannot be resolved. On
        2026-11-23 the Thor and its network switch were powered up together: the backend started
        before the switch was passing traffic, the load failed, and drift triggers stayed off for
        the whole run (only routine checks ran). So the local copy is used without touching the
        network, and the network is only asked when the model is not on disk yet.
        """
        last_exc: Optional[Exception] = None
        for local_only in (True, False):
            self._hf_kwargs = {"local_files_only": True} if local_only else {}
            try:
                self._processor = AutoImageProcessor.from_pretrained(self.model_name, **self._hf_kwargs)
                try:
                    self._load_model()
                    self._warmup()
                except Exception as gpu_exc:
                    if self.device == "cpu" or isinstance(gpu_exc, OSError):
                        raise          # OSError = the files could not be loaded; CPU would not help
                    print(f"[SceneTrigger] ⚠️ GPU init failed ({gpu_exc}); falling back to CPU")
                    self.device = "cpu"
                    self._load_model()
                return
            except Exception as exc:
                last_exc = exc
                if local_only:
                    print(f"[SceneTrigger] Model not loadable from the local cache ({type(exc).__name__}); trying huggingface.co ...")
        raise last_exc

    async def _retry_load_loop(self) -> None:
        """Keep trying to load the model after a failed start, then begin monitoring."""
        while self._running:
            await asyncio.sleep(self.LOAD_RETRY_SEC)
            try:
                await asyncio.to_thread(self._load)
            except Exception as exc:
                print(f"[SceneTrigger] ⚠️ DINOv2 still not loaded ({type(exc).__name__}: {str(exc)[:120]}); retrying in {self.LOAD_RETRY_SEC:.0f}s")
                continue
            print(
                f"[SceneTrigger] ✅ DINOv2 ready on {self.device.upper()} "
                f"({str(self.dtype).replace('torch.', '')}) after retry; drift triggers are on"
            )
            self._task = asyncio.create_task(self._monitor_loop(), name="scene-trigger-loop")
            return

    def _warmup(self) -> None:
        dummy = np.zeros((224, 224, 3), dtype=np.uint8)
        inp = self._processor(images=Image.fromarray(dummy), return_tensors="pt").to(self.device)
        with torch.inference_mode():
            self._model(pixel_values=inp["pixel_values"].to(self.dtype))

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        try:
            self.device = self._resolve_device(self.device)
            print(f"[SceneTrigger] Loading {self.model_name} on {self.device}...")
            self._load()
            print(
                f"[SceneTrigger] ✅ DINOv2 ready on {self.device.upper()} "
                f"({str(self.dtype).replace('torch.', '')}) for scene shift detection"
            )
        except Exception as exc:
            error_tracker.capture_exception(
                exc,
                component="SceneTrigger",
                effect=(f"Failed to load DINOv2 model '{self.model_name}' on {self.device}; drift triggers are OFF "
                        f"until it loads (retrying every {self.LOAD_RETRY_SEC:.0f}s)"),
                severity="CRITICAL",
            )
            # Do not leave triggers off for the whole run: keep trying in the background.
            self._task = asyncio.create_task(self._retry_load_loop(), name="scene-trigger-load-retry")
            return

        self._task = asyncio.create_task(self._monitor_loop(), name="scene-trigger-loop")

    def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
        for task in self._active_collectors.values():
            task.cancel()
        self._active_collectors.clear()

    async def _monitor_loop(self) -> None:
        while self._running:
            try:
                active_cams = self.camera_manager.get_active_cameras()
                now = time.monotonic()

                # Pass 1: pick every camera that is due and grab its frame (same rules as before).
                due: list[tuple[str, float]] = []
                frames: list[np.ndarray] = []
                for cam_name in active_cams:
                    if cam_name not in self._cam_first_seen:
                        self._cam_first_seen[cam_name] = now

                    # Respect sampling interval per camera
                    if now - self._last_sample_time.get(cam_name, 0) < self.semantic_interval:
                        continue

                    # Don't sample if currently collecting post-trigger frames
                    if cam_name in self._active_collectors and not self._active_collectors[cam_name].done():
                        continue

                    latest = self.frame_store.get_latest(cam_name)
                    if latest is None:
                        continue

                    frame, frame_ts = latest
                    self._last_sample_time[cam_name] = now
                    due.append((cam_name, frame_ts))
                    frames.append(frame)

                # One batched DINOv2 forward pass for all due cameras, in a worker thread, instead
                # of one thread hop + GPU call per camera (18 per cycle on the slice vLLM shares).
                embs = await asyncio.to_thread(self._extract_embeddings, frames) if frames else []

                # Pass 2: per-camera drift evaluation, unchanged.
                for (cam_name, frame_ts), emb in zip(due, embs):
                    if emb is None:
                        continue

                    # Enforce 3.0s warmup guard so initial baseline stabilizes without false triggers
                    if (now - self._cam_first_seen[cam_name]) < 3.0:
                        self._prev_embeddings[cam_name] = emb
                        continue

                    prev_emb = self._prev_embeddings.get(cam_name)
                    self._prev_embeddings[cam_name] = emb

                    if prev_emb is not None:
                        # Cosine distance = 1 - dot(prev, curr)
                        distance = float(1.0 - np.dot(prev_emb, emb))
                        self.latest_drifts[cam_name] = round(distance, 4)

                        # Check dual thresholds and cooldown
                        cam_major, cam_minor = self._get_cam_thresholds(cam_name)
                        cooldown_elapsed = (now - self._last_event_time.get(cam_name, 0)) >= self.event_cooldown

                        is_major = distance >= cam_major
                        is_minor = distance >= cam_minor

                        if (is_major or is_minor) and cooldown_elapsed:
                            self._last_event_time[cam_name] = now
                            t_trigger = time.monotonic()
                            tier = 2 if is_major else 3
                            tag = "MAJOR SCENE SHIFT" if tier == 2 else "MINOR SCENE SHIFT"
                            thresh_val = cam_major if tier == 2 else cam_minor
                            thresh_str = f"major_threshold: {thresh_val:.4f}" if tier == 2 else f"minor_threshold: {thresh_val:.4f}"
                            print(
                                f"[SceneTrigger] {'🚨' if tier == 2 else '⚠️ '} {tag} on {cam_name}! "
                                f"Drift: {distance:.4f} ({thresh_str}) → Tier-{tier}"
                            )
                            # Start asynchronous post-trigger collection
                            self._active_collectors[cam_name] = asyncio.create_task(
                                self._collect_incident(cam_name, distance, frame_ts, trigger_time=t_trigger, tier=tier)
                            )

                # Small pause before next pass
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                break
            except Exception as e:
                error_tracker.capture_exception(
                    e,
                    component="SceneTrigger",
                    effect="Error in DINOv2 monitor loop; pausing for 0.5s",
                    severity="WARNING",
                )
                await asyncio.sleep(0.5)

    def _extract_embedding(self, frame: np.ndarray) -> Optional[np.ndarray]:
        try:
            # Resize frame down for fast feature extraction
            h, w = frame.shape[:2]
            target_w = DINOV2_INPUT_WIDTH
            target_h = int(h * (target_w / w))
            small = cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_AREA)
            rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB)
            img = Image.fromarray(rgb)

            inp = self._processor(images=img, return_tensors="pt").to(self.device)
            with torch.inference_mode():
                out = self._model(pixel_values=inp["pixel_values"].to(self.dtype))

            # Reduce + normalise in fp32 so cosine drift keeps full precision
            emb = out.last_hidden_state.float().mean(dim=1).cpu().numpy()[0]
            norm = np.linalg.norm(emb)
            if norm > 0:
                emb = emb / norm
            return emb
        except Exception as e:
            error_tracker.capture_exception(
                e,
                component="SceneTrigger",
                effect="Failed to extract DINOv2 embedding; frame skipped",
                severity="WARNING",
            )
            return None

    def _extract_embeddings(self, frames: List[np.ndarray]) -> List[Optional[np.ndarray]]:
        """
        Batched form of _extract_embedding: same resize, colour conversion, preprocessing, mean
        pooling and L2 normalisation, run as one forward pass. Returns one entry per input frame.
        If the batch fails for any reason, falls back to the per-frame path so one bad frame
        cannot blank out drift detection for every camera.
        """
        if not frames:
            return []
        try:
            images = []
            for frame in frames:
                h, w = frame.shape[:2]
                target_w = DINOV2_INPUT_WIDTH
                target_h = int(h * (target_w / w))
                small = cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_AREA)
                images.append(Image.fromarray(cv2.cvtColor(small, cv2.COLOR_BGR2RGB)))

            inp = self._processor(images=images, return_tensors="pt").to(self.device)
            with torch.inference_mode():
                out = self._model(pixel_values=inp["pixel_values"].to(self.dtype))

            pooled = out.last_hidden_state.float().mean(dim=1).cpu().numpy()
            result: List[Optional[np.ndarray]] = []
            for emb in pooled:
                norm = np.linalg.norm(emb)
                result.append(emb / norm if norm > 0 else emb)
            return result
        except Exception as e:
            error_tracker.capture_exception(
                e,
                component="SceneTrigger",
                effect="Batched DINOv2 embedding failed; falling back to per-camera extraction",
                severity="WARNING",
            )
            return [self._extract_embedding(frame) for frame in frames]

    def set_default_threshold(self, val: float) -> None:
        self.default_threshold = float(val)
        self.major_threshold = float(val)

    def set_thresholds(self, major: float, minor: float) -> None:
        self.major_threshold = float(major)
        self.minor_threshold = float(minor)
        print(f"[SceneTrigger] Dual drift thresholds updated → Major(T2): {self.major_threshold:.4f}, Minor(T3): {self.minor_threshold:.4f}")

    def _get_cam_thresholds(self, cam_name: str) -> tuple[float, float]:
        """Returns (major_threshold, minor_threshold) for a given camera feed."""
        cams = self.camera_manager.get_config()
        for c in cams:
            if c.get("name") == cam_name:
                try:
                    c_major = c.get("major_threshold")
                    c_minor = c.get("minor_threshold")
                    legacy = c.get("threshold")
                    
                    if c_major is not None and c_minor is not None:
                        return float(c_major), float(c_minor)
                    elif c_major is not None:
                        return float(c_major), max(0.010, float(c_major) * 0.5)
                    elif legacy is not None:
                        # Legacy single threshold: treat as major, and minor as 50%
                        val = float(legacy)
                        return val, max(0.010, val * 0.5)
                except (ValueError, TypeError) as exc:
                    error_tracker.capture_exception(
                        exc,
                        component="SceneTrigger",
                        camera=cam_name,
                        effect=f"Invalid threshold for {cam_name}; using global thresholds",
                        severity="WARNING",
                    )
        return float(self.major_threshold), float(self.minor_threshold)

    def _get_cam_threshold(self, cam_name: str) -> float:
        return self._get_cam_thresholds(cam_name)[0]

    async def _collect_incident(
        self,
        cam_name: str,
        drift_score: float,
        trigger_ts: float,
        trigger_time: Optional[float] = None,
        tier: int = 2,
    ) -> None:
        """
        Collects the frames around a trigger, before and after it:
        - t -5.0s  Pre-incident: the scene before anything changed
        - t -2.0s  Onset: just before the change the trigger caught
        - t  0.0s  Trigger: the frame that tripped the drift threshold
        - t +2.5s  After: how it develops
        - t +5.0s  Latest: where it ended up
        The first three are taken from the buffer at once (and the dashboard card pulses at
        once); the last two are taken as they happen, so the model sees what the event turned
        into, not only what led up to it. The analysis therefore starts POST_TRIGGER_OFFSETS[-1]
        seconds after the trigger.
        """
        try:
            if trigger_time is None:
                trigger_time = time.monotonic()

            _cfg = config_manager.get()   # frame size / quality sent to the model
            pre_frames = self.frame_store.get_pre_trigger_frames_with_timestamps(
                cam_name,
                trigger_time=trigger_time,
                offsets=list(PRE_TRIGGER_OFFSETS),
            )
            latest_entry = self.frame_store.get_latest(cam_name)
            all_raw_frames = list(pre_frames)
            if latest_entry is not None:
                all_raw_frames.append(latest_entry)
            pre_tags = ["Pre-incident", "Onset"] if len(pre_frames) == 2 else ["Before"] * len(pre_frames)
            frame_tags = pre_tags + (["Trigger"] if latest_entry is not None else [])

            # With little history (camera just connected) the closest frame to t-5 and t-2 can be
            # the same frame. Send each frame once, keeping the tag of its latest role.
            deduped: list = []
            deduped_tags: list = []
            for entry, tag in zip(all_raw_frames, frame_tags):
                if deduped and entry[1] == deduped[-1][1]:
                    deduped_tags[-1] = tag
                else:
                    deduped.append(entry)
                    deduped_tags.append(tag)
            all_raw_frames, frame_tags = deduped, deduped_tags

            if not all_raw_frames:
                # Nothing buffered for this camera: there is nothing to analyse.
                return

            # The trigger moment, sharp, for the alert preview; and tell the dashboard now,
            # before waiting for the frames that follow.
            trigger_frame_ts = all_raw_frames[-1][1]
            thumbs_b64 = self.frame_store.encode_frames(
                [frame for frame, _ in all_raw_frames], max_w=TEMPORAL_THUMB_WIDTH, quality=TEMPORAL_THUMB_QUALITY
            )
            high_res_snap = self.frame_store.get_snapshot_b64(
                cam_name, max_w=HIGH_RES_FRAME_WIDTH, quality=HIGH_RES_JPEG_QUALITY
            ) or (thumbs_b64[-1] if thumbs_b64 else None)
            timestamp_str = time.strftime("%Y-%m-%d %H:%M:%S")

            if self.broadcast_fn:
                await self.broadcast_fn({
                    "type": "scene_shift",
                    "cam": cam_name,
                    "drift": drift_score,
                    "timestamp": timestamp_str,
                    "thumbnail_b64": high_res_snap,
                    "thumbnails_b64": thumbs_b64,
                })

            # What happened next: the newest frame at each offset after the trigger frame. A
            # stalled stream yields no new frame, and then nothing is added (no repeats).
            for i, offset in enumerate(POST_TRIGGER_OFFSETS):
                wait = trigger_frame_ts + offset - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                entry = self.frame_store.get_latest(cam_name)
                if (entry is not None and entry[1] > all_raw_frames[-1][1]
                        and len(all_raw_frames) < MAX_TRIGGER_FRAMES):
                    all_raw_frames.append(entry)
                    frame_tags.append("Latest" if i == len(POST_TRIGGER_OFFSETS) - 1 else "After")
                    thumbs_b64.extend(self.frame_store.encode_frames(
                        [entry[0]], max_w=TEMPORAL_THUMB_WIDTH, quality=TEMPORAL_THUMB_QUALITY
                    ))

            frames_b64 = self.frame_store.encode_frames(
                [frame for frame, _ in all_raw_frames], max_w=_cfg.vlm_frame_width, quality=_cfg.vlm_frame_quality
            )
            frame_mono_ts = [ts for _, ts in all_raw_frames]

            # "t -5.0s (Pre-incident)", "t -2.0s (Onset)", "t 0.0s (Trigger)", "t +2.5s (After)",
            # "t +5.0s (Latest)": real capture times relative to the trigger frame, so they stay
            # true when history is short or the stream stalled.
            labels = self.frame_store.offset_labels(frame_mono_ts, zero_ts=trigger_frame_ts, tags=frame_tags)

            incident_data = {
                "cam": cam_name,
                "timestamp": timestamp_str,
                "trigger_ts": trigger_ts,
                "trigger_time": trigger_time,
                "drift": drift_score,
                "tier": tier,
                "frames_b64": frames_b64,
                "thumbs_b64": thumbs_b64,
                "frame_timestamps": [time.time() + (ts - time.monotonic()) for ts in frame_mono_ts],
                "thumbnail_b64": high_res_snap,
                "labels": labels,
                "priority": 0,  # High priority incident
                # The video around the trigger frame has to be copied out of the 20 s buffer now:
                # the model's answer comes too late for it (see clip_service). None if clipping is off.
                "clip_center_ts": trigger_frame_ts,
                "clip_snapshot": clip_service.schedule_snapshot(self.frame_store, cam_name, trigger_frame_ts),
            }

            # Queue for Cosmos Reason2 8B evaluation
            await self.on_incident_callback(incident_data)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            error_tracker.capture_exception(
                e,
                component="SceneTrigger",
                camera=cam_name,
                effect=f"Error collecting incident temporal frames for {cam_name}; incident evaluation aborted",
                severity="ERROR",
            )
        finally:
            self._active_collectors.pop(cam_name, None)
