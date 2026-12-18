#!/usr/bin/env python3
"""
RapidAlert — service request test

  python3 scripts/service_request_test.py           shows what would be sent for a sample HIGH alert:
                                                    the files and the request body.
                                                    Nothing leaves this machine.
  python3 scripts/service_request_test.py --login-only
                                                    logs in with the values in .env and says
                                                    whether a token came back. Nothing is created.
  python3 scripts/service_request_test.py --upload-only
                                                    uploads a plain placeholder picture to the
                                                    media-upload endpoint and shows the answer.
                                                    No request (ticket) is created.
  python3 scripts/service_request_test.py --send    really uploads the picture and clip and posts
                                                    the request, marked as a test in its text.

Options: --camera NAME (default: the camera of the newest stored clip, else TEST_CAMERA),
         --image FILE, --clip FILE (default: newest report picture, newest stored clip).
Settings: config/service_request.json; credentials: .env. "enabled" need not be true here.
"""
import argparse
import base64
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.services.clip_service import clip_service  # noqa: E402
from backend.services.service_request import service_request  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--login-only", action="store_true")
    ap.add_argument("--upload-only", action="store_true")
    ap.add_argument("--camera")
    ap.add_argument("--image")
    ap.add_argument("--clip")
    args = ap.parse_args()

    cfg = service_request.load_config()
    cfg["enabled"] = True
    problem = service_request.config_problem(cfg)
    if problem:
        print(f"Not set up: {problem}")
        return 2

    if args.login_only:
        if not cfg.get("login_url"):
            print("login_url is empty in config/service_request.json: this system needs no login")
            return 0
        try:
            service_request.login(cfg)
            print(f"login accepted by {cfg['login_url']}: a token came back")
            return 0
        except Exception as e:
            print(f"login failed: {type(e).__name__}: {e}")
            return 1

    if args.upload_only:
        import io
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (640, 360), (58, 66, 74))
        ImageDraw.Draw(img).text((230, 170), "RapidAlert upload test", fill=(225, 230, 235))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
        item = {"kind": "image", "filename": "rapidalert_test.jpeg", "content_type": "image/jpeg",
                "b64": base64.b64encode(buf.getvalue()).decode()}
        try:
            print(json.dumps(service_request._upload(cfg, item), indent=2))
            return 0
        except Exception as e:
            print(f"upload failed: {type(e).__name__}: {e}")
            return 1

    clips = clip_service.list_clips(1)
    clip = args.clip or (str(clip_service.video_dir / clips[0]["file"]) if clips else None)
    pictures = sorted((ROOT / "data" / "reports" / "evidence_cache").glob("*.jpg"), key=lambda p: p.stat().st_mtime)
    image = Path(args.image) if args.image else (pictures[-1] if pictures else None)
    alert = {
        "id": "TEST", "cam": args.camera or (clips[0].get("camera") if clips else None) or "TEST_CAMERA",
        "severity": "HIGH", "ts": time.time(), "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "observation": "TEST from RapidAlert. No incident has occurred; please ignore and close.",
        "thumbnail_b64": base64.b64encode(image.read_bytes()).decode() if image and image.exists() else None,
    }
    print(f"picture: {image or 'none'}\nclip:    {clip or 'none (no stored clip yet)'}\nendpoint: {cfg['url']}")
    result = service_request.submit(alert, cfg, clip, dry_run=not args.send)
    for m in result["media"]:
        print(f"  {m['kind']}: {m['filename']} -> {m.get('url', 'NOT uploaded')}")
    if result.get("attached"):
        print(f"  picture file in the request itself: {result['attached']}")
    for note in result["notes"]:
        print(f"  note: {note}")
    print("ServeReqData =")
    print(json.dumps(result["payload"], indent=2, ensure_ascii=False))
    if not args.send:
        print("\nDry run: nothing was uploaded or posted. Add --send to do it for real.")
        return 0
    print(f"\nHTTP {result.get('status')}: {result.get('response')}")
    return 0 if result.get("sent") else 1


if __name__ == "__main__":
    sys.exit(main())
