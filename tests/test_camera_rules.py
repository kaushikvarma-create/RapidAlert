"""No camera twice, by hand or by scan; and cameras can still be added when the comparison fails."""
from __future__ import annotations

import pytest

from backend.app import camera_rules
from backend.app.camera_rules import CameraRules
from backend.scanner import naming
from backend.services.mediamtx_service import get_safe_cam_slug

LOGIN = "rtsp://user:p%40ss@"
REC = LOGIN + "10.9.8.5:554/Streaming/Channels/"
CAMERAS = [
    {"name": "GATE", "url": REC + "3201"},
    {"name": "YARD EAST", "url": LOGIN + "10.9.8.6/cam/realmonitor?channel=2&subtype=0"},
    {"name": "FILE", "url": "/videos/a.mp4"},
]


def rules(cameras=CAMERAS):
    return CameraRules(lambda: [dict(c) for c in cameras], get_safe_cam_slug)


def refused(name, url, new=True, cameras=CAMERAS):
    clash = rules(cameras).refusal([{"name": name, "url": url}], new=new)
    return clash and (clash["reason"], clash["camera"])


@pytest.mark.parametrize("url", [
    REC + "3201", REC + "3201/", REC + "3202",                                 # the second stream is the same camera
    "rtsp://10.9.8.5/streaming/channels/3201",                                 # no login, usual port left out
    "rtsp://other:login@10.9.8.5:554/Streaming/Channels/3201",
    "rtsp://${CAMERA_USERNAME}:${CAMERA_PASSWORD}@10.9.8.5:554/Streaming/Channels/3201",
])
def test_the_same_stream_is_refused_however_it_is_written(url):
    assert refused("NEW", url) == ("stream", "GATE")


def test_dahua_second_stream_is_the_same_camera():
    assert refused("NEW", "rtsp://10.9.8.6:554/cam/realmonitor?subtype=1&channel=2") == ("stream", "YARD EAST")
    assert refused("NEW", "rtsp://10.9.8.6:554/cam/realmonitor?subtype=0&channel=3") is None


@pytest.mark.parametrize("url", [REC + "3301", REC + "201", LOGIN + "10.9.8.7:554/Streaming/Channels/3201", "/videos/b.mp4"])
def test_another_stream_is_added(url):
    assert refused("NEW", url) is None


def test_a_name_in_use_is_refused_when_adding_and_means_change_otherwise():
    assert refused("GATE", REC + "101") == ("name", "GATE")
    assert refused("gate", REC + "101") == ("name", "GATE")
    assert refused("YARD-EAST", REC + "101") == ("name", "YARD EAST")          # one live-view address for both
    assert refused("GATE", REC + "101", new=False) is None
    assert refused("GATE", REC + "3202", new=False) is None                    # its own other stream


def test_a_changed_address_must_not_be_another_camera():
    assert refused("GATE", CAMERAS[1]["url"], new=False) == ("stream", "YARD EAST")


def test_cameras_that_are_doubled_already_can_still_be_changed():
    doubled = [{"name": "A", "url": REC + "101"}, {"name": "a", "url": REC + "101"}]
    assert rules(doubled).refusal(doubled) is None
    assert refused("A", "", new=False, cameras=doubled) is None


def test_a_list_is_compared_with_itself():
    clash = rules().refusal([{"name": "N1", "url": REC + "501"}, {"name": "N2", "url": REC + "502"}])
    assert (clash["reason"], clash["camera"]) == ("stream", "N1")


def test_when_the_comparison_fails_cameras_can_still_be_added(monkeypatch):
    seen = []
    monkeypatch.setattr(camera_rules, "find_clash", lambda *a: 1 / 0)
    monkeypatch.setattr(camera_rules.error_tracker, "capture_exception", lambda e, **k: seen.append(k["component"]))
    assert refused("NEW", REC + "3201") is None and seen == ["CameraRules"]
    assert refused("GATE", REC + "101") == ("name", "GATE")


def test_no_login_is_in_the_answer():
    clash = rules().refusal([{"name": "NEW", "url": REC + "3201"}], new=True)
    assert "p%40ss" not in str(clash) and "user" not in str(clash)


def test_camera_key_leaves_other_paths_alone():
    for path in ("/live/ch00_1", "/Streaming/Channels/1", "/h264?subtype=1"):
        assert naming.camera_key("10.0.0.1", 554, path) == naming.stream_key("10.0.0.1", 554, path)


@pytest.mark.live_app
def test_the_routes_refuse_a_camera_twice_and_leave_the_first_one_alone(selftest_app):
    client = selftest_app.client()
    token = client.post("/api/auth/login", json={"username": "admin", "password": selftest_app.password}).json()["token"]
    auth = {"Authorization": f"Bearer {token}"}
    first = {"name": "RULES_1", "url": "rtsp://192.0.2.1:554/Streaming/Channels/101", "enabled": False, "normal_context": "kept"}
    add = lambda camera: client.post("/api/cameras?new=true", json=camera, headers=auth)
    assert add(first).status_code == 200
    try:
        same_stream = add({**first, "name": "RULES_2", "url": "rtsp://192.0.2.1/Streaming/Channels/102"})
        assert same_stream.status_code == 409 and same_stream.json()["duplicate"]["camera"] == "RULES_1"
        same_name = add({"name": "RULES_1", "url": "rtsp://192.0.2.1:554/Streaming/Channels/901", "enabled": False})
        assert same_name.status_code == 409 and same_name.json()["duplicate"]["reason"] == "name"
        batch = client.post("/api/cameras/batch", headers=auth, json=[
            {**first, "name": "RULES_3", "url": "rtsp://192.0.2.1/Streaming/Channels/301"}, {**first, "name": "RULES_4"}])
        assert batch.status_code == 409
        stored = {c["name"]: c for c in client.get("/api/cameras").json()}
        assert stored["RULES_1"]["url"] == first["url"] and stored["RULES_1"]["normal_context"] == "kept"
        assert not {"RULES_2", "RULES_3", "RULES_4"} & set(stored)
        assert client.post("/api/cameras", json={**first, "normal_context": "new"}, headers=auth).status_code == 200
    finally:
        client.delete("/api/cameras/RULES_1", headers=auth)
