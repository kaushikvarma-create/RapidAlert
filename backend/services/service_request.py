"""
Service requests — raise a ticket in the facility-management system for an alert.

WHAT IS SENT, for an alert of the configured severities (HIGH by default):
  1. Pictures. With "pictures" above 1, that many of the frames the model was shown, spread
     evenly from the first to the last (for a motion trigger: before, at and after it);
     otherwise one: the alert snapshot (the trigger moment) or, with "single_picture" set to
     "latest", the last of those frames, where what happened can be seen. Each goes to the system's media-upload endpoint as a
     multipart form (file, enterprise-code, property-id, media-type = image | video), which
     stores it and answers {"url": ..., "key": ...}. With "media_bucket" set and an S3 key
     pair in .env the files go straight into that bucket instead, under the same names.
     The video clip goes the same way unless "send_video" is off.
  2. The request: one multipart form field, "ServeReqData", holding the JSON
         {"Title", "Description", "EnterpriseCode", "PropertyId", "Priority", "DeviceType",
          "Category", "BimIdentifier", "CDATE", "ImageUrl": [...], "videoUrl": [...]}
     plus the fixed "request_fields" of the settings. CDATE (in ms) and the time in the text are
     when the newest frame of the look was taken, not when the model had finished with it.
     With "picture_field" set, a picture file goes in the same form under that name: the
     system stores it on the ticket, and that copy is the one its own page shows. With several
     pictures it is one sheet of them side by side, kept under "max_request_bytes".

LOGIN. When "login_url" is set, {"username", "pass", "EntCode"} is posted there and the "token"
of the answer goes with every upload and request (Authorization: Bearer), only to the server it
came from. A token that is no longer accepted (HTTP 401) is renewed once. The two login values
are in .env, already encrypted, and are sent as written (scripts/service_request_setup.py).
Without "login_url", a fixed SERVICE_REQUEST_AUTHORIZATION from .env is sent, if there is one.

WHEN. One request per incident and at most one per camera in cooldown_sec (an incident left out for
that is noted in the service's log). EXTREME counts as HIGH. With
"confirm_wait_sec" above 0 the first HIGH look of a camera does not raise the request at once:
it waits for the next look of that camera. HIGH again raises it, with both descriptions; a
re-check of the same incident that says LOW or MEDIUM drops it; and if no second look comes in
that time it is raised anyway, so a re-check that could not run never costs a real alert.

IF THE SYSTEM DOES NOT TAKE IT. A request is written to data/service_requests_pending.json
before it is sent and removed once the system has it. While the system is away it is sent again
every resend_every_sec for resend_hours, also after a restart of the backend. A request that
went out and got no answer, or was going out when the backend stopped, may have been raised all
the same: the resend pass first asks the system's own list ("lookup_url") and sends it again
only if it is not there. The same goes for HTTP 500, 502 and 504, which can come after the system
has stored the request, and for an answer of 200 that says it failed or has no request number.

ITS OWN THREAD. The rest of RapidAlert only calls post(), which hands the alert to the sender's
own thread and returns at once. Everything else happens in that thread, on its own event loop
with its own worker threads: reading the settings and the pending file, the wait for a second
look, the uploads, the request, the resend pass. So nothing here can delay or break a check or
an alert, however slow the outside system is. Every failure ends as a log line, an entry in the
error log and a record in data/service_requests.jsonl, which keeps what was sent and what came
back. Settings that cannot be used are written to the error log too, once when they are found and
again for every alert that got no request because of them.

SETTINGS. Every site value (addresses, enterprise code, property, category, the BIM identifier
of each camera) is in config/service_request.json; nothing about the site is in this code. That
file and .env are read again for every alert, so both can be changed while the system runs.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.core import env as env_file
from backend.core import paths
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
    "lookup_url": "",                  # the system's list of requests, asked before an unanswered one is sent again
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
    "pictures": 1,                     # how many of the frames given to the model are sent; 1 = the one snapshot
    "single_picture": "trigger",       # with pictures 1: "trigger" = the alert snapshot, "latest" = the last frame the model saw
    "send_video": True,                # False: the clip is neither waited for nor uploaded
    "max_request_bytes": 1000000,      # the request with its picture sheet is kept under this size
    "request_fields": {},              # further fixed fields the system wants in every request
    "title": "{severity} alert at {camera}",
    "cooldown_sec": 600,
    "confirm_wait_sec": 0,             # above 0: a request waits this long for a second HIGH look of the camera
    "resend_every_sec": 300,           # a request that was not taken is sent again this often ...
    "resend_hours": 24,                # ... for this long after the alert
    "clip_wait_sec": 45,               # how long to wait for the video clip before sending without it
}

RETRY_DELAYS = (5, 20, 60)
HTTP_TIMEOUT_SEC = 30
UPLOAD_TIMEOUT_SEC = (10, 120)         # to connect, to answer: a server that is away must not hold up the request
REFUSED_FOR_GOOD = (400, 413, 422)     # the request itself is not accepted; sending it again cannot help
# A request that went out and got no answer may or may not have been raised (on 2026-12-18 the
# system raised one and answered more than 30 s later). Before it is sent again the resend pass
# asks the system's own list ("lookup_url") whether it is there. Where that cannot be told, it
# is sent UNANSWERED_TRIES times in all and then given up: sending without limit could raise
# the same ticket many times, and never sending again could lose it.
NO_ANSWER = -1
UNANSWERED_TRIES = 2
MAX_LOOK_SEC = 900                     # a frame said to be older than this is not believed; the alert's own time is used
# Answers that can come after the system has stored the request. Where its list can be asked, such
# a request is not repeated at once; it is looked up before every further try.
MAYBE_RAISED = (500, 502, 504)
NUMBER_SETTINGS = ("pictures", "max_request_bytes", "cooldown_sec", "confirm_wait_sec", "resend_hours", "clip_wait_sec")


class LoginError(RuntimeError):
    """The login did not give a token. The text never holds the login values or the token."""

    def __init__(self, text: str, retry: bool = False):
        super().__init__(text)
        self.retry = retry


def _stored_clip(clip_path: Optional[str]) -> Optional[str]:
    """The kept clip path as written, or where it is now when it moved with the data folder
    (paths.resolve_stored). The pending file itself is not rewritten."""
    found = paths.resolve_stored(clip_path) if clip_path else None
    return str(found) if found is not None else clip_path


def _slug(text: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(text or "")).strip("_") or "camera"


class ServiceRequestNotifier:
    def __init__(self, config_path: Path = SERVICE_REQUEST_CONFIG_PATH,
                 log_path: Path = SERVICE_REQUEST_LOG_PATH, env_get=env_file.get):
        self.config_path = Path(config_path)
        self.log_path = Path(log_path)
        self.pending_path = self.log_path.with_name("service_requests_pending.json")
        self._sending: set = set()                             # ids of alerts being sent, or waiting for a second look
        self._ask_first: set = set()                           # ids answered with MAYBE_RAISED: not sent again unasked
        self._held: Dict[str, Dict[str, Any]] = {}             # camera -> its alert that waits for a second look
        self._env = env_get
        self._last_sent: Dict[str, float] = {}
        self._sent_incidents: Dict[str, float] = {}
        self._tasks: set = set()
        self._settings_problem: Optional[str] = None           # the one last written to the error log
        self._token = ""
        self._token_for: Optional[Tuple[str, ...]] = None      # the login the token belongs to
        self._login_lock = threading.Lock()                    # requests run in worker threads
        self._loop: Optional[asyncio.AbstractEventLoop] = None # the sender's own event loop ...
        self._thread: Optional[threading.Thread] = None        # ... and the thread it runs in
        self._start_lock = threading.Lock()

    # ── Settings ─────────────────────────────────────────────────────

    def load_config(self) -> Dict[str, Any]:
        cfg = json.loads(json.dumps(DEFAULTS))
        try:
            if self.config_path.exists():
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("it does not hold a JSON object")
                cfg.update(data)
        except Exception as e:
            print(f"[ServiceRequest] ⚠️ Could not read {self.config_path.name}: {e}")
            cfg["enabled"] = False
            cfg["settings_error"] = f"{self.config_path.name} cannot be read ({type(e).__name__}: {e})"
        cfg["severities"] = [str(s).upper() for s in cfg.get("severities") or []]
        return cfg

    @staticmethod
    def config_problem(cfg: Dict[str, Any]) -> Optional[str]:
        if cfg.get("settings_error"):
            return cfg["settings_error"]
        if not cfg.get("enabled"):
            return "disabled"
        for key in ("url", "enterprise_code", "property_id"):
            if not str(cfg.get(key) or "").strip():
                return f"{key} is empty in config/service_request.json"
        for key in NUMBER_SETTINGS:
            try:
                float(cfg.get(key) or 0)
            except (TypeError, ValueError):
                return f"{key} is not a number in {SERVICE_REQUEST_CONFIG_PATH.name}"
        return None

    def check_settings(self) -> None:
        """Writes a problem of the settings to the error log, once for each new one."""
        try:
            problem = self.config_problem(self.load_config())
        except Exception as e:
            problem = f"{self.config_path.name} cannot be used ({type(e).__name__}: {e})"
        if problem == "disabled":
            problem = None
        if problem and problem != self._settings_problem:
            print(f"[ServiceRequest] ❌ No request can be raised: {problem}")
            self._log_error(f"Service requests cannot be raised: {problem}",
                            "No alert gets a ticket in the facility-management system until this is corrected.")
        self._settings_problem = problem

    def bucket_keys(self, cfg: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """The S3 key pair, when files are to go straight into the bucket; else None."""
        pair = (self._env("S3_ACCESS_KEY_ID"), self._env("S3_SECRET_ACCESS_KEY"))
        return pair if cfg.get("media_bucket") and all(pair) else None

    def upload_problem(self, cfg: Dict[str, Any]) -> Optional[str]:
        if self.bucket_keys(cfg):
            return None
        return None if str(cfg.get("media_upload_url") or "").strip() else "media_upload_url is empty in config/service_request.json"

    # ── Its own thread ───────────────────────────────────────────────

    def start(self) -> None:
        """Starts the sender's thread, its event loop and the resend pass. Safe to call again."""
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            ready = threading.Event()

            def run() -> None:
                try:
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    resend = loop.create_task(self.resend_loop())
                    self._loop = loop
                except Exception as e:
                    self._loop = None
                    print(f"[ServiceRequest] ❌ The sender's thread could not start: {type(e).__name__}: {e}")
                    return
                finally:
                    ready.set()                 # whatever happened, the caller must not wait
                try:
                    loop.run_forever()
                finally:
                    waiting = [resend, *self._tasks]
                    for task in waiting:
                        task.cancel()
                    loop.run_until_complete(asyncio.gather(*waiting, return_exceptions=True))
                    loop.close()
                    # What waited is in the pending file; in memory it would only block the next start.
                    self._held.clear()
                    self._sending.clear()

            self._thread = threading.Thread(target=run, name="service-request", daemon=True)
            self._thread.start()
            ready.wait(5)

    def stop(self) -> None:
        """Stops the sender's thread. Requests that wait stay in the pending file."""
        with self._start_lock:
            thread, loop = self._thread, self._loop
            self._thread = None
        if thread is not None and thread.is_alive() and loop is not None:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(10)

    def post(self, alert: dict, clip_task: Optional[asyncio.Future] = None, frames: Optional[List[str]] = None) -> None:
        """
        What the rest of the system calls for every alert: hands it to the sender's own thread
        and returns at once. Never raises, never waits, never touches a file or the network.
        """
        try:
            self.start()
            clip: Optional[concurrent.futures.Future] = None
            if clip_task is not None:
                # The clip is made on the caller's event loop; its result crosses to ours through this.
                clip = concurrent.futures.Future()

                def done(task, clip=clip) -> None:
                    try:
                        clip.set_result(task.result())
                    except asyncio.CancelledError:
                        clip.cancel()
                    except BaseException as e:
                        clip.set_exception(e)

                clip_task.add_done_callback(done)
            self._loop.call_soon_threadsafe(self.notify, dict(alert), clip, list(frames) if frames else None)
        except Exception as e:
            print(f"[ServiceRequest] ⚠️ Could not hand the alert to the sender: {type(e).__name__}: {e}")
            if self._severity_wanted(alert, {"severities": DEFAULTS["severities"]}):
                self._log_failure(alert, f"it could not be handed to the sender ({type(e).__name__}: {e})", wait=False)

    # ── Deciding what is sent ────────────────────────────────────────

    @staticmethod
    def _severity_wanted(alert: dict, cfg: Dict[str, Any]) -> bool:
        """EXTREME is worse than HIGH: it is wanted wherever HIGH is."""
        severity = str(alert.get("severity") or "").upper()
        return severity in cfg["severities"] or (severity == "EXTREME" and "HIGH" in cfg["severities"])

    def should_send(self, alert: dict, cfg: Dict[str, Any], now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        if not self._severity_wanted(alert, cfg):
            return False
        if str(alert.get("activity") or "") == "MANUAL_TEST":
            return False
        incident = alert.get("incident_id")
        if incident and incident in self._sent_incidents:
            return False
        cooldown = float(cfg.get("cooldown_sec") or 0)
        cam = str(alert.get("cam") or "")
        return not (cooldown > 0 and now - self._last_sent.get(cam, 0.0) < cooldown)

    @staticmethod
    def _at_capture(alert: dict) -> dict:
        """
        The alert with the time its newest frame was taken ("seen_at") as its time. The alert's own
        time is when the model had finished, some 10 to 25 s after what the picture shows.
        """
        try:
            seen = float(alert["seen_at"])
            if not 0 <= float(alert.get("ts") or time.time()) - seen <= MAX_LOOK_SEC:
                return alert
        except (KeyError, TypeError, ValueError):
            return alert
        return dict(alert, ts=seen, timestamp=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(seen)))

    def notify(self, alert: dict, clip_task: Optional[Any] = None, frames: Optional[List[str]] = None) -> bool:
        """
        Decides what happens with one alert, given the frames the model was shown for it (base64
        JPEG, in time order). Runs on the sender's own event loop (see post()). Returns True when
        a request was scheduled. Never raises.
        """
        try:
            cfg = self.load_config()
            problem = self.config_problem(cfg)
            if problem is not None:
                if (problem != "disabled" and self._severity_wanted(alert, cfg) and not alert.get("is_followup")
                        and str(alert.get("activity") or "") != "MANUAL_TEST"):
                    self._log_failure(alert, problem)
                return False
            now = time.time()
            alert = self._at_capture(alert)
            cam = str(alert.get("cam") or "")
            if cam in self._held:
                return self._second_look(cam, alert, cfg, now)
            if not self.should_send(alert, cfg, now):
                self._note_cooldown(cam, alert, cfg, now)
                return False
            count = int(cfg.get("pictures") or 1)
            pictures = self.spaced(frames or [], alert.get("labels") or [], count)
            if len(pictures) > 1:
                alert = dict(alert, pictures=pictures)
            elif count <= 1 and cfg.get("single_picture") == "latest" and any(frames or []):
                alert = dict(alert, thumbnail_b64=[f for f in frames if f][-1])
            wait = float(cfg.get("confirm_wait_sec") or 0)
            if wait > 0:
                self._hold(cam, alert, clip_task, cfg, wait)
                return True
            self._mark_sent(alert, now)
            self._start(alert, cfg, clip_task)
            return True
        except Exception as e:
            print(f"[ServiceRequest] ⚠️ notify failed: {type(e).__name__}: {e}")
            if self._severity_wanted(alert, {"severities": DEFAULTS["severities"]}):
                self._log_failure(alert, f"{type(e).__name__}: {e}")
            return False

    def _note_cooldown(self, cam: str, alert: dict, cfg: Dict[str, Any], now: float) -> None:
        """One log line for an incident that gets no request only because its camera had one just before."""
        if (alert.get("is_followup") or not self._severity_wanted(alert, cfg) or str(alert.get("activity") or "") == "MANUAL_TEST"
                or alert.get("incident_id") in self._sent_incidents):
            return
        print(f"[ServiceRequest] ⏭ No request for {cam}: the last one was {now - self._last_sent.get(cam, 0.0):.0f} s ago "
              f"(cooldown_sec {float(cfg.get('cooldown_sec') or 0):g}); left out: {alert.get('severity')} alert {alert.get('id')}")

    def _mark_sent(self, alert: dict, now: float, also: Optional[dict] = None) -> None:
        self._last_sent[str(alert.get("cam") or "")] = now
        for one in (alert, also):
            if one and one.get("incident_id"):
                self._sent_incidents[one["incident_id"]] = now
        for key in [k for k, t in self._sent_incidents.items() if now - t > 24 * 3600]:
            del self._sent_incidents[key]

    def _start(self, alert: dict, cfg: Dict[str, Any], clip_task: Optional[asyncio.Task]) -> None:
        task = asyncio.get_running_loop().create_task(self._run(alert, cfg, clip_task))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ── Waiting for a second look (confirm_wait_sec) ─────────────────

    def _hold(self, cam: str, alert: dict, clip_task: Optional[asyncio.Task], cfg: Dict[str, Any], wait: float) -> None:
        """The first HIGH look of a camera: its request waits for the next look, and is on disk meanwhile."""
        key = str(alert.get("id"))
        timer = asyncio.get_running_loop().create_task(self._release_later(cam, key, wait))
        self._tasks.add(timer)
        timer.add_done_callback(self._tasks.discard)
        self._held[cam] = {"alert": alert, "clip_task": clip_task, "key": key, "timer": timer}
        self._sending.add(key)                  # the resend pass leaves it alone while it waits
        self._keep(alert, None, cfg)            # a restart in these seconds must not lose it
        print(f"[ServiceRequest] ⏸ {alert.get('severity')} alert for {cam}: the request waits up to {wait:g} s for a second look")

    def _second_look(self, cam: str, alert: dict, cfg: Dict[str, Any], now: float) -> bool:
        """A later look of a camera whose request is waiting. True when it raised the request."""
        held = self._held[cam]
        first = held["alert"]
        severity = str(alert.get("severity") or "").upper()
        if self._severity_wanted(alert, cfg) and str(alert.get("activity") or "") != "MANUAL_TEST":
            gap = max(0.0, float(alert.get("ts") or now) - float(first.get("ts") or now))
            seen = re.sub(r"\s+", " ", str(alert.get("observation") or "")).strip()
            self._release(cam, cfg, now, f"Second check {gap:.0f} s later: {seen}" if seen else "", alert)
            return True
        if severity in ("LOW", "MEDIUM") and alert.get("is_followup") and alert.get("incident_id") == first.get("incident_id"):
            self._held.pop(cam, None)
            held["timer"].cancel()
            self._sending.discard(held["key"])
            self._forget(held["key"])
            print(f"[ServiceRequest] ⏹ No request for {cam}: the re-check of the {first.get('severity')} alert "
                  f"{first.get('id')} said {alert.get('severity')}")
        return False

    def _release(self, cam: str, cfg: Dict[str, Any], now: float, second_check: str, second: Optional[dict] = None) -> None:
        held = self._held.pop(cam, None)
        if held is None:
            return
        if held["timer"] is not asyncio.current_task():
            held["timer"].cancel()
        first = dict(held["alert"], second_check=second_check) if second_check else held["alert"]
        self._mark_sent(first, now, second)
        self._start(first, cfg, held["clip_task"])

    async def _release_later(self, cam: str, key: str, wait: float) -> None:
        await asyncio.sleep(wait)
        held = self._held.get(cam)
        if held is None or held["key"] != key:
            return
        cfg = self.load_config()
        if self.config_problem(cfg) is not None:
            # Switched off, or the settings file is unreadable just now. Not raised here, but it
            # stays in the pending file like any kept request, so an unreadable file loses nothing.
            self._held.pop(cam, None)
            self._sending.discard(key)
            return
        print(f"[ServiceRequest] ⚠️ No second look at {cam} within {wait:g} s: the request is raised anyway")
        self._release(cam, cfg, time.time(), "The second check did not arrive.")

    async def _run(self, alert: dict, cfg: Dict[str, Any], clip_task: Optional[asyncio.Task]) -> None:
        key = str(alert.get("id"))
        self._sending.add(key)
        try:
            clip_path = None
            if clip_task is not None and cfg.get("send_video", True):
                try:
                    if isinstance(clip_task, concurrent.futures.Future):       # made on another event loop
                        clip_task = asyncio.wrap_future(clip_task)
                    info = await asyncio.wait_for(asyncio.shield(clip_task), timeout=float(cfg.get("clip_wait_sec") or 45))
                    clip_path = (info or {}).get("path")
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():      # this request itself is being stopped
                        raise
                    print(f"[ServiceRequest] ⚠️ The clip for {alert.get('cam')} was cancelled; sending without video")
                except Exception as e:
                    print(f"[ServiceRequest] ⚠️ No clip for {alert.get('cam')} ({type(e).__name__}); sending without video")
            self._keep(alert, clip_path, cfg, going_out=True)
            result = await asyncio.to_thread(self.submit, alert, cfg, clip_path)
            final = self._final(key, result)
            if final:
                self._forget(key)
            else:
                self._note_answer(key, result.get("status"), cfg)
            if not result.get("sent"):
                then = "" if final else (" It is checked against the system's list and sent once more only if it is missing."
                                         if result.get("status") == NO_ANSWER
                                         else f" It is kept for {float(cfg['resend_hours']):g} hours and sent again only while the system's list does not show it."
                                         if self._maybe_raised(result.get("status"), cfg)
                                         else f" It is kept and sent again for {float(cfg['resend_hours']):g} hours.")
                self._log_failure(alert, f"HTTP {result.get('status')}: {str(result.get('response'))[:300]}", then)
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

    def _keep(self, alert: dict, clip_path: Optional[str], cfg: Dict[str, Any], going_out: bool = False) -> None:
        """
        Writes the request to the pending file (one entry per alert). `going_out` marks one that
        is about to be sent: if the backend stops before the answer is handled, the system may
        have it, so the resend pass asks the system's list before sending it again.
        """
        fields = ("id", "event_id", "incident_id", "cam", "severity", "ts", "timestamp", "observation", "second_check",
                  "thumbnail_b64")
        kept = {k: alert[k] for k in fields if isinstance(alert.get(k), (str, int, float))}
        if isinstance(alert.get("pictures"), list):
            kept["pictures"] = alert["pictures"]
        until = float(alert.get("ts") or time.time()) + float(cfg["resend_hours"]) * 3600
        others = [x for x in self._pending() if str(x["alert"].get("id")) != str(alert.get("id"))]      # one entry per alert
        self._write_pending(others + [{"alert": kept, "clip_path": str(clip_path) if clip_path else None, "until": until,
                                       "going_out": going_out}])

    @staticmethod
    def _maybe_raised(status: Any, cfg: Dict[str, Any]) -> bool:
        """True when the system may hold the request although it did not say so, and its list can tell."""
        return status == NO_ANSWER or (status in MAYBE_RAISED and bool(str(cfg.get("lookup_url") or "").strip()))

    def _final(self, key: str, result: Dict[str, Any]) -> bool:
        """True when a request is finished with: raised, refused as such, or unanswered for the last allowed time."""
        if result.get("sent") or result.get("status") in REFUSED_FOR_GOOD:
            return True
        return result.get("status") == NO_ANSWER and self._unanswered(key) >= UNANSWERED_TRIES

    def _unanswered(self, key: str) -> int:
        """Notes on the kept request that it went out once more without an answer; returns how often by now."""
        items, count = self._pending(), 1
        for item in items:
            if str(item["alert"].get("id")) == key:
                count = item["unanswered"] = int(item.get("unanswered") or 0) + 1
        self._write_pending(items)
        return count

    def _going_out(self, key: str, going_out: bool) -> None:
        """Notes on the kept request whether a send is under way whose end has not been seen yet."""
        items = self._pending()
        for item in items:
            if str(item["alert"].get("id")) == key:
                item["going_out"] = going_out
        self._write_pending(items)

    def _note_answer(self, key: str, status: Any, cfg: Dict[str, Any]) -> None:
        """After a send that did not finish the request: is it to be looked up before the next one?"""
        if not self._maybe_raised(status, cfg):
            self._going_out(key, False)                      # refused or never left: nothing to look up
        if status in MAYBE_RAISED and self._maybe_raised(status, cfg):
            self._ask_first.add(key)
        else:
            self._ask_first.discard(key)

    def _forget(self, key: str) -> None:
        self._ask_first.discard(key)
        self._write_pending([x for x in self._pending() if str(x["alert"].get("id")) != key])

    async def resend_pending(self) -> int:
        """
        One pass over the kept requests, oldest first. It stops when the system is away, busy or
        silent (not reached, 429, 5xx, no answer); a request refused for itself (another 4xx)
        stays for the next pass and the ones behind it are still tried.
        """
        cfg = self.load_config()
        if self.config_problem(cfg) is not None:
            return 0
        sent = 0
        for item in self._pending():
            alert, key = item["alert"], str(item["alert"].get("id"))
            # Being sent or waiting for its second look, or taken by the system since this pass began.
            if key in self._sending or not any(str(x["alert"].get("id")) == key for x in self._pending()):
                continue
            if time.time() > float(item.get("until") or 0):
                self._forget(key)
                self._log_failure(alert, f"the system did not take it in {float(cfg['resend_hours']):g} hours; given up")
                continue
            if item.get("unanswered") or item.get("going_out"):
                # It went out before, with no answer or with the backend stopped before the answer
                # was handled. If the system raised it all the same, it is done.
                found = await asyncio.to_thread(self.raised_already, cfg, alert)
                if found:
                    self._forget(key)
                    sent += 1
                    print(f"[ServiceRequest] ✅ The request for {alert.get('cam')} was raised after all ({found}); it is not sent again")
                    self._record(alert, {"payload": self.build_payload(alert, cfg, [], []), "media": [],
                                         "notes": ["no answer when it was sent; found in the system's list afterwards"],
                                         "sent": True, "status": 200, "response": json.dumps({"SRId": found})})
                    continue
                if found is None and key in self._ask_first and float(item["until"]) - time.time() > self._resend_wait():
                    continue        # the list cannot be asked now: wait for it, but not past the last pass
            self._going_out(key, True)
            result = await asyncio.to_thread(self.submit, alert, dict(cfg, retry_now=False), _stored_clip(item.get("clip_path")),
                                             record_failure=False)
            status = result.get("status") or 0
            final = self._final(key, result)
            if final:
                self._forget(key)
                sent += bool(result.get("sent"))
                if not result.get("sent"):
                    self._log_failure(alert, f"HTTP {status}: {str(result.get('response'))[:300]}")
            else:
                self._note_answer(key, status, cfg)
            if status == NO_ANSWER or (not final and (status == 429 or not 400 <= status < 500)):
                break
        return sent

    def _resend_wait(self) -> float:
        """Seconds until the next resend pass; a setting that cannot be read must not end the passes."""
        try:
            return max(30.0, float(self.load_config().get("resend_every_sec") or 300))
        except Exception:
            return 300.0

    async def resend_loop(self) -> None:
        while True:
            await asyncio.to_thread(self.check_settings)
            await asyncio.sleep(self._resend_wait())
            try:
                await self.resend_pending()
            except Exception as e:
                print(f"[ServiceRequest] ⚠️ Sending kept requests again failed: {type(e).__name__}: {e}")

    @classmethod
    def _log_failure(cls, alert: dict, why: str, then: str = "", wait: bool = True) -> None:
        """A ticket that was not raised goes to the error log, so it is seen without reading this service's own file."""
        cls._log_error(
            f"Service request for the {alert.get('severity')} alert {alert.get('event_id') or alert.get('id')} was not raised: {why}{then}",
            "The facility-management system has no ticket for this alert. Mail and dashboard are not affected.",
            camera=alert.get("cam"), wait=wait)

    @staticmethod
    def _log_error(message: str, effect: str, camera: Optional[str] = None, wait: bool = True) -> None:
        """
        Written from a plain thread: the error log also pushes each entry to the dashboard when it
        is called on a running event loop, and that must never be this sender's loop, because the
        dashboard's connections belong to the main one.
        """
        def write() -> None:
            try:
                error_tracker.capture_error(message, component="ServiceRequest", function="submit", camera=camera,
                                            effect=effect, error_type="ServiceRequestFailed")
            except Exception:
                pass

        try:
            writer = threading.Thread(target=write, name="service-request-log", daemon=True)
            writer.start()
            if wait:
                writer.join(10)
        except Exception:
            pass

    # ── Building ─────────────────────────────────────────────────────

    @staticmethod
    def spaced(frames: List[str], labels: List[str], count: int) -> List[Dict[str, str]]:
        """`count` of the frames, spread evenly from the first to the last, each with its time label."""
        frames = [f for f in frames if f]
        if count <= 1 or len(frames) <= 1:
            return []
        if count >= len(frames):
            chosen = list(range(len(frames)))
        else:
            chosen = sorted({round(i * (len(frames) - 1) / (count - 1)) for i in range(count)})
        return [{"b64": frames[i], "label": str(labels[i]) if i < len(labels) else ""} for i in chosen]

    def media_plan(self, alert: dict, cfg: Dict[str, Any], clip_path: Optional[str]) -> List[Dict[str, Any]]:
        """What would be uploaded: one entry per file (media-type, file name, where the bytes come from)."""
        cam = _slug(alert.get("cam"))
        plan: List[Dict[str, Any]] = []
        pictures = alert.get("pictures") or ([{"b64": alert["thumbnail_b64"]}] if alert.get("thumbnail_b64") else [])
        for i, picture in enumerate(pictures, 1):
            plan.append({"kind": "image", "filename": f"{cam}.jpeg" if len(pictures) == 1 else f"{cam}_{i}.jpeg",
                         "content_type": "image/jpeg", "b64": picture["b64"], "label": picture.get("label") or ""})
        if cfg.get("send_video", True) and clip_path and Path(clip_path).exists():
            plan.append({"kind": "video", "filename": f"{cam}.mp4", "content_type": "video/mp4", "path": str(clip_path)})
        return plan

    def build_payload(self, alert: dict, cfg: Dict[str, Any], image_urls: List[str], video_urls: List[str]) -> Dict[str, Any]:
        cam = str(alert.get("cam") or "")
        severity = str(alert.get("severity") or "").upper()
        when = str(alert.get("timestamp") or time.strftime("%Y-%m-%d %H:%M:%S"))
        observation = re.sub(r"\s+", " ", str(alert.get("observation") or "")).strip() or "No description"
        if alert.get("second_check"):
            observation = f"{observation} {alert['second_check']}"
        priorities = cfg.get("priority_map") or {}
        priority = priorities.get(severity) or (priorities.get("HIGH") if severity == "EXTREME" else None) or severity.title()
        title = str(cfg["title"]).format(severity=severity, camera=cam, time=when[-8:])
        return {
            **(cfg.get("request_fields") or {}),
            "Title": title[:150],
            "Description": f"{observation} (Camera {cam}, {when})",
            "EnterpriseCode": cfg["enterprise_code"],
            "PropertyId": cfg["property_id"],
            "Priority": priority,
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
        images = [item for item in plan if item["kind"] == "image"] if field else []
        name = f"{_slug(alert.get('cam'))}.jpeg"
        if images:
            result["attached"] = f"{name} as {field}" + (f" ({len(images)} pictures on one sheet)" if len(images) > 1 else "")
        if dry_run:
            result["sent"] = False
            return result

        picture = None
        if len(images) == 1:
            picture = (field, name, self._content(images[0]), images[0]["content_type"])
        elif images:
            room = int(cfg.get("max_request_bytes") or 0) - len(json.dumps(payload, ensure_ascii=False).encode()) - 2000
            try:
                picture = (field, name, self.sheet(images, alert, room), "image/jpeg")
            except Exception as e:              # a sheet that cannot be made must not cost the ticket its picture
                notes.append(f"picture sheet not made ({type(e).__name__}: {str(e)[:120]}); the last picture is sent alone")
                picture = (field, name, self._content(images[-1]), images[-1]["content_type"])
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
            try:
                resp = requests.post(cfg["login_url"], json={"username": user, "pass": password, "EntCode": enterprise},
                                     timeout=HTTP_TIMEOUT_SEC)
            except requests.RequestException as e:          # told apart from an unanswered request below
                raise LoginError(f"login: network error ({type(e).__name__})", retry=True)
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

    def sheet(self, images: List[Dict[str, Any]], alert: dict, max_bytes: int = 0) -> bytes:
        """
        One JPEG showing the pictures in time order, each numbered and labelled: two side by
        side, three or four in a square with the camera and time in the free corner. Quality,
        then size, is reduced until it is under max_bytes (0 = no limit).
        """
        import io
        from PIL import Image, ImageDraw, ImageFont
        frames = [Image.open(io.BytesIO(self._content(item))).convert("RGB") for item in images[:4]]
        w, h = frames[0].size
        cols = 2
        rows = 1 if len(frames) <= 2 else 2
        page = Image.new("RGB", (cols * w, rows * h), (24, 28, 32))
        draw = ImageDraw.Draw(page)

        def font(size: int):
            try:
                return ImageFont.truetype("DejaVuSans-Bold.ttf", size)
            except Exception:
                return ImageFont.load_default()

        small, big = font(max(12, w // 34)), font(max(14, w // 24))
        for i, frame in enumerate(frames):
            x, y = (i % cols) * w, (i // cols) * h
            page.paste(frame if frame.size == (w, h) else frame.resize((w, h)), (x, y))
            text = f" {i + 1}  {images[i].get('label') or ''} ".rstrip() + " "
            box = draw.textbbox((x, y), text, font=small)
            draw.rectangle((x, y, box[2] + 4, box[3] + 6), fill=(0, 0, 0))
            draw.text((x + 2, y + 2), text, font=small, fill=(255, 255, 255))
        if len(frames) == 3:                    # the free corner: where and when
            x, y, line = w + w // 12, h + h // 5, max(18, w // 18)
            draw.text((x, y), str(alert.get("cam") or ""), font=big, fill=(255, 255, 255))
            draw.text((x, y + line), str(alert.get("timestamp") or ""), font=small, fill=(200, 205, 210))
            draw.text((x, y + 2 * line), "Pictures 1 to 3, in time order", font=small, fill=(200, 205, 210))

        def encoded(image, quality: int) -> bytes:
            out = io.BytesIO()
            image.save(out, "JPEG", quality=quality)
            return out.getvalue()

        data = encoded(page, 85)
        for quality in (75, 60, 45):
            if not max_bytes or len(data) <= max_bytes:
                break
            data = encoded(page, quality)
        while max_bytes and len(data) > max_bytes and page.width > 320:
            page = page.resize((page.width // 2, page.height // 2))
            data = encoded(page, 60)
        return data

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
        (field, file name, bytes, content type). Errors before the request is out, and 429/5xx
        answers, are retried at once. A request that went out and got no answer is not: the
        system may have raised it (see UNANSWERED_TRIES). Neither are the answers of MAYBE_RAISED
        when the system's list can be asked, nor a 200 that does not confirm the request.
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
                if 200 <= status < 300:
                    number, problem = self._confirmation(resp.text, cfg)
                    if problem:
                        status, text = NO_ANSWER, f"the system answered HTTP {status} but {problem}: {text[:300]}"
                        break
                    if number and number not in text:       # the kept part of the answer ends before it
                        text = f'"SRId":"{number}" | {text}'
            except requests.RequestException as e:
                if self._went_out(e):
                    status, text = NO_ANSWER, f"no answer after the request went out ({type(e).__name__}); the system may have raised it"
                    break
                status, text = 0, f"network error ({type(e).__name__})"
                continue
            except LoginError as e:
                status, text = 0, str(e)
                if e.retry:
                    continue
                break
            if (status < 500 and status != 429) or self._maybe_raised(status, cfg):
                break
        return 200 <= status < 300, status, text

    @staticmethod
    def _confirmation(body: str, cfg: Dict[str, Any]) -> Tuple[str, str]:
        """
        (request number, problem) of a 2xx answer. With a number it is raised. Without one it is
        not taken as raised when the answer says so itself, or when the system's list can tell.
        """
        try:
            reply = json.loads(body)
        except ValueError:
            reply = None
        fields = reply if isinstance(reply, dict) else {}
        inner = fields.get("data") if isinstance(fields.get("data"), dict) else {}
        number = str(fields.get("SRId") or inner.get("SRId") or "")
        if number:
            return number, ""
        if str(fields.get("success")).lower() == "false" or str(fields.get("status")).lower() in ("error", "fail", "failed"):
            return "", "said that it failed"
        if str(cfg.get("lookup_url") or "").strip():
            return "", "gave no request number"
        return "", ""

    def raised_already(self, cfg: Dict[str, Any], alert: dict) -> Optional[str]:
        """
        Asks the system's list whether it holds the request of this alert: same title and same
        time. Returns its id when it does, "" when it does not, None when that cannot be told
        (no lookup_url, no answer, an answer that is not a list).
        """
        import requests
        url = str(cfg.get("lookup_url") or "").strip()
        if not url:
            return None
        try:
            mine = self.build_payload(alert, cfg, [], [])
            query = {"EnterpriseCode": cfg["enterprise_code"], "PropertyId": cfg["property_id"],
                     "StartDate": mine["CDATE"] - 120000, "EndDate": mine["CDATE"] + 120000, "RequestType": "All"}
            token = self.login(cfg) if cfg.get("login_url") else ""
            auth = lambda t: {"Authorization": f"Bearer {t}"} if t else {}
            resp = requests.get(url, params=query, headers=auth(token), timeout=HTTP_TIMEOUT_SEC)
            if resp.status_code == 401 and token:
                resp = requests.get(url, params=query, headers=auth(self.login(cfg, rejected=token)), timeout=HTTP_TIMEOUT_SEC)
            data = resp.json() if resp.status_code == 200 else None
            if isinstance(data, dict):
                data = next((v for v in data.values() if isinstance(v, list)), None)
            if not isinstance(data, list):
                return None
            for row in data:
                if isinstance(row, dict) and row.get("CDATE") == mine["CDATE"] and row.get("Title") == mine["Title"]:
                    return str(row.get("SRId") or "listed")
            return ""
        except Exception as e:
            print(f"[ServiceRequest] ⚠️ Could not ask the system's list ({type(e).__name__}); treating it as unknown")
            return None

    @staticmethod
    def _went_out(error: Exception) -> bool:
        """
        True when the request may have reached the system: no answer in time, or the connection
        broke after it was open. False when it never got there (not resolved, refused, connect
        timeout), which is safe to try again at once.
        """
        import requests
        from urllib3.exceptions import ProtocolError, ReadTimeoutError
        if isinstance(error, (requests.ReadTimeout, requests.exceptions.ChunkedEncodingError)):
            return True
        return (isinstance(error, requests.ConnectionError) and bool(error.args)
                and isinstance(error.args[0], (ProtocolError, ReadTimeoutError)))

    def _record(self, alert: dict, result: Dict[str, Any]) -> None:
        try:
            entry = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "event_id": alert.get("id"), "cam": alert.get("cam"), **result}
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            print(f"[ServiceRequest] ⚠️ Could not write {self.log_path.name}: {e}")


service_request = ServiceRequestNotifier()
