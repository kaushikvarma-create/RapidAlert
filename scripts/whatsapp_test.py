#!/usr/bin/env python3
"""
RapidAlert — WhatsApp test

  python3 scripts/whatsapp_test.py            sends Meta's "hello_world" template to every recipient
                                              (proves the phone number ID, token and recipients)
  python3 scripts/whatsapp_test.py --alert    sends a sample HIGH alert with a picture, using the
                                              alert template named in config/whatsapp.json
  python3 scripts/whatsapp_test.py --alert --image /path/to/picture.jpg

The token, sender ID and recipients come from .env, the template settings from
config/whatsapp.json; "enabled" does not have to be true for this test.
"""
import argparse
import asyncio
import base64
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.whatsapp_notifier import whatsapp_notifier  # noqa: E402


def _latest_frame() -> Path | None:
    # Alert frames live in the database; the report builder leaves JPEG copies of recent ones here.
    frames = sorted((ROOT / "data" / "reports" / "evidence_cache").glob("*.jpg"), key=lambda p: p.stat().st_mtime)
    return frames[-1] if frames else None


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--alert", action="store_true", help="send a sample alert with the alert template")
    ap.add_argument("--image", help="picture for the sample alert (default: the newest report evidence picture)")
    args = ap.parse_args()

    cfg = whatsapp_notifier.load_config()
    cfg["enabled"] = True
    problem = whatsapp_notifier.config_problem(cfg)
    if problem:
        print(f"WhatsApp is not set up: {problem}")
        return 2
    print(f"Sender phone number ID …{str(cfg['phone_number_id'])[-4:]}, {len(cfg['recipients'])} recipient(s), API {cfg['api_version']}")

    if not args.alert:
        failed = 0
        for to in cfg["recipients"]:
            ok, detail = await whatsapp_notifier.send_template(to, "hello_world", "en_US", cfg)
            print(f"  …{to[-4:]}: {'accepted by Meta' if ok else 'FAILED: ' + str(detail)}")
            failed += 0 if ok else 1
        return 1 if failed else 0

    image = Path(args.image) if args.image else _latest_frame()
    if cfg.get("template_header_image") and not (image and image.exists()):
        print("No picture found for the sample alert; pass one with --image")
        return 2
    alert = {
        "cam": "TEST_CAMERA",
        "severity": "HIGH",
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "observation": "This is a test of RapidAlert WhatsApp alerts. No incident has occurred.",
        "thumbnail_b64": base64.b64encode(image.read_bytes()).decode() if image and image.exists() else None,
    }
    sent = await whatsapp_notifier.send_alert(alert, cfg)
    return 0 if sent == len(cfg["recipients"]) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
