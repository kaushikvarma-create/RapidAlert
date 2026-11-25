"""Service requests: the request body, the media uploads, what is sent and when, and quiet failure."""
import asyncio
import base64
import json

import pytest

from backend.services.service_request import ServiceRequestNotifier

JPEG = base64.b64encode(b"\xff\xd8pic\xff\xd9").decode()
SITE = {"enabled": True, "url": "https://fm.example/PostServiceRequest", "enterprise_code": "ALEKHYA",
        "property_id": "PM248", "category": "Safety", "bim_identifier": "DEFAULT_BIM",
        "camera_bim_identifiers": {"C_BLOCK_GF": "AKH_C_GF_001"},
        "media_upload_url": "https://fm.example/vi-media-upload"}
BUCKET = "https://clv-vision-ai.s3.us-east-1.amazonaws.com/"


def make(tmp_path, env=None, **over):
    cfg = dict(SITE, **over)
    path = tmp_path / "service_request.json"
    path.write_text(json.dumps(cfg))
    n = ServiceRequestNotifier(path, tmp_path / "log.jsonl", env_get=lambda name, default="": (env or {}).get(name, default))
    n.uploads, n.posts = [], []

    def upload(cfg, item):                     # what the media-upload endpoint answers
        n.uploads.append((item["kind"], item["filename"]))
        key = f"ALEKHYA/PM248/{item['kind']}/1789899300959_{item['filename']}"
        return {"url": BUCKET + key.replace("/", "%2F"), "key": key}

    n._upload = upload

    def post(cfg, payload):
        n.posts.append(payload)
        return True, 200, '{"status":"ok"}'

    n._post = post
    return n


def alert(**over):
    a = {"id": "EVT-1", "incident_id": "INC-1", "cam": "C_BLOCK_GF", "severity": "HIGH", "activity": "ACTIVE",
         "ts": 1789899300.959, "timestamp": "2026-09-20 15:45:00",
         "observation": "Smoke is filling\nthe corridor.", "thumbnail_b64": JPEG}
    a.update(over)
    return a


def test_request_body_and_uploads_match_the_given_format(tmp_path):
    n = make(tmp_path)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"video")
    result = n.submit(alert(), n.load_config(), str(clip))
    assert n.uploads == [("image", "C_BLOCK_GF.jpeg"), ("video", "C_BLOCK_GF.mp4")]
    assert n.posts[0] == {
        "Title": "HIGH alert at C_BLOCK_GF",
        "Description": "Smoke is filling the corridor. (Camera C_BLOCK_GF, 2026-09-20 15:45:00)",
        "EnterpriseCode": "ALEKHYA", "PropertyId": "PM248", "Priority": "High", "DeviceType": "camera",
        "Category": "Safety", "BimIdentifier": "AKH_C_GF_001",
        "ImageUrl": ["https://clv-vision-ai.s3.us-east-1.amazonaws.com/ALEKHYA%2FPM248%2Fimage%2F1789899300959_C_BLOCK_GF.jpeg"],
        "videoUrl": ["https://clv-vision-ai.s3.us-east-1.amazonaws.com/ALEKHYA%2FPM248%2Fvideo%2F1789899300959_C_BLOCK_GF.mp4"],
    }
    assert result["sent"] is True and result["status"] == 200
    logged = json.loads((tmp_path / "log.jsonl").read_text().splitlines()[0])
    assert logged["event_id"] == "EVT-1" and logged["payload"]["PropertyId"] == "PM248"


def test_camera_without_its_own_identifier_uses_the_default(tmp_path):
    n = make(tmp_path)
    payload = n.build_payload(alert(cam="ENTRY_GATE", severity="MEDIUM"), n.load_config(), [], [])
    assert payload["BimIdentifier"] == "DEFAULT_BIM" and payload["Priority"] == "Medium"
    assert payload["ImageUrl"] == [] and payload["videoUrl"] == []


def test_dry_run_sends_nothing(tmp_path):
    n = make(tmp_path)
    result = n.submit(alert(), n.load_config(), None, dry_run=True)
    assert n.uploads == [] and n.posts == [] and result["sent"] is False
    assert len(result["payload"]["ImageUrl"]) == 1 and result["media"][0]["filename"] == "C_BLOCK_GF.jpeg"
    assert not (tmp_path / "log.jsonl").exists()


def test_request_still_goes_without_media_when_no_upload_endpoint_is_set(tmp_path, capsys):
    n = make(tmp_path, media_upload_url="")
    n.submit(alert(), n.load_config(), None)
    assert n.uploads == [] and n.posts[0]["ImageUrl"] == [] and n.posts[0]["Title"]
    assert "not uploaded" in capsys.readouterr().out


def test_upload_failure_does_not_stop_the_request(tmp_path):
    n = make(tmp_path)

    def boom(cfg, item):
        raise RuntimeError("AccessDenied")

    n._upload = boom
    result = n.submit(alert(), n.load_config(), None)
    assert n.posts and n.posts[0]["ImageUrl"] == [] and "AccessDenied" in result["notes"][0]


def test_only_high_once_per_incident_with_cooldown(tmp_path):
    n = make(tmp_path)

    async def run():
        out = (n.notify(alert()),
               n.notify(alert(id="EVT-2")),                                   # follow-up, same incident
               n.notify(alert(incident_id="INC-2")),                          # same camera, in cooldown
               n.notify(alert(cam="ENTRY_GATE", incident_id="INC-3")),
               n.notify(alert(cam="EXIT_GATE", incident_id="INC-4", severity="MEDIUM")),
               n.notify(alert(cam="B1", incident_id="INC-5", activity="MANUAL_TEST")))
        await asyncio.gather(*list(n._tasks))
        return out

    assert asyncio.run(run()) == (True, False, False, True, False, False)
    assert [p["Title"] for p in n.posts] == ["HIGH alert at C_BLOCK_GF", "HIGH alert at ENTRY_GATE"]


def test_waits_for_the_clip_and_attaches_it(tmp_path):
    n = make(tmp_path)
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"v")

    async def run():
        async def make_clip():
            await asyncio.sleep(0.05)
            return {"path": str(clip)}

        async def no_clip():
            return None

        n.notify(alert(), asyncio.ensure_future(make_clip()))
        n.notify(alert(cam="ENTRY_GATE", incident_id="INC-9"), asyncio.ensure_future(no_clip()))
        await asyncio.gather(*list(n._tasks))

    asyncio.run(run())
    by_title = {p["Title"]: p for p in n.posts}
    assert len(by_title["HIGH alert at C_BLOCK_GF"]["videoUrl"]) == 1
    assert by_title["HIGH alert at ENTRY_GATE"]["videoUrl"] == []


@pytest.mark.parametrize("over", [{"enabled": False}, {"url": ""}, {"enterprise_code": ""}, {"property_id": ""}])
def test_nothing_happens_when_not_configured(tmp_path, over):
    n = make(tmp_path, **over)

    async def run():
        return n.notify(alert())

    assert asyncio.run(run()) is False and n.posts == [] and n.uploads == []


def test_upload_request_carries_the_file_and_the_three_fields(tmp_path, monkeypatch):
    import requests
    seen = {}

    class Resp:
        status_code, text = 200, ""

        @staticmethod
        def json():
            return {"url": "https://bucket/x", "key": "ALEKHYA/PM248/image/1_C.jpeg"}

    def fake_post(url, data=None, files=None, headers=None, timeout=None):
        seen.update(url=url, data=data, files=files, headers=headers)
        return Resp()

    monkeypatch.setattr(requests, "post", fake_post)
    n = ServiceRequestNotifier(tmp_path / "x.json", tmp_path / "l.jsonl", env_get=lambda name, default="": default)
    cfg = {"media_upload_url": "https://fm.example/up", "enterprise_code": "ALEKHYA", "property_id": "PM248"}
    reply = n._upload(cfg, {"kind": "image", "filename": "C.jpeg", "content_type": "image/jpeg", "b64": JPEG})
    assert reply["url"] == "https://bucket/x"
    assert seen["url"] == "https://fm.example/up" and seen["headers"] == {}
    assert seen["data"] == {"enterprise-code": "ALEKHYA", "property-id": "PM248", "media-type": "image"}
    name, content, ctype = seen["files"]["file"]
    assert (name, ctype) == ("C.jpeg", "image/jpeg") and content.startswith(b"\xff\xd8")


def test_upload_without_a_url_in_the_answer_is_an_error(tmp_path, monkeypatch):
    import requests

    class Resp:
        status_code, text = 400, "bad media-type"

        @staticmethod
        def json():
            return {"error": "bad media-type"}

    monkeypatch.setattr(requests, "post", lambda *a, **k: Resp())
    n = ServiceRequestNotifier(tmp_path / "x.json", tmp_path / "l.jsonl", env_get=lambda name, default="": default)
    with pytest.raises(RuntimeError, match="HTTP 400"):
        n._upload({"media_upload_url": "u", "enterprise_code": "A", "property_id": "P"},
                  {"kind": "image", "filename": "C.jpeg", "content_type": "image/jpeg", "b64": JPEG})


def test_post_is_multipart_with_one_field(tmp_path, monkeypatch):
    import requests
    seen = {}

    class Resp:
        status_code, text = 200, "ok"

    def fake_post(url, files=None, headers=None, timeout=None):
        seen.update(url=url, files=files, headers=headers)
        return Resp()

    monkeypatch.setattr(requests, "post", fake_post)
    n = ServiceRequestNotifier(tmp_path / "x.json", tmp_path / "l.jsonl",
                               env_get=lambda name, default="": {"SERVICE_REQUEST_AUTHORIZATION": "Bearer T"}.get(name, default))
    ok, status, body = n._post({"url": "https://fm.example/p"}, {"Title": "t"})
    assert (ok, status, body) == (True, 200, "ok")
    assert list(seen["files"]) == ["ServeReqData"] and seen["files"]["ServeReqData"] == (None, '{"Title": "t"}')
    assert seen["headers"] == {"Authorization": "Bearer T"}
