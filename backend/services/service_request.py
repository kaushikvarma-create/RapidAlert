"""
Service requests — raise a ticket in the facility-management system for an alert.

For each alert of the configured severities (HIGH by default) this:
  1. waits for the alert's video clip (clip_service makes it in the background),
  2. uploads the alert picture and the clip through the system's media-upload endpoint
     (multipart form: file, enterprise-code, property-id, media-type = image | video). The
     endpoint stores the file and answers {"url": ..., "key": ...}; the file lands at
         <enterprise_code>/<property_id>/<media-type>/<ms>_<file name>
     With "media_bucket" set and an S3 key pair in .env the files go straight into that bucket
     instead, under the same names,
  3. POSTs one multipart form field, "ServeReqData", holding this JSON:
         {"Title", "Description", "EnterpriseCode", "PropertyId", "Priority", "DeviceType",
          "Category", "BimIdentifier", "CDATE", "ImageUrl": [...], "videoUrl": [...]}
     plus the fixed "request_fields" of the settings. CDATE is the time of the alert in ms.
     With "picture_field" set, the picture file itself goes in the same form under that
     name: the system stores it with the request, and that copy is the one its own page shows.

Every site value (endpoints, enterprise code, property, category, the BIM identifier of each
camera) is in config/service_request.json; nothing about the site is in this code.

The media-upload endpoint may be on another server than the one that takes the requests.

When "login_url" is set, the system wants a login: {"username", "pass", "EntCode"} is posted
there, the "token" of the answer is sent with every upload and request (Authorization: Bearer),
and a token that is no longer accepted (HTTP 401) is renewed once. The two login values are in
.env, already encrypted, and are sent as written there. The token goes only to the server it
came from (scripts/service_request_setup.py). Without "login_url", a fixed SERVICE_REQUEST_AUTHORIZATION from .env
is sent as the Authorization header, if there is one.

One request per incident (follow-up checks do not raise another) and at most one per camera
in cooldown_sec. A request is kept in data/service_requests_pending.json until the system has
taken it: while the system does not answer it is sent again every resend_every_sec, for
resend_hours, also after a restart of the backend. Nothing here can delay or break an alert: notify() only schedules a
background task, and every failure ends as a log line and a record in
data/service_requests.jsonl, which keeps what was sent and what came back.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.core import env as env_file
from backend.core.error_tracker import error_tracker
from backend.core.config import CONFIG_DIR, DATA_DIR

SERVICE_REQUEST_CONFIG_PATH = CONFIG_DIR / "service_request.json"
SERVICE_REQUEST_LOG_PATH = DATA_DIR / "service_requests.jsonl"

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "url": "",                         # the PostServiceRequest endpoint
    "media_upload_url": "",            # the media-upload endpoint
    "media_bucket": "",                # S3 bucket to upload to directly; used when .env has a key pair
    "media_bucket_region": "us-east-1",
    "login_url": "",                   # the login endpoint; empty = the system needs no login
    "login_enterprise_code": "",       # EntCode of the login, where it is not enterprise_code
    "enterprise_code": "",
    "property_id": "",
    "device_type": "camera",
    "severities": ["HIGH"],
    "priority_map": {"HIGH": "High", "MEDIUM": "Medium", "LOW": "Low"},
    "category": "",                    # default Category
    "camera_categories": {},           # camera name -> Category, where it differs
    "bim_identifier": "",              # default BimIdentifier
    "camera_bim_identifiers": {},      # camera name -> BimIdentifier
    "picture_field": "",               # form field for the picture file in the request itself; empty = links only
    "request_fields": {},              # further fixed fields the system wants in every request
    "title": "{severity} alert at {camera}",
    "cooldown_sec": 600,
    "resend_every_sec": 300,           # a request that was not taken is sent again this often ...
    "resend_hours": 24,                # ... for this long after the alert
    "clip_wait_sec": 45,               # how long to wait for the video clip before sending without it
}

RETRY_DELAYS = (5, 20, 60)
HTTP_TIMEOUT_SEC = 30
UPLOAD_TIMEOUT_SEC = (10, 120)         # to connect, to answer: a server that is away must not hold up the request
REFUSED_FOR_GOOD = (400, 413, 422)     # the request itself is not accepted; sending it again cannot help


class LoginError(RuntimeError):
    """The login did not give a token. The text never holds the login values or the token."""

    def __init__(self, text: str, retry: bool = False):
        super().__init__(text)
        self.retry = retry


def _slug(text: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(text or "")).strip("_") or "camera"


class ServiceRequestNotifier:
    def __init__(self, config_path: Path = SERVICE_REQUEST_CONFIG_PATH,
                 log_path: Path = SERVICE_REQUEST_LOG_PATH, env_get=env_file.get):
        self.config_path = Path(config_path)
        self.log_path = Path(log_path)
        self.pending_path = self.log_path.with_name("service_requests_pending.json")
        self._sending: set = set()                             # ids of alerts being sent right now
        self._env = env_get
        self._last_sent: Dict[str, float] = {}
        self._sent_incidents: Dict[str, float] = {}
        self._tasks: set = set()
        self._token = ""
        self._token_for: Optional[Tuple[str, ...]] = None      # the login the token belongs to
        self._login_lock = threading.Lock()                    # requests run in worker threads

    # ── Settings ─────────────────────────────────────────────────────

    def load_config(self) -> Dict[str, Any]:
        cfg = json.loads(json.dumps(DEFAULTS))
        try:
            if self.config_path.exists():
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cfg.update(data)
        except Exception as e:
            print(f"[ServiceRequest] ⚠️ Could not read {self.config_path.name}: {e}")
            cfg["enabled"] = False
        cfg["severities"] = [str(s).upper() for s in cfg.get("severities") or []]
        return cfg

    @staticmethod
    def config_problem(cfg: Dict[str, Any]) -> Optional[str]:
        if not cfg.get("enabled"):
            return "disabled"
        for key in ("url", "enterprise_code", "property_id"):
            if not str(cfg.get(key) or "").strip():
                return f"{key} is empty in config/service_request.json"
        return None

    def bucket_keys(self, cfg: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """The S3 key pair, when files are to go straight into the bucket; else None."""
        pair = (self._env("S3_ACCESS_KEY_ID"), self._env("S3_SECRET_ACCESS_KEY"))
        return pair if cfg.get("media_bucket") and all(pair) else None

    def upload_problem(self, cfg: Dict[str, Any]) -> Optional[str]:
        if self.bucket_keys(cfg):
            return None
        return None if str(cfg.get("media_upload_url") or "").strip() else "media_upload_url is empty in config/service_request.json"

    # ── Deciding what is sent ────────────────────────────────────────

    def should_send(self, alert: dict, cfg: Dict[str, Any], now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        if str(alert.get("severity") or "").upper() not in cfg["severities"]:
            return False
        if str(alert.get("activity") or "") == "MANUAL_TEST":
            return False
        incident = alert.get("incident_id")
        if incident and incident in self._sent_incidents:
            return False
        cooldown = float(cfg.get("cooldown_sec") or 0)
        cam = str(alert.get("cam") or "")
        return not (cooldown > 0 and now - self._last_sent.get(cam, 0.0) < cooldown)

    def notify(self, alert: dict, clip_task: Optional[asyncio.Task] = None) -> bool:
        """Called for every alert. Returns True when a request was scheduled. Never raises, never waits."""
        try:
            cfg = self.load_config()
            if self.config_problem(cfg) is not None:
                return False
            now = time.time()
            if not self.should_send(alert, cfg, now):
                return False
            self._last_sent[str(alert.get("cam") or "")] = now
            if alert.get("incident_id"):
                self._sent_incidents[alert["incident_id"]] = now
            for key in [k for k, t in self._sent_incidents.items() if now - t > 24 * 3600]:
                del self._sent_incidents[key]
            task = asyncio.get_running_loop().create_task(self._run(alert, cfg, clip_task))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return True
        except Exception as e:
            print(f"[ServiceRequest] ⚠️ notify failed: {type(e).__name__}: {e}")
            return False

    async def _run(self, alert: dict, cfg: Dict[str, Any], clip_task: Optional[asyncio.Task]) -> None:
        clip_path = None
        if clip_task is not None:
            try:
                info = await asyncio.wait_for(asyncio.shield(clip_task), timeout=float(cfg.get("clip_wait_sec") or 45))
                clip_path = (info or {}).get("path")
            except Exception as e:
                print(f"[ServiceRequest] ⚠️ No clip for {alert.get('cam')} ({type(e).__name__}); sending without video")
        key = str(alert.get("id"))
        self._sending.add(key)
        self._keep(alert, clip_path, cfg)
        try:
            result = await asyncio.to_thread(self.submit, alert, cfg, clip_path)
            final = result.get("sent") or result.get("status") in REFUSED_FOR_GOOD
            if final:
                self._forget(key)
            if not result.get("sent"):
                self._log_failure(alert, f"HTTP {result.get('status')}: {str(result.get('response'))[:300]}",
                                  "" if final else f" It is kept and sent again for {float(cfg['resend_hours']):g} hours.")
        except Exception as e:
            print(f"[ServiceRequest] ❌ Request for {alert.get('cam')} failed: {type(e).__name__}: {e}")
            self._log_failure(alert, f"{type(e).__name__}: {e}")
        finally:
            self._sending.discard(key)

    # ── Requests the system has not taken yet: on disk, sent again ───

    def _pending(self) -> List[Dict[str, Any]]:
        try:
            data = json.loads(self.pending_path.read_text(encoding="utf-8"))
            return [x for x in data if isinstance(x, dict) and isinstance(x.get("alert"), dict)]
        except FileNotFoundError:
            return []
        except Exception as e:
            print(f"[ServiceRequest] ⚠️ Could not read {self.pending_path.name}: {type(e).__name__}: {e}")
            return []

    def _write_pending(self, items: List[Dict[str, Any]]) -> None:
        try:
            self.pending_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.pending_path.with_name(self.pending_path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())                           # the machine may lose power at any time
            os.replace(tmp, self.pending_path)
        except Exception as e:
            print(f"[ServiceRequest] ⚠️ Could not write {self.pending_path.name}: {type(e).__name__}: {e}")

    def _keep(self, alert: dict, clip_path: Optional[str], cfg: Dict[str, Any]) -> None:
        fields = ("id", "event_id", "incident_id", "cam", "severity", "ts", "timestamp", "observation", "thumbnail_b64")
        kept = {k: alert[k] for k in fields if isinstance(alert.get(k), (str, int, float))}
        until = float(alert.get("ts") or time.time()) + float(cfg["resend_hours"]) * 3600
        self._write_pending(self._pending() + [{"alert": kept, "clip_path": str(clip_path) if clip_path else None, "until": until}])

    def _forget(self, key: str) -> None:
        self._write_pending([x for x in self._pending() if str(x["alert"].get("id")) != key])

    async def resend_pending(self) -> int:
        """One pass over the kept requests, oldest first. Stops at the first one the system does not take."""
        cfg = self.load_config()
        if self.config_problem(cfg) is not None:
            return 0
        sent = 0
        for item in self._pending():
            alert, key = item["alert"], str(item["alert"].get("id"))
            if key in self._sending:
                continue
            if time.time() > float(item.get("until") or 0):
                self._forget(key)
                self._log_failure(alert, f"the system did not take it in {float(cfg['resend_hours']):g} hours; given up")
                continue
            result = await asyncio.to_thread(self.submit, alert, dict(cfg, retry_now=False), item.get("clip_path"),
                                             record_failure=False)
            if result.get("sent") or result.get("status") in REFUSED_FOR_GOOD:
                self._forget(key)
                sent += bool(result.get("sent"))
                if not result.get("sent"):
                    self._log_failure(alert, f"HTTP {result.get('status')}: {str(result.get('response'))[:300]}")
            else:
                break
        return sent

    async def resend_loop(self) -> None:
        while True:
            await asyncio.sleep(max(30.0, float(self.load_config().get("resend_every_sec") or 300)))
            try:
                await self.resend_pending()
            except Exception as e:
                print(f"[ServiceRequest] ⚠️ Sending kept requests again failed: {type(e).__name__}: {e}")

    @staticmethod
    def _log_failure(alert: dict, why: str, then: str = "") -> None:
        """A ticket that was not raised goes to the error log, so it is seen without reading this service's own file."""
        try:
            error_tracker.capture_error(
                f"Service request for the {alert.get('severity')} alert {alert.get('event_id') or alert.get('id')} was not raised: {why}{then}",
                component="ServiceRequest", function="submit", camera=alert.get("cam"),
                effect="The facility-management system has no ticket for this alert. Mail and dashboard are not affected.",
                error_type="ServiceRequestFailed")
        except Exception:
            pass

    # ── Building ─────────────────────────────────────────────────────

    def media_plan(self, alert: dict, cfg: Dict[str, Any], clip_path: Optional[str]) -> List[Dict[str, Any]]:
        """What would be uploaded: one entry per file (media-type, file name, where the bytes come from)."""
        cam = _slug(alert.get("cam"))
        plan: List[Dict[str, Any]] = []
        if alert.get("thumbnail_b64"):
            plan.append({"kind": "image", "filename": f"{cam}.jpeg", "content_type": "image/jpeg", "b64": alert["thumbnail_b64"]})
        if clip_path and Path(clip_path).exists():
            plan.append({"kind": "video", "filename": f"{cam}.mp4", "content_type": "video/mp4", "path": str(clip_path)})
        return plan

    def build_payload(self, alert: dict, cfg: Dict[str, Any], image_urls: List[str], video_urls: List[str]) -> Dict[str, Any]:
        cam = str(alert.get("cam") or "")
        severity = str(alert.get("severity") or "").upper()
        when = str(alert.get("timestamp") or time.strftime("%Y-%m-%d %H:%M:%S"))
        observation = re.sub(r"\s+", " ", str(alert.get("observation") or "")).strip() or "No description"
        title = str(cfg["title"]).format(severity=severity, camera=cam, time=when[-8:])
        return {
            **(cfg.get("request_fields") or {}),
            "Title": title[:150],
            "Description": f"{observation} (Camera {cam}, {when})",
            "EnterpriseCode": cfg["enterprise_code"],
            "PropertyId": cfg["property_id"],
            "Priority": (cfg.get("priority_map") or {}).get(severity, severity.title()),
            "DeviceType": cfg["device_type"],
            "Category": (cfg.get("camera_categories") or {}).get(cam) or cfg.get("category") or "",
            "BimIdentifier": (cfg.get("camera_bim_identifiers") or {}).get(cam) or cfg.get("bim_identifier") or "",
            "CDATE": int(float(alert.get("ts") or time.time()) * 1000),
            "ImageUrl": image_urls,
            "videoUrl": video_urls,
        }

    # ── Sending (blocking: run in a worker thread) ───────────────────

    def submit(self, alert: dict, cfg: Dict[str, Any], clip_path: Optional[str] = None, dry_run: bool = False,
               record_failure: bool = True) -> Dict[str, Any]:
        """
        Uploads the media and posts the request. With dry_run nothing leaves the machine: the
        result shows the files and the payload that would be used (media URLs are placeholders,
        since the real ones come back from the upload).
        """
        plan = self.media_plan(alert, cfg, clip_path)
        problem = self.upload_problem(cfg)
        uploaded: Dict[str, List[str]] = {"image": [], "video": []}
        media: List[Dict[str, Any]] = []
        notes: List[str] = []
        for item in plan:
            entry = {"kind": item["kind"], "filename": item["filename"]}
            if dry_run:
                entry["url"] = f"<url returned by the upload of {item['filename']}>"
                uploaded[item["kind"]].append(entry["url"])
            elif problem:
                pass
            else:
                try:
                    # After one failed upload the next file gets one try only, so the request goes out soon.
                    reply = self._upload(dict(cfg, retry_now=False) if notes else cfg, item)
                    entry.update(url=reply["url"], key=reply.get("key"))
                    uploaded[item["kind"]].append(reply["url"])
                except Exception as e:
                    notes.append(f"{item['kind']} upload failed: {type(e).__name__}: {str(e)[:200]}")
                    print(f"[ServiceRequest] ⚠️ {item['kind']} upload for {alert.get('cam')} failed: {type(e).__name__}: {str(e)[:200]}")
            media.append(entry)
        if plan and problem:
            notes.append(f"media not uploaded: {problem}")
            if not dry_run:
                print(f"[ServiceRequest] ⚠️ Media for {alert.get('cam')} not uploaded: {problem}")

        payload = self.build_payload(alert, cfg, uploaded["image"], uploaded["video"])
        result: Dict[str, Any] = {"payload": payload, "media": media, "notes": notes}
        field = str(cfg.get("picture_field") or "")
        image = next((item for item in plan if item["kind"] == "image"), None) if field else None
        if image:
            result["attached"] = f"{image['filename']} as {field}"
        if dry_run:
            result["sent"] = False
            return result

        picture = (field, image["filename"], self._content(image), image["content_type"]) if image else None
        ok, status, body = self._post(cfg, payload, picture)
        result.update(sent=ok, status=status, response=body)
        mark = "✅" if ok else "❌"
        print(f"[ServiceRequest] {mark} {payload['Priority']} request for {alert.get('cam')}: HTTP {status} "
              f"| {len(uploaded['image'])} image, {len(uploaded['video'])} video{', picture attached' if picture else ''} | {str(body)[:160]}")
        if ok or record_failure:
            self._record(alert, result)
        return result

    @staticmethod
    def _delays(cfg: Dict[str, Any]) -> Tuple[int, ...]:
        return (0,) + (tuple(RETRY_DELAYS) if cfg.get("retry_now", True) else ())

    def login(self, cfg: Dict[str, Any], rejected: str = "") -> str:
        """
        The login token: the one already held, or a new one when there is none, the login
        settings changed, or the held one is the token that was just rejected.
        """
        import requests
        user = self._env("SERVICE_REQUEST_LOGIN_USERNAME")
        password = self._env("SERVICE_REQUEST_LOGIN_PASSWORD")
        if not (user and password):
            raise LoginError("SERVICE_REQUEST_LOGIN_USERNAME and SERVICE_REQUEST_LOGIN_PASSWORD are not set in .env")
        enterprise = cfg.get("login_enterprise_code") or cfg["enterprise_code"]
        wanted = (cfg["login_url"], user, password, enterprise)
        with self._login_lock:
            if self._token and self._token_for == wanted and self._token != rejected:
                return self._token
            self._token = ""
            resp = requests.post(cfg["login_url"], json={"username": user, "pass": password, "EntCode": enterprise},
                                 timeout=HTTP_TIMEOUT_SEC)
            try:
                reply = resp.json()
            except ValueError:
                reply = None
            reply = reply if isinstance(reply, dict) else {}
            token = reply.get("token")
            if resp.status_code >= 300 or not isinstance(token, str) or not token:
                raise LoginError(f"login: HTTP {resp.status_code}, {str(reply.get('message') or 'no message')[:150]}"
                                 f" (no token; fields in the answer: {', '.join(sorted(reply)) or 'none'})",
                                 retry=resp.status_code in (429, 502, 503, 504))
            self._token, self._token_for = token, wanted
            return token

    def _send(self, cfg: Dict[str, Any], url: str, **kwargs):
        """requests.post with the credentials the system wants; a rejected login token is renewed once."""
        import requests
        server = lambda address: urllib.parse.urlsplit(address).netloc
        if cfg.get("login_url") and server(url) != server(cfg["login_url"]):
            return requests.post(url, headers={}, **kwargs)             # another server: not its token
        if not cfg.get("login_url"):
            auth = self._env("SERVICE_REQUEST_AUTHORIZATION")
            return requests.post(url, headers={"Authorization": auth} if auth else {}, **kwargs)
        token = self.login(cfg)
        resp = requests.post(url, headers={"Authorization": f"Bearer {token}"}, **kwargs)
        if resp.status_code == 401:
            token = self.login(cfg, rejected=token)
            resp = requests.post(url, headers={"Authorization": f"Bearer {token}"}, **kwargs)
        return resp

    @staticmethod
    def _content(item: Dict[str, Any]) -> bytes:
        if item.get("path"):
            return Path(item["path"]).read_bytes()
        return base64.b64decode(str(item["b64"]).split(",", 1)[-1])

    def _upload(self, cfg: Dict[str, Any], item: Dict[str, Any]) -> Dict[str, Any]:
        """
        One file to the media-upload endpoint. Returns its answer, {"url": ..., "key": ...}.
        Network errors and a busy server are retried. HTTP 500 is the endpoint's own "could not
        store it", which a second try does not change: it raises at once, like anything else
        without a "url", so that the request is not held up.
        """
        import requests
        content = self._content(item)
        keys = self.bucket_keys(cfg)
        if keys:
            return self._upload_to_bucket(cfg, item, content, keys)
        fields = {"enterprise-code": cfg["enterprise_code"], "property-id": cfg["property_id"], "media-type": item["kind"]}
        error = "not attempted"
        for delay in self._delays(cfg):
            if delay:
                time.sleep(delay)
            try:
                resp = self._send(cfg, cfg["media_upload_url"], data=fields, timeout=UPLOAD_TIMEOUT_SEC,
                                  files={"file": (item["filename"], content, item["content_type"])})
            except requests.RequestException as e:
                error = f"network error ({type(e).__name__})"
                continue
            except LoginError as e:
                if not e.retry:
                    raise
                error = str(e)
                continue
            if resp.status_code in (429, 502, 503, 504):
                error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                continue
            try:
                reply = resp.json()
            except ValueError:
                reply = None
            if resp.status_code < 300 and isinstance(reply, dict) and reply.get("url"):
                return reply
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        raise RuntimeError(error)

    @staticmethod
    def _upload_to_bucket(cfg: Dict[str, Any], item: Dict[str, Any], content: bytes, keys: Tuple[str, str]) -> Dict[str, Any]:
        """One file straight into the bucket, named and linked the way the media-upload endpoint does it."""
        import boto3
        from botocore.config import Config
        bucket, region = cfg["media_bucket"], cfg["media_bucket_region"]
        key = f"{cfg['enterprise_code']}/{cfg['property_id']}/{item['kind']}/{int(time.time() * 1000)}_{item['filename']}"
        client = boto3.client("s3", region_name=region, aws_access_key_id=keys[0], aws_secret_access_key=keys[1],
                              config=Config(connect_timeout=15, read_timeout=60,
                                            retries={"max_attempts": 4 if cfg.get("retry_now", True) else 1, "mode": "standard"}))
        client.put_object(Bucket=bucket, Key=key, Body=content, ContentType=item["content_type"])
        return {"url": f"https://{bucket}.s3.{region}.amazonaws.com/{urllib.parse.quote(key, safe='')}", "key": key}

    def _post(self, cfg: Dict[str, Any], payload: Dict[str, Any],
              picture: Optional[Tuple[str, str, bytes, str]] = None) -> Tuple[bool, int, str]:
        """
        multipart/form-data with the field ServeReqData and, when given, the picture file as
        (field, file name, bytes, content type). Network errors and 5xx are retried.
        """
        import requests
        body = json.dumps(payload, ensure_ascii=False)
        files: Dict[str, Any] = {"ServeReqData": (None, body)}
        if picture:
            files[picture[0]] = picture[1:]
        status, text = 0, "not attempted"
        for delay in self._delays(cfg):
            if delay:
                time.sleep(delay)
            try:
                resp = self._send(cfg, cfg["url"], files=files, timeout=HTTP_TIMEOUT_SEC)
                status, text = resp.status_code, resp.text[:1000]
            except requests.RequestException as e:
                status, text = 0, f"network error ({type(e).__name__})"
                continue
            except LoginError as e:
                status, text = 0, str(e)
                if e.retry:
                    continue
                break
            if status < 500 and status != 429:
                break
        return 200 <= status < 300, status, text

    def _record(self, alert: dict, result: Dict[str, Any]) -> None:
        try:
            entry = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "event_id": alert.get("id"), "cam": alert.get("cam"), **result}
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            print(f"[ServiceRequest] ⚠️ Could not write {self.log_path.name}: {e}")


service_request = ServiceRequestNotifier()
