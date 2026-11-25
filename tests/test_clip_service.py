"""Video clips: the window that is cut, the file that is written, retention, and export."""
import asyncio
import json
import os
import shutil
import time

import cv2
import numpy as np
import pytest

from backend.services.clip_service import ClipService, ClipSnapshot

needs_gst = pytest.mark.skipif(shutil.which("gst-launch-1.0") is None, reason="GStreamer not installed")


class Buffer:
    """20 s of frames at 5 fps ending now, like FrameStore."""
    def __init__(self, seconds=20.0, fps=5, size=(360, 640)):
        now = time.monotonic()
        n = int(seconds * fps)
        self.frames = []
        for i in range(n):
            f = np.full((size[0], size[1], 3), 30, np.uint8)
            cv2.rectangle(f, (i * 4 % size[1], 100), (i * 4 % size[1] + 60, 200), (0, 200, 255), -1)
            self.frames.append((f, now - (n - 1 - i) / fps))

    def get_buffered_frames(self, cam):
        return self.frames if cam == "CAM" else []


def service(tmp_path, env=None, **settings):
    cfg = tmp_path / "clips.json"
    if settings:
        cfg.write_text(json.dumps(settings))
    env = env or {}
    return ClipService(config_path=cfg, video_dir=tmp_path / "video",
                       env_get=lambda name, default="": env.get(name, default))


def test_defaults_when_no_file(tmp_path):
    svc = service(tmp_path)
    cfg = svc.load_config()
    assert cfg["enabled"] and cfg["seconds_before"] == 6.0 and cfg["seconds_after"] == 6.0
    assert cfg["export"]["enabled"] is False
    assert svc.wants("HIGH") and svc.wants("medium") and not svc.wants("LOW") and not svc.wants(None)


def test_settings_file_overrides_and_reloads(tmp_path):
    svc = service(tmp_path, severities=["high"], seconds_before=40, export={"type": "directory"})
    cfg = svc.load_config()
    assert cfg["severities"] == ["HIGH"] and not svc.wants("MEDIUM")
    assert cfg["seconds_before"] == 15.0                       # capped: the buffer holds 20 s
    assert cfg["export"]["type"] == "directory" and cfg["export"]["prefix"] == "rapidalert/"   # merged
    time.sleep(0.01)
    (tmp_path / "clips.json").write_text(json.dumps({"enabled": False}))
    os.utime(tmp_path / "clips.json", (time.time() + 5, time.time() + 5))
    assert not svc.wants("HIGH")


def test_snapshot_takes_six_seconds_each_side(tmp_path):
    svc = service(tmp_path)
    buf = Buffer()
    center = time.monotonic() - 7.0
    snap = svc.take_snapshot(buf, "CAM", center)
    assert 58 <= len(snap.frames) <= 62                        # 12 s at 5 fps
    assert abs(snap.center_wall - (time.time() - 7.0)) < 0.5
    before = snap.center_wall - snap.frames[0][0]
    after = snap.frames[-1][0] - snap.center_wall
    assert 5.7 <= before <= 6.01 and 5.7 <= after <= 6.01
    assert snap.frames[0][1][:2] == b"\xff\xd8"                # JPEG
    assert svc.take_snapshot(buf, "OTHER", center).frames == []


def test_schedule_snapshot_waits_for_the_after_part(tmp_path):
    svc = service(tmp_path, seconds_before=1, seconds_after=0.6)

    async def run():
        buf = Buffer(seconds=3)
        center = buf.frames[-1][1]                             # the event is the newest frame
        task = svc.schedule_snapshot(buf, "CAM", center)
        started = time.monotonic()
        for i in range(1, 5):                                  # frames keep arriving after the event
            buf.frames.append((buf.frames[-1][0], center + i * 0.2))
        snap = await task
        return snap, time.monotonic() - started

    snap, waited = asyncio.run(run())
    assert waited >= 0.6
    assert snap.frames[-1][0] - snap.center_wall >= 0.55       # it includes what came after


def test_no_snapshot_when_disabled(tmp_path):
    (tmp_path / "x").mkdir()
    svc = service(tmp_path / "x", enabled=False)

    async def run():
        return svc.schedule_snapshot(Buffer(seconds=1), "CAM")

    assert asyncio.run(run()) is None
    assert svc.start_clip(None, "n") is False


@needs_gst
def test_clip_is_h264_plays_at_real_speed_and_is_described(tmp_path):
    svc = service(tmp_path)

    async def run():
        buf = Buffer()
        task = svc.schedule_snapshot(buf, "CAM", time.monotonic() - 7.0)
        snap = await task
        name = svc.clip_name("CAM", snap.center_wall, "HIGH")
        assert svc.start_clip(task, name, {"severity": "HIGH", "event_id": "EVT-1", "observation": "x"})
        await asyncio.gather(*list(svc._tasks))
        return name

    name = asyncio.run(run())
    info = svc.get_clip(name)
    assert info["url"] == f"/clips/video/{name}.mp4" and info["event_id"] == "EVT-1" and info["camera"] == "CAM"
    assert 11.0 <= info["duration_sec"] <= 12.1 and info["frames"] >= 58
    cap = cv2.VideoCapture(str(tmp_path / "video" / f"{name}.mp4"))
    fourcc = int(cap.get(cv2.CAP_PROP_FOURCC)).to_bytes(4, "little").decode("ascii", "replace").lower()
    fps = cap.get(cv2.CAP_PROP_FPS)
    count = 0
    while cap.read()[0]:
        count += 1
    assert fourcc in ("avc1", "h264") and count == info["frames"]
    assert abs(count / fps - info["duration_sec"]) < 0.6       # plays for as long as it really lasted
    assert not list((tmp_path / "video").glob("clip_*"))       # work folder removed
    assert [c["name"] for c in svc.list_clips()] == [name]


def test_too_few_frames_makes_no_clip(tmp_path):
    svc = service(tmp_path)
    assert svc.write_clip(ClipSnapshot("CAM", time.time(), [(time.time(), b"x")]), "n") is None
    assert svc.list_clips() == []


def _fake_clip(svc, name, age_days=0.0, size=1000):
    svc.video_dir.mkdir(parents=True, exist_ok=True)
    mp4 = svc.video_dir / f"{name}.mp4"
    mp4.write_bytes(b"0" * size)
    svc._write_info(name, {"name": name, "file": mp4.name, "event_ts": time.time() - age_days * 86400, "exports": []})
    t = time.time() - age_days * 86400
    os.utime(mp4, (t, t))
    return mp4


def test_prune_by_age_and_by_size(tmp_path):
    svc = service(tmp_path, retention_days=7, max_gb=2500 / 1024 ** 3)
    _fake_clip(svc, "old", age_days=8)
    _fake_clip(svc, "a", age_days=3)
    _fake_clip(svc, "b", age_days=2)
    _fake_clip(svc, "c", age_days=1)
    assert svc.prune() == 2                                    # "old" by age, then "a" by size
    assert sorted(p.stem for p in svc.video_dir.glob("*.mp4")) == ["b", "c"]
    assert not (svc.video_dir / "old.json").exists()


def test_export_to_directory_and_record_it(tmp_path):
    dest = tmp_path / "share"
    svc = service(tmp_path, export={"type": "directory", "directory": str(dest), "prefix": "site/"})
    _fake_clip(svc, "CAM_1")
    result = svc.export_clip("CAM_1.mp4")
    assert result == {"ok": True, "destination": str(dest / "site" / "CAM_1.mp4")}
    assert (dest / "site" / "CAM_1.mp4").exists() and (dest / "site" / "CAM_1.json").exists()
    assert svc.get_clip("CAM_1")["exports"][0]["to"] == result["destination"]


def test_export_reports_what_is_missing(tmp_path):
    svc = service(tmp_path)
    _fake_clip(svc, "CAM_1")
    assert svc.export_clip("nope") == {"ok": False, "error": "no clip named nope"}
    error = svc.export_clip("CAM_1")["error"]                  # default type s3, nothing filled in
    assert "bucket" in error and "CLIPS_S3_SECRET_ACCESS_KEY (.env)" in error
    assert svc.get_clip("CAM_1")["exports"] == []
    assert svc.export_problem({"type": "ftp"}).startswith("unknown")


def test_export_to_s3_uses_bucket_prefix_and_content_type(tmp_path, monkeypatch):
    calls = []

    class Client:
        def upload_file(self, path, bucket, key, ExtraArgs=None):
            calls.append((os.path.basename(path), bucket, key, ExtraArgs))

    class FakeBoto:
        @staticmethod
        def client(kind, **kw):
            calls.append((kind, kw))
            return Client()

    import sys
    monkeypatch.setitem(sys.modules, "boto3", FakeBoto)
    svc = service(tmp_path, env={"CLIPS_S3_ACCESS_KEY_ID": "AK", "CLIPS_S3_SECRET_ACCESS_KEY": "SK"},
                  export={"type": "s3", "bucket": "b", "region": "ap-south-1", "prefix": "site/",
                          "access_key_id": "IGNORED", "secret_access_key": "IGNORED"})
    _fake_clip(svc, "CAM_1")
    result = svc.export_clip("CAM_1")
    assert result == {"ok": True, "destination": "s3://b/site/CAM_1.mp4"}
    assert calls[0] == ("s3", {"aws_access_key_id": "AK", "aws_secret_access_key": "SK",
                               "region_name": "ap-south-1", "endpoint_url": None})
    assert calls[1] == ("CAM_1.mp4", "b", "site/CAM_1.mp4", {"ContentType": "video/mp4"})
    assert calls[2] == ("CAM_1.json", "b", "site/CAM_1.json", {"ContentType": "application/json"})


def test_failed_export_is_reported_not_raised(tmp_path, monkeypatch, capsys):
    class FakeBoto:
        @staticmethod
        def client(kind, **kw):
            raise RuntimeError("no route to host")

    import sys
    monkeypatch.setitem(sys.modules, "boto3", FakeBoto)
    svc = service(tmp_path, env={"CLIPS_S3_ACCESS_KEY_ID": "AK", "CLIPS_S3_SECRET_ACCESS_KEY": "SECRETKEY"},
                  export={"type": "s3", "bucket": "b"})
    _fake_clip(svc, "CAM_1")
    result = svc.export_clip("CAM_1")
    assert result["ok"] is False and "no route" in result["error"]
    assert "SECRETKEY" not in capsys.readouterr().out
    assert svc.get_clip("CAM_1")["exports"] == []
