"""
Pins the request body the model client sends to a model server.

What: `_EndpointShard._infer` (backend/services/vlm_client.py) builds the JSON body of
POST <shard url>/v1/chat/completions. Each case below runs `_infer` against a fake session
that records the keyword `json=` and answers with a canned reply. The recorded body is written
as canonical JSON (sorted keys, two-space indent, UTF-8, one final newline) and compared byte
for byte with tests/golden/model_request/<case>.json. No connection is ever opened: the shard
is given a fake session object and a host name that cannot resolve.

Relied on by: step 11 (the request recorded by the fake model server must equal these files)
and by every later step that moves or splits the model client.

Regenerate on purpose:
    RA_UPDATE_GOLDEN=1 python3 -m pytest tests/characterisation/test_model_request.py -q -p no:cacheprovider
A golden may change only in a commit that carries the owner's sign-off.
"""
import asyncio
import base64
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services.vlm_client import _EndpointShard  # noqa: E402

GOLDEN_DIR = ROOT / "tests" / "golden" / "model_request"
UPDATE = os.environ.get("RA_UPDATE_GOLDEN") == "1"

# Synthetic values only. The host cannot resolve (RFC 2606 ".invalid") and is never contacted.
SHARD_URL = "http://model.invalid:9"
MODEL_NAME = "synthetic/model-under-test"
CANNED_REPLY = '{"observation": "synthetic", "severity": "LOW", "safety": "OK"}'


def _frame(n: int) -> str:
    """A stand-in for one base64 JPEG: the text is fixed, so the golden is stable."""
    return base64.b64encode(f"synthetic-frame-{n}".encode()).decode()


class _FakeResponse:
    status = 200

    async def json(self):
        return {
            "choices": [{"message": {"content": CANNED_REPLY}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        }

    async def text(self):
        return CANNED_REPLY

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    """Records every post(); has no other method, so any other use of the session fails loudly."""

    def __init__(self):
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _FakeResponse()


def _image_job(frames, labels=None, cam="CAM_A", prompt="SYNTHETIC PROMPT for CAM_A"):
    # Same shape as the job MIGAwareVLMPool.analyze() builds:
    #   job = {"cam": cam_name, "frames_b64": frame_b64, "prompt": system_prompt, "labels": labels}
    return {"cam": cam, "frames_b64": frames, "prompt": prompt, "labels": labels}


def _text_job(**over):
    # Same shape as the job MIGAwareVLMPool.query_text() builds.
    job = {
        "type": "text",
        "cam": "compliance_check",
        "prompt": "SYNTHETIC QUESTION: is the checklist consistent?",
        "system_msg": "SYNTHETIC SYSTEM MESSAGE.",
        "frames_b64": [],
        "max_tokens": 300,
        "temperature": 0.0,
    }
    job.update(over)
    return job


CASES = {
    # the four cases named in the step
    "one_frame": _image_job([_frame(1)]),
    "four_frames_labels": _image_job(
        [_frame(1), _frame(2), _frame(3), _frame(4)],
        labels=["t -10.0s", "t -6.7s", "t -3.3s", "t 0.0s (Current)"],
        cam="Gate 1", prompt="SYNTHETIC PROMPT for Gate 1",
    ),
    "five_frames": _image_job([_frame(1), _frame(2), _frame(3), _frame(4), _frame(5)]),
    "text_job": _text_job(),
    # branches of the same code that the four cases do not reach
    "three_frames_mixed_labels": _image_job(
        [_frame(1), _frame(2), _frame(3)],
        labels=["Frame 1 (before)", "frame two, lower case"],   # third label missing -> computed
    ),
    "text_job_defaults": {"cam": "compliance_check", "prompt": "SYNTHETIC QUESTION with defaults"},
}


def _capture(job: dict):
    session = _FakeSession()
    shard = _EndpointShard(
        url=SHARD_URL, model=MODEL_NAME, weight=1, max_concurrent=1, queue_depth=1, session=session,
    )
    result = asyncio.run(shard._infer(dict(job)))
    return session.calls, result


def _canonical(payload) -> str:
    return json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


@pytest.mark.parametrize("name", sorted(CASES))
def test_request_body_equals_golden(name):
    calls, _ = _capture(CASES[name])
    assert len(calls) == 1, "one request per job when the server answers 200"
    url, kwargs = calls[0]
    assert url == SHARD_URL + "/v1/chat/completions"
    assert sorted(kwargs) == ["json"], "the body is passed as json= and nothing else is passed"

    text = _canonical(kwargs["json"])
    path = GOLDEN_DIR / f"{name}.json"
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    assert path.exists(), f"missing golden {path}; see the docstring for the command"
    assert path.read_bytes() == text.encode("utf-8")


def test_golden_folder_holds_exactly_the_cases():
    assert sorted(p.name for p in GOLDEN_DIR.glob("*")) == sorted(f"{n}.json" for n in CASES)


def test_one_frame_given_as_a_string_sends_the_same_body():
    # analyze() accepts "str | list[str]"; a bare string is wrapped in a list by _infer.
    as_list, _ = _capture(_image_job([_frame(1)]))
    as_str, _ = _capture(_image_job(_frame(1)))
    assert _canonical(as_str[0][1]["json"]) == _canonical(as_list[0][1]["json"])


def test_labels_are_ignored_for_a_single_frame():
    plain, _ = _capture(_image_job([_frame(1)]))
    labelled, _ = _capture(_image_job([_frame(1)], labels=["t 0.0s (Current)"]))
    assert _canonical(labelled[0][1]["json"]) == _canonical(plain[0][1]["json"])


def test_camera_name_is_not_part_of_the_body():
    a, _ = _capture(_image_job([_frame(1)], cam="CAM_A", prompt="P"))
    b, _ = _capture(_image_job([_frame(1)], cam="Gate 1", prompt="P"))
    assert _canonical(a[0][1]["json"]) == _canonical(b[0][1]["json"])


def test_job_without_frames_is_sent_as_a_text_job_even_without_the_type_key():
    calls, result = _capture({"cam": "CAM_A", "frames_b64": [], "prompt": "P", "labels": None})
    body = calls[0][1]["json"]
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert body["messages"][1]["content"] == "P"          # a plain string, not a content list
    assert "repetition_penalty" not in body
    assert result["text"] == CANNED_REPLY                 # text jobs return the raw reply


def test_image_job_reply_goes_through_the_parser_and_carries_token_counts():
    _, result = _capture(CASES["one_frame"])
    assert result["cam"] == "CAM_A" and result["severity"] == "LOW" and result["safety"] == "OK"
    assert (result["prompt_tokens"], result["completion_tokens"], result["total_tokens"], result["tokens"]) == (11, 7, 18, 18)
