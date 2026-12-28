# API reference

Part 1 is RapidAlert's own API, part 2 every call RapidAlert makes to other systems. Checked against the code on 28 December 2026; what was actually called, and with what result, is in [status.md](status.md).

Examples use made-up values. `$RA` stands for the dashboard's address, for example `http://<address of the Thor>:7000`.

---

## Part 1: RapidAlert's own API

### Logging in

```bash
curl -s -X POST $RA/api/auth/login -H 'Content-Type: application/json' \
     -d '{"username": "admin", "password": "<password>"}'
# {"status": "ok", "token": "<token>", "username": "admin"}
```

Routes marked ✔ need `Authorization: Bearer <token>`. A token lasts 24 hours. Five failed logins within a minute lock that client out for a minute.

Answers are JSON unless stated. Faults come as `{"detail": "..."}` with: `401` login missing or expired, `404` no such item, `409` a scan is already running or the camera is already there, `413` file too large, `422` the request does not have the right form, `503` not ready.

> [!WARNING]
> The routes without ✔ answer anyone who can reach the dashboard. Three of them hold logins: `GET /api/cameras` and `GET /api/config` the camera login (inside the stream addresses), `GET /api/config` and `GET /api/network/status` the hotspot password. `GET /api/reports` and `GET /api/config` hold mail addresses. Keep the dashboard on a trusted network.

### Login and account

| Method | Path | Body or query | Answer | ✔ |
| :--- | :--- | :--- | :--- | :---: |
| `GET` | `/api/auth/status` | | `configured`, `authenticated`, `username` | |
| `POST` | `/api/auth/login` | `username`, `password` | `status`, `token`, `username` | |
| `POST` | `/api/auth/setup` | `username`, `password`; only while no admin exists | as login | |
| `POST` | `/api/auth/logout` | | `status` | |
| `POST` | `/api/auth/change-password` | `old_password`, `new_password` | `status`, `message` | ✔ |

### System

| Method | Path | Body or query | Answer | ✔ |
| :--- | :--- | :--- | :--- | :---: |
| `GET` | `/api/health/ready` | | `ready`, `reasons`, `cameras`, `cameras_live`, `shards`, `shards_ok`, `last_check_age_s`; `503` while not ready | |
| `GET` | `/api/version` | | `version`, `config_version`, `schema_version`, `profile` | |
| `GET` | `/api/metrics` | | load, latencies, queue, processor, memory, temperatures | |
| `GET` | `/api/blackbox/app-state` | | cameras sending, model servers, queue, overdue checks | |
| `GET` | `/api/errors` | `limit` (1–500), `component`, `camera`, `severity` | `count`, `errors` | |
| `GET` | `/api/errors/summary` | | counts by component, severity and effect | |
| `GET` | `/api/errors/journal` | `limit` (1–1000) | complete records with stack trace | ✔ |
| `DELETE` | `/api/errors` | | clears the error list | ✔ |
| `GET` | `/api/storage/stats`, `/api/archive/stats` | | rows, pictures and time span kept (the second can take a few seconds) | |

### Cameras and live view

| Method | Path | Body or query | Answer | ✔ |
| :--- | :--- | :--- | :--- | :---: |
| `GET` | `/api/cameras` | | list of cameras with all settings | |
| `POST` | `/api/cameras` | one camera, see below; `new` (false) | `status`, `cameras`; `409` with `duplicate` | ✔ |
| `POST` | `/api/cameras/batch` | a list of cameras | as above | ✔ |
| `DELETE` | `/api/cameras/{name}` | | `status` | ✔ |
| `POST` | `/api/cameras/validate-context` | `name`, `normal_context`, `severe_incidents`, `low_incidents`, `night_context_enabled`, `night_context` | what the model finds contradictory; uses the model | ✔ |
| `GET` | `/api/cameras/{name}/frame` | `width` (640), `quality` (80) | newest picture, JPEG | |
| `GET` | `/api/cameras/{name}/stream` | `width` (640), `quality` (70) | endless MJPEG | |
| `GET` | `/api/cameras/{name}/stream-urls` | | `whep_url`, `webrtc_player`, `hls_m3u8`, `hls_player`, `mjpeg_url` | |
| `GET` | `/api/cameras/active-streams` | | who is being watched now | |
| `GET` | `/api/cameras/{name}/history` | `limit` (50), `offset` | checks of this camera, newest first | |
| `GET` | `/api/cameras/{name}/stats` | `hours` (24) | `total`, `high`, `medium`, `danger`, `avg_latency` | |
| `POST` | `/api/cameras/{name}/clip` | `export` (false) | cuts a clip of the last seconds | ✔ |
| `GET` | `/api/drifts` | | scene-change score per camera | |

A camera: `name` (required), `url`, `enabled`, `normal_context`, `night_context_enabled`, `night_context`, `severe_incidents`, `low_incidents`, `priority`, `major_threshold`, `minor_threshold`, `heartbeat_sec`. Saving a camera replaces all of its settings, so send every field, not only the changed one.

No camera can be there twice. An address that is already a camera (also its second stream) and a name too close to another one are answered with `409` and `duplicate`: `reason` (`stream` or `name`), `camera` (the one in the way), `detail`. Nothing is saved then, for `batch` nothing of the list. With `new=true` a name in use is refused too; without it, it means "change that camera".

### Checks, alerts and clips

| Method | Path | Body or query | Answer | ✔ |
| :--- | :--- | :--- | :--- | :---: |
| `GET` | `/api/status` | | newest result of every camera | |
| `GET` | `/api/history` | `cam`, `severity`, `safety`, `search`, `incident_id`, `trigger_mode`, `since`, `until`, `limit`, `offset` | checks, newest first | |
| `GET` | `/api/alerts` | `n` (50) | newest alerts | |
| `GET` | `/api/alerts/{alert_id}` | | one alert | |
| `DELETE` | `/api/alerts` | | clears the alert list | ✔ |
| `POST` | `/api/alerts/test` | query `cam`, `severity`, `followup` | raises a test alert in the dashboard; it sends no ticket | ✔ |
| `GET` | `/api/incidents/{id}/frames` | | stored pictures as base64: `count`, `frames` | |
| `GET` | `/api/incidents/{id}/frame/{idx}` | `idx` from 0 | one stored picture, JPEG | |
| `GET` | `/api/clips` | `limit` (200) | stored clips; the files are under `/clips/` | |
| `POST` | `/api/clips/{name}/export` | | copies the clip to the export destination | ✔ |

`{id}` is an `event_id` or an `incident_id`. **Use the `event_id`.** By `incident_id` at most the four newest pictures come back, so the first picture of a motion check (it has five) is missing and `frame/0` answers `404`.

### Settings and prompts

| Method | Path | Body or query | Answer | ✔ |
| :--- | :--- | :--- | :--- | :---: |
| `GET` | `/api/config` | | `system`, `cameras` | |
| `POST` `PATCH` | `/api/config`, `/api/config/system` | only the settings to change (thresholds, follow-ups, clips, `network`) | `status`, `system` | ✔ |
| `GET` | `/api/prompts` | | `master`, `master_scene_context`, `followup`, `cameras` | |
| `POST` | `/api/prompts` | `master`, `master_scene_context`, `followup`, or `cam_name` with `cam_prompt` | `status` | ✔ |

Tickets, clips, WhatsApp, scanner limits and time sync have no route; they are set in the files under `config/`.

### Camera scanner

| Method | Path | Body or query | Answer | ✔ |
| :--- | :--- | :--- | :--- | :---: |
| `GET` | `/api/scanner/networks` | | networks that can be scanned, and the limit | ✔ |
| `POST` | `/api/scanner/scans` | `targets`, `username`, `password`, `read_cameras` (`auto`, `all`, `none`) | `202` with `job_id`; `409` while one runs | ✔ |
| `GET` | `/api/scanner/scans/{job_id}` | | state, progress and devices, never a login | ✔ |
| `POST` | `/api/scanner/scans/{job_id}/cancel` | | the job | ✔ |
| `GET` | `/api/scanner/scans/{job_id}/preview` | `ip`, `channel` | live MJPEG of a channel before it is added; 4 at once, 2 minutes each | ✔ |
| `POST` | `/api/scanner/scans/{job_id}/add` | `items`: list of `ip`, `channel`, `name` | `results`, one per item | ✔ |

### Locations

| Method | Path | Body or query | Answer | ✔ |
| :--- | :--- | :--- | :--- | :---: |
| `GET` | `/api/locations` | | locations, and which camera has which | ✔ |
| `GET` | `/api/locations/template` | | empty model file (`.xlsx`) | ✔ |
| `POST` | `/api/locations/import` | the `.xlsx` or `.csv` file as the body, at most 5 MB; `apply` (false) | what would change or, with `apply=true`, what was changed | ✔ |
| `POST` | `/api/locations/cameras` | `{"cameras": {"<camera>": "<location ID>"}}`, `null` to clear | `status` | ✔ |
| `DELETE` | `/api/locations` | `location_id` | `status` | ✔ |

### Reports

| Method | Path | Body or query | Answer | ✔ |
| :--- | :--- | :--- | :--- | :---: |
| `GET` | `/api/reports` | `limit` (50) | reports with mail status | |
| `GET` | `/api/reports/{id}/pdf` | | the PDF | |
| `GET` | `/api/reports/stats` | | schedule and storage; mail addresses only when logged in | |
| `GET` | `/api/mail/recipients` | | the mail addresses in two groups: `reports` and `reports_and_logs` (each with the mails it does not get, `without`) | ✔ |
| `PUT` | `/api/mail/recipients` | `{"reports": ["<address>"], "reports_and_logs": ["<address>"]}`, both complete lists | the same as `GET` | ✔ |
| `POST` | `/api/reports/generate` | `shift_type` (`AUTO`, `DAY`, `NIGHT`, `CUSTOM`), `send_email` (**true**), `start_ts`, `end_ts` | builds a report now and mails it unless `send_email` is false | ✔ |

### Network

| Method | Path | Body or query | Answer | ✔ |
| :--- | :--- | :--- | :--- | :---: |
| `GET` | `/api/network/status` | | wired port, Wi-Fi, hotspot, addresses of the dashboard | |
| `GET` | `/api/network/wifi/scan` | | networks in range | ✔ |
| `POST` | `/api/network/hotspot/start`, `/stop` | | new state | ✔ |
| `POST` | `/api/network/hotspot/config` | `hotspot_ssid`, `hotspot_password`, `hotspot_mode` (`auto`, `always_on`, `disabled`) | new state | ✔ |
| `POST` | `/api/network/wifi/connect`, `/disconnect`, `/forget` | `ssid`, `password` (`forget`: `ssid`) | new state | ✔ |

### Model servers and watchdog

| Method | Path | Body or query | Answer | ✔ |
| :--- | :--- | :--- | :--- | :---: |
| `GET` | `/api/health/vlm`, `/api/vlm/health` | | healthy or not, per server | |
| `GET` | `/api/vlm/stats`, `/api/vlm/containers` | | load, latency, container state | |
| `POST` | `/api/vlm/probe` | | asks the servers now | ✔ |
| `POST` | `/api/vlm/containers/restart/{name}` | | restarts a model container (minutes without that server) | ✔ |
| `GET` | `/api/watchdog/status` | | health over 24 hours; mail addresses only when logged in | |
| `POST` | `/api/watchdog/test-alert`, `/api/watchdog/send-daily-digest` | | **sends a real mail** | ✔ |
| `POST` | `/api/watchdog/audit-containers` | | checks the containers now and restarts a crashed one | ✔ |
| `POST` | `/api/watchdog/sweep-processes` | | ends stray processes | ✔ |

### Live updates: `ws://…/ws`

No login. The first message is `init` with the whole state. After that each message has a `type`: `result_concurrent` (a finished check), `scene_shift`, `alert`, `alert_linked`, `followup_status`, `cameras`, `config_updated`, `prompts`, `metrics`, `sys_metrics`, `network_status`, `active_streams_count`, `system_error`, `ping`.

---

## Part 2: calls to other systems

### Ticket system (`backend/services/service_request.py`)

Addresses, codes and switches are in `config/service_request.json`, the login in `.env`. How a ticket is decided, repeated and recorded is in the [README](../README.md#service-requests-facility-management-tickets).

**1. Log in:** `POST <login_url>`, JSON

```json
{"username": "<encrypted>", "pass": "<encrypted>", "EntCode": "<enterprise code>"}
```

The answer holds `token`. It goes with every other call as `Authorization: Bearer <token>` and lasts 24 hours. A call answered with `401` renews it once.

**2. Store a picture:** `POST <media_upload_url>`, form: `file`, `enterprise-code`, `property-id`, `media-type` (`image` or `video`). The answer holds the address of the stored file.

**3. Raise the ticket:** `POST <url>`, form with `ServeReqData` (text, JSON) and `uploadimage` (the picture file)

```json
{
  "Title": "HIGH alert at CAMERA_1",
  "Description": "<what was seen> (Camera CAMERA_1, 2026-01-31 10:15:00)",
  "EnterpriseCode": "<code>", "PropertyId": "<id>",
  "Priority": "High", "DeviceType": "camera", "Category": "Surveillance",
  "BimIdentifier": "<asset>",
  "CDATE": 1769834700000,
  "ImageUrl": ["<address from step 2>"], "videoUrl": [],
  "CurrentStatus": "NEW", "AYN": "Y", "RequestType": "", "CUSER": "RapidAlert"
}
```

`CDATE` is the time the newest picture was taken, in milliseconds. The ticket counts as raised only when the answer holds `SRId`.

What the system does with it, found by testing:

| Sent | Result |
| :--- | :--- |
| one picture as `uploadimage` | shown on the ticket |
| several files, under any field name | none, or only the one called `uploadimage`, is kept |
| an animated GIF as `uploadimage` | plays on the ticket page |
| an MP4 as `uploadimage` | stored; whether the page plays it is not confirmed |
| `ImageUrl`, `videoUrl` | stored, not shown on the page |

**4. Ask whether a ticket exists:** `GET <lookup_url>?EnterpriseCode=&PropertyId=&StartDate=&EndDate=&RequestType=All` (times in milliseconds). Only used before a ticket that got no clear answer is sent again; `Title` and `CDATE` must match.

### Recorders and cameras

| Call | Used for |
| :--- | :--- |
| RTSP, port 554 | video of every camera |
| Hikvision `GET /ISAPI/System/deviceInfo`, `/ISAPI/ContentMgmt/InputProxy/channels` and `/status`, `/ISAPI/Streaming/channels`, `/ISAPI/System/Video/inputs/channels` | scanner: names and channels |
| Hikvision `GET /ISAPI/System/time`, `/ISAPI/System/time/ntpServers/1` | time sync: the clock and its time server, hourly |
| Hikvision `PUT` on the same two paths | time sync: only when the time server entered is out of date |
| Dahua / CP Plus `/cgi-bin/magicBox.cgi`, `/cgi-bin/configManager.cgi` | scanner |
| ONVIF discovery (UDP 3702) and device service | scanner |

Logins go only to devices that ask for one (digest). After a refusal the same login is not offered again.

The recorders in turn ask the Thor for the time: NTP on UDP port 10123.

### Model servers (this machine, ports 8000 and 8001)

`POST /v1/chat/completions` with the frames as base64 pictures (OpenAI format), `GET /health` and `GET /v1/models`.

### Mail

SMTP to `smtp.gmail.com:587` with STARTTLS and an app password: reports, fault mails, status mails.

### Switched off here

| Call | Setting |
| :--- | :--- |
| WhatsApp: `POST https://graph.facebook.com/<version>/<phone number id>/media` and `/messages` | `enabled` in `config/whatsapp.json` |
| Clip export: S3 upload, HTTP `PUT`, or a folder | `export.enabled` in `config/clips.json` |
