#!/usr/bin/env python3
"""
RapidAlert — create the WhatsApp alert template in a Meta WhatsApp Business account

    python3 scripts/whatsapp_create_template.py --waba-id <WhatsApp Business account ID> --app-id <Meta app ID>
    python3 scripts/whatsapp_create_template.py --waba-id <ID> --status        (only show its review status)

Creates the template named in config/whatsapp.json ("template_name", default high_alert):
an image header, and a body with {{1}} camera, {{2}} time, {{3}} what was seen. Meta reviews
it before it can be sent. The token comes from .env (WHATSAPP_ACCESS_TOKEN) and needs the
whatsapp_business_management permission. The sample picture sent for review is a plain
placeholder drawn here, never a camera frame.

Needed again when moving from Meta's test account to the real one: templates belong to the account.
"""
import argparse
import io
import json
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.whatsapp_notifier import GRAPH_URL, whatsapp_notifier  # noqa: E402

BODY_TEXT = (
    "*HIGH alert* at {{1}} at {{2}}.\n\n"
    "What was seen: {{3}}\n\n"
    "Open the RapidAlert dashboard to review this alert."
)
BODY_EXAMPLE = ["CAMERA_1", "18:51:28", "Smoke is filling the corridor near the lift lobby."]
HEADERS = {"Accept-Encoding": "gzip, deflate"}


def _placeholder_jpeg() -> bytes:
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (800, 450), (58, 66, 74))
    d = ImageDraw.Draw(img)
    d.rectangle([20, 20, 780, 430], outline=(150, 160, 170), width=3)
    d.text((300, 215), "Sample camera picture", fill=(225, 230, 235))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def _show(resp: requests.Response, token: str) -> dict:
    try:
        data = resp.json()
    except Exception:
        data = {"raw": resp.text[:300]}
    if resp.status_code >= 300:
        print(f"  HTTP {resp.status_code}: {json.dumps(data)[:600].replace(token, '<token>')}")
    return data


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--waba-id", required=True, help="WhatsApp Business account ID ('Messaging account ID' on the API setup page)")
    ap.add_argument("--app-id", help="Meta app ID (needed to create, not for --status)")
    ap.add_argument("--status", action="store_true", help="only show the template's review status")
    args = ap.parse_args()

    cfg = whatsapp_notifier.load_config()
    token, name, lang, ver = cfg["access_token"], cfg["template_name"], cfg["template_language"], cfg["api_version"]
    if not token:
        print("WHATSAPP_ACCESS_TOKEN is not set in .env")
        return 2
    auth = dict(HEADERS, Authorization=f"Bearer {token}")
    base = f"{GRAPH_URL}/{ver}"

    r = requests.get(f"{base}/{args.waba_id}/message_templates", headers=auth, timeout=30,
                     params={"name": name, "fields": "name,status,category,language,rejected_reason"})
    found = [t for t in _show(r, token).get("data", []) if t.get("name") == name]
    for t in found:
        print(f"  template {t['name']} ({t.get('language')}): {t.get('status')} | category {t.get('category')}"
              + (f" | rejected: {t['rejected_reason']}" if t.get("rejected_reason") not in (None, "NONE") else ""))
    if args.status or found:
        if not found:
            print(f"  no template named {name} in this account")
        return 0 if found else 1
    if r.status_code >= 300:
        return 1
    if not args.app_id:
        print("--app-id is needed to create the template")
        return 2

    # 1. Upload the sample header picture (Resumable Upload API) to get a handle for the review.
    jpeg = _placeholder_jpeg()
    r = requests.post(f"{base}/{args.app_id}/uploads", headers=auth, timeout=30,
                      params={"file_name": "sample.jpg", "file_length": len(jpeg), "file_type": "image/jpeg"})
    upload_id = _show(r, token).get("id")
    if not upload_id:
        print("  could not start the sample picture upload")
        return 1
    r = requests.post(f"{base}/{upload_id}", data=jpeg, timeout=60,
                      headers=dict(HEADERS, Authorization=f"OAuth {token}", file_offset="0"))
    handle = _show(r, token).get("h")
    if not handle:
        print("  could not upload the sample picture")
        return 1

    # 2. Create the template.
    payload = {
        "name": name, "language": lang, "category": "UTILITY",
        "components": [
            {"type": "HEADER", "format": "IMAGE", "example": {"header_handle": [handle]}},
            {"type": "BODY", "text": BODY_TEXT, "example": {"body_text": [BODY_EXAMPLE]}},
        ],
    }
    r = requests.post(f"{base}/{args.waba_id}/message_templates", headers=auth, json=payload, timeout=30)
    data = _show(r, token)
    if r.status_code >= 300:
        return 1
    print(f"  created: id {data.get('id')} | status {data.get('status')} | category {data.get('category')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
