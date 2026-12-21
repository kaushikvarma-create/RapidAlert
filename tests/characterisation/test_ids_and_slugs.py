"""
Pins the formats of the ids and names that other code, stored rows and file names depend on.

What:
  - event and incident ids made by AlertEngine.process (backend/services/alert_engine.py), for
    routine checks, motion triggers and follow-ups, with the clock replaced by a fixed time;
  - the incident id the scheduler makes up itself when there is no alert (the expression
    `f"INC-{cam_name}-{int(rec_ts)}"` in DeadlineScheduler._analyze_job), driven through
    _analyze_job with recording fakes;
  - clip names and clip addresses (ClipService.clip_name, ClipService.url_for);
  - the slug functions, on ONE list of invented camera names: get_safe_cam_slug (live-view
    path), service_request._slug (ticket file names), clip_service._safe (clip file names), the
    id slug of the alert engine, and the two JavaScript rules of frontend/app.js (_getCamSlug,
    _eid). The JavaScript rules are written again in Python below from the quoted source lines;
    the test fails when those lines change in app.js, and where the `gjs` shell is installed the
    expression taken from app.js is also run and compared.

There is no golden file: the expected values are the literals in this file, written by hand
from one run of today's code. To change one on purpose, edit the literal here; like a golden,
it may change only in a commit that carries the owner's sign-off.
Run: python3 -m pytest tests/characterisation/test_ids_and_slugs.py -q -p no:cacheprovider

Relied on by: every later step that moves the alert engine, the scheduler, the clip service,
the live-view gateway or the ticket sender (stored rows and files keep these names).
"""
import asyncio
import json
import re
import shutil
import subprocess
import sys
import time as real_time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import backend.services.alert_engine as alert_engine_module  # noqa: E402
import backend.services.clip_service as clip_service_module  # noqa: E402
import backend.services.scheduler as scheduler_module  # noqa: E402
from backend.services.alert_engine import AlertEngine  # noqa: E402
from backend.services.clip_service import ClipService, _safe  # noqa: E402
from backend.services.mediamtx_service import get_safe_cam_slug  # noqa: E402
from backend.services.scheduler import DeadlineScheduler  # noqa: E402
from backend.services.service_request import _slug  # noqa: E402

APP_JS = ROOT / "frontend" / "app.js"

# ══════════════════════════════════════════════════════════════════════════════
#  The JavaScript rules, written again in Python
# ══════════════════════════════════════════════════════════════════════════════
# Source lines read from frontend/app.js (the design cites them as app.js:749-752):
#
#   _getCamSlug(name) {
#     // Must match get_safe_cam_slug() in backend/services/mediamtx_service.py exactly.
#     return (name || '').trim().toLowerCase().replace(/[^a-z0-9_]/g, '_') || 'cam';
#   },
#
# and, further down in the same file:
#
#   // CSS ID-safe encoding for camera names
#   _eid(name) {
#     return name.replace(/[^a-zA-Z0-9_-]/g, '_');
#   },
JS_SLUG_LINE = "return (name || '').trim().toLowerCase().replace(/[^a-z0-9_]/g, '_') || 'cam';"
JS_EID_LINE = "return name.replace(/[^a-zA-Z0-9_-]/g, '_');"

# What String.prototype.trim removes: the WhiteSpace and LineTerminator code points of ECMAScript.
_JS_SPACE = set("\t\n\x0b\x0c\r \xa0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff") | {chr(c) for c in range(0x2000, 0x200B)}


def _js_trim(text: str) -> str:
    start, end = 0, len(text)
    while start < end and text[start] in _JS_SPACE:
        start += 1
    while end > start and text[end - 1] in _JS_SPACE:
        end -= 1
    return text[start:end]


def _js_replace_units(text: str, keep: str) -> str:
    """
    replace(/[^...]/g, '_') without the u flag works on UTF-16 code units, so a character
    outside the basic plane (two code units) becomes two underscores.
    """
    raw = text.encode("utf-16-le")
    out = []
    for i in range(0, len(raw), 2):
        unit = int.from_bytes(raw[i:i + 2], "little")
        out.append(chr(unit) if unit < 128 and chr(unit) in keep else "_")
    return "".join(out)


_LOWER_DIGITS = "abcdefghijklmnopqrstuvwxyz0123456789_"
_EID_KEEP = _LOWER_DIGITS + "ABCDEFGHIJKLMNOPQRSTUVWXYZ-"


def js_get_cam_slug(name) -> str:
    return _js_replace_units(_js_trim(name or "").lower(), _LOWER_DIGITS) or "cam"


def js_eid(name: str) -> str:
    return _js_replace_units(name, _EID_KEEP)


# ══════════════════════════════════════════════════════════════════════════════
#  One name list, every slug rule
# ══════════════════════════════════════════════════════════════════════════════
# name -> (live-view path: Python, live-view path: JavaScript, ticket file, clip file,
#          id slug of the alert engine, JavaScript element id)
SLUGS = {
    "CAM_A":            ("cam_a", "cam_a", "CAM_A", "CAM_A", "CAM_A", "CAM_A"),
    "Gate 1":           ("gate_1", "gate_1", "Gate_1", "Gate_1", "GATE_1", "Gate_1"),
    "gate-2 north":     ("gate_2_north", "gate_2_north", "gate-2_north", "gate-2_north", "GATE-2_NORTH", "gate-2_north"),
    "Yard/East #3":     ("yard_east__3", "yard_east__3", "Yard_East_3", "Yard_East_3", "YARD/EAST_#3", "Yard_East__3"),
    "  Lobby  ":        ("lobby", "lobby", "Lobby", "Lobby", "__LOBBY__", "__Lobby__"),
    "Dock.4 (rear)":    ("dock_4__rear_", "dock_4__rear_", "Dock_4_rear", "Dock_4_rear", "DOCK.4_(REAR)", "Dock_4__rear_"),
    "Café Tür": ("caf__t_r", "caf__t_r", "Caf_T_r", "Caf_T_r", "CAFÉ_TÜR", "Caf__T_r"),
    "CAM__B":           ("cam__b", "cam__b", "CAM__B", "CAM__B", "CAM__B", "CAM__B"),
    "1st Floor":        ("1st_floor", "1st_floor", "1st_Floor", "1st_Floor", "1ST_FLOOR", "1st_Floor"),
    'Bay & "Ramp"':     ("bay____ramp_", "bay____ramp_", "Bay_Ramp", "Bay_Ramp", 'BAY_&_"RAMP"', "Bay____Ramp_"),
    "Gate\xa01\xa0": ("gate_1", "gate_1", "Gate_1", "Gate_1", "GATE\xa01\xa0", "Gate_1_"),
    "İstasyon":    ("i_stasyon", "i_stasyon", "stasyon", "stasyon", "İSTASYON", "_stasyon"),
    "":                 ("cam", "cam", "camera", "clip", "", ""),
    "   ":              ("cam", "cam", "camera", "clip", "___", "___"),
    "___":              ("___", "___", "camera", "clip", "___", "___"),
    # The three names below are where the Python rule and the JavaScript rule DISAGREE today.
    "Cam \U0001F600":   ("cam__", "cam___", "Cam", "Cam", "CAM_\U0001F600", "Cam___"),      # outside the basic plane
    "\ufeffCAM_C":      ("_cam_c", "cam_c", "CAM_C", "CAM_C", "\ufeffCAM_C", "_CAM_C"),     # byte-order mark in front
    "\x1fCAM_D":        ("cam_d", "_cam_d", "CAM_D", "CAM_D", "\x1fCAM_D", "_CAM_D"),       # control character in front
}
PYTHON_AND_JS_DISAGREE = {"Cam \U0001F600", "\ufeffCAM_C", "\x1fCAM_D"}


def _alert_id_slug(name: str) -> str:
    """The id slug as the alert engine really builds it: taken out of a real event id."""
    alert = _alerts_at_fixed_time([dict(cam_name=name, is_incident=True)])[0]
    prefix, suffix = "EVT-", f"-{TS_CODE}-{SUFFIX}-TRIGGER"
    assert alert["id"].startswith(prefix) and alert["id"].endswith(suffix)
    return alert["id"][len(prefix):-len(suffix)]


@pytest.mark.parametrize("name", list(SLUGS), ids=[ascii(n) for n in SLUGS])
def test_every_slug_rule_on_one_name(name):
    stream_py, stream_js, ticket, clip, alert_id, element_id = SLUGS[name]
    assert get_safe_cam_slug(name) == stream_py
    assert js_get_cam_slug(name) == stream_js
    assert _slug(name) == ticket
    assert _safe(name) == clip
    assert _alert_id_slug(name) == alert_id
    assert js_eid(name) == element_id


def test_python_and_javascript_live_view_slug_agree_except_on_the_three_known_names():
    differ = {name for name in SLUGS if get_safe_cam_slug(name) != js_get_cam_slug(name)}
    assert differ == PYTHON_AND_JS_DISAGREE


def test_different_camera_names_can_share_one_live_view_path():
    # Pinned as it is: the rule is not one-to-one.
    assert get_safe_cam_slug("Gate 1") == get_safe_cam_slug("gate-1") == get_safe_cam_slug("GATE_1") == "gate_1"


def test_slug_fallbacks_for_missing_values():
    assert _slug(None) == "camera" and _safe(None) == "clip"
    assert js_get_cam_slug(None) == "cam"


def test_the_quoted_javascript_lines_are_still_in_app_js():
    source = APP_JS.read_text(encoding="utf-8")
    slug_body = re.search(r"_getCamSlug\(name\)\s*\{(.*?)\n\s*\},", source, re.S)
    eid_body = re.search(r"_eid\(name\)\s*\{(.*?)\n\s*\},", source, re.S)
    assert slug_body and eid_body
    slug_code = [ln.strip() for ln in slug_body.group(1).splitlines() if ln.strip() and not ln.strip().startswith("//")]
    eid_code = [ln.strip() for ln in eid_body.group(1).splitlines() if ln.strip() and not ln.strip().startswith("//")]
    assert slug_code == [JS_SLUG_LINE]
    assert eid_code == [JS_EID_LINE]


def test_the_python_copy_equals_the_real_javascript_where_gjs_is_installed(tmp_path):
    gjs = shutil.which("gjs")
    if not gjs:
        pytest.skip("gjs is not installed; the Python copy is then checked against the literals only")
    source = APP_JS.read_text(encoding="utf-8")
    slug_body = re.search(r"_getCamSlug\(name\)\s*\{(.*?)\n\s*\},", source, re.S).group(1)
    eid_body = re.search(r"_eid\(name\)\s*\{(.*?)\n\s*\},", source, re.S).group(1)
    names = list(SLUGS)
    script = tmp_path / "slug_rules.js"
    script.write_text(
        f"const slug = function(name) {{{slug_body}\n}};\n"
        f"const eid = function(name) {{{eid_body}\n}};\n"
        f"const names = {json.dumps(names)};\n"                       # ASCII-only: \\uXXXX escapes
        "print(JSON.stringify(names.map(n => [slug(n), eid(n)])));\n",
        encoding="utf-8",
    )
    done = subprocess.run([gjs, str(script)], capture_output=True, text=True, timeout=30, cwd=str(tmp_path))
    assert done.returncode == 0, done.stderr
    from_js = json.loads(done.stdout.strip().splitlines()[-1])
    assert from_js == [[js_get_cam_slug(n), js_eid(n)] for n in names]
    assert from_js == [[SLUGS[n][1], SLUGS[n][5]] for n in names]


# ══════════════════════════════════════════════════════════════════════════════
#  Event and incident ids of the alert engine
# ══════════════════════════════════════════════════════════════════════════════
FIXED_LOCAL = real_time.struct_time((2026, 1, 2, 3, 4, 5, 4, 2, 0))    # 2026-01-02 03:04:05, as local time
FIXED_EPOCH = 1700000000.0625                                         # .0625 is exact: milliseconds part 62
TS_CODE, SUFFIX = "20260102030405", "062"


def _alerts_at_fixed_time(calls: list, engine: AlertEngine = None) -> list:
    """Run AlertEngine.process for each call with the clock and the trigger lists replaced."""
    patch = pytest.MonkeyPatch()
    try:
        fake_time = SimpleNamespace(
            time=lambda: FIXED_EPOCH,
            strftime=lambda fmt, *args: real_time.strftime(fmt, FIXED_LOCAL),
        )
        settings = SimpleNamespace(alert_severity_triggers=["HIGH", "MEDIUM"], alert_safety_triggers=["DANGER", "WARNING"])
        patch.setattr(alert_engine_module, "time", fake_time)
        patch.setattr(alert_engine_module, "config_manager", SimpleNamespace(get=lambda: settings))
        engine = engine or AlertEngine()

        async def run():
            out = []
            for kwargs in calls:
                kwargs = dict(kwargs)
                kwargs.setdefault("result", {"severity": "HIGH", "safety": "DANGER", "observation": "synthetic"})
                out.append(await engine.process(**kwargs))
            return out

        return asyncio.run(run())
    finally:
        patch.undo()


def test_routine_check_ids():
    alert = _alerts_at_fixed_time([dict(cam_name="CAM_A")])[0]
    assert alert["id"] == "EVT-CAM_A-20260102030405-062-PERIODIC"
    assert alert["incident_id"] == "PER-CAM_A-20260102030405-062"
    assert (alert["trigger_mode"], alert["trigger_badge"]) == ("PERIODIC", "⏱️ PERIODIC")
    assert (alert["cycle"], alert["delay_sec"], alert["is_periodic"]) == (0, 0.0, True)
    assert alert["timestamp"] == "2026-01-02 03:04:05" and alert["ts"] == FIXED_EPOCH


def test_trigger_ids():
    alert = _alerts_at_fixed_time([dict(cam_name="Gate 1", is_incident=True)])[0]
    assert alert["id"] == "EVT-GATE_1-20260102030405-062-TRIGGER"
    assert alert["incident_id"] == "INC-GATE_1-20260102030405-062"
    assert (alert["trigger_mode"], alert["trigger_badge"]) == ("TRIGGER", "⚡ TRIGGER")


def test_a_given_incident_id_is_kept_in_every_mode():
    given = "INC-GIVEN-1"
    alerts = _alerts_at_fixed_time([
        dict(cam_name="Gate 1", incident_id=given),
        dict(cam_name="Gate 1", incident_id=given, is_incident=True),
        dict(cam_name="Gate 1", incident_id=given, is_incident=True, is_followup=True, cycle=2),
    ])
    assert [a["incident_id"] for a in alerts] == [given, given, given]


def test_followup_ids_and_badges():
    first, third = _alerts_at_fixed_time([
        dict(cam_name="Gate 1", is_incident=True, is_followup=True, cycle=1, delay_sec=10.0),
        dict(cam_name="Gate 1", is_incident=True, is_followup=True, cycle=3, delay_sec=45.9),
    ])
    assert first["id"] == "EVT-GATE_1-20260102030405-062-FOLLOWUP"
    assert first["incident_id"] == "INC-GATE_1-20260102030405-062"
    assert first["trigger_badge"] == "\U0001f504 FOLLOW-UP (+10s)"
    assert third["id"] == "EVT-GATE_1-20260102030405-062-FOLLOWUP-C3"
    assert third["trigger_badge"] == "\U0001f504 FOLLOW-UP #3 (+45s)"
    assert (third["trigger_mode"], third["cycle"], third["delay_sec"]) == ("FOLLOWUP", 3, 45.9)


def test_followup_takes_the_incident_id_of_its_parent_and_links_back():
    engine = AlertEngine()
    parent = _alerts_at_fixed_time([dict(cam_name="Gate 1", is_incident=True, incident_id="INC-PARENT-1")], engine)[0]
    child = _alerts_at_fixed_time(
        [dict(cam_name="Gate 1", is_incident=True, is_followup=True, parent_id=parent["id"])], engine)[0]
    assert child["incident_id"] == "INC-PARENT-1" and child["parent_id"] == parent["id"]
    assert parent["followup_id"] == child["id"] == "EVT-GATE_1-20260102030405-062-FOLLOWUP"


def test_followup_with_an_unknown_parent_starts_a_new_incident_id():
    child = _alerts_at_fixed_time(
        [dict(cam_name="Gate 1", is_incident=True, is_followup=True, parent_id="EVT-NOT-IN-MEMORY")])[0]
    assert child["incident_id"] == "INC-GATE_1-20260102030405-062"


def test_the_id_slug_only_upper_cases_and_replaces_spaces():
    alert = _alerts_at_fixed_time([dict(cam_name="Yard/East #3", is_incident=True)])[0]
    assert alert["id"] == "EVT-YARD/EAST_#3-20260102030405-062-TRIGGER"      # slash and hash stay in the id
    assert alert["incident_id"] == "INC-YARD/EAST_#3-20260102030405-062"


# ══════════════════════════════════════════════════════════════════════════════
#  The incident id the scheduler makes up when there is no alert
# ══════════════════════════════════════════════════════════════════════════════
def _saved_by_scheduler(cam: str, job_extra: dict, model_result: dict) -> dict:
    """Run one job through _analyze_job with no alert and return the keywords of storage.save."""
    patch = pytest.MonkeyPatch()
    try:
        patch.setattr(scheduler_module, "clip_service", MagicMock())
        patch.setattr(scheduler_module, "service_request", MagicMock())
        patch.setattr(scheduler_module, "time", SimpleNamespace(time=lambda: 1700000000.9, monotonic=real_time.monotonic))
        cams = MagicMock()
        cams.get_cam.return_value = {"name": cam}
        storage = MagicMock()
        sched = DeadlineScheduler(
            camera_manager=cams, frame_store=MagicMock(), vlm_pool=MagicMock(), prompt_manager=MagicMock(),
            result_store=MagicMock(), alert_engine=MagicMock(), max_concurrency=4, storage=storage,
        )
        sched.vlm_pool.analyze = AsyncMock(return_value=dict(model_result))
        sched.alert_engine.process = AsyncMock(return_value=None)
        job = {"cam": cam, "frames_b64": ["c3ludGhldGlj"], "thumbs_b64": [], "thumbnail_b64": "c3ludGhldGlj",
               "trigger_time": real_time.monotonic(), **job_extra}
        asyncio.run(sched._analyze_job(job))
        assert storage.save.call_count == 1 and storage.save_incident_frames.call_count == 0
        return storage.save.call_args.kwargs
    finally:
        patch.undo()


def test_scheduler_incident_id_without_an_alert_uses_the_raw_camera_name_and_whole_seconds():
    saved = _saved_by_scheduler("Gate 1", {}, {"severity": "LOW", "safety": "OK"})
    # Not the format of the alert engine: the name is not upper-cased, the space stays, and the
    # time is seconds since 1970 instead of a date code.
    assert saved["incident_id"] == "INC-Gate 1-1700000000"
    assert saved["event_id"] == "INC-Gate 1-1700000000"
    assert saved["trigger_mode"] == "TRIGGER" and saved["parent_id"] is None and saved["clip_path"] is None


def test_scheduler_incident_id_uses_the_time_in_the_result_when_there_is_one():
    saved = _saved_by_scheduler("CAM_A", {}, {"severity": "LOW", "safety": "OK", "ts": 1650000000.7})
    assert saved["incident_id"] == saved["event_id"] == "INC-CAM_A-1650000000"


def test_scheduler_keeps_the_incident_id_of_the_job_and_uses_it_as_event_id_too():
    saved = _saved_by_scheduler("CAM_A", {"incident_id": "INC-GIVEN-1", "parent_id": "EVT-PARENT-1"},
                                {"severity": "LOW", "safety": "OK"})
    assert saved["incident_id"] == saved["event_id"] == "INC-GIVEN-1"
    assert saved["parent_id"] == "EVT-PARENT-1"


# ══════════════════════════════════════════════════════════════════════════════
#  Clip names
# ══════════════════════════════════════════════════════════════════════════════
@pytest.fixture
def clips(tmp_path, monkeypatch):
    # clip_name formats the event time as local time; UTC is used here so the test is the same everywhere.
    monkeypatch.setattr(clip_service_module, "time", SimpleNamespace(
        strftime=real_time.strftime, localtime=real_time.gmtime))
    return ClipService(config_path=tmp_path / "clips.json", video_dir=tmp_path / "video", env_get=lambda *a, **k: "")


def test_clip_names(clips):
    at = 1700000000.9                                   # 2023-11-14 22:13:20 UTC
    assert clips.clip_name("Gate 1", at, "HIGH") == "Gate_1_20231114_221320_HIGH"
    assert clips.clip_name("Gate 1", at) == "Gate_1_20231114_221320"
    assert clips.clip_name("Gate 1", at, "") == "Gate_1_20231114_221320"
    assert clips.clip_name("CAM_A", at, "MEDIUM") == "CAM_A_20231114_221320_MEDIUM"
    assert clips.clip_name("Yard/East #3", at, "high/extreme") == "Yard_East_3_20231114_221320_high_extreme"
    assert clips.clip_name("", at, "HIGH") == "clip_20231114_221320_HIGH"
    assert clips.clip_name("Gate 1", at, "!!") == "Gate_1_20231114_221320_clip"     # a label of signs only


def test_clip_address():
    assert ClipService.url_for("Gate_1_20231114_221320_HIGH") == "/clips/video/Gate_1_20231114_221320_HIGH.mp4"
    assert clip_service_module.VIDEO_URL_PREFIX == "/clips/video"
