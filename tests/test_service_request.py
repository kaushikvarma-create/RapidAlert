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
    n.uploads, n.posts, n.pictures = [], [], []

    def upload(cfg, item):                     # what the media-upload endpoint answers
        n.uploads.append((item["kind"], item["filename"]))
        key = f"ALEKHYA/PM248/{item['kind']}/1789899300959_{item['filename']}"
        return {"url": BUCKET + key.replace("/", "%2F"), "key": key}

    n._upload = upload

    def post(cfg, payload, picture=None):
        n.posts.append(payload)
        n.pictures.append(picture)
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
        "Category": "Safety", "BimIdentifier": "AKH_C_GF_001", "CDATE": 1789899300959,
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


def test_a_request_that_was_not_raised_is_written_to_the_error_log(tmp_path, monkeypatch):
    from backend.services import service_request as sr
    logged = []
    monkeypatch.setattr(sr.error_tracker, "capture_error", lambda message, **kw: logged.append((message, kw)))
    n = make(tmp_path)
    n._post = lambda cfg, payload, picture=None: (False, 0, "network error (ConnectTimeout)")

    async def run():
        n.notify(alert())
        await asyncio.gather(*list(n._tasks))

    asyncio.run(run())
    assert len(logged) == 1
    message, kw = logged[0]
    assert "ConnectTimeout" in message and kw["component"] == "ServiceRequest" and kw["camera"] == alert()["cam"]

    logged.clear()
    ok = make(tmp_path)                                # a request that went through logs nothing

    async def run_ok():
        ok.notify(alert())
        await asyncio.gather(*list(ok._tasks))

    asyncio.run(run_ok())
    assert logged == []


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


# ── Login (login_url set) ────────────────────────────────────────────

LOGIN = {"login_url": "https://fm.example/loginUser", "enterprise_code": "ALEKHYA",
         "property_id": "PM248", "url": "https://fm.example/p", "media_upload_url": "https://fm.example/up"}
CREDENTIALS = {"SERVICE_REQUEST_LOGIN_USERNAME": "enc-user", "SERVICE_REQUEST_LOGIN_PASSWORD": "enc-secret"}


class Answer:
    def __init__(self, status, body):
        self.status_code, self.body, self.text = status, body, json.dumps(body)

    def json(self):
        return self.body


def system_with_login(tmp_path, monkeypatch, valid, logins, env=CREDENTIALS):
    """A system that accepts the tokens in `valid` and answers each login with the next of `logins`."""
    import requests
    from backend.services import service_request as sr
    calls = []

    def fake_post(url, headers=None, json=None, data=None, files=None, timeout=None):
        calls.append((url.rsplit("/", 1)[-1], json if json is not None else headers))
        if url == LOGIN["login_url"]:
            return logins.pop(0)
        if headers.get("Authorization", "").removeprefix("Bearer ") not in valid:
            return Answer(401, {"success": False, "message": "Failed to authenticate token."})
        return Answer(200, {"url": "https://bucket/x", "key": "k"})

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(sr, "RETRY_DELAYS", (0, 0))
    n = ServiceRequestNotifier(tmp_path / "x.json", tmp_path / "l.jsonl", env_get=lambda name, default="": env.get(name, default))
    return n, calls


def test_logs_in_once_and_sends_the_token_with_upload_and_request(tmp_path, monkeypatch):
    n, calls = system_with_login(tmp_path, monkeypatch, {"T1"}, [Answer(200, {"status": "success", "token": "T1"})])
    n._upload(LOGIN, {"kind": "image", "filename": "C.jpeg", "content_type": "image/jpeg", "b64": JPEG})
    assert n._post(LOGIN, {"Title": "t"})[:2] == (True, 200)
    assert calls == [("loginUser", {"username": "enc-user", "pass": "enc-secret", "EntCode": "ALEKHYA"}),
                     ("up", {"Authorization": "Bearer T1"}), ("p", {"Authorization": "Bearer T1"})]


def test_expired_token_is_renewed_once(tmp_path, monkeypatch):
    valid = {"T1"}
    n, calls = system_with_login(tmp_path, monkeypatch, valid, [Answer(200, {"token": "T1"}), Answer(200, {"token": "T2"}),
                                                                Answer(200, {"token": "T3"})])
    assert n._post(LOGIN, {})[0] is True
    valid.clear()
    valid.add("T2")
    assert n._post(LOGIN, {})[0] is True
    assert [c[0] for c in calls] == ["loginUser", "p", "p", "loginUser", "p"]
    valid.clear()                                      # no token is accepted: one renewal, then it ends
    calls.clear()
    assert n._post(LOGIN, {})[:2] == (False, 401)
    assert [c[0] for c in calls] == ["p", "loginUser", "p"]


def test_refused_login_is_not_repeated_and_names_no_secret(tmp_path, monkeypatch):
    n, calls = system_with_login(tmp_path, monkeypatch, set(), [Answer(401, {"status": "error", "message": "Invalid username or password"})])
    ok, status, text = n._post(LOGIN, {})
    assert (ok, status) == (False, 0) and "Invalid username or password" in text and "enc-" not in text
    assert [c[0] for c in calls] == ["loginUser"]


def test_login_is_retried_while_the_system_is_unavailable(tmp_path, monkeypatch):
    n, calls = system_with_login(tmp_path, monkeypatch, {"T1"}, [Answer(503, {}), Answer(200, {"token": "T1"})])
    assert n._post(LOGIN, {})[0] is True
    assert [c[0] for c in calls] == ["loginUser", "loginUser", "p"]


def test_login_answer_without_a_token_shows_the_field_names_only(tmp_path, monkeypatch):
    n, _ = system_with_login(tmp_path, monkeypatch, set(), [Answer(200, {"accessKey": "SECRET-TOKEN", "status": "success"})])
    ok, _, text = n._post(LOGIN, {})
    assert ok is False and "accessKey" in text and "SECRET-TOKEN" not in text


def test_missing_login_values_fail_without_contacting_the_system(tmp_path, monkeypatch):
    n, calls = system_with_login(tmp_path, monkeypatch, set(), [], env={})
    ok, _, text = n._post(LOGIN, {})
    assert ok is False and "SERVICE_REQUEST_LOGIN_USERNAME" in text and calls == []


def test_setup_encrypts_the_way_the_login_page_does():
    import shutil
    import subprocess
    from scripts.service_request_setup import encrypt
    if not shutil.which("openssl"):
        pytest.skip("openssl is not installed")
    out = encrypt("user@example", "a pass phrase")
    assert out.startswith("U2FsdGVkX1") and out != encrypt("user@example", "a pass phrase")      # a new salt each time
    plain = subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-md", "md5", "-base64", "-A", "-pass", "pass:a pass phrase"],
                           input=out.encode(), capture_output=True, check=True).stdout
    assert plain == b"user@example"


def test_fixed_fields_go_into_every_request_and_cannot_replace_the_alert(tmp_path):
    n = make(tmp_path, request_fields={"CurrentStatus": "NEW", "AYN": "Y", "Title": "x"})
    payload = n.build_payload(alert(), n.load_config(), [], [])
    assert payload["CurrentStatus"] == "NEW" and payload["AYN"] == "Y" and payload["Title"] == "HIGH alert at C_BLOCK_GF"


def test_upload_failure_keeps_the_reason_the_system_gave(tmp_path, monkeypatch):
    import requests
    from backend.services import service_request as sr
    monkeypatch.setattr(sr, "RETRY_DELAYS", (0,))
    monkeypatch.setattr(requests, "post", lambda *a, **k: Answer(500, {"error": "S3 upload failed"}))
    n = ServiceRequestNotifier(tmp_path / "x.json", tmp_path / "l.jsonl", env_get=lambda name, default="": default)
    with pytest.raises(RuntimeError, match="S3 upload failed"):
        n._upload({"media_upload_url": "u", "enterprise_code": "A", "property_id": "P"},
                  {"kind": "image", "filename": "C.jpeg", "content_type": "image/jpeg", "b64": JPEG})


# ── Requests the system did not take are kept and sent again ─────────

def raise_alerts(n, *alerts):
    async def run():
        for a in alerts:
            n.notify(a)
        await asyncio.gather(*list(n._tasks))
    asyncio.run(run())


def kept(n):
    return [x["alert"]["id"] for x in n._pending()]


def test_request_is_kept_until_the_system_takes_it_also_after_a_restart(tmp_path, monkeypatch):
    from backend.services import service_request as sr
    logged = []
    monkeypatch.setattr(sr.error_tracker, "capture_error", lambda message, **kw: logged.append(message))
    now = sr.time.time()
    n = make(tmp_path)
    n._post = lambda cfg, payload, picture=None: (False, 0, "network error (ConnectTimeout)")
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"v")

    async def run():
        async def make_clip():
            return {"path": str(clip)}
        n.notify(alert(id="A", ts=now), asyncio.ensure_future(make_clip()))
        await asyncio.gather(*list(n._tasks))
    asyncio.run(run())
    assert kept(n) == ["A"] and len(logged) == 1 and "sent again for 24 hours" in logged[0]
    assert asyncio.run(n.resend_pending()) == 0 and kept(n) == ["A"]
    assert len(logged) == 1 and len((tmp_path / "log.jsonl").read_text().splitlines()) == 1     # no entry per attempt

    later = make(tmp_path)                             # the backend was restarted, the system is back
    assert asyncio.run(later.resend_pending()) == 1 and kept(later) == []
    assert later.posts[0]["CDATE"] == int(now * 1000) and later.posts[0]["videoUrl"]
    assert asyncio.run(later.resend_pending()) == 0 and len(later.posts) == 1                   # once


def test_a_request_that_went_through_or_was_refused_is_not_kept(tmp_path):
    n = make(tmp_path)
    raise_alerts(n, alert())
    assert kept(n) == []
    n._post = lambda cfg, payload, picture=None: (False, 400, "bad request")
    raise_alerts(n, alert(id="B", incident_id="INC-B", cam="GATE"))
    assert kept(n) == []


def test_resending_stops_at_the_first_failure_and_gives_up_in_the_end(tmp_path, monkeypatch):
    from backend.services import service_request as sr
    logged, tried = [], []
    monkeypatch.setattr(sr.error_tracker, "capture_error", lambda message, **kw: logged.append(message))
    n = make(tmp_path)
    now = sr.time.time()
    n._write_pending([{"alert": alert(id=i, ts=now), "clip_path": None, "until": until}
                      for i, until in (("old", now - 1), ("one", now + 900), ("two", now + 900))])

    def post(cfg, payload, picture=None):
        tried.append(cfg.get("retry_now"))
        return False, 503, "busy"

    n._post = post
    asyncio.run(n.resend_pending())
    assert kept(n) == ["one", "two"] and tried == [False]
    assert len(logged) == 1 and "old" in logged[0] and "given up" in logged[0]


def test_an_alert_being_sent_is_not_sent_a_second_time(tmp_path):
    n = make(tmp_path)
    n._keep(alert(id="A", ts=4e9), None, n.load_config())
    n._sending.add("A")
    assert asyncio.run(n.resend_pending()) == 0 and n.posts == [] and kept(n) == ["A"]


# ── Straight into the bucket ─────────────────────────────────────────

def test_files_go_into_the_bucket_under_the_same_names_when_there_is_a_key_pair(tmp_path, monkeypatch):
    import boto3
    import re as regex
    stored, clients = [], []

    class Client:
        def put_object(self, **kw):
            stored.append(kw)

    monkeypatch.setattr(boto3, "client", lambda *a, **kw: clients.append(kw) or Client())
    env = {"S3_ACCESS_KEY_ID": "id", "S3_SECRET_ACCESS_KEY": "key"}
    n = ServiceRequestNotifier(tmp_path / "x.json", tmp_path / "l.jsonl", env_get=lambda name, default="": env.get(name, default))
    cfg = dict(n.load_config(), media_bucket="clv-vision-ai", enterprise_code="ALEKHYA", property_id="PM248")
    reply = n._upload(cfg, {"kind": "image", "filename": "C.jpeg", "content_type": "image/jpeg", "b64": JPEG})
    assert regex.fullmatch(r"https://clv-vision-ai\.s3\.us-east-1\.amazonaws\.com/ALEKHYA%2FPM248%2Fimage%2F\d{13}_C\.jpeg", reply["url"])
    assert stored[0]["Key"] == reply["key"] and stored[0]["Bucket"] == "clv-vision-ai" and stored[0]["ContentType"] == "image/jpeg"
    assert stored[0]["Body"].startswith(b"\xff\xd8") and clients[0]["aws_access_key_id"] == "id"


def test_without_a_key_pair_the_upload_endpoint_is_used(tmp_path):
    n = ServiceRequestNotifier(tmp_path / "x.json", tmp_path / "l.jsonl", env_get=lambda name, default="": default)
    cfg = dict(n.load_config(), media_bucket="clv-vision-ai")
    assert n.bucket_keys(cfg) is None and "media_upload_url" in n.upload_problem(cfg)


def test_upload_on_another_server_gets_no_token_and_needs_no_login(tmp_path, monkeypatch):
    n, calls = system_with_login(tmp_path, monkeypatch, {None, "", "T1"}, [Answer(200, {"token": "T1"})])
    n._upload(dict(LOGIN, media_upload_url="https://old.example/up"),
              {"kind": "image", "filename": "C.jpeg", "content_type": "image/jpeg", "b64": JPEG})
    assert calls == [("up", {})]
    assert n._post(LOGIN, {})[0] is True and calls[-1] == ("p", {"Authorization": "Bearer T1"})


def test_after_a_failed_upload_the_next_file_gets_one_try(tmp_path):
    n = make(tmp_path)
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"v")
    tries = []

    def boom(cfg, item):
        tries.append((item["kind"], cfg.get("retry_now", True)))
        raise RuntimeError("network error")

    n._upload = boom
    n.submit(alert(), n.load_config(), str(clip))
    assert tries == [("image", True), ("video", False)] and len(n.posts) == 1


def test_upload_is_tried_again_when_the_server_is_busy_but_not_when_it_cannot_store(tmp_path, monkeypatch):
    import requests
    from backend.services import service_request as sr
    monkeypatch.setattr(sr, "RETRY_DELAYS", (0, 0))
    n = ServiceRequestNotifier(tmp_path / "x.json", tmp_path / "l.jsonl", env_get=lambda name, default="": default)
    cfg = {"media_upload_url": "u", "enterprise_code": "A", "property_id": "P"}
    item = {"kind": "image", "filename": "C.jpeg", "content_type": "image/jpeg", "b64": JPEG}
    for status, calls_expected in ((500, 1), (503, 3)):
        calls = []
        monkeypatch.setattr(requests, "post", lambda *a, **k: calls.append(1) or Answer(status, {"error": "S3 upload failed"}))
        with pytest.raises(RuntimeError, match=str(status)):
            n._upload(cfg, item)
        assert len(calls) == calls_expected


# ── The picture file in the request itself ───────────────────────────

def test_picture_file_goes_with_the_request_when_a_field_is_set_even_if_the_upload_failed(tmp_path):
    n = make(tmp_path, picture_field="uploadimage")

    def boom(cfg, item):
        raise RuntimeError("S3 upload failed")

    n._upload = boom
    result = n.submit(alert(), n.load_config(), None)
    field, name, content, ctype = n.pictures[0]
    assert (field, name, ctype) == ("uploadimage", "C_BLOCK_GF.jpeg", "image/jpeg") and content.startswith(b"\xff\xd8")
    assert n.posts[0]["ImageUrl"] == [] and result["attached"] == "C_BLOCK_GF.jpeg as uploadimage"


def test_no_picture_file_without_a_field_or_without_a_picture(tmp_path):
    n = make(tmp_path)
    n.submit(alert(), n.load_config(), None)
    with_field = make(tmp_path, picture_field="uploadimage")
    with_field.submit(alert(thumbnail_b64=None), with_field.load_config(), None)
    assert n.pictures == [None] and with_field.pictures == [None]


def test_post_carries_the_picture_as_a_second_form_field(tmp_path, monkeypatch):
    import requests
    seen = {}

    def fake_post(url, files=None, headers=None, timeout=None):
        seen.update(files=files)
        return Answer(200, {})

    monkeypatch.setattr(requests, "post", fake_post)
    n = ServiceRequestNotifier(tmp_path / "x.json", tmp_path / "l.jsonl", env_get=lambda name, default="": default)
    assert n._post({"url": "https://fm.example/p"}, {"Title": "t"}, ("uploadimage", "C.jpeg", b"pic", "image/jpeg"))[0] is True
    assert list(seen["files"]) == ["ServeReqData", "uploadimage"] and seen["files"]["uploadimage"] == ("C.jpeg", b"pic", "image/jpeg")


# ── Several pictures of one alert, and the video on hold ─────────────

def jpeg(shade, size=(64, 36)):
    import io
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", size, (shade, shade, shade)).save(out, "JPEG")
    return base64.b64encode(out.getvalue()).decode()


FRAMES = [jpeg(s) for s in (10, 60, 110, 160, 210)]
LABELS = ["t -5.0s (Pre-incident)", "t -2.0s (Onset)", "t 0.0s (Trigger)", "t +2.4s (After)", "t +4.8s (Latest)"]


def test_spaced_takes_first_middle_and_last():
    pick = ServiceRequestNotifier.spaced
    assert [p["label"] for p in pick(FRAMES, LABELS, 3)] == [LABELS[0], LABELS[2], LABELS[4]]
    assert [p["b64"] for p in pick(FRAMES[:4], [], 3)] == [FRAMES[0], FRAMES[2], FRAMES[3]]
    assert len(pick(FRAMES[:2], LABELS, 3)) == 2
    assert pick(FRAMES, LABELS, 1) == [] and pick(FRAMES[:1], LABELS, 3) == [] and pick([], [], 3) == []


def test_three_pictures_are_uploaded_linked_and_shown_on_one_sheet(tmp_path):
    import io
    from PIL import Image
    n = make(tmp_path, pictures=3, picture_field="uploadimage")

    async def run():
        n.notify(alert(labels=LABELS), None, FRAMES)
        await asyncio.gather(*list(n._tasks))

    asyncio.run(run())
    assert n.uploads == [("image", "C_BLOCK_GF_1.jpeg"), ("image", "C_BLOCK_GF_2.jpeg"), ("image", "C_BLOCK_GF_3.jpeg")]
    assert len(n.posts[0]["ImageUrl"]) == 3 and n.posts[0]["videoUrl"] == []
    field, name, content, ctype = n.pictures[0]
    assert (field, name, ctype) == ("uploadimage", "C_BLOCK_GF.jpeg", "image/jpeg")
    assert Image.open(io.BytesIO(content)).size == (128, 72)            # three 64x36 pictures and the caption corner


def test_one_picture_as_before_without_frames_or_with_pictures_1(tmp_path):
    n = make(tmp_path, pictures=3, picture_field="uploadimage")
    plain = make(tmp_path, picture_field="uploadimage")

    async def run():
        n.notify(alert(), None, None)
        plain.notify(alert(), None, FRAMES)
        await asyncio.gather(*list(n._tasks), *list(plain._tasks))

    asyncio.run(run())
    for it in (n, plain):
        assert it.uploads == [("image", "C_BLOCK_GF.jpeg")] and it.pictures[0][2].startswith(b"\xff\xd8pic")


def test_sheet_is_kept_under_the_size_limit(tmp_path):
    import io
    import os
    from PIL import Image
    noisy = []
    for _ in range(3):
        out = io.BytesIO()
        Image.frombytes("RGB", (320, 180), os.urandom(320 * 180 * 3)).save(out, "JPEG", quality=95)
        noisy.append({"kind": "image", "b64": base64.b64encode(out.getvalue()).decode(), "label": "t 0.0s"})
    n = make(tmp_path)
    free = n.sheet(noisy, alert())
    small = n.sheet(noisy, alert(), max_bytes=40000)
    assert len(free) > 40000 >= len(small) and Image.open(io.BytesIO(small)).size[0] < 640


def test_video_on_hold_is_neither_waited_for_nor_uploaded(tmp_path):
    n = make(tmp_path, send_video=False)
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"v")
    assert [p["kind"] for p in n.media_plan(alert(), n.load_config(), str(clip))] == ["image"]

    async def run():
        never = asyncio.get_running_loop().create_future()               # a clip that is never ready
        n.notify(alert(), never)
        await asyncio.wait_for(asyncio.gather(*list(n._tasks)), timeout=2)

    asyncio.run(run())
    assert len(n.posts) == 1 and n.posts[0]["videoUrl"] == []


def test_pictures_stay_with_a_request_that_is_sent_again(tmp_path):
    n = make(tmp_path, pictures=3)
    n._post = lambda cfg, payload, picture=None: (False, 0, "network error (ConnectTimeout)")

    async def run():
        n.notify(alert(ts=4e9, labels=LABELS), None, FRAMES)
        await asyncio.gather(*list(n._tasks))

    asyncio.run(run())
    later = make(tmp_path, pictures=3)
    assert asyncio.run(later.resend_pending()) == 1
    assert [u[1] for u in later.uploads] == ["C_BLOCK_GF_1.jpeg", "C_BLOCK_GF_2.jpeg", "C_BLOCK_GF_3.jpeg"]


# ── A second look before the request is raised (confirm_wait_sec) ────

def recheck(severity, **over):
    """The re-check of the incident of alert()."""
    return alert(**dict({"id": "EVT-FU", "severity": severity, "is_followup": True, "observation": "Still there."}, **over))


async def settle(n):
    await asyncio.gather(*[t for t in n._tasks if not t.done()], return_exceptions=True)


def test_request_waits_and_is_dropped_when_the_recheck_is_not_high(tmp_path, capsys):
    n = make(tmp_path, confirm_wait_sec=30)

    async def run():
        assert n.notify(alert()) is True
        assert n.posts == [] and kept(n) == ["EVT-1"]            # on disk while it waits
        assert n.notify(recheck("LOW")) is False
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert n.posts == [] and n.uploads == [] and kept(n) == [] and n._held == {} and n._sending == set()
    assert "said LOW" in capsys.readouterr().out


def test_second_high_look_raises_the_first_alert_with_both_descriptions(tmp_path):
    n = make(tmp_path, confirm_wait_sec=30)

    async def run():
        n.notify(alert(ts=1000.0))
        assert n.notify(recheck("HIGH", ts=1023.0)) is True
        await settle(n)
        assert n.notify(recheck("HIGH", id="EVT-FU2")) is False                      # same incident: once
        assert n.notify(alert(id="EVT-9", incident_id="INC-9")) is False             # same camera: cooldown

    asyncio.run(run())
    assert len(n.posts) == 1 and n.posts[0]["CDATE"] == 1000000
    assert n.posts[0]["Description"].startswith("Smoke is filling the corridor. Second check 23 s later: Still there. (Camera C_BLOCK_GF")
    assert kept(n) == [] and n._held == {}


def test_high_look_of_another_incident_confirms_and_unrelated_looks_do_not_drop(tmp_path):
    n = make(tmp_path, confirm_wait_sec=30)

    async def run():
        n.notify(alert())
        assert n.notify(alert(id="EVT-2", incident_id="INC-2", severity="LOW")) is False          # not its re-check
        assert n.notify(alert(id="EVT-3", cam="ENTRY_GATE", incident_id="INC-1", severity="LOW", is_followup=True)) is False
        assert n.notify(alert(id="EVT-5", incident_id="INC-5", activity="MANUAL_TEST")) is False    # a test is no second look
        assert "C_BLOCK_GF" in n._held
        assert n.notify(alert(id="EVT-4", incident_id="INC-4")) is True                             # HIGH again
        await settle(n)

    asyncio.run(run())
    assert [p["Title"] for p in n.posts] == ["HIGH alert at C_BLOCK_GF"] and {"INC-1", "INC-4"} <= set(n._sent_incidents)


def test_request_is_raised_anyway_when_no_second_look_comes(tmp_path):
    n = make(tmp_path, confirm_wait_sec=0.05)

    async def run():
        n.notify(alert())
        await asyncio.sleep(0.2)
        await settle(n)

    asyncio.run(run())
    assert len(n.posts) == 1 and "The second check did not arrive." in n.posts[0]["Description"] and n._held == {}


def test_a_waiting_request_is_left_alone_by_the_resend_pass_and_survives_a_restart(tmp_path):
    import time
    n = make(tmp_path, confirm_wait_sec=30)

    async def run():
        n.notify(alert(ts=time.time()))
        assert await n.resend_pending() == 0 and n.posts == []

    asyncio.run(run())
    after_restart = make(tmp_path, confirm_wait_sec=30)
    assert asyncio.run(after_restart.resend_pending()) == 1 and len(after_restart.posts) == 1 and kept(after_restart) == []


def test_keep_holds_one_entry_per_alert(tmp_path):
    n = make(tmp_path)
    cfg = n.load_config()
    n._keep(alert(ts=4e9), None, cfg)
    n._keep(alert(ts=4e9), "/x/c.mp4", cfg)
    assert kept(n) == ["EVT-1"] and n._pending()[0]["clip_path"] == "/x/c.mp4"


# ── Answers that never came, and requests refused for themselves ─────

def test_no_answer_to_a_request_that_went_out_is_not_repeated_at_once(tmp_path, monkeypatch):
    import requests
    from backend.services import service_request as sr
    monkeypatch.setattr(sr, "RETRY_DELAYS", (0, 0))
    calls = []
    errors = {"kind": requests.ReadTimeout}

    def fake_post(url, files=None, headers=None, timeout=None):
        calls.append(url)
        raise errors["kind"]("x")

    monkeypatch.setattr(requests, "post", fake_post)
    n = ServiceRequestNotifier(tmp_path / "x.json", tmp_path / "l.jsonl", env_get=lambda name, default="": default)
    ok, status, text = n._post({"url": "https://fm.example/p"}, {"Title": "t"})
    assert (ok, status) == (False, sr.NO_ANSWER) and len(calls) == 1 and "may have raised it" in text

    calls.clear()
    errors["kind"] = requests.ConnectTimeout                 # never reached the system: tried again as before
    assert n._post({"url": "https://fm.example/p"}, {"Title": "t"})[:2] == (False, 0) and len(calls) == 3


def test_login_that_gets_no_answer_is_not_taken_for_an_unanswered_request(tmp_path, monkeypatch):
    import requests
    from backend.services import service_request as sr
    monkeypatch.setattr(sr, "RETRY_DELAYS", (0,))

    def fake_post(url, **kwargs):
        raise requests.ReadTimeout("login is slow")

    monkeypatch.setattr(requests, "post", fake_post)
    n = ServiceRequestNotifier(tmp_path / "x.json", tmp_path / "l.jsonl", env_get=lambda name, default="": CREDENTIALS.get(name, default))
    ok, status, text = n._post(LOGIN, {})
    assert (ok, status) == (False, 0) and "login: network error (ReadTimeout)" in text


def test_resend_goes_past_a_request_refused_for_itself_and_stops_when_the_system_is_busy(tmp_path):
    import time
    n = make(tmp_path)
    now = time.time()
    n._write_pending([{"alert": alert(id=i, observation=i, ts=now), "clip_path": None, "until": now + 900}
                      for i in ("one", "two", "three", "four")])
    answers = {"one": (False, 404, "not found"), "two": (True, 200, "{}"), "three": (False, 503, "busy"), "four": (True, 200, "{}")}
    tried = []

    def post(cfg, payload, picture=None):
        tried.append(payload["Description"].split(" ")[0])
        return answers[tried[-1]]

    n._post = post
    assert asyncio.run(n.resend_pending()) == 1
    assert tried == ["one", "two", "three"] and kept(n) == ["one", "three", "four"]


def test_resend_skips_a_request_taken_since_the_pass_began(tmp_path):
    import time
    n = make(tmp_path)
    now = time.time()
    n._write_pending([{"alert": alert(id=i, ts=now), "clip_path": None, "until": now + 900} for i in ("one", "two")])
    sent = []

    def post(cfg, payload, picture=None):
        sent.append(1)
        n._forget("two")                                     # "two" goes through elsewhere meanwhile
        return True, 200, "{}"

    n._post = post
    assert asyncio.run(n.resend_pending()) == 1 and len(sent) == 1 and kept(n) == []


def test_which_network_errors_mean_the_request_may_have_arrived():
    import requests
    from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError, ReadTimeoutError
    went_out = ServiceRequestNotifier._went_out
    assert went_out(requests.ReadTimeout("slow"))
    assert went_out(requests.exceptions.ChunkedEncodingError("cut in the answer"))
    assert went_out(requests.ConnectionError(ProtocolError("Connection aborted.", ConnectionResetError(104, "reset"))))
    assert went_out(requests.ConnectionError(ReadTimeoutError(None, "u", "read timed out")))
    assert not went_out(requests.ConnectTimeout("never connected"))
    assert not went_out(requests.ConnectionError(MaxRetryError(None, "u", NewConnectionError(None, "refused"))))
    assert not went_out(requests.ConnectionError())


def test_unanswered_request_is_sent_once_more_and_then_given_up(tmp_path, monkeypatch):
    import time
    from backend.services import service_request as sr
    logged = []
    monkeypatch.setattr(sr.error_tracker, "capture_error", lambda message, **kw: logged.append(message))
    n = make(tmp_path)
    n._post = lambda cfg, payload, picture=None: (False, sr.NO_ANSWER, "no answer after the request went out")
    raise_alerts(n, alert(ts=time.time()))
    assert kept(n) == ["EVT-1"] and n._pending()[0]["unanswered"] == 1 and "sent once more only if it is missing" in logged[0]
    assert asyncio.run(n.resend_pending()) == 0 and kept(n) == []          # the second silence is the last
    assert len(logged) == 2 and len(n.posts) == 0


def test_resend_stops_at_a_request_that_gets_no_answer(tmp_path):
    import time
    from backend.services import service_request as sr
    n = make(tmp_path)
    now = time.time()
    n._write_pending([{"alert": alert(id=i, observation=i, ts=now), "clip_path": None, "until": now + 900, "unanswered": 1}
                      for i in ("one", "two", "three")])
    tried = []

    def post(cfg, payload, picture=None):
        tried.append(payload["Description"].split(" ")[0])
        return False, sr.NO_ANSWER, "no answer"

    n._post = post
    assert asyncio.run(n.resend_pending()) == 0
    assert tried == ["one"] and kept(n) == ["two", "three"]                # the silent system is not asked for the rest


def test_recheck_that_is_worse_confirms_and_an_unreadable_one_decides_nothing(tmp_path):
    n = make(tmp_path, confirm_wait_sec=30)

    async def run():
        n.notify(alert())
        assert n.notify(recheck("")) is False and "C_BLOCK_GF" in n._held              # no readable verdict: keep waiting
        assert n.notify(recheck("EXTREME", id="EVT-FU2")) is True
        await settle(n)

    asyncio.run(run())
    assert len(n.posts) == 1


def test_unreadable_settings_when_the_wait_ends_do_not_lose_the_request(tmp_path):
    n = make(tmp_path, confirm_wait_sec=0.05)

    async def run():
        n.notify(alert())
        n.config_path.write_text("{ not json")
        await asyncio.sleep(0.2)

    asyncio.run(run())
    assert n.posts == [] and kept(n) == ["EVT-1"] and n._held == {} and n._sending == set()


def test_cancelled_clip_does_not_stop_the_request(tmp_path):
    n = make(tmp_path)

    async def run():
        clip = asyncio.get_running_loop().create_future()
        n.notify(alert(), clip)
        await asyncio.sleep(0)
        clip.cancel()
        await settle(n)

    asyncio.run(run())
    assert len(n.posts) == 1 and n._sending == set()


# ── An unanswered request is looked up before it is sent again ───────

def unanswered(n, *ids):
    import time
    now = time.time()
    n._write_pending([{"alert": alert(id=i, ts=now), "clip_path": None, "until": now + 900, "unanswered": 1} for i in ids])


def test_unanswered_request_found_in_the_systems_list_is_not_sent_again(tmp_path):
    n = make(tmp_path)
    unanswered(n, "one")
    n.raised_already = lambda cfg, a: "ALEK-ALR-SR1703"
    assert asyncio.run(n.resend_pending()) == 1 and n.posts == [] and kept(n) == []
    logged = json.loads((tmp_path / "log.jsonl").read_text().splitlines()[-1])
    assert logged["sent"] is True and "SR1703" in logged["response"]


@pytest.mark.parametrize("answer", ["", None])
def test_unanswered_request_missing_from_the_list_or_not_checkable_is_sent_once_more(tmp_path, answer):
    n = make(tmp_path)
    unanswered(n, "one")
    n.raised_already = lambda cfg, a: answer
    assert asyncio.run(n.resend_pending()) == 1 and len(n.posts) == 1 and kept(n) == []


def test_lookup_matches_title_and_time_and_tells_unknown_from_missing(tmp_path, monkeypatch):
    import requests
    n = ServiceRequestNotifier(tmp_path / "x.json", tmp_path / "l.jsonl", env_get=lambda name, default="": default)
    cfg = dict(n.load_config(), enterprise_code="ALEKHYA", property_id="PM248", lookup_url="https://fm.example/list")
    a = alert(ts=1000.0)
    seen = {}
    answers = {"body": [{"Title": "HIGH alert at C_BLOCK_GF", "CDATE": 1000000, "SRId": "SR-9"}], "status": 200}

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.update(url=url, params=params, headers=headers)
        return Answer(answers["status"], answers["body"])

    monkeypatch.setattr(requests, "get", fake_get)
    assert n.raised_already(cfg, a) == "SR-9"
    assert seen["params"]["StartDate"] < 1000000 < seen["params"]["EndDate"] and seen["headers"] == {}
    answers["body"] = [{"Title": "HIGH alert at C_BLOCK_GF", "CDATE": 1000001}, {"Title": "Other", "CDATE": 1000000}]
    assert n.raised_already(cfg, a) == ""                           # listed requests, none is this one
    answers["body"] = {"data": []}
    assert n.raised_already(cfg, a) == ""
    answers["body"] = {"error": "x"}
    assert n.raised_already(cfg, a) is None                         # not a list: unknown
    answers["status"] = 500
    assert n.raised_already(cfg, a) is None
    assert n.raised_already(dict(cfg, lookup_url=""), a) is None    # not configured


# ── The sender's own thread ──────────────────────────────────────────

def wait_until(condition, seconds=5.0):
    import time
    end = time.time() + seconds
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_post_returns_at_once_and_a_slow_system_does_not_hold_up_the_caller(tmp_path):
    import threading
    import time
    n = make(tmp_path)
    seen = {}
    decide = n.notify

    def notify(*args):
        seen["decided_in"] = threading.current_thread().name
        return decide(*args)

    def slow_post(cfg, payload, picture=None):
        seen["sent_from"] = threading.get_ident()
        time.sleep(0.6)                                   # the outside system takes its time
        n.posts.append(payload)
        return True, 200, "{}"

    n.notify, n._post = notify, slow_post

    async def caller():
        ticks = 0
        started = time.time()
        n.post(alert())
        took = time.time() - started
        while not n.posts and time.time() - started < 5:
            await asyncio.sleep(0.01)                     # the caller's loop keeps running meanwhile
            ticks += 1
        return took, ticks

    try:
        took, ticks = asyncio.run(caller())
    finally:
        n.stop()
    assert took < 0.2 and ticks > 30 and len(n.posts) == 1
    assert seen["decided_in"] == "service-request" and seen["sent_from"] != threading.get_ident()


def test_second_look_works_across_posts_and_the_thread_stops_cleanly(tmp_path):
    n = make(tmp_path, confirm_wait_sec=30)
    try:
        n.post(alert())
        assert wait_until(lambda: "C_BLOCK_GF" in n._held) and n.posts == []
        n.post(recheck("HIGH"))
        assert wait_until(lambda: len(n.posts) == 1)
        assert "Second check" in n.posts[0]["Description"]
        thread = n._thread
        n.start()                                         # already running: nothing new is started
        assert n._thread is thread
    finally:
        n.stop()
    assert not thread.is_alive()


def test_clip_made_on_the_callers_loop_reaches_the_sender(tmp_path):
    n = make(tmp_path)
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"v")

    async def caller():
        async def make_clip():
            await asyncio.sleep(0.05)
            return {"path": str(clip)}

        n.post(alert(), asyncio.ensure_future(make_clip()))
        for _ in range(300):
            if n.posts:
                break
            await asyncio.sleep(0.01)

    try:
        asyncio.run(caller())
    finally:
        n.stop()
    assert len(n.posts) == 1 and len(n.posts[0]["videoUrl"]) == 1


def test_a_waiting_request_survives_the_thread_being_stopped(tmp_path):
    import time
    n = make(tmp_path, confirm_wait_sec=30)
    n.post(alert(ts=time.time()))
    assert wait_until(lambda: kept(n) == ["EVT-1"])
    n.stop()
    assert n.posts == [] and kept(n) == ["EVT-1"]            # still on disk for the next start
    assert n._held == {} and n._sending == set()             # and nothing in memory that would block it
    assert asyncio.run(n.resend_pending()) == 1 and len(n.posts) == 1 and kept(n) == []


def test_failed_request_is_logged_from_a_plain_thread_not_from_the_senders_loop(tmp_path, monkeypatch):
    import threading
    from backend.services import service_request as sr
    seen = []

    def capture(message, **kw):
        try:
            asyncio.get_running_loop()
            on_a_loop = True
        except RuntimeError:
            on_a_loop = False
        seen.append((threading.current_thread().name, on_a_loop, message))

    monkeypatch.setattr(sr.error_tracker, "capture_error", capture)
    n = make(tmp_path)
    n._post = lambda cfg, payload, picture=None: (False, 400, "bad request")
    try:
        n.post(alert())
        assert wait_until(lambda: len(seen) == 1)
    finally:
        n.stop()
    thread, on_a_loop, message = seen[0]
    assert thread == "service-request-log" and on_a_loop is False and "bad request" in message


def test_request_that_was_going_out_is_looked_up_before_it_is_sent_again(tmp_path):
    import time
    n = make(tmp_path, confirm_wait_sec=30)
    asked = []
    n.raised_already = lambda cfg, a: asked.append(a["id"]) or "SR-77"
    cfg = n.load_config()
    n._keep(alert(id="held", ts=time.time()), None, cfg)                       # waited for its second look, never sent
    n._keep(alert(id="out", ts=time.time()), None, cfg, going_out=True)        # the backend stopped while it was going out
    assert asyncio.run(n.resend_pending()) == 2
    assert asked == ["out"] and len(n.posts) == 1 and kept(n) == []            # "held" is sent, "out" was already raised


def test_going_out_mark_is_on_only_while_the_end_of_a_send_is_unknown(tmp_path):
    import json, time
    n = make(tmp_path)
    marks = lambda: [bool(x.get("going_out")) for x in json.loads(n.pending_path.read_text())]
    during = []
    n._post = lambda cfg, payload, picture=None: during.append(marks()) or (False, 503, "busy")
    asked = []
    n.raised_already = lambda cfg, a: asked.append(a["id"]) or ""
    asyncio.run(n._run(alert(ts=time.time()), n.load_config(), None))
    assert during[0] == [True] and marks() == [False]          # on while it is out, off once the system answered
    during.clear()
    assert asyncio.run(n.resend_pending()) == 0
    assert asked == [] and during == [[True]] and marks() == [False]      # no lookup for an answered one; marked again while out


def test_resend_pass_survives_a_setting_it_cannot_read(tmp_path):
    n = make(tmp_path, resend_every_sec="soon")
    assert n._resend_wait() == 300.0
    assert make(tmp_path, resend_every_sec=45)._resend_wait() == 45.0 and make(tmp_path, resend_every_sec=1)._resend_wait() == 30.0
    n.config_path.write_text('{"enabled": true, "severities": 5}')
    assert n._resend_wait() == 300.0


# ── Gaps found by the audit of 24 December ───────────────────────────

LIST = "https://fm.example/list"


@pytest.fixture
def error_log(monkeypatch):
    from backend.services import service_request as sr
    logged = []
    monkeypatch.setattr(sr.error_tracker, "capture_error", lambda message, **kw: logged.append(message))
    return logged


def answering(tmp_path, monkeypatch, status, body, **over):
    """A sender whose requests really go through _post, to a system that always answers the same."""
    import requests
    from backend.services import service_request as sr
    monkeypatch.setattr(sr, "RETRY_DELAYS", (0, 0, 0))
    n = make(tmp_path, **over)
    del n._post
    sent = []

    class Reply:
        status_code, text = status, body

    monkeypatch.setattr(requests, "post", lambda url, **kw: sent.append(url) or Reply())
    return n, sent


def test_single_picture_is_the_last_frame_when_asked_for_and_stays_with_the_request(tmp_path):
    n = make(tmp_path, single_picture="latest", picture_field="uploadimage")
    raise_alerts_with = lambda it, frames: asyncio.run(_one(it, frames))

    async def _one(it, frames):
        it.notify(alert(ts=4e9), None, frames)
        await asyncio.gather(*list(it._tasks))

    raise_alerts_with(n, FRAMES)
    assert n.uploads == [("image", "C_BLOCK_GF.jpeg")] and n.pictures[0][2] == base64.b64decode(FRAMES[-1])

    away = make(tmp_path, single_picture="latest", picture_field="uploadimage")
    away._post = lambda cfg, payload, picture=None: (False, 0, "network error")
    raise_alerts_with(away, FRAMES)
    later = make(tmp_path, single_picture="latest", picture_field="uploadimage")
    assert asyncio.run(later.resend_pending()) == 1 and later.pictures[0][2] == base64.b64decode(FRAMES[-1])

    for frames in (None, [], [None]):                         # no frames: the alert snapshot
        plain = make(tmp_path, single_picture="latest", picture_field="uploadimage")
        raise_alerts_with(plain, frames)
        assert plain.pictures[0][2].startswith(b"\xff\xd8pic")


@pytest.mark.parametrize("status", [500, 502, 504])
def test_gateway_error_is_looked_up_before_every_further_try(tmp_path, monkeypatch, error_log, status):
    import time
    n, sent = answering(tmp_path, monkeypatch, status, "bad gateway", lookup_url=LIST)
    answers = [None, "", "", ""]                               # list away, then: the request is not in it
    n.raised_already = lambda cfg, a: answers.pop(0)
    raise_alerts(n, alert(ts=time.time()))
    assert len(sent) == 1 and n._pending()[0]["going_out"] is True and "does not show it" in error_log[0]
    asyncio.run(n.resend_pending())
    assert len(sent) == 1 and kept(n) == ["EVT-1"]             # the list could not be asked: it waits
    for tries in (2, 3, 4):                                    # a long outage loses nothing
        asyncio.run(n.resend_pending())
        assert len(sent) == tries and kept(n) == ["EVT-1"]
    n.raised_already = lambda cfg, a: "SR-5"                   # stored after all: never sent again
    assert asyncio.run(n.resend_pending()) == 1 and len(sent) == 4 and kept(n) == []


def test_busy_server_and_a_system_without_a_list_are_tried_again_as_before(tmp_path, monkeypatch, error_log):
    n, sent = answering(tmp_path, monkeypatch, 503, "busy", lookup_url=LIST)
    raise_alerts(n, alert(ts=4e9))
    assert len(sent) == 4 and n._pending()[0]["going_out"] is False
    other, sent = answering(tmp_path, monkeypatch, 502, "bad gateway")
    raise_alerts(other, alert(ts=4e9))
    assert len(sent) == 4 and other._pending()[0]["going_out"] is False


def test_request_whose_list_never_answers_is_sent_in_the_last_pass(tmp_path):
    import time
    n = make(tmp_path, lookup_url=LIST)
    n.raised_already = lambda cfg, a: None
    n._ask_first.add("one")                                    # it was answered with HTTP 502
    entry = {"alert": alert(id="one", ts=time.time()), "clip_path": None, "going_out": True}
    n._write_pending([dict(entry, until=time.time() + 3600)])
    assert asyncio.run(n.resend_pending()) == 0 and n.posts == [] and kept(n) == ["one"]
    n._write_pending([dict(entry, until=time.time() + 60)])
    assert asyncio.run(n.resend_pending()) == 1 and len(n.posts) == 1 and kept(n) == []


@pytest.mark.parametrize("body, lookup", [('{"success": false, "message": "db error"}', ""), ('{"status": "error"}', LIST),
                                          ("<html>login</html>", LIST), ('{"Title": "HIGH alert"}', LIST)])
def test_a_200_that_does_not_confirm_the_request_is_not_taken_as_raised(tmp_path, monkeypatch, error_log, body, lookup):
    import time
    n, sent = answering(tmp_path, monkeypatch, 200, body, lookup_url=lookup)
    raise_alerts(n, alert(ts=time.time()))
    assert len(sent) == 1 and kept(n) == ["EVT-1"] and "HTTP 200 but" in error_log[0]
    n.raised_already = lambda cfg, a: ""
    asyncio.run(n.resend_pending())
    assert len(sent) == 2 and kept(n) == [] and len(error_log) == 2      # once more, then given up


def test_request_number_is_found_beyond_the_part_of_the_answer_that_is_kept(tmp_path, monkeypatch, error_log):
    body = json.dumps({"Description": "x" * 3000, "success": True, "SRId": "SR-1708"})
    n, sent = answering(tmp_path, monkeypatch, 200, body, lookup_url=LIST)
    raise_alerts(n, alert())
    assert len(sent) == 1 and kept(n) == [] and error_log == []
    assert "SR-1708" in json.loads((tmp_path / "log.jsonl").read_text().splitlines()[-1])["response"]


@pytest.mark.parametrize("text", ['{"enabled": true,', "[]", json.dumps(dict(SITE, url="")),
                                  json.dumps(dict(SITE, cooldown_sec="ten")), json.dumps(dict(SITE, severities=5))])
def test_unusable_settings_are_written_to_the_error_log(tmp_path, error_log, text):
    n = make(tmp_path)
    n.config_path.write_text(text)
    n.check_settings()
    n.check_settings()
    assert len(error_log) == 1 and "cannot be raised" in error_log[0]    # once for each problem

    async def run():
        return n.notify(alert()), n.notify(alert(severity="LOW"))

    assert asyncio.run(run()) == (False, False) and n.posts == []
    assert len(error_log) == 2 and "EVT-1" in error_log[1]               # and for the alert that got no request
    n.config_path.write_text(json.dumps(SITE))
    n.check_settings()
    n.config_path.write_text(text)
    n.check_settings()
    assert len(error_log) == 3                                           # broken again: said again


def test_switched_off_is_no_error(tmp_path, error_log):
    n = make(tmp_path, enabled=False)
    n.check_settings()

    async def run():
        return n.notify(alert())

    assert asyncio.run(run()) is False and error_log == []


def test_extreme_alert_raises_a_request_with_the_priority_of_high(tmp_path):
    n = make(tmp_path)
    raise_alerts(n, alert(severity="EXTREME"))
    assert n.posts[0]["Priority"] == "High" and n.posts[0]["Title"] == "EXTREME alert at C_BLOCK_GF"
    low = make(tmp_path, severities=["LOW"])
    raise_alerts(low, alert(severity="EXTREME"))
    assert low.posts == []


def test_incident_left_out_by_the_cooldown_is_noted_once(tmp_path, capsys):
    n = make(tmp_path)
    raise_alerts(n, alert(), recheck("HIGH"), alert(id="EVT-7", incident_id="INC-7"),
                 recheck("HIGH", id="EVT-8", incident_id="INC-7"), alert(id="EVT-9", incident_id="INC-9", severity="LOW"))
    noted = [line for line in capsys.readouterr().out.splitlines() if "⏭" in line]
    assert len(n.posts) == 1 and len(noted) == 1 and "EVT-7" in noted[0] and "cooldown_sec 600" in noted[0]


def test_ticket_has_the_time_its_picture_was_taken_not_when_the_model_finished(tmp_path):
    import time
    n = make(tmp_path, confirm_wait_sec=30)
    done = 1789899300.0

    async def run():
        n.notify(alert(ts=done, seen_at=done - 17.5))
        assert n._pending()[0]["alert"]["ts"] == done - 17.5 and "seen_at" not in n._pending()[0]["alert"]
        n.notify(recheck("HIGH", ts=done + 30, seen_at=done + 12.5))
        await settle(n)

    asyncio.run(run())
    shown = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(done - 17.5))
    assert n.posts[0]["CDATE"] == int((done - 17.5) * 1000) and n.posts[0]["Description"].endswith(f", {shown})")
    assert "Second check 30 s later" in n.posts[0]["Description"]


@pytest.mark.parametrize("seen_at", [None, "soon", 1789899300.959 + 5, 1789899300.959 - 3600])
def test_a_capture_time_that_cannot_be_right_leaves_the_time_of_the_alert(tmp_path, seen_at):
    n = make(tmp_path)
    raise_alerts(n, alert(seen_at=seen_at))
    assert n.posts[0]["CDATE"] == 1789899300959 and "2026-09-20 15:45:00" in n.posts[0]["Description"]
