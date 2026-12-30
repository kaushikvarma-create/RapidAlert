# RapidAlert: Architectural & Technical Deep Dive
### Engineering reference: hybrid edge VLM surveillance on NVIDIA Jetson AGX Thor

> **Last checked against the code: 2026-12-21.** The [README](../README.md) is the overview and operations guide; this document explains how each part works and why it is built that way. File and function names are given so each statement can be checked.

---

## 1. System Philosophy

Object detectors (bounding boxes, optical-flow thresholds) are fast but cannot say what is happening or whether it matters. Vision-language models can, but they are far too slow to run on every frame of every camera, and sending site video to a cloud model costs bandwidth and privacy.

RapidAlert splits the work:

1. **A cheap, always-on trigger.** DINOv2 (`facebook/dinov2-small`) embeds one frame per camera every 1.5 s, all cameras in a single batch, and measures how far each camera has moved from its previous sample.
2. **An expensive, on-demand judge.** Only when a camera's scene changes, or it has been quiet for its routine interval, are a few labelled frames sent to the vision-language model (`cyankiwi/Qwen3.5-9B-AWQ-4bit` on vLLM), which returns a description and a severity as JSON.
3. **Persistence.** A HIGH or DANGER result is re-checked every 10 s until it clears.
4. **Everything on the device.** Two model containers on separate GPU slices, one Python backend, one SQLite file.

---

## 2. Process Layout

| Process | Started by | Role |
| :--- | :--- | :--- |
| `python3 -m uvicorn backend.main:app` (port 7000) | `run.sh`, under the `rapidalert` systemd service | ingest, trigger, scheduler, storage, watchdog, reports, API, dashboard |
| `rapidalert_vllm_0` (port 8000), `rapidalert_vllm_1` (port 8001) | `scripts/start_vllm.sh`, called by `run.sh` and by the watchdog | the vision-language model |
| `mediamtx` (ports 8554, 8888, 8889, API 9997) | `backend/services/mediamtx_service.py` | live video gateway |
| `scripts/stream_transcode.sh`, one per watched camera | MediaMTX, on demand | H.265 → H.264 for the browser |

uvicorn runs with `--loop asyncio`, not uvloop: uvloop starts every subprocess with a full `fork()` of this multi-gigabyte, roughly 500-thread process, which froze the event loop for about a second per call. The network check alone runs about ten `nmcli`/`ip` commands every 10 s, so the loop was frozen most of the time (a status request took 4–14 s). asyncio's loop starts subprocesses with `vfork`/`posix_spawn`.

Blocking work (decoding, DINOv2, JPEG encoding, SQLite writes, PDF rendering, SMTP) runs in worker threads so the event loop stays free for WebSocket and API traffic.

The ticket sender (`backend/services/service_request.py`) goes one step further: it has a thread of its own, `service-request`, with its own event loop and its own worker threads. The main loop only hands it each alert (`post()`); see section 5.4.

---

## 3. Ingest and the Frame Buffer

**Decoding** (`backend/services/nvidia_ingest.py`, `camera_manager.py`). Each camera has its own GStreamer pipeline built on `nvurisrcbin` (hardware decode, RTSP over TCP, automatic reconnect), followed by `videorate drop-only=true max-rate=5`. Frames are dropped while still on the GPU, *before* the conversion and copy to CPU memory (measured: about 24% of a core per camera down to about 8%). If the hardware pipeline cannot be built, the camera falls back to OpenCV/FFmpeg on the CPU, and after a failure it retries with a delay.

**Buffer** (`backend/services/frame_store.py`). Each camera has a `deque(maxlen=INGEST_FPS × FRAME_HISTORY_SEC)` = 5 fps × 20 s = 100 entries of `(frame, monotonic timestamp)`. `put()` also rejects a frame that arrives less than 0.15 s after the previous one, because the CPU fallback delivers the camera's full frame rate and would otherwise shrink the history to a few seconds.

**Choosing frames.** `get_temporal_frames(cam, count, span_sec)` picks `count` frames evenly spread over the last `span_sec` seconds and removes consecutive duplicates (a camera that has just connected has too little history to fill every position). `offset_labels()` builds the label for each frame from its **real** capture timestamp, so a label never claims a spacing the frames do not have.

---

## 4. The Scene Trigger

`backend/services/scene_trigger.py`

**Loop.** Every `semantic_interval` (1.5 s) the engine takes the newest frame of every camera that is due and runs them through DINOv2 in one batched forward pass in a worker thread. If the batch fails, it falls back to one frame at a time so one bad frame cannot blind every camera.

**Drift.** Embeddings are L2-normalised; drift is

$$\text{drift} = 1 - E_{\text{prev}} \cdot E_{\text{now}}$$

against the camera's **previous sample**. Comparing consecutive samples means a slow change in lighting never accumulates into a trigger, while anything that changes the scene between two samples does. A camera's first 3 seconds only record a sample and cannot trigger.

**Decision.**

| Condition | Result |
| :--- | :--- |
| drift ≥ major threshold (`dino_major_threshold`, 0.06) | tier 2, priority 0 |
| drift ≥ minor threshold (`dino_minor_threshold`, 0.03) | tier 3, priority 1 |
| camera triggered less than `event_cooldown` (15 s) ago | ignored |

A camera can override the thresholds with `major_threshold` / `minor_threshold`. If only a major (or the legacy single `threshold`) is given, the minor is half of it. These thresholds were calibrated on site; treat them as tuned values.

**Collecting the frames** (`_collect_incident`). Constants at the top of the file:

```python
PRE_TRIGGER_OFFSETS  = (-5.0, -2.0)
POST_TRIGGER_OFFSETS = (2.5, 5.0)
MAX_TRIGGER_FRAMES   = 5
```

1. Take the frames nearest to 5 s and 2 s before the trigger from the buffer, plus the trigger frame. Duplicates are dropped.
2. Broadcast a `scene_shift` event to the dashboard at once, with thumbnails, so the operator sees the trigger immediately.
3. Sleep until 2.5 s and then 5 s after the trigger frame, taking the newest frame each time.
4. Encode all frames at the model size (`vlm_frame_width` 960 px, quality 90), build the labels, and hand the incident to the scheduler.

The earlier design sent four frames from *before* the trigger, the oldest 10 s back. That showed the model the lead-up but not the outcome, which is the part that decides severity (did the person get up, did the vehicle stop). The cost is a deliberate 5-second wait.

> **The 5-image limit.** The total must not exceed the model server's `--limit-mm-per-prompt '{"image": 5}'`. A request with more images is rejected with HTTP 400 and the trigger is lost. Raise the server limit and recreate both containers *before* raising the frame count.

---

## 5. Scheduler

`backend/services/scheduler.py`, `priority_queue.py`

### 5.1 Queue and priorities
One priority queue of `(priority, sequence, job)`:

| Priority | Jobs |
| :---: | :--- |
| 0 | follow-ups, major shifts |
| 1 | minor shifts |
| 2 | routine checks |

A pool of worker tasks takes jobs from it (`initial_concurrency` 4, at most `max_concurrency` 4 on site). `_tune_loop` adds a worker when the recent 95th-percentile latency is under 4 s and removes one when it is over 12 s, within those bounds.

### 5.2 Triggers are never dropped
`queue_incident()` handles every collision for a camera:

| Already outstanding for this camera | What happens to the new trigger |
| :--- | :--- |
| a queued routine check | the routine check is cancelled; the trigger is queued |
| a queued trigger | replaced by the newer one; the earliest trigger time is kept |
| a running trigger | held in one pending slot and run immediately afterwards (further triggers merge into it) |
| a running routine check | runs alongside it on the reserved slot |

### 5.3 Routine checks
`_feed_loop` picks the camera that has gone longest without an analysis and is past its `heartbeat_sec`. It only admits a routine check while the number of outstanding routine checks is below *healthy model capacity − 1* (`TRIGGER_RESERVED_SLOTS`), so one slot is always free for triggers. There is always room for at least one routine check, so they are slowed by load but never starved.

If the model was still warming up and returned a placeholder, the result is not stored as a real LOW result, and the camera is retried soon instead of waiting a full interval.

### 5.4 After the result
`_analyze_job` applies, in order:

1. **Camera policy** (`_apply_severity_policy`). The model's `priority_flags` and `routine_flags` are kept only if they match an item in that camera's `severe_incidents` / `low_incidents`, so the model cannot invent a checklist item and use it as proof. Then, first match wins:

   | Condition | Severity / safety |
   | :--- | :--- |
   | a matched priority flag | HIGH / DANGER |
   | a matched routine flag | LOW / OK |
   | model said HIGH or DANGER | HIGH / DANGER |
   | model said MEDIUM or WARNING | MEDIUM / WARNING |
   | anything else | LOW / OK |

2. **Consistency fix**: safety `DANGER` with a severity below HIGH becomes `HIGH`.
3. **Storage**: the analysis row and the frames (480 px thumbnails) are written in a worker thread.
4. **Alert engine**: raises an alert if severity or safety is in the configured trigger lists, and broadcasts over WebSocket. Every motion-trigger and follow-up result also becomes an alert at its own severity, `LOW` included (`is_incident or is_followup`), which is how the ticket sender sees the re-check of a HIGH.
   Each alert is also handed to the outside notifier set with `AlertEngine.set_notifier()`: `WhatsAppNotifier.notify()` (`backend/services/whatsapp_notifier.py`). It returns at once and can never delay or fail an alert. It reads `config/whatsapp.json` and the credentials in `.env` (`backend/core/env.py`) on every call, sends only the configured severities (HIGH), skips follow-ups of an incident already sent and anything within `cooldown_sec` of the camera's last message, and does the sending in a background task: upload the alert JPEG to Meta (`POST /<phone_number_id>/media`, which returns a media ID, because the Thor has no public URL to link to), then one template message per recipient (`POST /<phone_number_id>/messages`). Network errors, 429 and 5xx are retried after 5, 20 and 60 s; other 4xx answers are refusals and are logged once with Meta's error code.
5. **Follow-up**: if the result is HIGH/EXTREME or DANGER and raised an alert, a follow-up is scheduled after `followup_interval_sec`. A follow-up that is still elevated schedules the next, up to `followup_max_cycles`; one that is not ends the chain with a "resolved" log line. One chain per camera: `_chain_until[cam]` is set when a chain starts and at every cycle (to that cycle's time plus 90 s) and cleared when the chain ends, and a first-look HIGH that arrives while it is set starts no second chain. The marker runs out by itself, so a chain that ends abnormally cannot leave the camera without follow-ups. Before, a lasting scene (haze in a room) opened a new 6-cycle chain with every trigger: 8 incidents and 48 follow-ups in 10 minutes, half the model capacity.

**Frames of a stopped stream.** A camera whose stream has stopped keeps its last frames in the buffer. A routine check whose newest frame is older than 30 s (`STALE_FRAME_SEC`) is skipped and the camera is looked at again 30 s later; a follow-up with no frame newer than the previous check is skipped. Before, those frames were analysed every 5 minutes as the current scene, which raised a HIGH alert from a picture 9 hours old.

**Video clips** (`backend/services/clip_service.py`). A clip is cut from the frame buffer (20 s per camera at 5 fps), and the timing decides the design. A motion-triggered result comes back 16 s after the trigger on average and up to 24 s, so by the time the model says HIGH the seconds before the trigger have already left the buffer. The frames are therefore copied when the job is built, not when the answer arrives:

1. `schedule_snapshot()` is called by the scene trigger (centre = the trigger frame) and for each follow-up job (centre = its newest frame). It sleeps until `seconds_after` has passed, then a worker thread copies the window `[centre - seconds_before, centre + seconds_after]` out of the buffer as JPEGs (about 60 frames, 1.5 MB, 0.25 s of CPU). The task rides in the job as `clip_snapshot`.
2. After the severity policy, `_analyze_job` asks `clip_service.wants(severity)`. If not wanted, the task is cancelled and the JPEGs are dropped. A routine check has no snapshot yet and schedules one then, which is in time because routine checks are analysed within a few seconds of taking their frames.
3. The clip's name and URL are fixed at once and passed to the alert as `clip_path`; `start_clip()` then waits for the snapshot and encodes in the background, so the alert is never held up by video.
4. Encoding is `gst-launch-1.0 multifilesrc ! jpegdec ! x264enc ! mp4mux faststart=true` at the frame rate the frames really had. It is software H.264 on purpose: it opens no GPU session, so it cannot disturb the model slices or the live-view encoder (and this machine's ffmpeg has only hardware encoders). A 12 s clip takes about 0.3 s to encode and is about 200 KB to 2 MB. The code is in `backend/services/video_encoder.py`; the short clip of a `LOW` movement alert (`clip_recorder.py`) uses it too.
5. A `.json` file with the event's details is written beside the MP4, then retention is applied, then the clip is exported if `export.enabled` and its severity is in `export.auto_severities`.

`export_clip()` sends the MP4 and the JSON to S3 (boto3, with the key pair from `.env`), a directory or an HTTP endpoint and appends the result to the JSON's `exports` list. Failures are logged and returned, never raised. The older `ClipRecorder` (a short preview stitched from the analysed frames) is still used for results that get no real clip.

**Service requests** (`backend/services/service_request.py`). After the alert is raised, `_analyze_job` calls `service_request.post(alert, clip_task, frames)`. That copies the alert dict, bridges the clip task to a `concurrent.futures.Future`, and schedules `notify()` on the sender's own event loop with `call_soon_threadsafe`; nothing else of the sender runs on the main loop. The sender's thread (`service-request`, started by `scheduler.start()`) runs that loop, the resend pass, and its own default executor for the blocking work.

`notify()` decides. A `HIGH` alert that is the first of its incident and outside the camera's cooldown is either sent at once or, with `confirm_wait_sec` above 0, *held*: it is written to the pending file, its id is put in `_sending` so the resend pass leaves it alone, and a timer is started. The next alert of that camera settles it: HIGH (or EXTREME) again releases the first alert's request with "Second check N s later: …" appended; a follow-up of the same incident that says LOW or MEDIUM drops it; the timer releases it anyway. Replayed on 21 days of alerts this gave 14 requests where there would have been 43, and 6 false ones where there would have been 33; the cost is about 23 s on a confirmed request.

Sending (`submit()`, in a worker thread): up to `pictures` of the frames the model was shown are uploaded to the media-upload endpoint (`multipart/form-data`: `file`, `enterprise-code`, `property-id`, `media-type`), which stores each and returns its URL; the request is then posted as `multipart/form-data` with `ServeReqData` carrying those URLs and, under `picture_field`, one JPEG sheet of the pictures side by side, because the system's own page shows only the picture stored with the request. An upload failure does not stop the request. With a `login_url` every call carries a bearer token from `login()`, renewed once on a 401.

Failures: a request that did not get to the system (not resolved, refused, connect timeout) or got 429/503 (without a `lookup_url` any 5xx) is retried after 5, 20 and 60 s and then stays in `data/service_requests_pending.json` for the resend pass (every `resend_every_sec`, for `resend_hours`). One that went out and got no answer, was marked `going_out` when the backend stopped, got HTTP 500/502/504, or got a 200 without a request number, may have been raised all the same, so the pass first asks the system's list (`raised_already()`, `lookup_url`) and sends it again only if it is missing: at most once after silence or an unconfirmed 200, in every pass after a 500/502/504. While the list cannot be asked, a request with a 5xx answer waits. HTTP 400, 413 and 422 are final. The first try of every request and every success is appended to `data/service_requests.jsonl` (failed tries of the resend pass are not). All site values are in `config/service_request.json`, read again for every alert.

Follow-up frames span the time since the previous check, and the first label is marked "Previous check" only when a frame really sits within half a second of that moment.

---

## 6. Model Pool and Routing

`backend/services/vlm_client.py` — `MIGAwareVLMPool`, `_EndpointShard`

Each shard has a bounded priority queue and `max_concurrent` (2) worker tasks, so at most two requests are in flight per container.

**Routing.** `analyze()` sends a job to the shard with the lowest

$$\text{load score} = (\text{in flight} + \text{queued} + 1) \times \text{recent seconds per request}$$

"Recent" is the mean of the last 12 request times. If a shard has had no result for 180 s the measurement is considered stale and a guess is used instead (10 s ÷ `weight`). Routing originally used fixed weights on the assumption that the 12-SM slice is the faster one. Measurements showed that is not stable: the slice that is sharing its GPU with decoding, transcoding or the desktop at that moment is the slow one. So speed is measured.

**Request.** OpenAI-style `/v1/chat/completions`: a system message, then for each frame a text label (`Frame 2 of 5 [t -2.0s (Onset)]:`) followed by the image, then the prompt. `max_tokens` 256, temperature 0.15, and `enable_thinking: false`, which keeps the reply short and JSON-only.

**Health.** A background loop probes each shard. A shard is suspended (`load score = ∞`) when all three tries of a request fail to connect, or when a request times out. After failed connections a `/health` 200 brings it back; after a timeout it is marked suspect and comes back only when a real one-token inference succeeds. If no shard is healthy, `analyze()` returns a "warming up" placeholder and checks `/health` directly so a freshly loaded model is used at once.

**Container settings** (`scripts/start_vllm.sh`, the single definition of the launch command):

| Flag | Value | Why |
| :--- | :--- | :--- |
| `--max-model-len` | 6144 | 5 frames at 960 px are about 3,550 prompt tokens; this leaves room for the reply |
| `--limit-mm-per-prompt` | `{"image": 5}` | matches the trigger frame count |
| `--max-num-seqs` | 4 | the server's own cap; the backend sends at most 2 at a time |
| `--kv-cache-memory-bytes` | 12 GiB | fixed size. Left to itself vLLM measures free memory while it starts, and on unified memory that measurement includes whatever other processes allocate or free in those minutes; it once computed a negative cache size and the container crashed |
| `--gpu-memory-utilization` | 0.2 | per endpoint (`gpu_utilization`) |
| restart policy | **none** | see section 9.3 |

`max_concurrent: 2` and `kv_cache_gb: 12` are calibrated values; changing them changes latency for every camera.

---

## 7. GPU Slices and Containers

### 7.1 MIG on the Thor
`scripts/create-thor-mig.sh` (installed as `nvidia-mig.service` by `scripts/install_clean_mig_service.sh`, ordered before the display manager and before `rapidalert.service`):

1. waits up to 180 s for the NVIDIA driver;
2. turns on persistence mode and MIG;
3. creates the 2-slice instance (profile 83, `2g.0gb+gfx`, 12 SMs; fallback 82) and the 1-slice instance (profile 78, `1g.0gb+me`, 6 SMs plus the media engine; fallback 80) if either is missing;
4. opens the second slice once, alone, and makes it again if it does not answer within 20 s (`slice_check.py --repair`, at most twice). After starts on 10, 16, 29 and 30 Dec 2026 that slice existed but hung every program in `cuDevicePrimaryCtxRetain`, also with the model server stopped. The trigger is not proven; both model servers opening their slices for the first time in the same second is suspected;
5. makes `/dev/nvidia-caps/nvidia-cap*` accessible to containers;
6. writes the discovered MIG UUIDs into `config/system.json` (`vllm_endpoints[*].mig_uuid`, `backend_mig_uuid`).

### 7.2 How a container reaches its slice
On JetPack, `--gpus` and `NVIDIA_VISIBLE_DEVICES=MIG-…` do not select a slice. The container must be given the capability device nodes for its GPU instance:

```
/dev/nvidia-caps/
├── nvidia-cap1    ┐
├── nvidia-cap12   ├─ rapidalert_vllm_0  (GPU instance 1)
├── nvidia-cap13   ┘
├── nvidia-cap2    ┐
├── nvidia-cap21   ├─ rapidalert_vllm_1  (GPU instance 2)
└── nvidia-cap22   ┘
```

`start_vllm.sh <index>` passes every node matching `nvidia-cap<index+1>*`; the lists above are what the two running containers hold (`docker inspect`). The backend itself is pinned to slice 0 by `run.sh` (`CUDA_VISIBLE_DEVICES=<backend_mig_uuid>`), falling back to device 0 if that UUID is not active.

### 7.3 Memory
CPU and GPU share one pool (122 GiB usable). Measured on 2026-11-21 with 24 cameras: about 21.8 GiB of GPU memory per model container, about 3.7 GiB for the backend, 72 GiB used in total and 50 GiB available. Compiler caches (`~/.cache/rapidalert/vllm`) are mounted into the containers so a restart does not recompile. On 2026-12-30 with 44 live cameras and both model servers: 43 GB available. Each camera keeps about 0.4 GB of pictures; how many cameras fit is in the README ("How many cameras").

---

## 8. Live Video

`backend/services/mediamtx_service.py`, `scripts/stream_transcode.sh`, `frontend/app.js`

The backend writes `stream/mediamtx.yml` from the camera list, with two paths per camera:

* `<slug>`: the camera's own stream, pulled only on demand;
* `<slug>_live`: `runOnDemand: stream_transcode.sh`, closed 10 s after the last viewer.

The transcoder decodes on the hardware decoder, scales on the GPU to 1280×720, encodes H.264 on the hardware encoder and publishes to MediaMTX over local RTMP. No frame passes through Python. The browser connects with WebRTC (WHEP) to `:8889/<slug>_live/whep`.

The camera-name-to-slug rule (`get_safe_cam_slug` in Python, `_getCamSlug` in JavaScript) must produce the same string on both sides: only `a-z`, `0-9` and `_`.

MJPEG fallback: `FrameStore.get_frame_since()` blocks on a per-camera condition variable and encodes a JPEG only when a client is waiting, so cameras nobody is watching cost nothing.

---

## 9. Watchdog

`backend/services/watchdog.py`, `container_manager.py`, `watchdog_emailer.py`

### 9.1 Loop
Every 15 s: camera staleness, disk space, container audit, and the daily-digest clock. Every 30 s: a sweep for stray backend processes and launchers left by an earlier run.

### 9.2 Cameras and disk
A camera with no frame for 15 s is logged as a warning when it stops and then once an hour (one line a minute per dead camera was 98% of the error log). A camera with no frame at all counts the same way 2 minutes after the process started, or after the first check that found it without frames if it was added later. When at least half the cameras (and at least 2) are stale, and the backend has been up 45 s, a `CAMERA_BLACKOUT` email is sent. The incident ends, with a "recovered" email, once the count has stayed below that level for 5 minutes; a later blackout is then mailed again. (It used to end only when no camera was stale, so with one camera down for days every later blackout was silent.) Disk below 5% free raises `STORAGE_CRITICAL`, cleared at 10%.

### 9.3 Containers
```
                 every 15 s: docker inspect each container
                              │
        ┌─────────────────────┼──────────────────────────┐
        ▼                     ▼                          ▼
   running                exited / dead / OOM         missing
   (even if slow)             │                          │
        │                     └────────────┬─────────────┘
   left alone                              ▼
                                   restart allowed?
                               (3 per 10 min, 30 s apart)
                                  │                 │
                                 yes                no → CRITICAL error recorded
                                  ▼                      and emailed; one try per 30 min
              exited: docker restart
              missing: recreate with start_vllm.sh
                                  ▼
              email with the last 40 log lines,
              host memory, disk and power
```

One recovery is handled per 15-second cycle, and a container whose state could not be read (inspect timed out) is not touched.

Three rules, each learned from an incident:

* **A running container is never restarted by the watchdog for being slow.** The only restart of a running container is the planned one below. Slow responses and probe timeouts are normal under load, and restarting a loaded model costs four minutes of capacity.
* **No Docker restart policy.** With `--restart unless-stopped`, Docker started the old container at boot one second before the GPU slices were created. It failed with "No CUDA GPUs are available", Docker restarted it forever, and `run.sh` saw a "running, still loading" container and left it alone (2026-11-20: 15 restarts, the shard never came up). Without a policy the container stays stopped at boot and `run.sh` starts a fresh one after slicing.
* **Planned restarts are staggered.** After `maintenance_restart_interval_days` (6) of uptime a container is restarted, and the other one cannot be restarted until the first has been healthy for `maintenance_stagger_delay_sec` (1 hour). The rule checks that the *other* container is running and answering, not the state of the one it restarts, so a container that is up but not answering is restarted by it too. `maintenance_restart_enabled` switches it off.

### 9.4 Emails
`WatchdogEmailer` sends from a background thread so SMTP never blocks the loop, and retries a failed send for about 33 minutes (`_SEND_RETRY_DELAYS`).

Container faults are mailed per **incident**, tracked by the watchdog in `_container_incidents` (saved to `data/watchdog_incidents.json`): "down" once, "not recovered" once after `MAX_FAST_ATTEMPTS` (3) failed restarts, a reminder every `REMINDER_SEC` (6 h), and "serving again" once, only when the model pool reports the shard healthy. `ContainerManager.diagnose_crash()` reads the cause from the container log before the restart overwrites it. These events are logged as `ERROR`, not `CRITICAL`, because `CRITICAL` errors are mailed again by the error tracker. On 2026-11-23 a faulty GPU slice produced two mails every 10 minutes, each saying "restarted successfully", because success meant "Docker accepted the restart" and the cooldowns were plain timers.

One-shot fault mails from the error tracker use a growing wait per fault (10 min, 20, 40 ... 6 h, reset after a quiet hour). On startup it reads the previous run's state file (`data/system_state.json`) and compares the kernel boot id to tell a service restart from a host reboot, and a clean stop from an unclean one. The label "power outage" means only "unclean stop plus a new boot"; it is not a measurement of power. The mail is composed after the clock has been set from a time server (up to 10 minutes' wait), because after a power loss the Thor starts with the time of its last shutdown. The daily digest (08:00) summarises uptime, analyses, errors by severity, camera decoding and container restarts for the last 24 hours.

**Recent logs in the mails** (`backend/outputs/mail/machine_log.py`). Fault, container, "resolved", status and daily mails show the starts of the machine and whether the stop before was abrupt, crash dumps, serious kernel messages, the errors of the last 24 hours (equal ones counted together), the latest log lines and system events, the containers and the busiest programs; the longer form goes along as a text file. Mails about a start also show the last lines of the run before it. These are found in the system log by process number, because after a power loss the journal of the lost run can be missing and the clock starts in the past. Values from `.env` and logins in addresses are taken out, and of a program only its name is shown. The machine's own records come from `backend/platform/thor/host_records.py`. If something cannot be read the mail says so and still goes. Report mails (PDF) carry none of this.

---

## 10. Reports

`backend/services/reporting_service.py`, `backend/templates/report_template.html`

**Clock.** A scheduler loop checks the 6-hour slots (00, 06, 12, 18). At each slot, every window whose length divides the slot hour counted from 06:00 is due: the 6-hour report at every slot, the 12-hour at 06 and 18, the 24-hour at 06. The 24-hour report is the exception to that rule: it goes out at every slot listed in `report_24h_slot_hours` (default 06 and 12, so a second one at noon covers 12:00 to 12:00). A report already sent for a period is not sent again, and a slot can be served up to 10 minutes late.

**Building.**
1. Read the period's analyses from SQLite.
2. Pick the HIGH and MEDIUM events, one per camera per minute, and attach a stored frame to each. The 20 most important are kept (every HIGH before any MEDIUM) and then shown in time order. Cutting to 20 *after* sorting by time once dropped a night's HIGH events behind an afternoon of MEDIUM ones.
3. For each camera, ask the model for a one- or two-sentence description of its period, and choose up to two pictures: alert frames first, then routine frames, then the live frame.
4. Build the camera table (table 1): serial number, camera, peak persons, peak time. Peak persons is the 95th percentile of the period's per-check person counts, so one miscount cannot set it; peak time is the first check in the period that saw that count (`HH:MM`, with the date when the period is longer than 24 hours, a dash when the peak is 0). There are no In, Out or zone columns: nothing counts entries or exits, and a camera's description appears only in its card title, when it has one.
5. Ask the model for the written summary.
6. Render the Jinja2 template to HTML and convert it to PDF with WeasyPrint.
7. Record it in the `reports` table, email it with the PDF attached and the logos inline, and delete reports beyond the newest 210. A network fault before the message is handed to the mail server is tried again after 30, 60 and 120 s (`_smtp_deliver`); a refusal, or a fault during the hand-over, is not repeated.

The HIGH figure in the headline is the number of distinct incidents among the HIGH rows, not the number of rows: an incident that stays HIGH is re-checked up to 6 times.

Report text requests go straight to a model container (`_llm_text`, with the model's "thinking" output turned off), not through the scheduler queue, with short timeouts. If the model does not answer, a fixed sentence is used for that camera and a statistics-based paragraph for the summary, so a report never fails for lack of the model.

**Summary links.** Each incident row carries the anchor `ev-<analysis id>`, and the summary prompt lists the events with short IDs (`E1`, `E2`, …). The model marks every phrase that refers to an event as `[words](E3)`; `_link_summary_to_events()` turns each mark into a PDF link to that row and drops marks whose ID is not in the table. Clock times in the text that match a table row are linked as well (`_link_times`): `HH:MM` matches that minute's row, and when two cameras share a time the camera named before it in the sentence decides. The email body and the stored summary get the plain text with the marks removed (`_plain_summary`). When the model cites an event and then writes the wrong time after it (`[words](E4) at CAMERA at HH:MM:SS` with another line's time), `_fix_cited_times()` puts the event's own time back; only that exact shape is touched, and only when the camera named is the cited event's.

**Links on phones and simple viewers.** Two things make the links usable where a viewer is limited. First, every incident row has a number (the No. column, 1 to 20 in time order) and each linked phrase ends with it in brackets, for example `[7]`; a viewer that ignores links, or that only jumps to the page and shows the top of the table, still lets the reader find the row. Second, `_explicit_link_targets()` rewrites the finished PDF with pypdf so each link holds its own target (page and position) instead of a name: WeasyPrint writes named destinations, which need the viewer to read the document's name table. The rewrite is skipped, and the PDF left as written, if pypdf is missing or anything fails. A viewer with no support for in-document links at all cannot be fixed from inside the file; the row numbers are for that case.

**Pictures.** Images in the template use `width: 100%; height: auto`, so the whole frame is shown at its own shape. (A fixed height with `object-fit: cover` used to cut the per-camera pictures down to a wide strip.)

---

## 11. Storage

`backend/services/storage.py` — SQLite in WAL mode with a long busy timeout, so a retention batch and a result write wait for each other instead of failing.

| Table | Contents |
| :--- | :--- |
| `analyses` | one row per check: camera, time, trigger mode, labels, latency, tokens, severity, the model's fields |
| `incident_frames` | the frames of a check (480 px JPEG thumbnails) |
| `error_logs` | recorded errors |
| `reports` | generated reports and their email status |
| `watchdog_sanitation_log` | watchdog repairs |
| `admin_users`, `admin_sessions` | login state |

The dashboard's alert list is separate: the alert engine keeps the latest 200 alerts in memory, so the list starts empty after a backend restart. The analyses behind those alerts are in the `analyses` table and stay in the history view and the reports.

`apply_retention()` deletes by importance: frames of LOW routine checks after 36 hours (long enough to appear in a 24-hour report), frames of LOW motion checks after 72 hours, frames of anything MEDIUM/HIGH, safety-flagged or a follow-up after 90 days, and analysis text after 90 days. `prune_incident_frames()` is the hard cap (100,000 frame sets or 11.5 GB).

---

## 12. Error Handling

`backend/core/error_tracker.py`

Every `capture_error` / `capture_exception` call records the message, component, camera, the effect on the system, severity and stack trace, and writes it, in this order, to memory (last 300), `logs/errors.log` (`RotatingFileHandler`, 20 MB x 5), `logs/errors.jsonl`, the `error_logs` table and stdout (which systemd sends to the journal). `CRITICAL` and `FATAL` are emailed.

`logs/errors.jsonl` is the complete record: the dataclass as JSON plus `ctx`. `ctx` always has `pid`, `thread`, `task` (when inside the event loop) and `process_up_s`; `set_context_provider()` adds whatever the provider returns, cached for 2 s. `main._error_context()` supplies `machine` (a black-box reading: temperatures, supply, power, fan, alarm flags, over-current counters, throttling, processor, memory, disk, network links) and `app` (`main._app_state()`). The file is `fsync`ed per record; inside a burst the sync is deferred by at most 0.2 s (one timer covers the burst), and `CRITICAL` records are always synced at once. `clear()` empties memory and the table, never the files. A failed database write puts the record in `_unsaved` (up to 500) and the next successful write carries them.

`UNDER_TEST` (pytest imported, or `RAPIDALERT_TESTING=1`) points the log folder and the database at a temporary directory. `tests/test_refactoring.py` calls `error_tracker.clear()` and `DELETE /api/errors`; before this guard that emptied `error_logs` in `data/analyses.db` on every test run, and other tests wrote invented container failures into `logs/errors.log`.

`_install_crash_logging()` in `backend/main.py` adds the catch-alls: `threading.excepthook` (component `Thread`), the asyncio loop's exception handler (`AsyncLoop`), `sys.excepthook` and `sys.unraisablehook` (`Process`), and a FastAPI handler for unhandled exceptions (`API`) that also returns the reason to the dashboard as `{"detail": "Server error in <path>: <type>: <message>"}`. `faulthandler` is enabled on `logs/crash_tracebacks.log` with a start marker per run; `_report_previous_native_crash()` reads what follows the last marker at the next start and logs it as `NativeCrash`.

**Routine-check monitor.** `main._app_state()` computes, for every camera whose newest frame is under 30 s old, the time since `scheduler._last_analyzed` (counted from the process start for a camera not yet checked). A camera is overdue past `max(3 x interval, interval + 600 s)`. `Diagnostics.check_routine_checks()` polls it every 60 s after the first 5 minutes and acts on the second consecutive poll: all live cameras overdue is `ChecksStalled` (error plus a mail to the diagnostic address, and a mail on recovery); some overdue is `CheckOverdue` per camera (warning, once per episode). The same dictionary is served at `GET /api/blackbox/app-state` for the black-box recorder; the route is `async` on purpose, so a stuck event loop shows up as "not answering" in the record.

**Atomic config writes.** `atomic_write_json()` in `backend/core/config.py` writes to `<file>.tmp`, flushes, `fsync`s and renames. Before this, the camera-file watcher could read `cameras.json` halfway through a save and report a JSON error on every camera add.

---

## 13. Network

`backend/services/network_service.py` drives NetworkManager through `nmcli`.

The radio is one device: hotspot or client. In `auto` mode, `_enforce_auto_failover()` runs every 10 s:

1. If Ethernet has internet: make sure the hotspot is up, and stop. The Wi-Fi network joined from the dashboard (`wifi_client_ssid`) stays saved but is not used.
2. Otherwise, if the radio is connected to that saved network, leave it there.
3. Otherwise the hotspot is up. If a network is saved and nobody is connected to the hotspot, the join is retried now and then; if it fails the hotspot comes straight back.

A Wi-Fi network that NetworkManager joined by itself (an old saved one) does not count: only the one the operator chose keeps the radio off the hotspot.

`_check_ethernet_internet()` asks NetworkManager for the wired port's own connectivity state (`full` means internet), and falls back to a ping through that interface when the state is unknown. The answer is debounced: 2 good checks to switch to "has internet", 3 bad ones to switch away. An unplugged cable counts immediately.

**Time sync** (`backend/ops/time_sync/`, started last in the production start list). `server.py`: `answer()` builds the reply to one NTP client packet, everything else is dropped; `clock_in_step()` asks the kernel (`adjtimex`, read only) before every reply. `recorders.py`: `wanted()` holds the whole rule for writing to a device; a device is recognised as ours when it asks our address or our port, and it is not taken from an address that still answers (`still_answers()`). `vendors/`: `read()` and `follow()` per maker. `service.py`: two threads, one that answers and one that looks. `backend/app/time_sync.py` hands in the devices from the camera list. This machine's address comes from `backend/core/net.py`, which asks the routing table and stores nothing; the links in the mails use it too.

**Camera scanner** (`backend/scanner/`, a package whose files import nothing from the rest of the backend; `backend/main.py` hands it the settings, the stored logins, the camera list and the function that adds cameras). `ScanService.start()` (`service.py`) runs one scan at a time as a job in its own thread with its own worker pools and a time limit; the routes are in `api.py`. `netinfo.py` takes the candidate networks from `ip -j -4 addr` and `ip -j -4 route` and turns typed targets into addresses (IPv4 only, at most 4096 per scan). `discovery.py` sends the ONVIF discovery call on every usable interface and sweeps ports 554, 80 and 443, paced in hosts per second so that the kernel's neighbour table cannot fill up: `sweep_hosts_per_sec` is the upper limit, and `tcp_sweep()` reads the table's size (`gc_thresh3`) and lowers the pace to 0.35 x size / 3.2 s when directly attached networks are swept. Discovery answers are received first and parsed when the sockets are quiet, because hundreds of cameras answer within hundredths of a second; answers the kernel still drops are made up for by `ws_probe_hosts()`, which sends the same probe to single hosts. `ScanService` runs that in a third thread of the scan: every address with an open port that did not announce itself is asked once, after the call to all is over, and is identified `discovery_direct_wait_sec` later or as soon as it has answered. A device whose ports are settled is identified without a login (`vendors/`) and, if it is a recorder or of unknown kind, read while the sweep is still running; single cameras are read at the end, by the `read_cameras` setting. `http.py` holds the rules for the login: never sent unasked, only in the scheme of the device's 401 challenge, after one refusal nothing more is sent to that device in that scan, and a login the device neither took nor clearly refused is not sent a second time either (`DeviceHttp.spend_login()`). Hikvision devices are read over ISAPI (`/ISAPI/System/deviceInfo`, `/ISAPI/ContentMgmt/InputProxy/channels` and `/status` for recorders, `/ISAPI/System/Video/inputs/channels` for cameras and DVRs), Dahua / CP Plus over `magicBox.cgi` and `configManager.cgi`, others over ONVIF, RTSP-only devices with one `DESCRIBE`. Results carry a stream path and ports, never a login; `add_scanned_cameras()` builds the address with a `${CAMERA_USERNAME_n}:${CAMERA_PASSWORD_n}` placeholder and never overwrites an existing camera.

**Site notes** (machine settings, not in the repository): at the first site the cameras and recorders sit on a flat network spanning `192.168.0.x`–`192.168.7.x` while the Thor gets a `/24` address, so an on-link route for `192.168.0.0/21` was added to the wired NetworkManager profile. The Wi-Fi country is set by `scripts/setup_network_identity.sh`.

---

## 14. Security Notes

* Admin passwords are stored as PBKDF2-HMAC-SHA256 (100,000 iterations, 32-byte salt); sessions are random tokens with a 24-hour life, kept in SQLite; 5 failed logins in 60 s lock that client out.
* An `admin` account is created when none exists, with the password `ADMIN_INITIAL_PASSWORD` from `.env` (a random one is made and written there if it is not set). While that first password is still in use, `admin` is accepted in its place. Change it after installation.
* Every route that changes something is behind the admin login; `tests/test_auth_matrix.py` pins this for each route. Reading is open (see [api.md](api.md)), so the dashboard is meant for a trusted network.
* **No password is in git.** `.env` (ignored by git, mode 600, read by `backend/core/env.py` whenever it changes) holds them all. Three of them are needed by settings files that are in git, and each has one place where it crosses over:
  * *Camera login.* `config/cameras.json` writes `${CAMERA_USERNAME}:${CAMERA_PASSWORD}` in each address. `CameraManager.sync()` and `update_camera()` call `env.expand()`, so in memory every address is complete and the stream threads, MediaMTX and the scanner work as before; `config_for_file()`, used by the one writer of the file (`_persist_cameras()` in `backend/main.py`), calls `env.hide_login()`. A name without a value is left as written and logged, and the stream does not open.
  * *Hotspot password.* `ConfigManager.load()` fills `network.hotspot_password` from `HOTSPOT_PASSWORD`; `save()` leaves it out of `system.json` and writes a changed one to `.env`. `ensure_hotspot_profile()` refuses a password shorter than 8 characters, so a missing one can neither open the hotspot nor change a working profile.
  * *First admin password.* Read once by `AuthService` when the admin table is empty.
* The dashboard still receives full camera addresses and the hotspot password over `/api/cameras`, `/api/config` and `/api/network/status`, as it did; that is one more reason for the trusted network.

---

## 15. Measured Performance

Site deployment, 2026-11-21, 24 cameras, over a 6-hour window (about 1,450 trigger checks and 1,360 routine checks):

| Measure | Median | 95th percentile |
| :--- | :---: | :---: |
| Model time, routine check (4 frames, about 3,000 prompt tokens) | 10.7 s | 15.2 s |
| Model time, trigger (5 frames, about 3,550 prompt tokens) | 13.5 s | 17.5 s |
| Trigger to stored result | 18.9 s | 30.7 s |

Trigger-to-result includes the deliberate 5 s wait for the "after" frames and any time spent queued. With four requests in flight across the two containers, the model is the limit: adding cameras lengthens the queue, not the per-request time.

| Fixed figure | Value |
| :--- | :--- |
| Analysis ingest | 5 fps per camera, 20 s of history |
| Trigger sampling | every 1.5 s, all cameras in one batch |
| Trigger cooldown | 15 s per camera |
| Model concurrency | 2 per container, 4 in total |
| Model container start | about 4 minutes each; the launcher does not wait for them and leaves a running one alone, unless it serves another model |
| Backend restart | about 30 s of dashboard downtime; containers keep running |
| Watchdog cycle | 15 s |
