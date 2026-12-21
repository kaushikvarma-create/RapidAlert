"""
Pins how a model result becomes a severity, a safety word and an alert: the three places that
decide it today, each exactly as it is, including where they disagree.

  1. DeadlineScheduler._apply_severity_policy (backend/services/scheduler.py): checklist flags
     that the camera's own lists confirm, then the conservative fallback.
  2. The "DANGER override" inside DeadlineScheduler._analyze_job (the statement
     `if res.get("safety", "").upper() == "DANGER" and res.get("severity", "").upper() not in
     ("HIGH", "EXTREME"): res["severity"] = "HIGH"`). It is inline code, so it is driven through
     _analyze_job with recording fakes, once with the policy switched off (the override alone)
     and once with the policy on (what really reaches the alert engine).
  3. AlertEngine.process (backend/services/alert_engine.py): alert or not, and the severity and
     safety the alert carries, for the trigger lists of the code defaults.

The golden tests/golden/policy_table.json holds the full cross product of severity word x
safety word x checklist situation (section "policy"), the flag matching rule including the
longer-than-18-characters containment rule ("flag_matching"), the override alone, the alert
decision per mode, the end-to-end rows with the EXTREME remap ("end_to_end", "disagreements")
and the chain reply text -> parser -> policy for the replies of test_reply_parser.py.

Relied on by: every later step that moves the scheduler, the policy or the alert engine. The
table is the one the owner reviews.

Regenerate on purpose:
    RA_UPDATE_GOLDEN=1 python3 -m pytest tests/characterisation/test_severity_policy.py -q -p no:cacheprovider
(the section "reply_to_policy" reads the reply texts from tests/golden/replies/parsed.json, so
when the replies of test_reply_parser.py change, regenerate that golden first and this one after it)
A golden may change only in a commit that carries the owner's sign-off.

Everything here is synthetic: invented camera, invented checklists, fakes for every collaborator.
No model server, camera, database, clip or ticket code is reached.
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import backend.services.alert_engine as alert_engine_module  # noqa: E402
import backend.services.scheduler as scheduler_module  # noqa: E402
from backend.core.config import DEFAULT_ALERT_SAFETIES, DEFAULT_ALERT_SEVERITIES  # noqa: E402
from backend.services.alert_engine import AlertEngine  # noqa: E402
from backend.services.scheduler import DeadlineScheduler  # noqa: E402
from backend.services.vlm_client import _parse_response  # noqa: E402

GOLDEN = ROOT / "tests" / "golden" / "policy_table.json"
REPLIES_GOLDEN = ROOT / "tests" / "golden" / "replies" / "parsed.json"
UPDATE = os.environ.get("RA_UPDATE_GOLDEN") == "1"

# ── Synthetic input ───────────────────────────────────────────────────────────
CAM = "CAM_A"
CAMERAS = {
    # severe_incidents as text (lines and commas both separate items), low_incidents as a list
    "CAM_A": {
        "name": "CAM_A",
        "severe_incidents": "Person climbing over the perimeter fence\nSmoke, open flame",
        "low_incidents": ["Delivery van parked at the gate", "People walking"],
    },
    "Gate 1": {"name": "Gate 1"},          # a camera with no checklists
}

SEVERITIES = ["LOW", "MEDIUM", "HIGH", "EXTREME", "high", "CRITICAL", "", None]
SAFETIES = ["OK", "WARNING", "DANGER", "UNKNOWN", "CRITICAL", "danger", "", None]

# Flag values in the form the reply parser hands them over: the upper-cased text of a list.
FLAG_CASES = {
    "no_flags":                     {"priority_flags": "[]", "routine_flags": "[]"},
    "priority_flag_configured":     {"priority_flags": "['PERSON CLIMBING OVER THE PERIMETER FENCE']", "routine_flags": "[]"},
    "routine_flag_configured":      {"priority_flags": "[]", "routine_flags": "['PEOPLE WALKING']"},
    "both_configured":              {"priority_flags": "['SMOKE']", "routine_flags": "['PEOPLE WALKING']"},
    "priority_flag_not_configured": {"priority_flags": "['VEHICLE ON FIRE']", "routine_flags": "[]"},
    "routine_flag_not_configured":  {"priority_flags": "[]", "routine_flags": "['DOG RUNNING']"},
}

# (what the case shows, camera, field, value given by the model)
FLAG_MATCHING = [
    ("exact item", CAM, "priority_flags", ["Smoke"]),
    ("case and punctuation are ignored", CAM, "priority_flags", ["SMOKE!"]),
    ("articles are ignored", CAM, "priority_flags", ["An open flame", "the Open Flame"]),
    ("people and persons count as person", CAM, "routine_flags", ["Persons walking"]),
    ("long flag that contains a configured item", CAM, "priority_flags",
     ["Person climbing over the perimeter fence near the gate"]),
    ("flag of 23 characters that is part of a configured item", CAM, "priority_flags", ["climbing over the perimeter"]),
    ("flag of 19 characters that is part of a configured item", CAM, "priority_flags", ["climbing over perim"]),
    ("flag of 18 characters that is part of a configured item", CAM, "priority_flags", ["climbing over peri"]),
    ("short flag that is part of a configured item", CAM, "priority_flags", ["climbing"]),
    ("long flag that says the opposite but contains a short configured item", CAM, "priority_flags",
     ["No smoke visible anywhere in the yard"]),
    ("long flag with a configured item inside another word", CAM, "priority_flags", ["Smokeless chimney on the roof"]),
    ("item the camera does not list, short", CAM, "priority_flags", ["Vehicle on fire"]),
    ("item the camera does not list, long", CAM, "priority_flags", ["Unattended bag left on the bench"]),
    ("routine item given as a priority flag", CAM, "priority_flags", ["People walking"]),
    ("priority item given as a routine flag", CAM, "routine_flags", ["Smoke"]),
    ("long routine flag that contains a configured item", CAM, "routine_flags",
     ["Delivery van parked at the gate with its doors open"]),
    ("one list entry holding two items joined by a comma", CAM, "priority_flags", ["Smoke, open flame"]),
    ("list with empty and non-text entries", CAM, "priority_flags", ["", "  ", 1, None, "Smoke"]),
    ("text: two items joined by a comma", CAM, "priority_flags", "Smoke, open flame"),
    ("text: a list as the parser writes it", CAM, "priority_flags", "['SMOKE', 'OPEN FLAME']"),
    ("text: a list followed by a comma (reply cut at the token limit)", CAM, "priority_flags",
     '["PERSON CLIMBING OVER THE PERIMETER FENCE"],'),
    ("text: a quoted item", CAM, "priority_flags", "'Smoke'"),
    ("text: an opening bracket only", CAM, "priority_flags", "['Smoke"),
    ("text: empty list", CAM, "priority_flags", "[]"),
    ("text: None", CAM, "priority_flags", "None"),
    ("text: NONE (the parser's form of null)", CAM, "priority_flags", "NONE"),
    ("text: list with one empty entry, single quotes", CAM, "priority_flags", "['']"),
    ("text: list with one empty entry, double quotes", CAM, "priority_flags", '[""]'),
    ("text: empty", CAM, "priority_flags", ""),
    ("text: a number", CAM, "priority_flags", "42"),
    ("no value", CAM, "priority_flags", None),
    ("camera without checklists", "Gate 1", "priority_flags", ["Smoke"]),
    ("camera that is not configured", "CAM_UNKNOWN", "priority_flags", ["Smoke"]),
]

# (is_incident, is_followup) as AlertEngine.process receives them. The scheduler sends the first
# three; the fourth cannot come from the scheduler (a follow-up job is never a heartbeat).
MODES = {
    "periodic":              (False, False),
    "trigger":               (True, False),
    "followup":              (True, True),
    "followup_not_incident": (False, True),
}


# ── Helpers ───────────────────────────────────────────────────────────────────
def _label(value) -> str:
    if value is None:
        return "<None>"
    if value == "":
        return "<empty>"
    return str(value)


def _pair(severity, safety) -> str:
    return f"{_label(severity)}/{_label(safety)}"


def _make_scheduler() -> DeadlineScheduler:
    """The construction used by tests/test_scheduler_queueing.py: every collaborator is a mock."""
    cams = MagicMock()
    cams.get_cam.side_effect = lambda name: dict(CAMERAS[name]) if name in CAMERAS else None
    sched = DeadlineScheduler(
        camera_manager=cams, frame_store=MagicMock(), vlm_pool=MagicMock(),
        prompt_manager=MagicMock(), result_store=MagicMock(), alert_engine=MagicMock(),
        max_concurrency=4,
    )
    assert sched.storage is None and sched.broadcast_fn is None
    return sched


def _policy(sched, cam, result: dict) -> dict:
    out = dict(result)
    sched._apply_severity_policy(cam, out)
    return out


async def _through_analyze_job(sched, model_result: dict) -> dict:
    """
    Run one motion-trigger job through _analyze_job and return the result dict exactly as it is
    handed to alert_engine.process (after the policy and after the override).
    """
    sched.vlm_pool.analyze = AsyncMock(return_value=dict(model_result))
    sched.alert_engine.process = AsyncMock(return_value=None)      # no alert: nothing further runs
    job = {
        "cam": CAM, "frames_b64": ["c3ludGhldGlj"], "thumbs_b64": [], "frame_timestamps": [0.0],
        "thumbnail_b64": "c3ludGhldGlj", "trigger_time": time.monotonic(),
    }
    await sched._analyze_job(job)
    assert sched.alert_engine.process.await_count == 1
    return sched.alert_engine.process.await_args.kwargs["result"]


async def _alert_outcome(severity, safety, mode: str) -> str:
    is_incident, is_followup = MODES[mode]
    engine = AlertEngine()
    result = {"observation": "synthetic", "severity": severity, "safety": safety}
    alert = await engine.process(cam_name=CAM, result=result, is_incident=is_incident, is_followup=is_followup)
    if alert is None:
        return "no alert"
    assert alert["trigger_mode"] == {"periodic": "PERIODIC", "trigger": "TRIGGER"}.get(mode, "FOLLOWUP")
    return _pair(alert["severity"], alert["safety"])


def _build_table() -> dict:
    patch = pytest.MonkeyPatch()
    try:
        # The alert engine reads its trigger lists from the settings singleton. Give it the code
        # defaults so the table does not depend on the settings file of this checkout.
        settings = SimpleNamespace(
            alert_severity_triggers=list(DEFAULT_ALERT_SEVERITIES),
            alert_safety_triggers=list(DEFAULT_ALERT_SAFETIES),
        )
        patch.setattr(alert_engine_module, "config_manager", SimpleNamespace(get=lambda: settings))
        # Nothing on the path below reaches clips or tickets (no clip time in the job, no alert).
        # They are replaced all the same so a later change cannot make this test touch them.
        clips, tickets = MagicMock(), MagicMock()
        patch.setattr(scheduler_module, "clip_service", clips)
        patch.setattr(scheduler_module, "service_request", tickets)

        table = asyncio.run(_build_table_async())
        assert not clips.method_calls and not tickets.method_calls
        return table
    finally:
        patch.undo()


async def _build_table_async() -> dict:
    sched = _make_scheduler()
    table: dict = {
        "inputs": {
            "camera": CAMERAS[CAM],
            "flag_cases": FLAG_CASES,
            "alert_severity_triggers": list(DEFAULT_ALERT_SEVERITIES),
            "alert_safety_triggers": list(DEFAULT_ALERT_SAFETIES),
            "reading": "every cell is severity/safety; <None> is a missing value, <empty> is empty text",
        },
    }

    # 1. the policy function, called directly: flag case -> severity given -> safety given -> result
    policy: dict = {}
    flags_kept: dict = {}
    for case, flags in FLAG_CASES.items():
        policy[case] = {}
        kept = set()
        for sev in SEVERITIES:
            row = {}
            for saf in SAFETIES:
                out = _policy(sched, CAM, {"severity": sev, "safety": saf, **flags})
                row[_label(saf)] = _pair(out["severity"], out["safety"])
                kept.add(json.dumps([out["priority_flags"], out["routine_flags"]]))
            policy[case][_label(sev)] = row
        assert len(kept) == 1, "the flags kept do not depend on the severity or safety word"
        prio, routine = json.loads(kept.pop())
        flags_kept[case] = {"priority_flags": prio, "routine_flags": routine}
    table["policy"] = policy
    table["policy_flags_kept"] = flags_kept

    # the flag matching rule
    matching = []
    for what, cam, field, given in FLAG_MATCHING:
        out = _policy(sched, cam, {"severity": "LOW", "safety": "OK", field: given})
        matching.append({
            "case": what, "camera": cam, "field": field, "given": given,
            "kept": out[field], "result": _pair(out["severity"], out["safety"]),
        })
    table["flag_matching"] = matching

    # 2a. the override alone: the policy is switched off for these runs
    alone = _make_scheduler()
    alone._apply_severity_policy = lambda cam_name, result: None
    override_alone: dict = {}
    for sev in SEVERITIES:
        row = {}
        for saf in SAFETIES:
            try:
                res = await _through_analyze_job(alone, {"severity": sev, "safety": saf, "latency": 0.5})
                row[_label(saf)] = _pair(res["severity"], res["safety"])
            except Exception as exc:                        # pinned as it is: see <None> safety
                row[_label(saf)] = f"raises {type(exc).__name__}"
        override_alone[_label(sev)] = row
    table["override_alone"] = override_alone

    # 2b. policy and override together, as _analyze_job runs them
    differs = []
    reaching_alert_engine = set()
    for case, flags in FLAG_CASES.items():
        for sev in SEVERITIES:
            for saf in SAFETIES:
                res = await _through_analyze_job(sched, {"severity": sev, "safety": saf, "latency": 0.5, **flags})
                got = _pair(res["severity"], res["safety"])
                reaching_alert_engine.add((res["severity"], res["safety"]))
                if got != policy[case][_label(sev)][_label(saf)]:
                    differs.append({"flag_case": case, "severity": _label(sev), "safety": _label(saf), "result": got})
    table["cells_where_the_override_changes_the_policy_result"] = differs

    # 3. the alert engine, called directly: mode -> severity -> safety -> alert carried
    engine_table: dict = {}
    for mode in MODES:
        engine_table[mode] = {}
        for sev in SEVERITIES:
            engine_table[mode][_label(sev)] = {
                _label(saf): await _alert_outcome(sev, saf, mode) for saf in SAFETIES
            }
    table["alert_engine"] = engine_table

    # End to end: every result the scheduler hands over for the 8 x 8 words above, through the
    # alert engine in each mode. Other safety texts (cut replies) are in "reply_to_policy".
    end_to_end: dict = {}
    disagreements = []
    for sev, saf in sorted(reaching_alert_engine):
        row = {mode: await _alert_outcome(sev, saf, mode) for mode in MODES}
        end_to_end[_pair(sev, saf)] = row
        for mode, alert in row.items():
            if alert not in ("no alert", _pair(sev, saf)):
                disagreements.append(
                    f"{mode}: the scheduler stores {_pair(sev, saf)}, the alert says {alert}")
    table["end_to_end"] = end_to_end
    table["disagreements"] = disagreements

    # Reply text -> parser -> policy -> alert of a routine check, for the hand-written replies of
    # test_reply_parser.py (the reply texts are read from that test's golden).
    replies = json.loads(REPLIES_GOLDEN.read_text(encoding="utf-8"))
    chain = {}
    for name in sorted(replies):
        out = _policy(sched, CAM, _parse_response(replies[name]["reply"], CAM))
        chain[name] = {
            "result": _pair(out["severity"], out["safety"]),
            "periodic_alert": await _alert_outcome(out["severity"], out["safety"], "periodic"),
            "priority_flags": out["priority_flags"], "routine_flags": out["routine_flags"],
        }
    table["reply_to_policy"] = chain
    return table


def _dump(obj, indent: int = 0, width: int = 230) -> str:
    """JSON with short containers on one line, so each row of a table is one line to read."""
    flat = json.dumps(obj, ensure_ascii=False)
    if not isinstance(obj, (dict, list)) or not obj or len(flat) + indent <= width:
        return flat
    pad, inner = " " * indent, " " * (indent + 2)
    if isinstance(obj, dict):
        parts = [f"{inner}{json.dumps(k, ensure_ascii=False)}: {_dump(v, indent + 2, width)}" for k, v in obj.items()]
        return "{\n" + ",\n".join(parts) + "\n" + pad + "}"
    parts = [f"{inner}{_dump(v, indent + 2, width)}" for v in obj]
    return "[\n" + ",\n".join(parts) + "\n" + pad + "]"


# ── Tests ─────────────────────────────────────────────────────────────────────
@pytest.fixture(scope="module")
def current() -> dict:
    return _build_table()


@pytest.fixture(scope="module")
def golden(current) -> dict:
    if UPDATE:
        GOLDEN.write_bytes((_dump(current) + "\n").encode("utf-8"))
    assert GOLDEN.exists(), f"missing golden {GOLDEN}; see the docstring for the command"
    return json.loads(GOLDEN.read_text(encoding="utf-8"))


SECTIONS = [
    "inputs", "policy", "policy_flags_kept", "flag_matching", "override_alone",
    "cells_where_the_override_changes_the_policy_result", "alert_engine", "end_to_end",
    "disagreements", "reply_to_policy",
]


def test_sections_are_the_known_ones(current, golden):
    assert list(current) == SECTIONS and list(golden) == SECTIONS


@pytest.mark.parametrize("section", SECTIONS)
def test_section_equals_golden(section, current, golden):
    assert current[section] == golden[section]


def test_golden_file_is_byte_identical_to_a_fresh_dump(current, golden):
    assert GOLDEN.read_bytes() == (_dump(current) + "\n").encode("utf-8")


def test_full_cross_product_is_present(golden):
    for case in FLAG_CASES:
        assert len(golden["policy"][case]) == len(SEVERITIES)
        assert all(len(row) == len(SAFETIES) for row in golden["policy"][case].values())
    for mode in MODES:
        assert all(len(row) == len(SAFETIES) for row in golden["alert_engine"][mode].values())
    assert len(golden["flag_matching"]) == len(FLAG_MATCHING)


# The rules below restate, in words a reader can check, facts the golden already holds. They
# fail together with the golden; they are here so a failure names the rule that moved.

def test_the_policy_never_leaves_danger_with_a_severity_below_high(current):
    for case in current["policy"].values():
        for row in case.values():
            for cell in row.values():
                severity, safety = cell.split("/")
                assert safety != "DANGER" or severity in ("HIGH", "EXTREME")


def test_the_override_has_nothing_left_to_change_after_the_policy(current):
    assert current["cells_where_the_override_changes_the_policy_result"] == []


def test_the_override_alone_raises_only_severity_and_only_for_danger(current):
    alone = current["override_alone"]
    assert alone["LOW"]["DANGER"] == "HIGH/DANGER" and alone["LOW"]["danger"] == "HIGH/danger"
    assert alone["MEDIUM"]["DANGER"] == "HIGH/DANGER"
    assert alone["EXTREME"]["DANGER"] == "EXTREME/DANGER" and alone["high"]["DANGER"] == "high/DANGER"
    assert alone["LOW"]["WARNING"] == "LOW/WARNING" and alone["LOW"]["CRITICAL"] == "LOW/CRITICAL"


def test_a_configured_priority_flag_wins_over_everything(current):
    for name in ("priority_flag_configured", "both_configured"):
        cells = {cell for row in current["policy"][name].values() for cell in row.values()}
        assert cells == {"HIGH/DANGER"}


def test_a_configured_routine_flag_overrides_the_models_own_high(current):
    cells = {cell for row in current["policy"]["routine_flag_configured"].values() for cell in row.values()}
    assert cells == {"LOW/OK"}


def test_flags_the_camera_does_not_list_change_nothing(current):
    assert current["policy"]["priority_flag_not_configured"] == current["policy"]["no_flags"]
    assert current["policy"]["routine_flag_not_configured"] == current["policy"]["no_flags"]
    assert current["policy_flags_kept"]["priority_flag_not_configured"] == {"priority_flags": [], "routine_flags": []}


def test_extreme_is_kept_by_the_policy_only_without_a_priority_flag(current):
    assert current["policy"]["no_flags"]["EXTREME"]["OK"] == "EXTREME/DANGER"
    assert current["policy"]["priority_flag_configured"]["EXTREME"]["OK"] == "HIGH/DANGER"


def test_containment_needs_more_than_18_characters(current):
    by_case = {row["case"]: row for row in current["flag_matching"]}
    assert by_case["flag of 19 characters that is part of a configured item"]["kept"] == ["climbing over perim"]
    assert by_case["flag of 18 characters that is part of a configured item"]["kept"] == []
    assert by_case["short flag that is part of a configured item"]["kept"] == []


def test_extreme_remap_in_the_alert_engine(current):
    engine = current["alert_engine"]
    # EXTREME is not in the default trigger list ["HIGH", "MEDIUM"]:
    assert engine["trigger"]["EXTREME"]["DANGER"] == "MEDIUM/DANGER"     # shown as MEDIUM
    assert engine["periodic"]["EXTREME"]["OK"] == "no alert"            # no alert at all
    assert engine["periodic"]["EXTREME"]["DANGER"] == "EXTREME/DANGER"  # alert through the safety word
    assert engine["followup"]["EXTREME"]["DANGER"] == "EXTREME/DANGER"
    assert current["end_to_end"]["EXTREME/DANGER"]["trigger"] == "MEDIUM/DANGER"


def test_trigger_and_followup_always_alert_and_periodic_only_on_a_trigger_word(current):
    engine = current["alert_engine"]
    for mode in ("trigger", "followup", "followup_not_incident"):
        assert all(cell != "no alert" for row in engine[mode].values() for cell in row.values())
    assert engine["periodic"]["LOW"]["OK"] == "no alert"
    assert engine["periodic"]["LOW"]["WARNING"] == "LOW/WARNING"
    assert engine["periodic"]["MEDIUM"]["OK"] == "MEDIUM/OK"


def test_warmup_placeholder_never_alerts(monkeypatch):
    settings = SimpleNamespace(alert_severity_triggers=["HIGH", "MEDIUM"], alert_safety_triggers=["DANGER", "WARNING"])
    monkeypatch.setattr(alert_engine_module, "config_manager", SimpleNamespace(get=lambda: settings))
    result = {"verdict": "WARMUP", "severity": "HIGH", "safety": "DANGER"}
    assert asyncio.run(AlertEngine().process(cam_name=CAM, result=result, is_incident=True)) is None


def test_code_defaults_of_the_trigger_lists():
    assert DEFAULT_ALERT_SEVERITIES == ["HIGH", "MEDIUM"]
    assert DEFAULT_ALERT_SAFETIES == ["DANGER", "WARNING"]


def test_a_high_reply_cut_at_the_token_limit_is_stored_low_and_raises_no_routine_alert(current):
    # Pinned as it is today, not as it should be: the line parser leaves the closing quote and
    # comma in the value ('HIGH",'), which no later stage recognises.
    row = current["reply_to_policy"]["cut_at_token_limit_high_without_flags"]
    assert row["result"] == 'LOW/DANGER",' and row["periodic_alert"] == "no alert"
