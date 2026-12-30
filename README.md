# ⚡ RapidAlert: Hybrid VLM Edge Surveillance Engine
### Multi-camera scene-change detection and vision-model reasoning on NVIDIA Jetson AGX Thor

[![Platform](https://img.shields.io/badge/Platform-NVIDIA%20Jetson%20AGX%20Thor-76B900?logo=nvidia&logoColor=white)](https://www.nvidia.com)
[![VLM](https://img.shields.io/badge/VLM-Qwen3.5%209B%20(AWQ%204--bit)-blueviolet)](#tier-2-vision-model-reasoning)
[![Trigger](https://img.shields.io/badge/Trigger-DINOv2%20Embedding%20Drift-06B6D4)](#tier-1-scene-trigger-dinov2)
[![Streaming](https://img.shields.io/badge/Live%20view-WebRTC%20(hardware%20transcode)-FF4081)](#-live-view)
[![MIG](https://img.shields.io/badge/MIG-12%20SM%20%2B%206%20SM%20slices-orange)](#-gpu-slices-mig)
[![Reporting](https://img.shields.io/badge/Reports-PDF%20every%206%2F12%2F24%20h-success)](#-reports)
[![Inference Engine](https://img.shields.io/badge/Engine-vLLM-green)](https://github.com/vllm-project/vllm)

RapidAlert watches RTSP cameras on a single **NVIDIA Jetson AGX Thor**. A small vision model (DINOv2) looks at every camera about once every 1.5 seconds and notices when the scene changes. When it does, a few frames from before and after the change are sent to a vision-language model (currently `cyankiwi/Qwen3.5-9B-AWQ-4bit`, served by two vLLM containers on separate GPU slices), which describes what is happening and rates it. Results go to a live dashboard, alerts, emails and PDF reports. Only two things leave the device: the emails, and a ticket with one picture for each confirmed `HIGH` alert, sent to the facility-management system. (WhatsApp and clip export can be switched on.)

This document is the overview and operations guide. More:

* [docs/status.md](docs/status.md): what works, what does not, what is untested
* [docs/api.md](docs/api.md): every API call, RapidAlert's own and those to other systems
* [docs/fixed_values.md](docs/fixed_values.md): what can be set without touching code, and what cannot
* [docs/technical_deep_dive.md](docs/technical_deep_dive.md): how each part works inside

> **Last checked against the code: 2026-12-21; API, tickets, time and network on 2026-12-28; mails, GPU slices and camera limits on 2026-12-30.** Numbers quoted as "measured" come from the site deployment on 2026-11-21 (24 cameras) unless another date is given.

---

## 📑 Table of Contents

1. [Architecture](#-architecture)
2. [Analysis Pipeline](#-analysis-pipeline)
3. [Live View](#-live-view)
4. [Queueing and Routing](#-queueing-and-routing)
5. [GPU Slices (MIG)](#-gpu-slices-mig)
6. [Follow-Ups and Alerts](#-follow-ups-and-alerts)
7. [Cameras and the Scanner](#-cameras-and-the-scanner)
8. [Network and Hotspot](#-network-and-hotspot)
9. [Watchdog and Email Alerts](#-watchdog-and-email-alerts)
10. [Reports](#-reports)
11. [Storage and Retention](#-storage-and-retention)
12. [Error Tracking](#-error-tracking)
13. [Configuration Reference](#-configuration-reference)
14. [REST API](#-rest-api)
15. [Deployment and Operations](#-deployment-and-operations)

---

## 🏗️ Architecture

```mermaid
flowchart TB
    subgraph CAMERAS["Cameras"]
        RTSP["RTSP cameras / recorder channels<br>(any number, config/cameras.json)"]
    end

    subgraph LIVE["Live view (only while someone is watching)"]
        RTSP --> TRANS["stream_transcode.sh<br>hardware decode -> H.264 encode"]
        TRANS --> MMTX["MediaMTX (WebRTC on 8889)"]
        MMTX --> VIDEO["Dashboard video tiles"]
    end

    subgraph INGEST["Analysis ingest"]
        RTSP --> NVDEC["Hardware decoder (nvurisrcbin)<br>CPU decoder as fallback"]
        NVDEC --> STORE["FrameStore<br>5 fps, 20 s of history per camera"]
        STORE --> DINO["DINOv2 (facebook/dinov2-small)<br>one batched pass every 1.5 s"]
        DINO --> DRIFT{"Drift between<br>consecutive samples"}
        DRIFT -->|">= major (0.06)"| T2["Major shift, priority 0"]
        DRIFT -->|">= minor (0.03)"| T3["Minor shift, priority 1"]
        STORE -->|"quiet for heartbeat_sec"| HB["Routine check, priority 2"]
    end

    subgraph QUEUE["Scheduler"]
        T2 --> PQ["Priority queue"]
        T3 --> PQ
        HB --> PQ
        PQ --> ROUTE["Router: shard with the lowest<br>expected time to finish"]
    end

    subgraph MODEL["Vision-language model (vLLM)"]
        ROUTE --> V0["rapidalert_vllm_0, port 8000<br>12-SM slice"]
        ROUTE --> V1["rapidalert_vllm_1, port 8001<br>6-SM slice"]
    end

    subgraph OUT["Results"]
        V0 --> RES["Severity policy + alert engine"]
        V1 --> RES
        RES -->|"HIGH or DANGER"| FU["Follow-up after 10 s (up to 6)"]
        FU --> PQ
        RES --> DB[("SQLite data/analyses.db")]
        RES --> WS["WebSocket /ws"]
        DB --> REP["Reports (PDF + email)"]
    end

    WS --> DASH["Dashboard, port 7000"]
    VIDEO --> DASH
```

One Python process (FastAPI on uvicorn, port 7000) runs everything except the model: ingest, the trigger, the scheduler, storage, the watchdog, reports and the dashboard. The model runs in two Docker containers. MediaMTX runs as a child process for live video.

---

## 🧠 Analysis Pipeline

### Tier 1: Scene Trigger (DINOv2)
* **Model**: `facebook/dinov2-small` on the GPU, loaded from the copy on disk (no internet needed at start-up; if loading fails it is retried every minute).
* **How it runs**: every `semantic_interval` seconds (1.5 s on site) the newest frame of every camera goes through the model in **one batch**.
* **Drift**: one minus the cosine similarity between a camera's current embedding and its **previous sample** (not a long-term baseline).
* **Thresholds** (system-wide defaults, overridable per camera with `major_threshold` / `minor_threshold`):
  * drift ≥ `dino_major_threshold` (0.06): major shift, priority 0
  * drift ≥ `dino_minor_threshold` (0.03): minor shift, priority 1
* **Cooldown**: a camera cannot trigger again for `event_cooldown` seconds (15 s).
* **Routine check**: a camera with no analysis for its `heartbeat_sec` (default `default_heartbeat_sec`, 300 s on site) gets a routine check at priority 2. A camera whose newest frame is older than 30 s has stopped sending: its last picture is not the current scene, so it is not checked. It is looked at again every 30 s and checked as soon as frames arrive.

### Tier 2: Vision-Model Reasoning
The frames sent to the model depend on why the camera is being checked:

| Check | Frames | Timing |
| :--- | :---: | :--- |
| Trigger | 5 | 5 s and 2 s **before** the trigger, the trigger frame, then 2.5 s and 5 s **after** it |
| Routine | 4 | spread over the last 10 s |
| Follow-up | 4 | spread over the time since the previous check |

A trigger therefore waits 5 seconds on purpose, so the model sees what happened next and not only the lead-up. Every frame is labelled with its real offset from the capture timestamps, and the label is sent as text just before the image:

```
Frame 1 of 5 [t -5.0s (Pre-incident)]:   Frame 2 of 5 [t -2.0s (Onset)]:   Frame 3 of 5 [t 0.0s (Trigger)]:
Frame 4 of 5 [t +2.5s (After)]:          Frame 5 of 5 [t +5.0s (Latest)]:
```

Frames are sent 960 px wide (`vlm_frame_width`) at JPEG quality 90. The model answers with JSON: `priority_flags`, `routine_flags`, `observation`, `activity`, `workers`, `machinery`, `evolution`, `reasoning`, `safety` (OK / WARNING / DANGER) and `severity` (LOW / MEDIUM / HIGH).

> [!IMPORTANT]
> The model server accepts at most **5 images per request** (`--limit-mm-per-prompt` in `scripts/start_vllm.sh`). A request with more is refused and that check is lost. To send more frames, raise that limit and recreate both containers first, then change `PRE_TRIGGER_OFFSETS` / `POST_TRIGGER_OFFSETS` in `backend/services/scene_trigger.py`.

The prompt is built from `config/prompts.json` (the master template and the site description) plus each camera's own context and checklists. See [VLM Alignment Workarounds](docs/vlm_alignment_workarounds.md) for how the rules are worded.

---

## 📺 Live View

Most cameras send H.265, which browsers cannot play over WebRTC. So the dashboard does not relay the camera stream directly:

1. The browser asks MediaMTX for `<camera>_live` over WebRTC (WHEP, port `8889`).
2. MediaMTX starts `scripts/stream_transcode.sh` for that camera. It decodes on the Thor's hardware decoder, scales to 1280×720, re-encodes to H.264 on the hardware encoder and publishes back to MediaMTX.
3. About 10 seconds after the last viewer leaves, MediaMTX stops the transcoder.

A camera is only transcoded while someone is watching it. If WebRTC fails, the tile falls back to the MJPEG endpoint (`/api/cameras/{name}/stream`), which is served from the analysis frames at 5 fps.

The grid shows 4 (2×2) or 6 (3×2) cameras per page. Only the cameras on the current page have a live stream; changing page closes the old streams.

---

## 🔀 Queueing and Routing

```
Trigger / follow-up / routine check
              │
              ▼
┌──────────────────────────────────────────────────────────┐
│  Scheduler priority queue (backend/services/scheduler.py) │
│   0  follow-ups and major shifts                          │
│   1  minor shifts                                         │
│   2  routine checks                                       │
└────────────────────────────┬─────────────────────────────┘
                             ▼
        Router: lowest expected time to finish
   (requests ahead + 1) × recent seconds per request
              │                               │
              ▼                               ▼
┌─────────────────────────┐     ┌─────────────────────────┐
│ Shard 0 (port 8000)     │     │ Shard 1 (port 8001)     │
│ 2 requests at a time    │     │ 2 requests at a time    │
│ bounded priority queue  │     │ bounded priority queue  │
└─────────────────────────┘     └─────────────────────────┘
```

* **Triggers are never dropped.** A newer trigger for the same camera replaces a queued one (the earliest trigger time is kept); a trigger that arrives while one is running for that camera runs right after it; a queued routine check for that camera is replaced by the trigger.
* **Routine checks cannot fill every slot.** One model slot is always kept free for triggers and follow-ups.
* **Routing follows measured speed.** Which slice is faster changes during the day (the slices share the GPU with decoding, live view and the desktop), so each shard's recent request times decide. The configured `weight` is only the starting guess until a shard has results.
* **Health.** A shard is suspended when all three tries of a request fail to connect, or when a request times out, and is checked in the background. After failed connections it rejoins as soon as its `/health` answers; after a timeout it rejoins only when a real one-token request succeeds. While a model is still loading, requests get a "warming up" placeholder instead of an error.

`max_concurrent: 2` per shard is a calibrated value for this hardware and model; do not raise it without measuring.

---

## 🧩 GPU Slices (MIG)

The Thor's GPU is split into two hardware-isolated slices at boot by `scripts/create-thor-mig.sh`:

| Slice | MIG profile | Compute | Used by |
| :---: | :--- | :--- | :--- |
| 0 | 83 (`2g.0gb+gfx`), fallback 82 | 12 SMs + graphics | desktop, the backend (decoding, DINOv2) and `rapidalert_vllm_0` (port 8000) |
| 1 | 78 (`1g.0gb+me`), fallback 80 (`1g.0gb`) | 6 SMs + media engine | `rapidalert_vllm_1` (port 8001) |

The script waits for the driver, enables MIG, creates any missing slice, opens the `/dev/nvidia-caps` device nodes to containers and writes the slice UUIDs into `config/system.json`.

On JetPack, containers reach a slice through capability device nodes, not `--gpus`. `scripts/start_vllm.sh` passes the nodes of the slice's GPU instance (`nvidia-cap1`, `12`, `13` for container 0; `nvidia-cap2`, `21`, `22` for container 1). That script is the **only** place the container launch command is defined; `run.sh` and the watchdog both call it.

Memory is unified on the Thor (CPU and GPU share 122 GiB usable). Measured on 2026-11-21: each model container holds about 21.8 GiB of GPU memory (weights plus a fixed 12 GiB KV cache, `kv_cache_gb`), the backend about 3.7 GiB, and about 50 GiB of the system total is still available.

---

## 🔄 Follow-Ups and Alerts

* **Severity policy**: the backend does not take the model's severity on trust. A flag the model returns counts only if it matches an item in that camera's own checklist. A matched priority item makes the result `HIGH` / `DANGER`; otherwise a matched routine item makes it `LOW` / `OK`; otherwise the model's own severity is used. `DANGER` with a lower severity is raised to `HIGH`.
* **Alerts**: a result raises an alert when its severity is in `alert_severity_triggers` (`HIGH`, `MEDIUM`) or its safety is in `alert_safety_triggers` (`DANGER`, `WARNING`). Every motion-trigger and follow-up result is also listed as an alert at its own severity, `LOW` included, so the list shows what each trigger turned out to be. The dashboard's alert list holds the latest 200 in memory and starts empty after a backend restart; the analyses behind them are stored and stay in the history and the reports.
* **Follow-ups**: when a result is `HIGH` (or safety `DANGER`) the camera is checked again after `followup_interval_sec` (10 s) at priority 0. With `persistent_followup` on, this repeats while the result stays elevated, up to `followup_max_cycles` (6). It stops as soon as severity drops. The follow-up prompt includes what the previous check saw. Only one follow-up chain runs per camera: a further `HIGH` look of the same lasting scene is stored and shown but starts no second chain. A follow-up is skipped when no frame has arrived since the previous check.
* **Per-camera policy**: `severe_incidents` and `low_incidents` in a camera's config are the two checklists the model is given for that camera.
* **Video clips**: every `HIGH` and `MEDIUM` result gets a 12-second video clip that can be exported to S3 or elsewhere; see [Video clips](#video-clips).
* **Service requests**: a `HIGH` alert can raise a ticket in the facility-management system with pictures of the alert attached; see [Service requests](#service-requests-facility-management-tickets).
* **WhatsApp**: every `HIGH` alert can also be sent to WhatsApp numbers through Meta's WhatsApp Business Cloud API, with the alert picture. Off until `config/whatsapp.json` is filled in; see [WhatsApp alerts](#whatsapp-alerts).

### Video clips

`backend/services/clip_service.py` makes a real video clip of every `HIGH` and `MEDIUM` result: the camera's own frames from **6 s before to 6 s after** the event (12 s at 5 fps, 1280 px wide), as an H.264 MP4 that plays in any browser or phone. The alert on the dashboard plays this clip. Beside each clip is a `.json` file with the camera, event time, severity, observation and event ID, so a clip is understandable on its own wherever it is copied.

* **Where:** `data/clips/video/`, served at `/clips/video/<name>.mp4`. Names look like `C_BLOCK_GF_CORR_20261125_185128_HIGH.mp4`.
* **Kept:** `retention_days` (7), and the oldest are removed first above `max_gb` (5).
* **Other results** (`LOW` motion events) keep the older preview made from the analysed frames.
* **On request:** `POST /api/cameras/{name}/clip` (admin) cuts a clip of a camera's last 12 s right now; add `?export=true` to send it out as well.

**Export** copies a clip and its `.json` to an S3 bucket (AWS or any S3-compatible store), a folder (a mounted disk or network share) or an HTTP endpoint (`PUT`). It can run automatically for chosen severities, or whenever needed:

```bash
python3 scripts/clip_tool.py list
```

```bash
python3 scripts/clip_tool.py export --pending
```

`export NAME` sends one clip and `export --since-hours 24` sends a day's worth; `POST /api/clips/{name}/export` (admin) does the same from the API. Each export is recorded in the clip's `.json`.

Settings are in `config/clips.json`, read whenever the file changes (no restart). The storage credentials are not in that file; they are in [`.env`](#env-credentials).

| Key | Meaning |
| :--- | :--- |
| `enabled` (`true`) | make clips at all |
| `severities` (`["HIGH", "MEDIUM"]`) | which results get a clip |
| `seconds_before`, `seconds_after` (6, 6) | the window around the event; at most 15 each, since the frame buffer holds 20 s |
| `bitrate_kbps` (2000), `jpeg_quality` (85) | video quality |
| `retention_days` (7), `max_gb` (5) | how long and how much is kept on the Thor |
| `export.type` | `s3`, `directory` or `http` |
| `export.auto_severities` (`[]`) with `export.enabled` | export these severities as soon as the clip is made, e.g. `["HIGH"]` |
| `export.prefix` (`rapidalert/`) | folder inside the destination |
| `export.bucket`, `region`, `endpoint_url` | S3; `endpoint_url` only for S3-compatible stores. The key pair is `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` in `.env` |
| `export.directory` | folder export |
| `export.url`, `export.headers` | HTTP export: each file is `PUT` to `<url>/<prefix><file name>`. `CLIPS_HTTP_AUTHORIZATION` in `.env`, if set, is sent as the `Authorization` header |

The module does not depend on the rest of RapidAlert (it needs only a frame buffer and a description of the event), so another product can use it unchanged.

### Service requests (facility-management tickets)

`backend/services/service_request.py` raises a ticket in the facility-management system for a `HIGH` alert. It uses four calls of that system's API:

| Call | Used for |
| :--- | :--- |
| `login_url` (`loginUser`) | a token, sent with every other call |
| `media_upload_url` (`vi-media-upload`) | storing each picture (and the clip, when video is on); answers with its link |
| `url` (`PostServiceRequest`) | the ticket itself, with the links and one picture file |
| `lookup_url` (`GetServiceRequestTrx`) | only to check whether a ticket that got no answer was raised after all |

**How it runs.** The rest of RapidAlert only calls `service_request.post()`, which hands the alert to the sender's own thread (`service-request`) and returns at once. That thread has its own event loop and its own worker threads. Reading the settings, the wait for a second look, the uploads, the request and the re-sending all happen there, so a slow or absent ticket system cannot delay a check, an alert or the dashboard. `config/service_request.json` and `.env` are read again for every alert: settings and the login can be changed while the system runs, with no restart. A change to the code itself needs a restart of the backend.

What it does for an alert:

* **Media:** each file is sent to `media_upload_url` as `multipart/form-data` with `file`, `enterprise-code`, `property-id` and `media-type` (`image` or `video`). The endpoint stores it in its own bucket as `<enterprise_code>/<property_id>/<media-type>/<ms>_<camera>.jpeg|mp4` and answers with the file's URL, which goes into the request. No bucket keys are needed on the Thor.
* **Request:** `POST <url>` as `multipart/form-data` with one field, `ServeReqData`, holding the JSON `{"Title", "Description", "EnterpriseCode", "PropertyId", "Priority", "DeviceType", "Category", "BimIdentifier", "CDATE", "ImageUrl": [...], "videoUrl": [...]}`, plus the fixed `request_fields`. `CDATE` is the time of the alert in milliseconds.
* **Picture on the system's own page:** with `picture_field` set (`uploadimage`), the picture file also goes in the request itself. The system stores that copy on the ticket's first timeline entry, which is the picture its page shows; the page does not read `ImageUrl` or `videoUrl`.
* **One picture:** with `pictures` 1 (as here) the ticket gets one picture. `single_picture` says which: `trigger` is the alert snapshot, taken at the moment of the trigger; `latest` (as here) is the last frame the model was given, about five seconds later, where what happened can be seen.
* **Several pictures:** with `pictures` above 1, that many of the frames the model was given are sent, spread evenly from the first to the last: for a motion trigger the moment before, the trigger and the moment after. Each is uploaded and linked in `ImageUrl`, and the picture in the request itself is one sheet showing them side by side, numbered, with the camera and time. The sheet is kept under `max_request_bytes`.
* **Video:** with `send_video` off the clip is neither waited for nor uploaded (the clip is still made and kept on this machine).
* **A second look first:** with `confirm_wait_sec` above 0 (90 here), the first `HIGH` look of a camera does not raise the request at once. The request waits for the next look of that camera, normally the follow-up check about 25 seconds later. `HIGH` again raises it, with both descriptions; a follow-up of the same incident that is not `HIGH` drops it; if no second look comes within that time it is raised anyway. A request that waits is already in the pending file, so a restart cannot lose it.
* **How often:** one request per incident (follow-up checks do not raise another) and at most one per camera in `cooldown_sec` (600 s).
* **If the upload fails**, the request is still sent, without the media links. If the clip is not ready within `clip_wait_sec` (45 s), it is sent with the picture only.
* **If the system does not answer:** the request is kept in `data/service_requests_pending.json` and sent again every `resend_every_sec` (300 s) for `resend_hours` (24 h), also after a restart. The ticket carries the time its newest picture was taken, not the time the model finished or the time of sending. (The time printed in the picture itself comes from the camera: it only agrees when the clocks of the cameras and recorders are right.) A request the system refuses as such (HTTP 400, 413, 422) is not sent again. One that went out and got no answer, or was going out when the backend stopped, may already have been raised (the system has answered more than 30 seconds late). The next pass first asks the system's own list (`lookup_url`) whether a request with the same title and time is there; if it is, the request counts as raised; if it is missing, or the list cannot be read, it is sent once more. HTTP 500, 502 and 504 can also come after the system has stored the request: with a `lookup_url` such a request is not repeated at once, and every later pass sends it only when the list can be read and does not show it (the last pass before `resend_hours` ends sends it in any case). An answer of 200 counts as raised only when it carries a request number (`SRId`); without a `lookup_url`, when it does not say that it failed.
* **Record:** the first try of every request, and every request that went through, is appended to `data/service_requests.jsonl` with the system's answer (failed tries of the resend pass are not). A request that could not be raised (the system did not answer after all retries, or refused it) is also written to the error log as `ServiceRequestFailed`. So are settings that cannot be used: once when they are found (checked every resend pass), and for every alert that got no ticket because of them. An incident that gets no ticket only because of `cooldown_sec` is noted in the service's log.

Settings are in `config/service_request.json`. The code's default is off; this site's file has it on.

| Key | Meaning |
| :--- | :--- |
| `enabled` | master switch |
| `url` | the `PostServiceRequest` endpoint |
| `media_upload_url` | the media-upload endpoint; may be on another server than `url`, which then gets no login token |
| `media_bucket`, `media_bucket_region` | S3 bucket for the pictures and clips. With a key pair in `.env` the files go straight into it, under the same names and links as the media-upload endpoint uses; without one, `media_upload_url` is used. Set the key pair with `python3 scripts/service_request_setup.py --bucket-key`, which stores a one-pixel test picture first |
| `lookup_url` | the system's list of requests (`GetServiceRequestTrx`), asked before an unanswered request is sent again; empty: such a request is sent once more without asking |
| `login_url` | the login endpoint; empty if the system needs no login. `{"username", "pass", "EntCode"}` is posted there, and the `token` of the answer goes with every upload and request as `Authorization: Bearer`. A token that is no longer accepted (HTTP 401) is renewed once |
| `login_enterprise_code` | `EntCode` of the login, if it is not `enterprise_code` |
| `enterprise_code`, `property_id`, `device_type` | fixed values of the request and of each upload |
| `severities` (`["HIGH"]`), `priority_map` | which alerts raise a request (`EXTREME` counts as `HIGH`), and the `Priority` word for each severity |
| `category`, `camera_categories` | `Category`: the default, and per camera where it differs |
| `bim_identifier`, `camera_bim_identifiers` | `BimIdentifier`: the default, and per camera |
| `cooldown_sec` (600) | least time between two requests for one camera |
| `clip_wait_sec` (45) | how long a request waits for its video clip, when `send_video` is on |
| `resend_every_sec` (300), `resend_hours` (24) | how often and how long a request the system did not take is sent again |
| `picture_field` | name of the form field that carries the picture file in the request itself; empty sends the links only |
| `pictures` (1), `single_picture` (`trigger`), `max_request_bytes` (1000000) | how many frames of the alert are sent, which one when it is one (`trigger` or `latest`), and the size the request with its picture sheet is kept under |
| `send_video` (`true`) | `false` holds the video: no wait for the clip and no upload |
| `confirm_wait_sec` (0) | above 0: how long a request waits for a second `HIGH` look of the camera before it is raised anyway |
| `request_fields` | further fixed fields sent in every request, such as `CurrentStatus` and `AYN`. Without a date and these, the system stores the request but does not list it |
| `title` | `Title` template; `{severity}`, `{camera}` and `{time}` are filled in |

To see exactly what would be sent, without sending anything:

```bash
python3 scripts/service_request_test.py
```

`--login-only` checks the login and creates nothing. `--upload-only` sends one plain placeholder picture to the upload endpoint and creates no request. `--send` uploads and posts for real, with a description that says it is a test.

### WhatsApp alerts

`backend/services/whatsapp_notifier.py` sends each `HIGH` alert as an approved message template: the picture as the header image, and the camera, time and observation as the three body values. One message per incident (follow-ups are not sent again) and at most one per camera in `cooldown_sec` (600 s). The dashboard's test-alert button does not send WhatsApp messages.

Setup:
1. In the Meta developer console, create an app with the WhatsApp product. Note the **phone number ID** and create a permanent **access token** (system user).
2. Create and get approved a template named `high_alert` (language `en`) with an **image header** and a body such as `HIGH alert at {{1}} at {{2}}: {{3}}`.
3. Run `python3 scripts/whatsapp_setup.py`. It asks for the phone number ID, the token (not shown as you paste it) and the recipient numbers (country code, digits only), saves them in [`.env`](#env-credentials) and sends a test message.
4. Set `"enabled": true` in `config/whatsapp.json`. Both files are read at every alert, so no restart is needed.
5. Test: `python3 scripts/whatsapp_test.py` sends Meta's `hello_world` template to every recipient; `python3 scripts/whatsapp_test.py --alert` sends a sample alert with a picture using your template.

| Key | Meaning |
| :--- | :--- |
| `enabled` | master switch |
| `.env`: `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_ACCESS_TOKEN` | the sender and its credential from Meta |
| `.env`: `WHATSAPP_RECIPIENTS` | numbers that receive the alerts, comma separated |
| `severities` (`["HIGH"]`) | which alert severities are sent |
| `template_name`, `template_language` | the approved alert template |
| `template_header_image` (`true`) | the template has an image header |
| `fallback_text_template` | optional template with the same body and no header, used when an alert has no picture; without it such an alert is not sent |
| `cooldown_sec` (600) | minimum gap between two messages for one camera |
| `api_version` (`v25.0`) | Graph API version in the request URL |

Network errors and Meta server errors are retried after 5, 20 and 60 s. A refusal (expired token, unknown template, number not allowed) is logged once with Meta's reason. Log lines start with `[WhatsApp]`; the token is never printed and numbers are shown by their last four digits.

---

## 🎥 Cameras and the Scanner

Cameras live in `config/cameras.json`; any number is supported and nothing is tied to a fixed list. They can be added from the dashboard (admin login needed). Each camera has:

| Field | Meaning |
| :--- | :--- |
| `name`, `url`, `enabled` | identity and RTSP address. The login is not written in the file: `rtsp://${CAMERA_USERNAME}:${CAMERA_PASSWORD}@192.168.0.8:554/...` takes it from [`.env`](#env-credentials) when the stream is opened |
| `heartbeat_sec` | routine-check interval for this camera |
| `major_threshold`, `minor_threshold` | drift thresholds for this camera (optional) |
| `normal_context`, `night_context`, `night_context_enabled` | what is normal in this view, by day and by night |
| `severe_incidents`, `low_incidents` | checklist A (priority threats) and checklist B (routine) |
| `priority` | a label saved with the camera (`normal`, `high`, `critical`); the scheduler does not use it |

An address typed in the dashboard may carry the login as usual; when it is the one in `.env`, the file gets `${CAMERA_USERNAME}:${CAMERA_PASSWORD}` in its place. A camera with a different login keeps it in its address (or uses names of its own, such as `${GATE_CAMERA_PASSWORD}`, added to `.env`: any `${NAME}` in an address is filled in from there). An address without a login is opened without one.

**Scanner** (`backend/scanner/`, dashboard: *Scan Cameras*):
* Offers the networks the Thor reaches directly (its interfaces and on-link routes; never the hotspot or container bridges) and the private networks of cameras already added, all ticked. A network of any size, a single address, a range (`10.9.8.10-40`) or a short form such as `10.9.8` can be typed as well. One scan covers at most 4096 addresses.
* Runs as a job in its own thread with a time limit (30 s by default, in `config/scanner.json`): the page shows the phase, a progress bar and the devices as they are found, and the scan can be cancelled. Only one scan runs at a time.
* Finds devices by ONVIF discovery and by a paced probe of ports 554, 80 and 443, works out the maker without a login, then reads names and channels: Hikvision over ISAPI, Dahua / CP Plus over their CGI interface, other devices over ONVIF, and as a last resort one RTSP `DESCRIBE`. On a large site some answers to the discovery call are lost, so a device the port probe found that did not announce itself is sent the discovery question once more, alone, and given half a second to answer before it is looked at (`discovery_direct`, `discovery_direct_per_sec`, `discovery_direct_wait_sec` in `config/scanner.json`). The port probe never goes faster than `sweep_hosts_per_sec`, and slower when the machine's neighbour table is small.
* A recorder is listed with all its channels, the offline ones too, under the **names set on the recorder**. A camera that is a channel of a found recorder is not offered a second time. Channels that are already cameras are marked. A channel nobody has named is suggested as `<recorder name or model>_CH<number>`; when several recorders would give the same word, the last number of the recorder's address is added (`<model>_<number>_CH<number>`).
* Every device that was found is listed, also when it could not be read, with the reason (login needed, login rejected, not supported, no answer in time) and a button to scan it again with another login.
* **View** (or a click on a channel's name) shows that channel live before it is added, while its name and location can be typed. The recorder's small stream is used where there is one. Each picture is a process of its own (`preview.py`, `preview_worker.py`), at most 4 at once and 2 minutes each, and it ends when the picture is closed; the login stays on the server.
* Tick the channels, change the suggested names if wanted, and press **Add selected**. An existing camera is never overwritten. The page never receives an address with a login; the address is put together on the server.
* In the camera list, **Remove All** clears the list after one confirmation.

> [!WARNING]
> The scanner offers a login only to devices it has decided to read, in the scheme the device asks for, and **once per device per scan**: after one refusal nothing more is sent to that device. It uses the login typed for the scan, else the stored login the device's cameras already use, else stored login 1. Repeating scans with a wrong login can still reach the lock-out limit of a camera or recorder, one failed login per scan.

**Locations** (`backend/locations/`, dashboard: *Locations*):
* The official list of site locations is uploaded as an Excel (`.xlsx`) or CSV file with the columns `LocationName`, `LocationType`, `Description` and `LocationID`; *Download model Excel* gives an empty file in that form. The page shows what would change before anything is saved. A location is known by its ID; an upload adds and updates, it never removes.
* After an upload, and when a camera is added, a camera without a location gets the one its name belongs to (tower, floor or basement, and the words of the name; `match.py`), only when exactly one fits. It can also be picked by hand, in the *Cameras* tab or while adding it from a scan; a picked location is never changed by an upload. The list and the assignments are in `data/locations.db`. They are not sent with tickets yet.

---

## 📶 Network and Hotspot

The Thor has one Wi-Fi radio, which can be a hotspot **or** a Wi-Fi client, not both. `backend/services/network_service.py` (via NetworkManager) decides, with `network.hotspot_mode` set to `auto`:

1. **Ethernet has internet** → the hotspot is on, always. The dashboard is reachable on the hotspot at `http://10.42.0.1:7000` and on the wired address. A Wi-Fi network joined earlier from the dashboard stays saved (`network.wifi_client_ssid`).
2. **No Ethernet, or Ethernet without internet**, and the radio is connected to that saved Wi-Fi network → it stays on it.
3. **Otherwise** → the hotspot is on, and the saved Wi-Fi network is retried now and then, but only while nobody is connected to the hotspot.

The rule is checked every 10 seconds. "Ethernet has internet" is NetworkManager's own connectivity check for the wired port, with a ping through that port as a fallback, and is debounced so a brief glitch does not flip the radio. Unplugging the cable acts at once. The other modes are `always_on` (hotspot only) and `disabled`.

`sudo ./scripts/setup_network_identity.sh [COUNTRY]` (run once) sets the Wi-Fi country code, so 5 GHz networks appear in scans, and publishes the name **`clove.local`** on the local network.

**Time for the recorders** (`backend/ops/time_sync/`): recorders without internet take their time from this machine, so the time printed in the pictures is right. The devices are the ones the cameras are on; nothing names them anywhere else.
* The Thor answers standard NTP questions from private networks, only while its own clock is in step with the internet.
* Once an hour, and within half a minute after its own address, a camera's recorder or a setting changed, it reads the clock of every device and corrects the time server entered in those that already ask it. A device that uses another time server, or another machine that still answers, is never changed.
* A clock that is off, a refused login (offered once, never repeated) and a port that cannot be opened go to the error log.
* Settings, all optional and applied without a restart: `"time_sync": {"enabled": true, "port": 10123, "recorders": "follow", "check_every_min": 60, "warn_after_sec": 10}` in `config/system.json`. `recorders`: `follow` (as described), `all` (a device whose clock is set by hand is switched to this machine as well), `check` (nothing is ever changed on a device).
* Makers: Hikvision (`vendors/hikvision.py`). Another maker is one more file there. Its cameras follow the recorder when time sync is on for the channel.

---

## 🛡️ Watchdog and Email Alerts

`backend/services/watchdog.py` runs every 15 seconds:

| Check | Action |
| :--- | :--- |
| Camera has no new frame for 15 s, or has sent none 2 minutes after it was started | warning in the error list when it stops and then once an hour; the camera connection recycles itself |
| Half or more of the cameras stale (at least 2) | `CAMERA_BLACKOUT` email. A "recovered" email follows once fewer than that have been stale for 5 minutes, and a later blackout is mailed again |
| Disk below 5% free | `STORAGE_CRITICAL` email, resolved at 10% |
| Model container **crashed, exited or missing** | restarted or recreated; one email when it goes down (with the cause read from its log), one when it is serving again |
| Stray processes from an earlier run | cleaned up every 30 s |
| Containers up for 6 days | planned restart, one container at a time, the second at least 1 hour after the first is healthy again. It needs the *other* container to answer; the container's own state is not checked, so one that is up but not answering is restarted too. Switch: `maintenance_restart_enabled` |
| `daily_digest_hour` (08:00) | 24-hour health digest email |

Rules worth knowing:
* The watchdog **never restarts a running container** because it is slow or a probe timed out. Two things restart a container: it died on its own, or the planned restart after 6 days up (table above).
* At most 3 restarts per container in 10 minutes, and at least 30 seconds apart. If three in a row do not bring it back, one "not recovered, action needed" email is sent and restarts slow to one every 30 minutes.
* Containers have **no Docker restart policy**, on purpose: with one, Docker started them at boot before the GPU slices existed and they failed forever. `run.sh` starts them after slicing.
* A restart of the backend or of the Thor sends a `SYSTEM_RESTART` email, which says whether the previous shutdown was clean.
* **One email per incident, not per retry.** A container that is down produces: one email when it goes down, one if it cannot be recovered automatically, a reminder every 6 hours while it stays down, and one when it is serving again. "Serving again" means the model answers, not that Docker accepted a restart. The open incident is kept in `data/watchdog_incidents.json`, so a backend restart neither repeats nor loses these emails.
* **The cause is in the email.** The container's log is checked for known failures (GPU slice unusable, no GPU visible, out of memory, cache memory, port in use, model files missing). An unknown failure quotes the last error line instead of guessing.
* **Recent logs come along.** Every fault, status and daily email shows recent crashes and restarts, errors, log lines and running programs, with more in an attached text file. After a restart it also shows the last lines before the stop. Report emails do not carry logs.
* A fault that keeps repeating is emailed less and less often (after 10 minutes, then 20, 40 ... up to 6 hours).
* An email that cannot be sent is retried for about 33 minutes, so a network that comes up late does not lose it.
* The start-up email waits for the clock to be set from a time server (the Thor keeps no time without power), and tells a host reboot from a service restart by the kernel's boot id.
* If `rapidalert_vllm_1` fails with "CUDA device busy or unavailable", its GPU slice is faulty: `sudo ./scripts/recreate_gpu_slice.sh` recreates it without a reboot (it restarts the backend).
* If `rapidalert_vllm_1` runs but never answers and its log ends at `rank 0 in world size 1`, its GPU slice is blocked; restarting the container does not help. `python3 -I backend/platform/thor/slice_check.py` tests the slice (no sudo, changes nothing) and the same script as above repairs it.

Emails go through Gmail SMTP using `report_sender_email` and the password in `.env` (`MAIL_SENDER_PASSWORD`), to `watchdog_email_recipients` (falling back to `report_email_recipients`).

**Who gets what** is set in the dashboard, Settings > Reports, in two columns: *Reports only* gets the PDF reports; *Reports and logs* gets the reports, the fault mails with their logs and the machine's status mails. A change counts from the next mail, without a restart. The page edits three lists in `config/system.json` (`report_email_recipients`, `watchdog_email_recipients`, `diagnostic_email_recipients`); an address that stays in its column keeps exactly the mails it had.

---

## 📊 Reports

`backend/services/reporting_service.py` builds a PDF with **WeasyPrint** from `backend/templates/report_template.html` and emails it.

| Slot | Reports sent |
| :--- | :--- |
| 00:00 | 6-hour |
| 12:00 | 6-hour and 24-hour (12:00 to 12:00) |
| 18:00 | 6-hour and 12-hour (Day) |
| 06:00 | 6-hour, 12-hour (Night) and 24-hour (06:00 to 06:00) |

That is 8 reports a day. Which windows are sent is set by `report_windows_hours` (default `[6, 12, 24]`), and the slots that get a 24-hour report by `report_24h_slot_hours` (default `[6, 12]`). A slot missed by up to 10 minutes (for example during a restart) is still served.

Each report contains: headline counts, a written summary produced by the model, a numbered table of every camera with its peak person count and the time of that peak, the HIGH and MEDIUM incidents with a snapshot each (the 20 most important, HIGH before MEDIUM, shown in time order), and one card per camera with a short description of its period and up to two pictures. Pictures are shown whole, never cropped. In the PDF, each event the summary mentions is a link that jumps to that event's row in the incident table, followed by that row's number in brackets (the table's No. column), so the row can also be found in a PDF viewer that does not follow links.

* The **HIGH** figure counts incidents, not checks: an incident that stays `HIGH` through its follow-up checks is one.
* A report mail that cannot reach the mail server (no name resolution, no route, a connection dropped before the message is handed over) is tried again after 30, 60 and 120 s. A refusal by the mail server, such as a wrong password, is not repeated.
* The last **210** reports are kept in `data/reports/` (about 26 days); older ones are deleted.
* Branding: `report_site_name`, `report_provider_name`, `report_title`, `report_site_logo`, `report_provider_logo`.
* On demand: the dashboard's Reports window, or `POST /api/reports/generate` with `{"shift_type": "CUSTOM", "start_ts": ..., "end_ts": ..., "send_email": false}`.

---

## 🗄️ Storage and Retention

Everything that must survive a restart is in SQLite (`data/analyses.db`, WAL mode): analyses, stored frames (480 px thumbnails), errors, reports, watchdog repairs, and admin users and sessions.

Frames are kept by importance, not as a fixed-size ring:

| What | Kept for | Setting |
| :--- | :--- | :--- |
| Frames of MEDIUM/HIGH events, safety warnings, follow-ups | 90 days | `retention_important_days` |
| Frames of LOW checks started by motion | 72 hours | `retention_low_trigger_hours` |
| Frames of LOW routine checks | 36 hours | `retention_low_periodic_hours` |
| Analysis text | 90 days | `retention_analysis_days` |
| Short alert clips | 24 hours, at most 5 GB (oldest go first) | `clip_retention_hours` |

A hard cap also applies to stored frames: `incident_frames_max_sets` (100,000) and `incident_frames_max_gb` (11.5 GB).

---

## 🧯 Error Tracking

Errors are recorded with what failed, where, the camera, the effect on the system and the stack trace (`backend/core/error_tracker.py`). Each one goes to:

* the dashboard's error list (`GET /api/errors`, the last 300 in memory),
* `logs/errors.log`: one readable line per error, rotated at 20 MB with five old files kept,
* `logs/errors.jsonl`: the complete record as one JSON line, with the stack trace and a `ctx` block holding the state of the process and the machine at that moment (thread, task, uptime, temperatures, supply voltage, power, fan, alarm flags, memory, disk, network links, cameras sending video, queue, model containers, routine checks). Each line is forced to disk, so the errors just before a sudden stop survive. The dashboard's "clear" does not touch it. Rotated at 50 MB with three old files kept. Newest records: `GET /api/errors/journal` (admin),
* the `error_logs` table in `data/analyses.db`; a record the database refuses is kept and written with the next one,
* the system journal (`journalctl -u rapidalert`).

`CRITICAL` and `FATAL` errors are also emailed. Catch-alls make sure nothing fails silently: unhandled errors in an API request (component `API`; the dashboard shows the reason), in a background thread (`Thread`), in the asyncio loop (`AsyncLoop`), on the main thread or where Python cannot raise them (`Process`). A crash below Python (a segmentation fault in a video or maths library) leaves no exception, so where every thread was is dumped to `logs/crash_tracebacks.log` and the next start logs it as an error.

**Routine checks.** Every camera that sends video is checked at least once per `default_heartbeat_sec` (300 s), by a routine check or by a trigger. If no camera has been checked for three intervals, that is logged as an error and mailed to the diagnostic address ("RapidAlert has stopped checking the cameras", and again when checks resume). A single camera left behind while others are checked is logged once as a warning.

**Tests.** Under pytest (or `RAPIDALERT_TESTING=1`) errors go to a temporary folder. Before this, each test run wrote made-up errors into `logs/errors.log` and emptied the `error_logs` table of the live database.

Config files are written atomically (to a temporary file, then renamed), so a reader never sees a half-written file.

---

## ⚙️ Configuration Reference

All in `config/`. The dashboard's settings pages edit these files (admin login needed). Settings that are part of the model container's launch command (`vllm_*`, `kv_cache_gb`) only take effect when the container is recreated.

### `config/system.json` (main settings, site values)
```json
{
  "vllm_model": "cyankiwi/Qwen3.5-9B-AWQ-4bit",
  "vllm_instances": 2,
  "vllm_max_model_len": 6144,
  "vllm_max_seqs": 4,
  "vllm_endpoints": [
    { "url": "http://localhost:8000", "sm_count": 12, "weight": 2, "max_concurrent": 2, "queue_depth": 12, "gpu_utilization": 0.2, "kv_cache_gb": 12.0 },
    { "url": "http://localhost:8001", "sm_count": 6,  "weight": 3, "max_concurrent": 2, "queue_depth": 12, "gpu_utilization": 0.2, "kv_cache_gb": 12.0 }
  ],

  "dino_major_threshold": 0.06,
  "dino_minor_threshold": 0.03,
  "semantic_interval": 1.5,
  "event_cooldown": 15.0,
  "default_heartbeat_sec": 300.0,

  "followup_interval_sec": 10.0,
  "persistent_followup": true,
  "followup_max_cycles": 6,
  "alert_severity_triggers": ["HIGH", "MEDIUM"],
  "alert_safety_triggers": ["DANGER", "WARNING"],

  "frame_width": 1280,
  "vlm_frame_width": 960,
  "vlm_frame_quality": 90,

  "retention_important_days": 90.0,
  "retention_low_trigger_hours": 72.0,
  "retention_low_periodic_hours": 36.0,
  "retention_analysis_days": 90.0,
  "clip_retention_hours": 24.0,

  "maintenance_restart_enabled": true,
  "maintenance_restart_interval_days": 6,
  "maintenance_stagger_delay_sec": 3600,

  "network": {
    "hotspot_mode": "auto",
    "hotspot_ssid": "<hotspot name>",
    "wifi_interface": "wlP1p1s0",
    "ethernet_interface": "enP2p1s0",
    "wifi_client_ssid": "<pinned Wi-Fi, or empty>"
  },

  "dashboard_port": 7000
}
```

`maintenance_restart_enabled` switches the planned 6-day restart of the model containers (see [Watchdog](#-watchdog-and-email-alerts)). `auto_start_vllm` (`true`) lets `run.sh` manage the model containers; with `false`, or with `./run.sh --no-vllm`, the launcher starts and removes none.

Optional keys read with defaults: `reporting_enabled`, `report_windows_hours`, `report_24h_slot_hours`, `report_sender_email`, `report_email_recipients`, `watchdog_email_recipients`, `daily_digest_enabled`, `daily_digest_hour`, and the `report_*` branding keys.

### Other files
| File | Contents |
| :--- | :--- |
| `config/cameras.json` | the camera list (see [Cameras](#-cameras-and-the-scanner)) |
| `config/prompts.json` | `master` and `followup` prompt templates, and `master_scene_context` (the site description) |
| `config/scanner.json` | scanner time limits, ports, pace of the port probe, and whether single cameras are read |
| `config/whatsapp.json` | WhatsApp alert settings (no credentials) |
| `config/clips.json` | video clip and export settings (no credentials) |
| `config/service_request.json` | facility-management ticket settings: endpoints, site codes, per-camera identifiers (no credentials) |
| `.env` | credentials; see below |

### `.env` (credentials)

Every password, token and phone number lives in one file, `.env`, in the project folder; none is in the code or in `config/*.json`. It is listed in `.gitignore` and is never committed; `.env.example` (in git) lists the names without values. `backend/core/env.py` reads it again whenever it changes, so an edit needs no restart. A variable set in the process environment wins over the file.

| Name | Used for |
| :--- | :--- |
| `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_RECIPIENTS` | WhatsApp alerts |
| `CAMERA_USERNAME`, `CAMERA_PASSWORD` | the login the cameras share, written exactly as it stands in an RTSP address (a special character percent-encoded, e.g. `%40` for `@`). `config/cameras.json` refers to them as `${CAMERA_USERNAME}:${CAMERA_PASSWORD}` |
| `CAMERA_USERNAME_2`, `CAMERA_PASSWORD_2`, … `_20` | further camera logins, written the same way. The scanner calls the pairs "stored login 1", "stored login 2", …. Adding a camera that was scanned with a typed login writes that login here as the next free pair, and the camera's address refers to it as `${CAMERA_USERNAME_2}:${CAMERA_PASSWORD_2}` |
| `HOTSPOT_PASSWORD` | password of the Thor's own Wi-Fi hotspot, at least 8 characters. Changing it in the dashboard (Network) writes it here; without one the hotspot profile is left as it is |
| `ADMIN_INITIAL_PASSWORD` | password of the `admin` account when it is first created (a database without an admin). If it is not set, a random one is made and written here. Changing the password in the dashboard does not change this line; it then no longer opens anything |
| `MAIL_SENDER_PASSWORD` | Google app password of the account that sends the mails. Set it with `python3 scripts/mail_setup.py`, which tries the sign-in first and sends no mail; `--check` tries the saved one |
| `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | video clip export to S3, and the pictures and clips of service requests (`media_bucket`) |
| `SERVICE_REQUEST_AUTHORIZATION` | sent as the `Authorization` header to the service-request and media-upload endpoints (optional; not used when `login_url` is set) |
| `SERVICE_REQUEST_LOGIN_USERNAME`, `SERVICE_REQUEST_LOGIN_PASSWORD` | login of the service-request system, already encrypted. Set them with `python3 scripts/service_request_setup.py`, which asks for the plain ones, does not store them, and tries the login |
| `SERVICE_REQUEST_LOGIN_KEY` | the fixed key the system's login page encrypts with; used only by that script |
| `CLIPS_HTTP_AUTHORIZATION` | video clip export over HTTP (optional) |

On a new machine: copy `.env.example` to `.env` and fill it in. Without `MAIL_SENDER_PASSWORD` no mail is sent; without the camera login no stream opens (the log names the camera); without `HOTSPOT_PASSWORD` no hotspot is set up.

What is *not* in `.env`: the mail addresses that reports and fault mails go to (`config/system.json`), and the names of the site and its cameras. `tests/test_secrets_in_env.py` fails if a file in git holds an address with a login in it.

Moving a password out of the files does not take it out of the repository's history. A password that was ever committed has to be changed where it is used (the cameras or recorder, the hotspot, the dashboard, the mail account) to be private again.

> [!NOTE]
> Site-specific wording (what kind of site this is, what is normal there) belongs in `prompts.json` and the camera contexts, which operators can edit. It is never hard-coded in the Python code.

---

## 📡 REST API

Every route, with its request, answer and whether it needs the login, is in **[docs/api.md](docs/api.md)**, together with the calls RapidAlert makes to the ticket system, the recorders, the model servers and the mail server. The ones used most:

| Method | Endpoint | Description | Login |
| :--- | :--- | :--- | :---: |
| `GET` | `/api/health/ready` | is everything up: cameras live, model servers healthy | |
| `GET` | `/api/status` | newest result of every camera | |
| `GET` | `/api/alerts` | newest alerts | |
| `POST` | `/api/auth/login` | login; gives the token for the routes that need one | |
| `POST` | `/api/cameras` | add or change a camera | ✔ |
| `POST` | `/api/scanner/scans` | start a camera scan | ✔ |
| `WS` | `/ws` | live results and alerts | |

> [!WARNING]
> Every route that changes something needs the login (only the login routes themselves do not), but reading does not: `/api/cameras`, `/api/config` and `/api/network/status` show the camera login and the hotspot password to anyone who can reach the dashboard. Treat it as trusted-network only. An `admin` account is created on first start with the password `ADMIN_INITIAL_PASSWORD` from `.env`; change it from the dashboard (Settings).

---

## 🚀 Deployment and Operations

### One-time setup
```bash
sudo ./scripts/install_clean_mig_service.sh     # create the GPU slices at every boot
./scripts/setup_autostart.sh --systemd          # install the rapidalert systemd service
sudo ./scripts/setup_network_identity.sh IN     # Wi-Fi country + clove.local
```

### Start and stop
The system runs as the `rapidalert` systemd service (`Restart=always`), which runs `run.sh`:

1. pre-flight checks and `scripts/system_health_audit.py --fix`;
2. cleans up processes left by an earlier run;
3. starts each model container that is missing or has exited through `scripts/start_vllm.sh` (about 4 minutes until it answers). It does not wait for them: the backend starts at once and shows "warming up" until a model answers. A container that is running is left alone, whether it answers or not, with two exceptions: one that answers with a different model than `vllm_endpoints[i].model`, and one whose index is beyond `vllm_instances`, are removed (see [Model servers](#model-servers-vllm));
4. pins the backend to slice 0 and starts it on port 7000.

```bash
sudo systemctl restart rapidalert     # restart the backend (containers keep running; about 30 s of dashboard downtime)
./stop.sh                             # stop the service and the backend
./stop.sh --all                       # also stop the model containers
journalctl -u rapidalert -f           # follow the log
```

The dashboard is at `http://<thor address>:7000`, `http://clove.local:7000`, or `http://10.42.0.1:7000` on the hotspot.

> [!NOTE]
> Prefer restarting the service over rebooting the Thor remotely. A reboot once hung at a black screen and needed someone on site to power-cycle it.

### Keeping the Thor up (heat, power, restarts, remote access)

What is known about this board (established 26 Nov 2026):

* It starts by itself whenever power is **applied** (auto power-on jumper on header J42, pins 5 and 6).
* Once it has switched itself off with the adapter still live (for example the hardware cut-off at 114 °C), **nothing on the board switches it back on**. A clock-chip wake alarm was tested and did not work. Only re-applying power from outside does: a person, or a self-resetting smart plug. A UPS in front of the Thor and the network switch removes power dips as a cause.
* On a cold start the GPU slicing step can be refused once ("In use by another client"). With no slices the display server crashes at every start, so there is no desktop, no AnyDesk (it starts from the desktop session) and no RapidAlert.

One script installs everything that software can do about this. It needs sudo once and is safe to repeat:

```bash
sudo ./scripts/setup_always_on.sh
```

```bash
./scripts/setup_always_on.sh --status
```

The AnyDesk keeper is part of that setup. It can also be installed, looked at and removed on its own, as the desktop user and without sudo:

```bash
./scripts/rapidalert-remote-keeper.sh --install
```

```bash
./scripts/rapidalert-remote-keeper.sh --status
```

| Part | What it does |
| :--- | :--- |
| Kernel crash | restart after 10 s instead of stopping forever |
| Sleep | disabled outright |
| GPU slicing (`scripts/create-thor-mig.sh`) | retries for up to a minute and reports failure instead of going on without slices |
| Second slice test (`backend/platform/thor/slice_check.py`) | after some starts the second slice exists but answers no program, and `rapidalert_vllm_1` hangs for good. Right after slicing, before anything else uses the GPU, the slice is opened once and made again (at most twice) if it does not answer. The boot guard tests it again 4 minutes later and only reports |
| Boot guard (`scripts/rapidalert-boot-guard.sh`) | 4 minutes after every start checks GPU slices, desktop session and AnyDesk; re-runs the slicing, restarts the login manager; restarts the machine as a last resort, at most 3 times in a row; then keeps watching AnyDesk (10 minutes not reachable with the internet up: restarts the login manager, at most once an hour) |
| AnyDesk keeper (`scripts/rapidalert-remote-keeper.sh`) | a service of the desktop user, no root. Every 20 s it reads whether AnyDesk holds a connection to a server outside the machine. Not reachable for 2 minutes while the internet is up (stuck, crashed or never started): stops AnyDesk's processes and starts AnyDesk again in the desktop session. Restarts AnyDesk only, at most once in 10 minutes. Without internet it does nothing |
| Cool-down guard (`scripts/rapidalert-thermal-guard.sh`) | hottest sensor at 98 °C for 15 s: stops RapidAlert and the model containers. 10 minutes after the board is back at 75 °C or below: starts RapidAlert again. Restarts anyway after 45 minutes if at or below 85 °C. Stops and starts the application only |
| Fan curve | full speed from 80 °C (factory: 100 °C) |
| Login hook | `/etc/gdm3/PostSession/Default` no longer runs `killall -9` on the user's processes when a desktop session ends |
| Black box service | records heat and power while RapidAlert is stopped or restarting |

Nothing here powers the machine off. The only parts that act on their own are the boot guard (a restart, never a power-off) and the cool-down guard (the application only).

**Originals.** The script copies every file it replaces to `/var/backups/rapidalert-always-on/` before changing it, and `sudo ./scripts/setup_always_on.sh --undo` puts them back. A full copy of the system files, settings and code from before the first run, with a `RESTORE.txt`, is in `/home/clove/RapidAlert-backups/`.

**Black box.** `data/blackbox/YYYYMMDD.jsonl` holds one line every 2 seconds, forced to disk at once. After a stop, the last lines show whether heat was climbing, the supply sagging, or RapidAlert had stopped answering first.

| In every line (2 s) | Key |
| :--- | :--- |
| Every temperature sensor, and the hottest | `temp`, `hot` |
| Fan drive and speed | `fan_pwm`, `fan_rpm` |
| Supply voltage, current, power; lowest and highest voltage read every 0.1 s; the main rails | `pwr` |
| Alarm flags raised by the power and temperature chips (under-voltage, over-current, over-temperature) | `alarms` |
| Over-current events counted by the board | `oc` |
| Whether the processor or graphics chip is being slowed down for heat; fan step | `cool` |
| Processor use, time waiting on disk, core speeds and the speed cap | `cpu` |
| Graphics clock | `gpu_mhz` |
| Load, number of processes, free memory, swap in use, free disk | `load1`, `procs`, `mem_avail_gb`, `swap_used_gb`, `disk_free_gb` |
| Each network link: up or down, speed, errors, drops, how often the link dropped | `net` |

| Every 10 s, in the `sys` block | Key |
| :--- | :--- |
| Model containers: running or not | `containers` |
| Graphics temperature and power, number of GPU slices | `gpu` |
| Alive or not: backend, AnyDesk, desktop, Docker, fan service, both guards; backend memory and open files | `alive` |
| RapidAlert's own report and how long it took to answer: cameras sending video, cameras not sending, queue, workers, model containers healthy, checks done, age of the newest and oldest check, overdue cameras, whether checks have stalled. `ok: 0` means it did not answer | `app` |
| Router seen, internet reachable | `net` |
| State of the cool-down guard and the boot guard | `cool_guard`, `boot_guard` |
| AnyDesk keeper: AnyDesk's state, restarts it has done, and the file handles open in AnyDesk's own service (about 200 when healthy; it stops working at 16,384) | `remote_keeper` |
| AnyDesk state (every 60 s): `online` when an AnyDesk process holds a connection to a server outside the machine, else `offline` or `not running` | `anydesk` |

AnyDesk's state is read from the machine's connection table (`ss`), by the black box, the status mails and the boot guard alike. It is never asked with `anydesk --get-status`: every call of that command leaves four file handles open in AnyDesk's own service, which stops working at 16,384 of them. With three monitors asking four times a minute that took about 17 hours, and AnyDesk became unreachable on 27 and 28 November 2026 while the command still answered "online". Do not call it from anything that repeats.

Kernel messages are copied as they arrive to `data/blackbox/kernel_YYYYMMDD.log` and forced to disk line by line, because the system log loses its last minutes in a sudden stop. Both kinds of file are kept 21 days (about 45 MB a day).

```bash
python3 scripts/blackbox_show.py --last 10     # last 10 minutes of the newest ended run, then its kernel messages
python3 scripts/blackbox_show.py --now --slow  # every reading right now
python3 scripts/blackbox_show.py --kernel 30   # kernel messages of the last 30 minutes
```

Each printed reading ends with whatever was out of the ordinary at that moment (alarm, supply dip, slowed for heat, link down, RapidAlert not answering, container not running, no internet).

**Machine status mails** go only to `diagnostic_email_recipients` in `config/system.json`, not to the report or fault lists:

| Mail | When |
| :--- | :--- |
| Boot report | once per start of the machine: when it started, how the previous run ended, how long it was off, heat and power before the stop, and whether slices, desktop, AnyDesk, internet, containers, cameras and the guards are up |
| AnyDesk not reachable / reachable again | 5 minutes not online, and on recovery |
| Running hot | hottest sensor at 95 °C for a minute |
| Supply voltage low | input more than 10% under its usual value for 10 s |
| Stopped checking the cameras / checking again | cameras send video but none has been checked for three check intervals, and on recovery |
| Stopped to cool down / restarted / still hot | from the cool-down guard |

Logs: `/var/log/rapidalert-boot-guard.log`, `/var/log/rapidalert-thermal-guard.log`, `/var/log/nvidia-thor-mig.log`.

### Model servers (vLLM)
Two containers serve the vision model, one per GPU slice (see [GPU Slices](#-gpu-slices-mig)):

| | Container 0 | Container 1 |
| :--- | :--- | :--- |
| Name | `rapidalert_vllm_0` | `rapidalert_vllm_1` |
| Port | 8000 | 8001 |
| GPU slice | 0: 12 SMs, shared with the backend and the desktop | 1: 6 SMs |

* **Image and model:** `ghcr.io/nvidia-ai-iot/vllm:latest-jetson-thor` running `vllm serve` with `cyankiwi/Qwen3.5-9B-AWQ-4bit` (`model` of each entry in `vllm_endpoints`; `vllm_model` is the fallback and the name report text requests use, so keep them the same). The model files are read from `~/huggingface` on the Thor with `HF_HUB_OFFLINE=1`, so starting needs no internet.
* **Launch command:** defined only in `scripts/start_vllm.sh <index>`. It removes any container of that name and starts a fresh one. Its settings come from `config/system.json`: `vllm_max_model_len` (6144), `vllm_max_seqs` (4), and per endpoint `gpu_utilization` (0.2) and `kv_cache_gb` (12). The GPU slice follows the index (container 0 on slice 0, container 1 on slice 1); `mig_uuid` is not part of the launch command (`run.sh` uses the first one to pin the backend). Fixed in the script: at most 5 images per request, eager mode, and no Docker restart policy.
* **Who starts them:** `run.sh` when the service starts (missing or exited containers only), the watchdog when one crashes or exits while the backend runs, and the watchdog's planned restart after 6 days up. Apart from that planned restart, nothing restarts a container that is running, even one that does not answer.
* **Is it working:** `docker ps`; `curl -s -o /dev/null -w '%{http_code}\n' localhost:8000/health` (and `8001`) prints `200` when the model answers; `shards_ok` in `curl -s localhost:7000/api/blackbox/app-state` is the number answering. The backend keeps working on one container: checks take turns on fewer slots.
* **Up but never answering:** seen with container 1, whose log stops after start-up while it uses a full CPU core. It is not repaired when it happens; only the planned 6-day restart will restart it by itself. Restart it by hand (`docker restart rapidalert_vllm_1`, or recreate it as below) when someone can watch the machine: on 8 Dec 2026 the Thor stopped within a minute of such a restart.

#### Recreating a model container
Needed after changing a launch setting (context length, image limit, KV cache). Do one at a time so the other keeps serving:
```bash
./scripts/start_vllm.sh 1     # wait until  curl -s -o /dev/null -w '%{http_code}' localhost:8001/health  prints 200, about 4 minutes
./scripts/start_vllm.sh 0
```

### Measured on site (2026-11-21, 24 cameras, 6-hour window)
| Measure | Median | 95th percentile |
| :--- | :---: | :---: |
| Model time, routine check (4 frames, about 3,000 prompt tokens) | 10.7 s | 15.2 s |
| Model time, trigger (5 frames, about 3,550 prompt tokens) | 13.5 s | 17.5 s |
| Trigger to result (includes the deliberate 5 s wait for the "after" frames) | 18.9 s | 30.7 s |

### How many cameras (2026-12-30)
Measured with test cameras (real video, RapidAlert's own decoding and scene check) added step by step beside 44 live ones, about 80 seconds a step:

| Cameras | Pictures a second per test camera | Test cameras keeping at least 85% of their rate |
| :--- | :--- | :--- |
| 54 | 4.67 | all |
| 64 | 4.69 | all |
| 74 | 4.61 (1% less) | all |
| 76 | 4.30 (8% less) | all; one no longer got the hardware decoder and used the processor |
| 79 | 3.50 (25% less) | 7 of 35 |
| 84 | 4.08 (13% less, a separate run) | 25 of 40 |

So it starts at about 75 cameras. Most likely the hardware decoder of the first slice is full, but its load was not measured, and the scene check on the same slice slowed down as well (52 ms at 74 cameras, 169 ms at 76). Power, heat, processor and memory had room left; 53 GB of memory was free at 74 cameras.

Ten more cameras cost about 4 GB of memory, 3 points of processor and 1 W. **The model is full much earlier:** with both model servers, 45 cameras used 90 to 94% of it in busy daytime hours and about 55% at night. More cameras are then checked later, not lost; movement goes first, so quiet cameras wait longest. In a simulation of the queue that agrees with the site's data at 45 cameras, about 35 cameras stay close to the 5-minute check by day and about 55 at night.

Only one model server ran during the camera test, so its power readings are low: with both servers and 45 cameras the Thor averaged 104 W.

Do not start or restart the backend while another large program runs on the Thor. On 30 December memory went from 50 GB free to none within minutes that way, and the machine restarted.

### Tests
```bash
python3 -m pytest tests/
```
