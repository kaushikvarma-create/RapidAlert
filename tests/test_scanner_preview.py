"""The live picture of a scanned channel: backend/scanner/preview.py, its process and its route.

No camera is involved: the route is driven with small stand-in processes, and
the real process is given a video file made here.
"""
from __future__ import annotations

import io
import json
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.scanner import Login, ScannerDeps, ScanRequest, build_router
from backend.scanner import preview as preview_module
from backend.scanner.api import PreviewResponse
from backend.scanner.preview import WORKER, Previews, preview_paths
from tests import scanner_fakes as fakes
from tests.scanner_fakes import HOST, PASSWORD
from tests.scanner_testkit import finished, install_local_only_guard, make_service
from tests.test_scanner_api import ADMIN, require_admin

ROOT = Path(__file__).resolve().parent.parent

# Says what it was told in its first "picture", then sends the given number of others.
TALKER = """
import json, struct, sys, time
order = sys.stdin.buffer.readline()
def send(data):
    sys.stdout.buffer.write(struct.pack(">I", len(data)) + data); sys.stdout.buffer.flush()
send(order)
for n in range({more}):
    send(b"p%d" % n)
time.sleep({hold})
"""


def talker(more: int = 2, hold: float = 0) -> tuple:
    return (sys.executable, "-c", TALKER.format(more=more, hold=hold))


def pictures(data: bytes) -> list:
    found, stream = [], io.BytesIO(data)
    while head := stream.read(4):
        found.append(stream.read(struct.unpack(">I", head)[0]))
    return found


@pytest.fixture(autouse=True)
def only_local_network(monkeypatch):
    install_local_only_guard(monkeypatch)


@pytest.fixture
def recorder():
    with fakes.FakeHikvisionRecorder() as device:
        yield device


def site(recorder, previews: Previews):
    """(client, address of the preview route) for a finished scan of the fake recorder."""
    service = make_service([recorder.port])
    app = FastAPI()
    app.include_router(build_router(service, require_admin, ScannerDeps(add_cameras=lambda items: []), previews))
    job_id = service.start(ScanRequest(targets=[HOST])).job_id
    device = finished(service, job_id)["devices"][0]
    assert device["channels"], device
    return TestClient(app), f"/api/scanner/scans/{job_id}/preview", device["channels"][0]


# ── which stream ─────────────────────────────────────────────────

@pytest.mark.parametrize("path, expected", [
    ("/Streaming/Channels/101", ["/Streaming/Channels/102", "/Streaming/Channels/101"]),
    ("/Streaming/Channels/3201", ["/Streaming/Channels/3202", "/Streaming/Channels/3201"]),
    ("/cam/realmonitor?channel=1&subtype=0", ["/cam/realmonitor?channel=1&subtype=1", "/cam/realmonitor?channel=1&subtype=0"]),
    ("/live/main?track=1", ["/live/main?track=1"]),
])
def test_the_small_stream_is_tried_first(path, expected):
    assert preview_paths(path) == expected


def test_a_login_is_written_so_that_it_cannot_change_the_address():
    login = Login("typed", "a@b", "p/w:@${X}")
    address = preview_module._address("10.0.0.9", 554, "/x", login)
    assert address == "rtsp://a%40b:p%2Fw%3A%40%24%7BX%7D@10.0.0.9:554/x"


# ── the route ────────────────────────────────────────────────────

def test_pictures_arrive_and_the_login_goes_only_to_the_process(recorder):
    previews = Previews(worker=talker())
    client, route, channel = site(recorder, previews)
    answer = client.get(route, params={"ip": HOST, "channel": channel["number"]}, headers=ADMIN)
    assert answer.status_code == 200
    order, *rest = pictures(answer.content)
    urls = json.loads(order)["urls"]
    assert urls[-1].endswith(channel["stream_path"]) and PASSWORD not in " ".join(previews.worker)
    assert rest == [b"p0", b"p1"]
    assert not previews.running


def test_it_needs_an_administrator_and_a_channel_of_the_scan(recorder):
    client, route, channel = site(recorder, Previews(worker=talker()))
    good = {"ip": HOST, "channel": channel["number"]}
    assert client.get(route, params=good).status_code == 401
    assert client.get(route, params={"ip": "10.1.2.3", "channel": 1}, headers=ADMIN).status_code == 404
    assert client.get(route, params={"ip": HOST, "channel": 999}, headers=ADMIN).status_code == 404
    assert client.get("/api/scanner/scans/none/preview", params=good, headers=ADMIN).status_code == 404


@pytest.mark.parametrize("worker, limit", [
    ((sys.executable, "-c", "pass"), 10.0),                          # ends without a picture
    ((sys.executable, "-c", "import time; time.sleep(60)"), 0.3),    # never sends one
])
def test_no_picture_is_said_in_plain_words_and_leaves_nothing_running(recorder, worker, limit):
    previews = Previews(worker=worker, first_picture_sec=limit)
    client, route, channel = site(recorder, previews)
    began = time.monotonic()
    answer = client.get(route, params={"ip": HOST, "channel": channel["number"]}, headers=ADMIN)
    assert answer.status_code == 502 and "No picture came" in answer.json()["detail"]
    assert time.monotonic() - began < 10 and not previews.running


def test_a_stream_that_goes_silent_ends(recorder, monkeypatch):
    monkeypatch.setattr(preview_module, "NEXT_PICTURE_SEC", 0.3)
    previews = Previews(worker=talker(more=0, hold=60))
    client, route, channel = site(recorder, previews)
    began = time.monotonic()
    answer = client.get(route, params={"ip": HOST, "channel": channel["number"]}, headers=ADMIN)
    assert len(pictures(answer.content)) == 1
    assert time.monotonic() - began < 10 and not previews.running


def test_only_a_few_at_once(recorder):
    previews = Previews(worker=talker())
    client, route, channel = site(recorder, previews)
    previews.running.update(object() for _ in range(preview_module.MAX_PREVIEWS))
    answer = client.get(route, params={"ip": HOST, "channel": channel["number"]}, headers=ADMIN)
    assert answer.status_code == 409


def test_a_page_that_leaves_ends_the_process():
    import asyncio

    async def run():
        previews = Previews(worker=talker(more=100000, hold=60))

        async def here():
            return False

        preview = await previews.open(HOST, 554, "/x", None, here)
        process, response = preview._process, PreviewResponse(preview)
        messages = 0

        async def send(message):
            nonlocal messages
            messages += 1

        async def receive():
            await asyncio.sleep(0.2)
            return {"type": "http.disconnect"}

        await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send), 10)
        await asyncio.wait_for(process.wait(), 10)
        assert messages > 1 and process.returncode != 0 and not previews.running
        await asyncio.sleep(0.05)
        assert not previews.ending

        async def left():
            return True

        with pytest.raises(preview_module.NoPicture):
            await Previews(worker=(sys.executable, "-c", "import time; time.sleep(60)")).open(HOST, 554, "/x", None, left)

    asyncio.run(run())


# ── the real process ─────────────────────────────────────────────

def test_the_process_turns_a_video_into_small_pictures(tmp_path):
    cv2 = pytest.importorskip("cv2")
    import numpy as np

    video = tmp_path / "wide.avi"
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"MJPG"), 10, (1280, 720))
    for shade in range(10):
        writer.write(np.full((720, 1280, 3), shade * 20, np.uint8))
    writer.release()
    order = {"urls": [str(tmp_path / "missing.avi"), str(video)], "width": 640, "fps": 1000, "limit_sec": 20}
    done = subprocess.run(WORKER, cwd=ROOT, input=json.dumps(order).encode() + b"\n", capture_output=True, timeout=60)
    found = pictures(done.stdout)
    assert done.returncode == 0 and found
    assert cv2.imdecode(np.frombuffer(found[0], np.uint8), 1).shape == (360, 640, 3)
    order["urls"] = order["urls"][:1]
    none = subprocess.run(WORKER, cwd=ROOT, input=json.dumps(order).encode() + b"\n", capture_output=True, timeout=60)
    assert none.returncode == 1 and none.stdout == b""
