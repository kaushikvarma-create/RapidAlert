"""The short clip of an alert: a real H.264 file, or no clip at all; never one a browser cannot play."""
import base64
import os
import shutil
import subprocess
import time

import cv2
import numpy as np
import pytest

from backend.services import clip_recorder as module
from backend.services.clip_recorder import ClipRecorder

needs_gst = pytest.mark.skipif(shutil.which("gst-launch-1.0") is None, reason="GStreamer not installed")


def pictures(n=5, size=(270, 480)):
    out = []
    for i in range(n):
        img = np.full((*size, 3), 40 * i, np.uint8)
        out.append(base64.b64encode(cv2.imencode(".jpg", img)[1].tobytes()).decode())
    return out


@pytest.fixture
def errors(monkeypatch):
    seen = []
    monkeypatch.setattr(module.error_tracker, "capture_exception", lambda exc, **kw: seen.append((exc, kw)))
    return seen


@needs_gst
def test_clip_is_h264_with_one_second_for_each_picture(tmp_path, errors):
    odd = pictures(1, (271, 481))                       # another, odd size is fitted to the first picture
    url = ClipRecorder(tmp_path).create_clip("CAM", "EVT-1", pictures(5) + odd)
    assert url == "/clips/EVT-1.mp4" and errors == []
    data = (tmp_path / "EVT-1.mp4").read_bytes()
    assert b"avc1" in data and b"mp4v" not in data
    assert data.index(b"moov") < data.index(b"mdat")    # starts playing before it is loaded completely
    cap = cv2.VideoCapture(str(tmp_path / "EVT-1.mp4"))
    count = 0
    while cap.read()[0]:
        count += 1
    assert count == 6 and abs(cap.get(cv2.CAP_PROP_FPS) - 1.0) < 0.01
    assert [p.name for p in tmp_path.iterdir()] == ["EVT-1.mp4"]


def _too_slow(*a, **k):
    raise subprocess.TimeoutExpired("gst-launch-1.0", 10)


@pytest.mark.parametrize("encoder", [_too_slow, lambda *a, **k: "no element x264enc"])
def test_a_failed_clip_is_reported_and_leaves_nothing(tmp_path, errors, monkeypatch, encoder):
    monkeypatch.setattr(module, "encode_jpegs", encoder)
    assert ClipRecorder(tmp_path).create_clip("CAM", "EVT-1", pictures()) is None
    assert len(errors) == 1 and errors[0][1]["camera"] == "CAM"
    assert list(tmp_path.iterdir()) == []


def test_one_picture_makes_no_clip(tmp_path, errors):
    assert ClipRecorder(tmp_path).create_clip("CAM", "EVT-1", pictures(1)) is None
    assert errors == []


def _clip(folder, name, age_sec, size=1000):
    path = folder / f"{name}.mp4"
    path.write_bytes(b"0" * size)
    os.utime(path, (time.time() - age_sec,) * 2)
    return path


def test_clips_are_limited_by_size_not_by_number(tmp_path, errors):
    recorder = ClipRecorder(tmp_path, max_total_mb=1)
    many = [_clip(tmp_path, f"c{i}", 1000 - i) for i in range(500)]
    recorder.prune()
    assert all(p.exists() for p in many)                # 500 small clips: nothing is deleted
    big = _clip(tmp_path, "big", 0, 1024 * 1024 - 100_000)
    recorder.prune()
    assert many[0].exists()                             # looked less than a minute ago
    recorder._next_prune = 0.0
    recorder.prune()
    left = [p.exists() for p in many]
    assert big.exists() and not any(left[:400]) and all(left[401:])      # the oldest went first, down to the limit
    assert sum(p.stat().st_size for p in tmp_path.iterdir()) <= 1024 * 1024 and errors == []


def test_clips_past_their_time_are_deleted_and_the_longer_videos_stay(tmp_path, monkeypatch):
    from backend.services import storage as storage_module
    monkeypatch.setattr(storage_module.paths, "clips_dir", lambda: tmp_path / "clips")
    (tmp_path / "clips" / "video").mkdir(parents=True)
    old, new = _clip(tmp_path / "clips", "old", 0), _clip(tmp_path / "clips", "new", 0)
    video = _clip(tmp_path / "clips" / "video", "high", 0)
    outside = _clip(tmp_path, "outside", 0)
    storage = storage_module.StorageManager(tmp_path / "a.db")
    conn, now = storage._conn(), time.time()
    for hours, url in ((25, "/clips/old.mp4"), (23, "/clips/new.mp4"), (25, "/clips/video/high.mp4"), (25, "/clips/../outside.mp4")):
        conn.execute("INSERT INTO analyses (ts, cam, clip_path) VALUES (?, 'CAM', ?)", (now - hours * 3600, url))
    conn.commit()
    assert storage.prune_expired_clips(24.0) == 3
    assert not old.exists() and new.exists() and video.exists() and outside.exists()
    assert [r[0] for r in conn.execute("SELECT clip_path FROM analyses WHERE clip_path IS NOT NULL")] == ["/clips/new.mp4"]
