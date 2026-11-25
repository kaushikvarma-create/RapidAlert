"""WhatsApp alert notifier: what is sent, to whom, how often, and that failures stay quiet."""
import asyncio
import base64
import json

import aiohttp
import pytest

from backend.services import whatsapp_notifier as wn
from backend.services.whatsapp_notifier import WhatsAppNotifier

TOKEN = "SECRET-TOKEN-VALUE"
JPEG = base64.b64encode(b"\xff\xd8fakejpeg\xff\xd9").decode()


ENV_KEYS = {"access_token": "WHATSAPP_ACCESS_TOKEN", "phone_number_id": "WHATSAPP_PHONE_NUMBER_ID",
            "recipients": "WHATSAPP_RECIPIENTS"}


def make(tmp_path, **over):
    """Settings go to whatsapp.json; the token, sender ID and recipients come from the (fake) .env."""
    env = {"WHATSAPP_ACCESS_TOKEN": TOKEN, "WHATSAPP_PHONE_NUMBER_ID": "1234567890",
           "WHATSAPP_RECIPIENTS": "+91 98765 43210, 919000000001"}
    cfg = {"enabled": True, "cooldown_sec": 600}
    for key, value in over.items():
        if key in ENV_KEYS:
            env[ENV_KEYS[key]] = ",".join(value) if isinstance(value, list) else value
        else:
            cfg[key] = value
    path = tmp_path / "whatsapp.json"
    path.write_text(json.dumps(cfg))
    n = WhatsAppNotifier(path, env_get=lambda name, default="": env.get(name, default))
    n.calls = []

    async def fake_post(url, token, json_body, form):
        n.calls.append({"url": url, "token": token, "json": json_body, "form": form})
        return (200, {"id": "MEDIA1"}) if url.endswith("/media") else (200, {"messages": [{"id": "wamid.1"}]})

    n._post = fake_post
    return n


def alert(**over):
    a = {"cam": "C_BLOCK_GF", "severity": "HIGH", "incident_id": "INC-1", "activity": "ACTIVE",
         "timestamp": "2026-11-25 18:51:28", "observation": "White smoke\nfills   the\tcorridor.", "thumbnail_b64": JPEG}
    a.update(over)
    return a


def messages(n):
    return [c for c in n.calls if c["url"].endswith("/messages")]


def test_high_alert_goes_to_every_recipient_with_picture(tmp_path):
    n = make(tmp_path)
    sent = asyncio.run(n.send_alert(alert(), n.load_config()))
    assert sent == 2
    assert sum(c["url"].endswith("/media") for c in n.calls) == 1          # one upload, reused
    msgs = messages(n)
    assert [m["json"]["to"] for m in msgs] == ["919876543210", "919000000001"]
    tpl = msgs[0]["json"]["template"]
    assert tpl["name"] == "high_alert" and tpl["language"] == {"code": "en"}
    header, body = tpl["components"]
    assert header == {"type": "header", "parameters": [{"type": "image", "image": {"id": "MEDIA1"}}]}
    texts = [p["text"] for p in body["parameters"]]
    assert texts == ["C_BLOCK_GF", "18:51:28", "White smoke fills the corridor."]   # no new lines or tabs
    assert msgs[0]["url"] == "https://graph.facebook.com/v25.0/1234567890/messages"


def test_only_configured_severities_and_no_manual_tests(tmp_path):
    n = make(tmp_path)
    cfg = n.load_config()
    assert n.should_send(alert(), cfg)
    assert not n.should_send(alert(severity="MEDIUM"), cfg)
    assert not n.should_send(alert(severity="LOW"), cfg)
    assert not n.should_send(alert(activity="MANUAL_TEST"), cfg)


def test_one_message_per_incident_and_per_camera_cooldown(tmp_path):
    n = make(tmp_path)

    async def run():
        first = n.notify(alert())
        followup = n.notify(alert(timestamp="2026-11-25 18:51:48"))               # same incident
        same_cam = n.notify(alert(incident_id="INC-2"))                           # same camera, within cooldown
        other_cam = n.notify(alert(cam="ENTRY_GATE", incident_id="INC-3"))
        await asyncio.gather(*list(n._tasks))
        return first, followup, same_cam, other_cam

    assert asyncio.run(run()) == (True, False, False, True)
    assert len(messages(n)) == 4                                                  # 2 alerts x 2 recipients
    cfg = n.load_config()
    later = n._last_sent["C_BLOCK_GF"] + 601
    assert n.should_send(alert(incident_id="INC-9"), cfg, now=later)              # cooldown over


@pytest.mark.parametrize("over", [{"enabled": False}, {"access_token": ""}, {"phone_number_id": ""}, {"recipients": []}])
def test_nothing_is_sent_when_not_configured(tmp_path, over):
    n = make(tmp_path, **over)

    async def run():
        return n.notify(alert())

    assert asyncio.run(run()) is False
    assert n.calls == []


def test_missing_or_broken_file_is_quiet(tmp_path):
    full_env = lambda name, default="": {"WHATSAPP_ACCESS_TOKEN": TOKEN, "WHATSAPP_PHONE_NUMBER_ID": "1",
                                         "WHATSAPP_RECIPIENTS": "919876543210"}.get(name, default)
    n = WhatsAppNotifier(tmp_path / "nope.json", env_get=full_env)
    assert n.notify(alert()) is False
    bad = tmp_path / "whatsapp.json"
    bad.write_text("{ not json")
    assert WhatsAppNotifier(bad, env_get=full_env).notify(alert()) is False


def test_credentials_in_the_settings_file_are_ignored(tmp_path):
    path = tmp_path / "whatsapp.json"
    path.write_text(json.dumps({"enabled": True, "access_token": "FROM-JSON", "phone_number_id": "9",
                                "recipients": ["911111111111"]}))
    n = WhatsAppNotifier(path, env_get=lambda name, default="": default)
    cfg = n.load_config()
    assert cfg["access_token"] == "" and cfg["phone_number_id"] == "" and cfg["recipients"] == []
    assert "WHATSAPP_PHONE_NUMBER_ID" in n.config_problem(cfg)


def test_refused_request_is_not_retried_and_token_is_never_printed(tmp_path, capsys, monkeypatch):
    n = make(tmp_path)
    monkeypatch.setattr(wn, "RETRY_DELAYS", (0, 0, 0))

    async def refused(url, token, json_body, form):
        n.calls.append({"url": url})
        if url.endswith("/media"):
            return 200, {"id": "M"}
        return 401, {"error": {"code": 190, "message": "Error validating access token"}}

    n._post = refused
    assert asyncio.run(n.send_alert(alert(), n.load_config())) == 0
    assert len(messages(n)) == 2                                                  # one try per recipient
    out = capsys.readouterr().out
    assert "expired or invalid" in out and TOKEN not in out and "…3210" in out
    assert "919876543210" not in out                                              # numbers are not logged in full


def test_network_failure_is_retried_then_reported(tmp_path, capsys, monkeypatch):
    n = make(tmp_path, recipients=["919876543210"], template_header_image=False)
    monkeypatch.setattr(wn, "RETRY_DELAYS", (0, 0, 0))
    attempts = []

    async def flaky(url, token, json_body, form):
        attempts.append(url)
        if len(attempts) < 3:
            raise aiohttp.ClientConnectionError("no route")
        return 200, {"messages": [{"id": "x"}]}

    n._post = flaky
    assert asyncio.run(n.send_alert(alert(), n.load_config())) == 1
    assert len(attempts) == 3


def test_no_picture_uses_fallback_template_or_sends_nothing(tmp_path, capsys):
    n = make(tmp_path, recipients=["919876543210"])
    assert asyncio.run(n.send_alert(alert(thumbnail_b64=None), n.load_config())) == 0
    assert n.calls == [] and "NOT sent" in capsys.readouterr().out

    n = make(tmp_path, recipients=["919876543210"], fallback_text_template="high_alert_text")
    assert asyncio.run(n.send_alert(alert(thumbnail_b64=None), n.load_config())) == 1
    tpl = messages(n)[0]["json"]["template"]
    assert tpl["name"] == "high_alert_text" and [c["type"] for c in tpl["components"]] == ["body"]


def test_alert_engine_calls_the_notifier_and_survives_its_failure():
    from backend.services.alert_engine import AlertEngine
    seen = []
    eng = AlertEngine()
    eng.set_notifier(seen.append)
    res = {"severity": "HIGH", "safety": "DANGER", "observation": "x"}
    a = asyncio.run(eng.process("CAM", dict(res)))
    assert a is not None and seen and seen[0]["id"] == a["id"]

    def boom(_):
        raise RuntimeError("down")

    eng.set_notifier(boom)
    assert asyncio.run(eng.process("CAM", dict(res))) is not None
