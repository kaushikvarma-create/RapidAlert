"""One live preview, as a program of its own: python3 -m backend.scanner.preview_worker

Decoding a stream runs in native code that can hang or crash on what a camera
sends. Here that can only end this process, never the program that watches
the site's cameras.

stdin   one JSON object: {"urls": [...], "width": 640, "fps": 8, "limit_sec": 120}
        (the address carries a login, so it is not given on the command line,
        where every user of the machine could read it)
stdout  pictures: four bytes with the length (big endian), then one JPEG

The first address that gives a picture is used. The process ends by itself
after limit_sec, when the stream stops, or when nobody reads its output.
"""
from __future__ import annotations

import json
import os
import struct
import sys
import time
from typing import Any, BinaryIO, Dict

OPEN_TIMEOUT_MS = 5000
READ_TIMEOUT_MS = 5000
JPEG_QUALITY = 70


def _show(cv2: Any, url: str, out: BinaryIO, width: int, fps: float, end: float) -> bool:
    """Write pictures of one address until it stops or the time is up; False when it gave none."""
    capture = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, OPEN_TIMEOUT_MS,
                                                     cv2.CAP_PROP_READ_TIMEOUT_MSEC, READ_TIMEOUT_MS])
    shown = False
    due = 0.0
    try:
        while time.monotonic() < end and capture.grab():      # every picture is taken, so the view never lags
            now = time.monotonic()
            if now < due:
                continue
            ok, picture = capture.retrieve()
            if not ok or picture is None:
                continue
            height, full = picture.shape[:2]
            if full > width:
                picture = cv2.resize(picture, (width, max(1, round(height * width / full))),
                                     interpolation=cv2.INTER_AREA)
            ok, jpeg = cv2.imencode(".jpg", picture, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
            if not ok:
                continue
            data = jpeg.tobytes()
            out.write(struct.pack(">I", len(data)) + data)
            out.flush()
            shown = True
            due = now + 1.0 / fps
    finally:
        capture.release()
    return shown


def main() -> int:
    order: Dict[str, Any] = json.loads(sys.stdin.buffer.readline())
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
    import cv2      # after the options above, which it reads when a stream is opened

    cv2.setNumThreads(1)
    end = time.monotonic() + float(order["limit_sec"])
    try:
        for url in order["urls"]:
            if _show(cv2, url, sys.stdout.buffer, int(order["width"]), float(order["fps"]), end):
                return 0
    except BrokenPipeError:
        # The viewer has gone. Nothing may be flushed at exit into the closed pipe.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
