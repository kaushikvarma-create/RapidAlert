"""
RapidAlert — WhatsApp alerts (Meta WhatsApp Business Cloud API)

Sends each HIGH alert to the configured WhatsApp numbers as an approved message template,
with the alert's picture as the template's header image.

Behaviour settings are in config/whatsapp.json. The access token, the sender's phone number ID
and the recipients' numbers are in the .env file (WHATSAPP_ACCESS_TOKEN,
WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_RECIPIENTS), which is not in git. Both are read at each
alert, so edits need no restart. Missing file or "enabled": false = no WhatsApp.

Nothing here can delay or break an alert: notify() only schedules a background task, and
every failure ends as one log line. The access token is never printed.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp

from backend.core import env as env_file
from backend.core.config import CONFIG_DIR

WHATSAPP_CONFIG_PATH = CONFIG_DIR / "whatsapp.json"
GRAPH_URL = "https://graph.facebook.com"

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "api_version": "v25.0",
    "severities": ["HIGH"],           # which alert severities are sent
    "template_name": "high_alert",    # approved template: image header + body {{1}} camera, {{2}} time, {{3}} what was seen
    "template_language": "en",
    "template_header_image": True,    # the template has an image header
    "fallback_text_template": "",     # optional template with the same body and no header, used when there is no picture
    "cooldown_sec": 600,              # at most one message per camera in this many seconds
}

# Seconds to wait before each further attempt when Meta cannot be reached or answers 5xx.
RETRY_DELAYS = (5, 20, 60)
MAX_PARAM_CHARS = 600                 # template body is limited to 1024 characters in all
HTTP_TIMEOUT_SEC = 30


def _clean_param(text: Any, limit: int = MAX_PARAM_CHARS) -> str:
    """Template parameters may not hold new lines, tabs or more than four spaces in a row."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s or "-"


def _clean_number(number: Any) -> str:
    return re.sub(r"\D", "", str(number or ""))


class WhatsAppNotifier:
    def __init__(self, config_path: Path = WHATSAPP_CONFIG_PATH, env_get=env_file.get):
        self.config_path = Path(config_path)
        self._env = env_get                           # name -> value from .env (replaced in tests)
        self._last_sent: Dict[str, float] = {}       # camera -> time of the last message
        self._sent_incidents: Dict[str, float] = {}  # incident id -> time (one message per incident)
        self._tasks: set = set()

    # ── Configuration ────────────────────────────────────────────────

    def load_config(self) -> Dict[str, Any]:
        cfg = dict(DEFAULTS)
        try:
            if self.config_path.exists():
                with open(self.config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    cfg.update(data)
        except Exception as e:
            print(f"[WhatsApp] ⚠️ Could not read {self.config_path.name}: {e}")
            cfg["enabled"] = False
        # Credentials and phone numbers come from .env only, never from the settings file.
        cfg["access_token"] = str(self._env("WHATSAPP_ACCESS_TOKEN") or "").strip()
        cfg["phone_number_id"] = _clean_number(self._env("WHATSAPP_PHONE_NUMBER_ID"))
        cfg["recipients"] = [n for n in (_clean_number(r) for r in str(self._env("WHATSAPP_RECIPIENTS") or "").split(",")) if n]
        cfg["severities"] = [str(s).upper() for s in cfg.get("severities") or []]
        return cfg

    @staticmethod
    def config_problem(cfg: Dict[str, Any]) -> Optional[str]:
        """What is missing before anything can be sent, or None when the settings are complete."""
        if not cfg.get("enabled"):
            return "disabled"
        if not cfg.get("phone_number_id"):
            return "WHATSAPP_PHONE_NUMBER_ID is not set in .env"
        if not cfg.get("access_token"):
            return "WHATSAPP_ACCESS_TOKEN is not set in .env"
        if not cfg.get("recipients"):
            return "WHATSAPP_RECIPIENTS is not set in .env"
        return None

    # ── Deciding what is sent ────────────────────────────────────────

    def should_send(self, alert: dict, cfg: Dict[str, Any], now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        if str(alert.get("severity") or "").upper() not in cfg["severities"]:
            return False
        if str(alert.get("activity") or "") == "MANUAL_TEST":      # the dashboard's test-alert button
            return False
        cooldown = float(cfg.get("cooldown_sec") or 0)
        incident = alert.get("incident_id")
        if incident and incident in self._sent_incidents:           # follow-ups of an incident already sent
            return False
        cam = str(alert.get("cam") or "")
        if cooldown > 0 and now - self._last_sent.get(cam, 0.0) < cooldown:
            return False
        return True

    def _mark_sent(self, alert: dict, now: float) -> None:
        self._last_sent[str(alert.get("cam") or "")] = now
        if alert.get("incident_id"):
            self._sent_incidents[alert["incident_id"]] = now
        for key in [k for k, t in self._sent_incidents.items() if now - t > 24 * 3600]:
            del self._sent_incidents[key]

    def notify(self, alert: dict) -> bool:
        """
        Called by the alert engine for every alert. Returns True when a send was scheduled.
        Never raises and never waits: the sending runs as a background task.
        """
        try:
            cfg = self.load_config()
            if self.config_problem(cfg) is not None:
                return False
            now = time.time()
            if not self.should_send(alert, cfg, now):
                return False
            self._mark_sent(alert, now)       # before sending, so a burst cannot queue duplicates
            task = asyncio.get_running_loop().create_task(self.send_alert(alert, cfg))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return True
        except Exception as e:
            print(f"[WhatsApp] ⚠️ notify failed: {type(e).__name__}: {e}")
            return False

    # ── Sending ──────────────────────────────────────────────────────

    def build_template_message(self, to: str, cfg: Dict[str, Any], alert: dict, media_id: Optional[str]) -> dict:
        body = {"type": "body", "parameters": [
            {"type": "text", "text": _clean_param(alert.get("cam"), 80)},
            {"type": "text", "text": _clean_param(str(alert.get("timestamp") or "")[-8:] or time.strftime("%H:%M:%S"), 20)},
            {"type": "text", "text": _clean_param(alert.get("observation") or "No description")},
        ]}
        name = cfg["template_name"]
        components: List[dict] = []
        if cfg.get("template_header_image"):
            if media_id:
                components.append({"type": "header", "parameters": [{"type": "image", "image": {"id": media_id}}]})
            elif cfg.get("fallback_text_template"):
                name = cfg["fallback_text_template"]
        components.append(body)
        return {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "template",
            "template": {"name": name, "language": {"code": cfg["template_language"]}, "components": components},
        }

    async def send_alert(self, alert: dict, cfg: Dict[str, Any]) -> int:
        """Sends one alert to every recipient. Returns how many were accepted by Meta."""
        cam = alert.get("cam")
        try:
            media_id = None
            needs_image = bool(cfg.get("template_header_image"))
            if needs_image and alert.get("thumbnail_b64"):
                media_id = await self.upload_image(cfg, alert["thumbnail_b64"])
            if needs_image and not media_id and not cfg.get("fallback_text_template"):
                print(f"[WhatsApp] ❌ HIGH alert for {cam} NOT sent: no picture could be uploaded and "
                      f"no fallback_text_template is set")
                return 0
            sent = 0
            for to in cfg["recipients"]:
                ok, detail = await self._post_with_retry(
                    f"{GRAPH_URL}/{cfg['api_version']}/{cfg['phone_number_id']}/messages",
                    cfg, json_body=self.build_template_message(to, cfg, alert, media_id),
                )
                if ok:
                    sent += 1
                else:
                    print(f"[WhatsApp] ❌ Alert for {cam} not delivered to …{to[-4:]}: {detail}")
            mark = "✅" if sent == len(cfg["recipients"]) else "⚠️"
            print(f"[WhatsApp] {mark} {alert.get('severity')} alert for {cam} sent to {sent}/{len(cfg['recipients'])} number(s)")
            return sent
        except Exception as e:
            print(f"[WhatsApp] ❌ Alert for {cam} failed: {type(e).__name__}: {e}")
            return 0

    async def send_template(self, to: str, name: str, language: str, cfg: Optional[Dict[str, Any]] = None) -> tuple:
        """Sends a template that takes no parameters (e.g. Meta's hello_world). Used by the test script."""
        cfg = cfg or self.load_config()
        return await self._post_with_retry(
            f"{GRAPH_URL}/{cfg['api_version']}/{cfg['phone_number_id']}/messages", cfg,
            json_body={"messaging_product": "whatsapp", "to": _clean_number(to), "type": "template",
                       "template": {"name": name, "language": {"code": language}}},
        )

    async def upload_image(self, cfg: Dict[str, Any], image_b64: str) -> Optional[str]:
        """Uploads a JPEG to Meta and returns its media ID (the Thor is not reachable by URL)."""
        try:
            raw = base64.b64decode(image_b64.split(",", 1)[-1])
        except Exception as e:
            print(f"[WhatsApp] ⚠️ Alert picture is not valid base64: {e}")
            return None

        def form() -> aiohttp.FormData:
            fd = aiohttp.FormData()
            fd.add_field("messaging_product", "whatsapp")
            fd.add_field("type", "image/jpeg")
            fd.add_field("file", raw, filename="alert.jpg", content_type="image/jpeg")
            return fd

        ok, detail = await self._post_with_retry(
            f"{GRAPH_URL}/{cfg['api_version']}/{cfg['phone_number_id']}/media", cfg, form_factory=form)
        if ok and isinstance(detail, dict) and detail.get("id"):
            return str(detail["id"])
        print(f"[WhatsApp] ⚠️ Picture upload failed: {detail}")
        return None

    async def _post_with_retry(self, url: str, cfg: Dict[str, Any], json_body: Optional[dict] = None,
                               form_factory=None) -> tuple:
        """
        (True, reply) or (False, reason). Network errors and 5xx/429 answers are retried; any
        other 4xx is Meta refusing the request (bad token, unknown template, number not allowed)
        and is returned at once.
        """
        reason = "not attempted"
        for attempt, delay in enumerate((0,) + RETRY_DELAYS):
            if delay:
                await asyncio.sleep(delay)
            try:
                status, reply = await self._post(url, cfg["access_token"], json_body,
                                                 form_factory() if form_factory else None)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                reason = f"network error ({type(e).__name__})"
                continue
            if 200 <= status < 300:
                return True, reply
            reason = self._describe_error(status, reply)
            if status != 429 and status < 500:
                return False, reason
        return False, f"{reason} after {len(RETRY_DELAYS) + 1} attempts"

    async def _post(self, url: str, token: str, json_body: Optional[dict], form) -> tuple:
        """One HTTPS request to Meta. Returns (status, parsed reply). Replaced by a fake in the tests."""
        # gzip only: Meta sends its error replies brotli-compressed when brotli is offered, and
        # aiohttp here cannot decode them ("Can not decode content-encoding: br"), which hid the
        # real reason for a refusal behind a fake network error (seen 2026-11-25).
        headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "gzip, deflate"}
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SEC)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            kwargs = {"data": form} if form is not None else {"json": json_body}
            async with session.post(url, headers=headers, **kwargs) as resp:
                try:
                    reply = await resp.json(content_type=None)
                except Exception:
                    reply = {"raw": (await resp.text())[:300]}
                return resp.status, reply

    @staticmethod
    def _describe_error(status: int, reply: Any) -> str:
        err = reply.get("error") if isinstance(reply, dict) else None
        if not isinstance(err, dict):
            return f"HTTP {status}"
        code = err.get("code")
        hint = ""
        if code == 190:
            hint = " (the access token is expired or invalid)"
        elif code in (131030, 131026):
            hint = " (this number is not allowed or cannot receive the message)"
        elif code in (132000, 132001, 132012):
            hint = " (the template name, language or its parameters do not match the approved template)"
        return f"HTTP {status}, Meta error {code}: {str(err.get('message') or '')[:200]}{hint}"


whatsapp_notifier = WhatsAppNotifier()
