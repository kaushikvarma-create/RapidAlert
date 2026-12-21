"""The scanner's web routes and the rules for adding a scanned camera.

The application is not imported: the routes are mounted on a bare FastAPI app
built from build_router() with fake dependencies. Devices are fakes on
127.0.0.1 (tests/scanner_fakes.py).
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from backend.core import env as env_file
from backend.scanner import Login, ScannerDeps, ScanService, build_router
from backend.scanner import api as scanner_api
from backend.scanner.api import (
    add_scanned_cameras,
    clean_camera_name,
    known_cameras,
    split_stream_address,
    stream_address,
)
from backend.scanner.http import DeviceHttp
from backend.scanner.models import ScanContext, ScanJob, ScanRequest
from backend.scanner.settings import load as load_scanner_settings
from backend.scanner.vendors import read_device
from tests import scanner_fakes as fakes
from tests.scanner_fakes import HOST, PASSWORD, USERNAME, WRONG_PASSWORD
from tests.scanner_testkit import (
    STORED_LABEL,
    in_phase,
    install_local_only_guard,
    make_service,
    no_ip_reader,
    stored_login,
)

ADMIN = {"x-admin-token": "let-me-in"}
PLACEHOLDER = "${CAMERA_USERNAME}:${CAMERA_PASSWORD}"
SLOW = {"http_read_timeout_sec": 20.0, "device_deadline_sec": 30.0, "overall_deadline_sec": 60.0}


@pytest.fixture(autouse=True)
def only_local_network(monkeypatch):
    install_local_only_guard(monkeypatch)


# ── fakes for what the application supplies ──────────────────────

class FakeCameras:
    """Behaves like the camera manager where it matters here: update_camera adds, or replaces a same-named camera."""

    def __init__(self, cameras: Optional[List[Dict[str, Any]]] = None) -> None:
        self.cameras = [dict(camera) for camera in cameras or []]
        self.updates: List[Dict[str, Any]] = []

    def get_config(self) -> List[Dict[str, Any]]:
        return [dict(camera) for camera in self.cameras]

    def update_camera(self, camera: Dict[str, Any]) -> None:
        self.updates.append(dict(camera))
        existing = next((item for item in self.cameras if item["name"] == camera["name"]), None)
        if existing is not None:
            existing.update(camera)
        else:
            self.cameras.append(dict(camera))


class Glue:
    """What backend/main.py does around add_scanned_cameras: save once, tell the pages once."""

    def __init__(self, cameras: FakeCameras) -> None:
        self.cameras = cameras
        self.persists = 0
        self.broadcasts = 0
        self.logins_asked: List[tuple] = []
        self.calls = 0

    def placeholder_for(self, username: str, password: str) -> str:
        self.logins_asked.append((username, password))
        return PLACEHOLDER

    async def add_cameras(self, requests: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        self.calls += 1
        outcomes, added = add_scanned_cameras(requests, self.cameras, self.placeholder_for)
        if added:
            self.persists += 1
            self.broadcasts += 1
        return outcomes


def require_admin(x_admin_token: Optional[str] = Header(None)) -> str:
    if x_admin_token != ADMIN["x-admin-token"]:
        raise HTTPException(status_code=401, detail="Administrator sign-in is needed.")
    return "admin"


class Site:
    """A service, its routes on a bare app, and a client that records every answer it gets."""

    def __init__(self, service: ScanService, cameras: Optional[FakeCameras] = None) -> None:
        self.service = service
        self.cameras = cameras or FakeCameras()
        self.glue = Glue(self.cameras)
        self.app = FastAPI()
        self.app.include_router(build_router(service, require_admin, ScannerDeps(add_cameras=self.glue.add_cameras)))
        self.client = TestClient(self.app)
        self.bodies: List[str] = []

    def get(self, path: str, **options: Any):
        return self._seen(self.client.get(path, headers=options.pop("headers", ADMIN), **options))

    def post(self, path: str, body: Any = None, **options: Any):
        return self._seen(self.client.post(path, json=body, headers=options.pop("headers", ADMIN), **options))

    def _seen(self, response):
        self.bodies.append(response.text)
        return response

    def start(self, **body: Any) -> str:
        body.setdefault("targets", [HOST])
        response = self.post("/api/scanner/scans", body)
        assert response.status_code == 202, response.text
        assert list(response.json()) == ["job_id"]
        return response.json()["job_id"]

    def job(self, job_id: str) -> Dict[str, Any]:
        response = self.get(f"/api/scanner/scans/{job_id}")
        assert response.status_code == 200, response.text
        return response.json()

    def done(self, job_id: str, timeout: float = 15.0) -> Dict[str, Any]:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            job = self.job(job_id)
            if job["state"] != "running":
                return job
            time.sleep(0.02)
        raise AssertionError("the scan did not end in time")

    def add(self, job_id: str, *items: Dict[str, Any]) -> List[Dict[str, Any]]:
        response = self.post(f"/api/scanner/scans/{job_id}/add", {"items": list(items)})
        assert response.status_code == 200, response.text
        return response.json()["results"]


def scanned_recorder(recorder, cameras: Optional[FakeCameras] = None, **start: Any):
    """A site with one finished scan of the fake recorder."""
    site = Site(make_service([recorder.port]), cameras)
    job_id = site.start(**start)
    job = site.done(job_id)
    assert job["devices"][0]["state"] == "read", job
    return site, job_id


def item(channel: int, name: str, ip: str = HOST) -> Dict[str, Any]:
    return {"ip": ip, "channel": channel, "name": name}


# ── admin only ───────────────────────────────────────────────────

def test_every_route_needs_an_administrator():
    site = Site(make_service())
    for method, path in [("get", "/api/scanner/networks"), ("post", "/api/scanner/scans"),
                         ("get", "/api/scanner/scans/abc"), ("post", "/api/scanner/scans/abc/cancel"),
                         ("post", "/api/scanner/scans/abc/add")]:
        response = getattr(site.client, method)(path)
        assert response.status_code == 401, (method, path)
    assert site.service.running_job() is None


def test_the_old_routes_are_gone():
    site = Site(make_service())
    assert site.get("/api/scanner/subnet").status_code == 404
    assert site.post("/api/scanner/scan", {}).status_code in (404, 405)


# ── networks, start, poll ────────────────────────────────────────

def test_networks_route():
    answer = Site(make_service()).get("/api/scanner/networks").json()
    assert answer["limit"] == 4096
    assert [network["cidr"] for network in answer["networks"]] == ["10.9.8.0/24", "10.9.4.0/22"]
    assert set(answer["networks"][0]) == {"cidr", "interface", "source", "addresses", "selected"}


def test_start_poll_done_gives_the_job_in_the_agreed_shape():
    with fakes.FakeHikvisionRecorder() as recorder:
        site = Site(make_service([recorder.port]))
        job = site.done(site.start())
    assert set(job) == {"job_id", "state", "phase", "started_at", "elapsed_sec", "deadline_sec", "progress",
                        "summary", "warnings", "devices"}
    assert job["state"] == "done"
    assert set(job["progress"]) == {"hosts_total", "hosts_swept", "devices_found", "devices_identified",
                                    "devices_read", "devices_to_read"}
    assert set(job["summary"]) == {"recorders", "cameras", "channels", "online", "already_added", "need_attention"}
    device = job["devices"][0]
    assert set(device) == {"ip", "kind", "vendor", "model", "name", "name_source", "http_port", "https",
                           "rtsp_port", "found_by", "state", "message", "login_label", "behind_recorder",
                           "channels"}
    assert set(device["channels"][0]) == {"number", "name", "name_source", "suggested_name", "online", "codec",
                                          "resolution", "stream_path", "camera_ip", "configured_as"}
    assert device["login_label"] == STORED_LABEL and len(device["channels"]) == 5


def test_unknown_job_is_404():
    site = Site(make_service())
    assert site.get("/api/scanner/scans/nope").status_code == 404
    assert site.post("/api/scanner/scans/nope/cancel", {}).status_code == 404
    assert site.post("/api/scanner/scans/nope/add", {"items": [item(1, "A")]}).status_code == 404


def test_second_start_is_409_with_the_running_job_and_cancel_ends_it():
    with fakes.SilentHost() as silent:
        site = Site(make_service([silent.port], settings=SLOW))
        job_id = site.start()
        assert in_phase(site.service, job_id, "identify")
        again = site.post("/api/scanner/scans", {"targets": [HOST]})
        assert again.status_code == 409
        assert again.json() == {"detail": "A scan is already running.", "job_id": job_id}
        # Cameras cannot be added from a scan that is still changing.
        assert site.post(f"/api/scanner/scans/{job_id}/add", {"items": [item(1, "A")]}).status_code == 409
        running = site.job(job_id)
        assert running["state"] == "running" and running["devices"][0]["ip"] == HOST      # partial result
        cancelled = site.post(f"/api/scanner/scans/{job_id}/cancel", {})
        assert cancelled.status_code == 200 and cancelled.json()["job_id"] == job_id
        job = site.done(job_id, timeout=5.0)
    assert job["state"] == "cancelled"
    assert site.done(site.start())["state"] == "done"                                     # free again


def test_closing_the_application_cancels_a_running_scan():
    with fakes.SilentHost() as silent:
        site = Site(make_service([silent.port], settings=SLOW))
        with site.client:                                           # runs the application's start and stop
            job_id = site.start()
            assert in_phase(site.service, job_id, "identify")
        assert site.service.wait(job_id, 5.0)
        assert site.service.get(job_id).state == "cancelled"


# ── refused requests ─────────────────────────────────────────────

@pytest.mark.parametrize("body, words", [
    ({"targets": ["not-an-address"]}, "not an address"),
    ({"targets": ["10.0.0.0/8"]}, "at most 4096"),
    ({"targets": [HOST], "password": PASSWORD}, "without a user name"),
    ({"targets": [HOST], "username": "  ", "password": PASSWORD}, "without a user name"),
    ({"targets": [HOST], "username": USERNAME}, "without a password"),
    ({"targets": [HOST], "read_cameras": "sometimes"}, "read_cameras"),
    ({"targets": [HOST], "password": 12345678}, "must be text"),
    ({"targets": [HOST], "username": USERNAME, "password": [PASSWORD]}, "must be text"),
    ({"targets": [1, 2]}, "Targets must be a list"),
    ({"targets": ["10.9.8.1"] * 300}, "Too many targets"),
    ([PASSWORD], "JSON object"),
])
def test_bad_start_requests_are_422_with_a_plain_sentence(body, words):
    site = Site(make_service())
    response = site.post("/api/scanner/scans", body)
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, str) and words in detail
    assert PASSWORD not in response.text and "12345678" not in response.text
    assert site.service.running_job() is None


def test_no_targets_and_no_network_is_422():
    response = Site(make_service(ip_reader=no_ip_reader)).post("/api/scanner/scans", {})
    assert response.status_code == 422 and "Type an address" in response.json()["detail"]
    empty = Site(make_service(ip_reader=no_ip_reader)).client.post("/api/scanner/scans", headers=ADMIN)
    assert empty.status_code == 422                                 # no body at all means: scan my networks


def test_a_password_typed_into_the_target_field_is_not_repeated():
    site = Site(make_service())
    response = site.post("/api/scanner/scans", {"targets": [f"{PASSWORD}@10.9.8.1"], "username": USERNAME,
                                                "password": PASSWORD})
    assert response.status_code == 422 and PASSWORD not in response.text


@pytest.mark.parametrize("body", [None, {}, {"items": []}, {"items": "all"}, [item(1, "A")],
                                  {"items": [item(1, "A")] * 1025}])
def test_bad_add_requests_are_422(body):
    with fakes.FakeHikvisionRecorder() as recorder:
        site, job_id = scanned_recorder(recorder)
        response = site.post(f"/api/scanner/scans/{job_id}/add", body)
    assert response.status_code == 422 and isinstance(response.json()["detail"], str)
    assert site.glue.calls == 0


# ── adding cameras from a job ────────────────────────────────────

def test_added_cameras_get_the_address_with_a_placeholder_saved_once_and_announced_once():
    with fakes.FakeHikvisionRecorder() as recorder:
        site, job_id = scanned_recorder(recorder)
        results = site.add(job_id, item(1, "Gate 1"), item(3, "Store"), item(4, "Dock_Yard"))
        job = site.job(job_id)
    assert [(r["ip"], r["channel"], r["name"], r["status"], r["detail"]) for r in results] == [
        (HOST, 1, "Gate_1", "added", ""), (HOST, 3, "Store", "added", ""), (HOST, 4, "Dock_Yard", "added", "")]
    assert all(set(result) == {"ip", "channel", "name", "status", "detail"} for result in results)
    assert site.cameras.updates == [
        {"name": "Gate_1", "url": f"rtsp://{PLACEHOLDER}@{HOST}:554/Streaming/Channels/101", "enabled": True},
        {"name": "Store", "url": f"rtsp://{PLACEHOLDER}@{HOST}:554/Streaming/Channels/301", "enabled": True},
        {"name": "Dock_Yard", "url": f"rtsp://{PLACEHOLDER}@{HOST}:554/Streaming/Channels/401", "enabled": True},
    ]
    assert (site.glue.calls, site.glue.persists, site.glue.broadcasts) == (1, 1, 1)
    assert site.glue.logins_asked == [(USERNAME, PASSWORD)]         # one look-up for the login, not one per camera
    # The job remembers what was added, for a page that reloads.
    channels = {channel["number"]: channel["configured_as"] for channel in job["devices"][0]["channels"]}
    assert channels == {1: "Gate_1", 2: None, 3: "Store", 4: "Dock_Yard", 5: None}


def test_typed_login_of_the_scan_is_the_login_of_the_added_camera():
    with fakes.FakeHikvisionRecorder(password="typed-Pass-99") as recorder:
        site, job_id = scanned_recorder(recorder, username=USERNAME, password="typed-Pass-99")
        assert site.add(job_id, item(2, "Yard"))[0]["status"] == "added"
    assert site.glue.logins_asked == [(USERNAME, "typed-Pass-99")]
    assert "typed-Pass-99" not in json.dumps(site.cameras.updates) and "typed-Pass-99" not in " ".join(site.bodies)


def test_same_stream_is_exists_and_same_name_is_name_taken_and_nothing_is_overwritten():
    before = [
        # The same stream as channel 1, written differently (other case, percent-encoded, another login).
        {"name": "Front", "url": f"rtsp://other:login@{HOST}:554/streaming/channels/1%301", "enabled": True},
        {"name": "Yard", "url": "rtsp://10.9.8.99:554/Streaming/Channels/101", "enabled": False,
         "normal_context": "trucks all day"},
    ]
    with fakes.FakeHikvisionRecorder() as recorder:
        site, job_id = scanned_recorder(recorder, FakeCameras(before))
        results = site.add(job_id, item(1, "Gate"), item(2, "Yard"), item(3, "yard"))
        job = site.job(job_id)
    assert [result["status"] for result in results] == ["exists", "name_taken", "name_taken"]
    assert "'Front'" in results[0]["detail"] and "'Yard'" in results[1]["detail"]
    assert site.cameras.updates == [] and site.cameras.get_config() == before          # nothing was touched
    assert (site.glue.persists, site.glue.broadcasts) == (0, 0)                        # nothing to save or announce
    assert job["devices"][0]["channels"][0]["configured_as"] == "Front"


def test_the_scan_itself_marks_what_is_already_a_camera():
    known = [{"name": "Front", "host": HOST, "port": 554, "path": "/Streaming/Channels/101", "login_label": None}]
    with fakes.FakeHikvisionRecorder() as recorder:
        site = Site(make_service([recorder.port], known=known))
        job = site.done(site.start())
    first = job["devices"][0]["channels"][0]
    assert first["configured_as"] == "Front" and first["suggested_name"] == "Front"
    assert job["summary"]["already_added"] == 1


def test_one_request_cannot_add_the_same_name_or_stream_twice():
    with fakes.FakeHikvisionRecorder() as recorder:
        site, job_id = scanned_recorder(recorder)
        results = site.add(job_id, item(1, "Gate"), item(2, "GATE"), item(1, "Other"), item(5, "Gate 5"))
    assert [result["status"] for result in results] == ["added", "name_taken", "exists", "added"]
    assert [camera["name"] for camera in site.cameras.cameras] == ["Gate", "Gate_5"]
    assert (site.glue.persists, site.glue.broadcasts) == (1, 1)


def test_adding_again_after_a_reload_is_exists_not_a_second_camera():
    with fakes.FakeHikvisionRecorder() as recorder:
        site, job_id = scanned_recorder(recorder)
        assert site.add(job_id, item(1, "Gate"))[0]["status"] == "added"
        again = site.add(job_id, item(1, "Gate"), item(1, "Gate_again"))
    assert [result["status"] for result in again] == ["exists", "exists"]
    assert len(site.cameras.cameras) == 1 and site.glue.persists == 1


def test_items_that_cannot_be_added_say_why():
    with fakes.FakeHikvisionRecorder() as recorder:
        site, job_id = scanned_recorder(recorder)
        results = site.add(job_id, item(99, "A"), item(1, "B", ip="10.9.8.200"), item(1, "###"), item(1, ""),
                           {"ip": HOST, "name": "C"}, {"ip": HOST, "channel": True, "name": "D"}, "nonsense",
                           {"ip": HOST, "channel": "2", "name": "E"})
    assert [result["status"] for result in results] == ["not_found", "not_found", "invalid", "invalid", "invalid",
                                                        "invalid", "invalid", "added"]
    assert all(result["detail"] for result in results[:-1])
    assert [camera["name"] for camera in site.cameras.cameras] == ["E"]


def test_a_device_that_was_not_read_cannot_be_added():
    with fakes.FakeHikvisionRecorder() as recorder:
        site = Site(make_service([recorder.port], logins=[stored_login(WRONG_PASSWORD)]))
        job_id = site.start()
        job = site.done(job_id)
        assert job["devices"][0]["state"] == "login_rejected"
        results = site.add(job_id, item(1, "Gate"))
    assert results[0]["status"] == "not_found" and site.glue.calls == 0


def test_a_camera_behind_a_recorder_is_added_through_the_recorder():
    with fakes.FakeHikvisionRecorder() as recorder:
        site, job_id = scanned_recorder(recorder)
        job = site.service.get(job_id)
        device = job.device(HOST)
        device.behind_recorder = {"ip": "10.9.8.5", "channel": 7, "name": "Gate"}
        results = site.add(job_id, item(1, "Gate"))
    assert results[0]["status"] == "invalid" and "channel 7 of the recorder at 10.9.8.5" in results[0]["detail"]
    assert site.glue.calls == 0


def test_a_failing_add_callback_is_a_500_without_the_text_of_the_fault(capsys):
    def add_cameras(_requests):
        raise RuntimeError(f"disk full while writing rtsp://{USERNAME}:{PASSWORD}@{HOST}/x")

    with fakes.FakeHikvisionRecorder() as recorder:
        service = make_service([recorder.port])
        app = FastAPI()
        app.include_router(build_router(service, require_admin, ScannerDeps(add_cameras=add_cameras)))
        client = TestClient(app, raise_server_exceptions=False)
        job_id = client.post("/api/scanner/scans", json={"targets": [HOST]}, headers=ADMIN).json()["job_id"]
        assert service.wait(job_id, 10.0)
        response = client.post(f"/api/scanner/scans/{job_id}/add", json={"items": [item(1, "Gate")]}, headers=ADMIN)
    assert response.status_code == 500 and "RuntimeError" in response.json()["detail"]
    printed = capsys.readouterr().out
    assert PASSWORD not in response.text and PASSWORD not in printed
    assert "adding cameras" in printed and "disk full" in printed  # the fault is in the log, password blanked


def test_a_plain_function_works_as_add_callback_too():
    cameras = FakeCameras()

    def add_cameras(requests):
        return add_scanned_cameras(requests, cameras, lambda _user, _password: PLACEHOLDER)[0]

    with fakes.FakeHikvisionRecorder() as recorder:
        service = make_service([recorder.port])
        app = FastAPI()
        app.include_router(build_router(service, require_admin, ScannerDeps(add_cameras=add_cameras)))
        client = TestClient(app)
        job_id = client.post("/api/scanner/scans", json={"targets": [HOST]}, headers=ADMIN).json()["job_id"]
        assert service.wait(job_id, 10.0)
        response = client.post(f"/api/scanner/scans/{job_id}/add", json={"items": [item(1, "Gate")]}, headers=ADMIN)
    assert response.json()["results"][0]["status"] == "added" and len(cameras.cameras) == 1


# ── no login ever leaves ─────────────────────────────────────────

def test_the_password_is_in_no_answer_and_in_no_printed_line(capsys):
    with fakes.FakeHikvisionRecorder() as recorder:
        site = Site(make_service([recorder.port], logins=[stored_login(WRONG_PASSWORD)]))
        # Stored (wrong) login: refused once. Then the same device with a typed login.
        refused = site.done(site.start())
        assert refused["devices"][0]["state"] == "login_rejected"
        job_id = site.start(username=USERNAME, password=PASSWORD)
        site.done(job_id)
        site.add(job_id, item(1, "Gate"), item(1, "Gate"), item(77, "Nothing"))
        site.post(f"/api/scanner/scans/{job_id}/cancel", {})
        site.post("/api/scanner/scans", {"targets": ["nonsense"], "username": USERNAME, "password": PASSWORD})
        site.post("/api/scanner/scans", {"targets": [HOST], "password": PASSWORD})
        site.get("/api/scanner/networks")
        site.job(job_id)
    printed = capsys.readouterr()
    everything = "\n".join([*site.bodies, printed.out, printed.err, json.dumps(site.cameras.updates)])
    assert len(site.bodies) >= 9 and "[Scanner]" in printed.out
    assert PASSWORD not in everything and WRONG_PASSWORD not in everything
    assert f"{USERNAME}:" not in everything                         # no address with a login anywhere
    assert recorder.auth_failures == 1                              # the wrong login was tried exactly once


# ── the rules for adding, without any web framework around them ──

def request(name: str, channel: int = 1, host: str = "10.9.8.5", login: Optional[Login] = None,
            **changes: Any) -> Dict[str, Any]:
    base = {"ip": host, "channel": channel, "name": name, "host": host, "port": 554,
            "path": f"/Streaming/Channels/{channel}01", "login": login}
    base.update(changes)
    return base


def test_add_scanned_cameras_statuses_and_count():
    cameras = FakeCameras([{"name": "Lobby", "url": "rtsp://10.9.8.5:554/Streaming/Channels/101"},
                           {"name": "Old_clip", "url": "/data/clip.mp4"}])     # no stream: only its name counts
    login = Login(STORED_LABEL, USERNAME, PASSWORD)
    outcomes, added = add_scanned_cameras(
        [request("Hall", 1), request("Lobby", 2), request("old CLIP", 3), request("Stairs", 4, login=login),
         request("", 5), request("Roof", 6, port=0), request("Roof", 6, path="no-slash"),
         request("Roof", 6, host="")],
        cameras, lambda user, password: PLACEHOLDER)
    assert [outcome["status"] for outcome in outcomes] == ["exists", "name_taken", "name_taken", "added",
                                                           "invalid", "invalid", "invalid", "invalid"]
    assert added == 1 and outcomes[0]["configured_as"] == "Lobby" and outcomes[3]["configured_as"] == "Stairs"
    assert cameras.updates == [{"name": "Stairs", "enabled": True,
                                "url": f"rtsp://{PLACEHOLDER}@10.9.8.5:554/Streaming/Channels/401"}]


def test_a_device_without_login_gives_an_address_without_login():
    cameras = FakeCameras()
    asked: List[tuple] = []
    outcomes, added = add_scanned_cameras([request("Open", 1)], cameras,
                                          lambda user, password: asked.append((user, password)) or PLACEHOLDER)
    assert added == 1 and asked == []
    assert cameras.updates[0]["url"] == "rtsp://10.9.8.5:554/Streaming/Channels/101"


def test_names_that_would_share_a_live_view_address_count_as_taken():
    cameras = FakeCameras([{"name": "Gate-1", "url": "rtsp://10.9.8.7:554/a"}])
    slug = lambda name: "".join(char if char.isalnum() else "_" for char in name.lower())    # noqa: E731
    outcomes, added = add_scanned_cameras([request("Gate_1"), request("Gate 2", 2)], cameras,
                                          lambda user, password: PLACEHOLDER, name_key=slug)
    assert [outcome["status"] for outcome in outcomes] == ["name_taken", "added"] and added == 1
    assert "'Gate-1'" in outcomes[0]["detail"]


def test_the_camera_entry_is_made_by_the_callers_function():
    cameras = FakeCameras()
    add_scanned_cameras([request("Hall")], cameras, lambda user, password: PLACEHOLDER,
                        new_camera=lambda name, url: {"name": name, "url": url, "priority": "normal"})
    assert cameras.updates == [{"name": "Hall", "url": "rtsp://10.9.8.5:554/Streaming/Channels/101",
                                "priority": "normal"}]


def test_one_failing_camera_does_not_cost_the_others_and_its_fault_text_is_not_passed_on():
    cameras = FakeCameras()
    login = Login("typed login", USERNAME, PASSWORD)

    def placeholder_for(user: str, password: str) -> str:
        raise OSError(f"cannot write the login {user}:{password}")

    outcomes, added = add_scanned_cameras([request("Hall", 1, login=login), request("Open", 2)], cameras,
                                          placeholder_for)
    assert [outcome["status"] for outcome in outcomes] == ["failed", "added"] and added == 1
    assert "OSError" in outcomes[0]["detail"] and PASSWORD not in json.dumps(outcomes)
    assert [camera["name"] for camera in cameras.cameras] == ["Open"]


def test_add_requests_never_show_their_login_when_printed():
    with fakes.FakeHikvisionRecorder() as recorder:
        site, job_id = scanned_recorder(recorder)
        _results, requests = scanner_api.prepare_add(site.service.get(job_id), [item(1, "Gate")])
    assert requests[0][1]["login"] == Login(STORED_LABEL, USERNAME, PASSWORD)
    assert PASSWORD not in repr(requests) and PASSWORD not in str(requests)


def test_stream_addresses_are_taken_apart_and_put_together():
    parts = split_stream_address("rtsp://view%40er:p%40ss%2Fword@10.9.8.5:8554/Streaming/Channels/101?x=1")
    assert parts == {"host": "10.9.8.5", "port": 8554, "path": "/Streaming/Channels/101?x=1",
                     "username": "view@er", "password": "p@ss/word"}
    assert split_stream_address("rtsp://10.9.8.5/live")["port"] == 554
    assert split_stream_address("rtsp://10.9.8.5")["path"] == "/"
    for other in ("/data/clip.mp4", "http://10.9.8.5/video", "rtsp://10.9.8.5:notaport/x", "", None, 7):
        assert split_stream_address(other) is None
    assert stream_address("10.9.8.5", 554, "/a/b") == "rtsp://10.9.8.5:554/a/b"
    assert stream_address("10.9.8.5", 554, "a", PLACEHOLDER) == f"rtsp://{PLACEHOLDER}@10.9.8.5:554/a"
    assert stream_address("fd00::5", 554, "/a") == "rtsp://[fd00::5]:554/a"


def test_known_cameras_name_the_stored_login_and_never_an_unset_placeholder():
    logins = [Login("stored login 1", "viewer", "p@ss word"), Login("stored login 2", "guard", "second")]
    configs = [
        {"name": "A", "url": "rtsp://viewer:p%40ss%20word@10.9.8.5:554/Streaming/Channels/101"},
        {"name": "B", "url": "rtsp://guard:second@10.9.8.6/live"},
        {"name": "C", "url": "rtsp://someone:else@10.9.8.7:554/live"},
        {"name": "D", "url": "rtsp://${CAMERA_USERNAME}:${CAMERA_PASSWORD}@10.9.8.8:554/live"},
        {"name": "E", "url": "rtsp://10.9.8.9:554/live"},
        {"name": "F", "url": "/data/clip.mp4"},
        {"name": "", "url": "rtsp://10.9.8.10:554/live"},
    ]
    cameras = known_cameras(configs, logins)
    assert [(camera["name"], camera["host"], camera["port"], camera["login_label"]) for camera in cameras] == [
        ("A", "10.9.8.5", 554, "stored login 1"), ("B", "10.9.8.6", 554, "stored login 2"),
        ("C", "10.9.8.7", 554, None), ("D", "10.9.8.8", 554, None), ("E", "10.9.8.9", 554, None)]
    assert all(set(camera) == {"name", "host", "port", "path", "login_label"} for camera in cameras)


def test_camera_names_are_cleaned_like_suggested_names():
    assert clean_camera_name("  Front Gate #2 ") == "Front_Gate_2"
    assert clean_camera_name("Склад №2") == "Склад_2"
    for unusable in ("", "   ", "###", None, 5):
        assert clean_camera_name(unusable) is None


# ── with the real .env module: a typed login is stored as a new pair ──

def test_a_typed_login_ends_up_in_env_and_only_its_placeholder_in_the_saved_address(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    monkeypatch.setattr(env_file, "ENV_PATH", path)
    for number in range(1, 4):
        for name in env_file.camera_login_names(number):
            monkeypatch.delenv(name, raising=False)
    env_file.set_values({"CAMERA_USERNAME": "viewer", "CAMERA_PASSWORD": "first%21"})
    cameras = FakeCameras()
    stored = Login("stored login 1", "viewer", "first!")
    typed = Login("typed login", "guard", "p@ss/w:rd")
    outcomes, added = add_scanned_cameras(
        [request("Hall", 1, login=stored), request("Yard", 2, login=typed), request("Roof", 3, login=typed)],
        cameras, env_file.login_placeholder)
    assert added == 3 and [outcome["status"] for outcome in outcomes] == ["added"] * 3
    urls = [camera["url"] for camera in cameras.updates]
    assert urls == ["rtsp://${CAMERA_USERNAME}:${CAMERA_PASSWORD}@10.9.8.5:554/Streaming/Channels/101",
                    "rtsp://${CAMERA_USERNAME_2}:${CAMERA_PASSWORD_2}@10.9.8.5:554/Streaming/Channels/201",
                    "rtsp://${CAMERA_USERNAME_2}:${CAMERA_PASSWORD_2}@10.9.8.5:554/Streaming/Channels/301"]
    # What the streams get (expand) carries the login percent-encoded; what is saved (hide_login) does not.
    full = env_file.expand(urls[1])
    assert full == "rtsp://guard:p%40ss%2Fw%3Ard@10.9.8.5:554/Streaming/Channels/201"
    assert env_file.hide_login(full) == urls[1]
    assert env_file.camera_logins() == [("stored login 1", "viewer", "first!"),
                                        ("stored login 2", "guard", "p@ss/w:rd")]
    # The scanner then recognises that camera's login by its label.
    assert known_cameras([{"name": "Yard", "url": full}],
                         [Login(*login) for login in env_file.camera_logins()])[0]["login_label"] == "stored login 2"


# ══════════════════════════════════════════════════════════════════
#  Cases found in review
# ══════════════════════════════════════════════════════════════════

# ── a device cannot make the system fill a stored value into an address ──

@pytest.mark.parametrize("path", ["/live/${WHATSAPP_ACCESS_TOKEN}", "/live?x=${S3_SECRET_ACCESS_KEY}",
                                  "/${CAMERA_PASSWORD}/main", "/live/a b", "/live/a\r\nX: y"])
def test_a_stream_path_that_names_a_stored_value_cannot_be_added(path):
    cameras = FakeCameras()
    login = Login(STORED_LABEL, USERNAME, PASSWORD)
    outcomes, added = add_scanned_cameras([request("Hall", 1, login=login, path=path), request("Yard", 2)], cameras,
                                          lambda user, password: PLACEHOLDER)
    assert [outcome["status"] for outcome in outcomes] == ["invalid", "added"] and added == 1
    assert [camera["name"] for camera in cameras.cameras] == ["Yard"]
    assert "${" not in outcomes[0]["detail"]


@pytest.mark.parametrize("host", ["${HOTSPOT_PASSWORD}", "10.9.8.5/x@10.9.8.6", "10.9.8.5 ", "a b"])
def test_a_host_that_is_no_address_cannot_be_added(host):
    cameras = FakeCameras()
    outcomes, added = add_scanned_cameras([request("Hall", 1, host=host.strip() if host.endswith(" ") else host)],
                                          cameras, lambda user, password: PLACEHOLDER)
    if host.endswith(" "):
        assert added == 1                                           # blanks around an address are only trimmed
    else:
        assert outcomes[0]["status"] == "invalid" and added == 0 and cameras.updates == []


def test_only_the_login_placeholder_of_a_built_address_can_name_a_stored_value():
    assert stream_address("10.9.8.5", 554, "/a", PLACEHOLDER).count("${") == PLACEHOLDER.count("${")
    for host, path in (("10.9.8.5", "/live/${TOKEN}"), ("${HOST}", "/a")):
        with pytest.raises(ValueError):
            stream_address(host, 554, path, PLACEHOLDER)


def test_a_device_that_names_a_stored_value_in_its_stream_address_cannot_get_it_filled_in():
    """The whole way: an ONVIF device hands out such an address, the scan reads it, the operator adds the
    channel. Nothing may reach the camera list, where the application fills in every ${NAME} it finds."""
    login = Login(STORED_LABEL, USERNAME, PASSWORD)
    scan_settings = load_scanner_settings({})
    with fakes.FakeOnvif(stream_path="/live/${WHATSAPP_ACCESS_TOKEN}") as camera:
        job = ScanJob("job", ScanRequest(), 30.0)
        job.remember_login(login)
        found = job.add_device(HOST, "ws-discovery")
        found.http_port, found.onvif_urls = camera.port, [camera.device_service]
        with DeviceHttp.for_device(found, login=login, settings=scan_settings) as http:
            read_device(found, http, ScanContext(scan_settings))
    assert found.state == "read" and found.channels[0].stream_path == "/live/${WHATSAPP_ACCESS_TOKEN}"
    job.finish("done")
    _results, requests = scanner_api.prepare_add(job, [item(1, "Lobby")])
    cameras = FakeCameras()
    outcomes, added = add_scanned_cameras([entry for _index, entry in requests], cameras,
                                          lambda user, password: PLACEHOLDER)
    assert [outcome["status"] for outcome in outcomes] == ["invalid"] and added == 0
    assert cameras.updates == [] and cameras.cameras == []


# ── a stored login with a raw '/', '?' or '#' ────────────────────

@pytest.mark.parametrize("password", ["pa/ss", "p#ss", "p?ss", "/abc", "a/b?c#d"])
def test_a_camera_whose_stored_login_holds_a_raw_separator_is_still_known(password):
    url = f"rtsp://viewer:{password}@10.9.8.8:554/Streaming/Channels/101"
    assert split_stream_address(url) == {"host": "10.9.8.8", "port": 554, "path": "/Streaming/Channels/101",
                                         "username": "viewer", "password": password}
    logins = [Login("stored login 1", "viewer", password)]
    assert known_cameras([{"name": "Gate", "url": url}], logins) == [
        {"name": "Gate", "host": "10.9.8.8", "port": 554, "path": "/Streaming/Channels/101",
         "login_label": "stored login 1"}]
    cameras = FakeCameras([{"name": "Gate", "url": url}])
    outcomes, added = add_scanned_cameras([request("Gate_again", 1, host="10.9.8.8")], cameras,
                                          lambda user, pw: PLACEHOLDER)
    assert outcomes[0]["status"] == "exists" and outcomes[0]["configured_as"] == "Gate" and added == 0


def test_ordinary_addresses_are_split_as_before():
    assert split_stream_address("rtsp://10.9.8.8/live@main")["host"] == "10.9.8.8"       # an '@' in the path only
    assert split_stream_address("rtsp://10.9.8.8/live@main")["path"] == "/live@main"
    assert split_stream_address("rtsp://nvr.example:8554/a@b")["port"] == 8554
    assert split_stream_address("rtsp://viewer:p%2Fss@10.9.8.8/x")["password"] == "p/ss"
    assert split_stream_address("rtsp://a:b/c@@/x") is None


# ── the camera behind a recorder channel was added by its own address ──

def test_a_channel_whose_camera_is_already_a_camera_by_its_own_address_is_marked_and_not_added_twice():
    cameras = FakeCameras([{"name": "Gate_cam", "url": "rtsp://10.9.8.11:554/Streaming/Channels/101"}])
    known = [{"name": "Gate_cam", "host": "10.9.8.11", "port": 554, "path": "/Streaming/Channels/101",
              "login_label": None}]
    with fakes.FakeHikvisionRecorder() as recorder:                 # its channel 1 shows the camera at 10.9.8.11
        site = Site(make_service([recorder.port], known=known), cameras)
        job_id = site.start()
        job = site.done(job_id)
        channels = {channel["number"]: channel for channel in job["devices"][0]["channels"]}
        assert channels[1]["configured_as"] == "Gate_cam" and channels[1]["suggested_name"] == "Gate_cam"
        assert channels[3]["configured_as"] is None
        assert job["summary"]["already_added"] == 1
        results = site.add(job_id, item(1, "Gate_second"), item(3, "Store"))
    assert [result["status"] for result in results] == ["exists", "added"]
    assert "Gate_cam" in results[0]["detail"]
    assert [camera["name"] for camera in cameras.cameras] == ["Gate_cam", "Store"]


# ── names the scan suggests are names the add accepts ────────────

def test_every_suggested_name_is_accepted_when_added():
    slug = lambda name: "".join(char if char in "abcdefghijklmnopqrstuvwxyz0123456789_" else "_"    # noqa: E731
                                for char in name.strip().lower()) or "cam"
    channels = [(1, "Gate 1", "10.9.8.11", True), (2, "Gate-1", "10.9.8.12", True),
                (3, "Склад", "10.9.8.13", True), (4, "Дверь", "10.9.8.14", True), (5, "gate_1", "10.9.8.15", True)]
    cameras = FakeCameras([{"name": "GATE 1", "url": "rtsp://10.9.7.7:554/x"}])
    with fakes.FakeHikvisionRecorder(channels=channels) as recorder:
        service = make_service([recorder.port], name_key=slug,
                               known=[{"name": "GATE 1", "host": "10.9.7.7", "port": 554, "path": "/x",
                                       "login_label": None}])
        site = Site(service, cameras)

        async def add_cameras(requests):                            # the application's rule: same key, same name
            return add_scanned_cameras(requests, cameras, lambda user, password: PLACEHOLDER, name_key=slug)[0]

        site.app = FastAPI()
        site.app.include_router(build_router(service, require_admin, ScannerDeps(add_cameras=add_cameras)))
        site.client = TestClient(site.app)
        job_id = site.start()
        job = site.done(job_id)
        suggested = [(channel["number"], channel["suggested_name"]) for channel in job["devices"][0]["channels"]]
        results = site.add(job_id, *[item(number, name) for number, name in suggested])
    assert [result["status"] for result in results] == ["added"] * 5, results


# ── the job is put into JSON in the worker thread ────────────────

def test_the_job_routes_hand_back_a_finished_response_not_a_dict_for_the_framework_to_serialise():
    from fastapi.responses import JSONResponse
    service = make_service([fakes.free_port()])
    router = build_router(service, require_admin, ScannerDeps(add_cameras=lambda requests: []))
    endpoints = {(route.path, tuple(sorted(route.methods))): route.endpoint for route in router.routes}
    job = service.start(ScanRequest(targets=[HOST]))
    assert service.wait(job.job_id, 10.0)
    for key in (("/api/scanner/scans/{job_id}", ("GET",)), ("/api/scanner/scans/{job_id}/cancel", ("POST",))):
        answer = endpoints[key](job.job_id)
        assert isinstance(answer, JSONResponse)
        assert json.loads(answer.body)["job_id"] == job.job_id
