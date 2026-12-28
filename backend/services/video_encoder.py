"""
Turns a folder of numbered JPEG pictures into an MP4 every browser and phone can play.

Software H.264 (x264 through GStreamer): no GPU session, so it cannot disturb the model slices or the live-view
encoder. Knows nothing about cameras or alerts; the clip modules use it. (The ffmpeg that comes with the
Jetson packages has no H.264 encoder, so it is not used here.)
"""
from __future__ import annotations

import subprocess
from fractions import Fraction
from pathlib import Path

FRAME_NAME = "{:05d}.jpg"          # 00000.jpg, 00001.jpg ... without gaps
MIN_VIDEO_BYTES = 1000             # anything smaller holds no picture


def encode_jpegs(folder: Path, target: Path, rate: Fraction, bitrate_kbps: int, timeout: float) -> str:
    """Blocking. Encodes folder/00000.jpg ... to `target`. Returns "" when done, else what went wrong.
    Raises subprocess.TimeoutExpired when it takes longer than `timeout` seconds."""
    cmd = [
        "gst-launch-1.0", "-q", "-e",
        "multifilesrc", f"location={folder}/%05d.jpg", "index=0",
        f"caps=image/jpeg,framerate={rate.numerator}/{rate.denominator}",
        "!", "jpegdec", "!", "videoconvert", "!", "video/x-raw,format=I420",
        "!", "x264enc", "speed-preset=veryfast", f"bitrate={int(bitrate_kbps)}",
        f"key-int-max={max(2, round(float(rate)) * 2)}",
        "!", "video/x-h264,profile=main", "!", "h264parse",
        "!", "mp4mux", "faststart=true", "!", "filesink", f"location={target}",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout)
    if proc.returncode == 0 and target.exists() and target.stat().st_size >= MIN_VIDEO_BYTES:
        return ""
    lines = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    return lines[-1] if lines else "no output"
