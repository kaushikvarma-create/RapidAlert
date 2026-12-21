"""
Pins what the reply parser makes of a model reply.

What: `_parse_response(raw, cam_name)` (backend/services/vlm_client.py) over the hand-written
replies in REPLIES below: clean JSON, fenced JSON, replies cut at the 256-token limit, prose,
checklist flags as a list and as a string, empty replies and the odd shapes in between. The
golden tests/golden/replies/parsed.json holds, per case, the reply text and the parsed result;
the test compares both, so editing a reply here without regenerating also fails.

Relied on by: every later step that moves the model client or the parser (the parser output
feeds the severity policy pinned in test_severity_policy.py).

Regenerate on purpose:
    RA_UPDATE_GOLDEN=1 python3 -m pytest tests/characterisation/test_reply_parser.py -q -p no:cacheprovider
A golden may change only in a commit that carries the owner's sign-off.
"""
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services.vlm_client import _parse_response  # noqa: E402

GOLDEN = ROOT / "tests" / "golden" / "replies" / "parsed.json"
UPDATE = os.environ.get("RA_UPDATE_GOLDEN") == "1"
CAM = "CAM_A"

_FULL = (
    '{\n'
    '  "observation": "Two people walk along the fence line.",\n'
    '  "activity": "walking",\n'
    '  "workers": "2",\n'
    '  "machinery": "None",\n'
    '  "priority_flags": [],\n'
    '  "routine_flags": ["People walking"],\n'
    '  "safety": "OK",\n'
    '  "severity": "LOW",\n'
    '  "reasoning": "Routine movement, nothing from checklist A is visible.",\n'
    '  "evolution": "Stable"\n'
    '}'
)

# name -> reply text. Hand-written; camera and scene wording is invented.
REPLIES = {
    # ── clean JSON ────────────────────────────────────────────────────────────
    "clean_json_full": _FULL,
    "clean_json_one_line": '{"observation": "Empty yard.", "safety": "OK", "severity": "LOW"}',
    "clean_json_lower_case_values": (
        '{"observation": "A van reverses towards the gate.", "activity": "vehicle movement", '
        '"safety": "warning", "severity": "medium", "evolution": "Worse"}'
    ),
    "clean_json_high_with_priority_list": (
        '{"observation": "A person climbs over the perimeter fence.", "activity": "climbing", "workers": "1", '
        '"priority_flags": ["Person climbing over the perimeter fence"], "routine_flags": [], '
        '"safety": "DANGER", "severity": "HIGH", "reasoning": "Checklist A item is visible."}'
    ),
    "clean_json_extreme": '{"observation": "Open flame next to the store.", "safety": "DANGER", "severity": "EXTREME"}',
    "clean_json_unknown_severity_word": '{"observation": "Smoke.", "safety": "CRITICAL", "severity": "Critical"}',
    "clean_json_verdict_and_keywords": (
        '{"observation": "Gate closed.", "safety": "OK", "severity": "LOW", "verdict": "monitoring", '
        '"keywords": "gate, closed"}'
    ),
    "clean_json_legacy_procedure_checklist": (
        '{"observation": "Forklift moving.", "procedure_checklist": ["Helmet worn", "Path clear"], '
        '"safety": "OK", "severity": "LOW"}'
    ),
    # ── value shapes ──────────────────────────────────────────────────────────
    "flags_as_list_two_items": (
        '{"observation": "Smoke rises behind the shed.", "priority_flags": ["Smoke", "open flame"], '
        '"routine_flags": [], "safety": "DANGER", "severity": "HIGH"}'
    ),
    "flags_as_comma_string": (
        '{"observation": "Smoke rises behind the shed.", "priority_flags": "Smoke, open flame", '
        '"routine_flags": "", "safety": "DANGER", "severity": "HIGH"}'
    ),
    "flags_as_string_holding_a_list": (
        '{"observation": "Van at the gate.", "priority_flags": "[]", '
        '"routine_flags": "[\'Delivery van parked at the gate\']", "safety": "OK", "severity": "LOW"}'
    ),
    "flags_null": '{"observation": "Nothing.", "priority_flags": null, "routine_flags": null, "safety": "OK", "severity": "LOW"}',
    "numbers_booleans_and_null_values": (
        '{"observation": "Three people at the gate.", "workers": 3, "machinery": null, "activity": true, '
        '"safety": null, "severity": null}'
    ),
    "nested_object_values": (
        '{"observation": {"summary": "Two people", "detail": "near the gate"}, "workers": {"count": 2}, '
        '"safety": "OK", "severity": "LOW"}'
    ),
    "keys_with_other_spelling": (
        '{"Observation": "Upper-case key.", "Safety_Status": "Warning", "severity_level": "Medium", '
        '"Workers Count": 4, "confidence": 0.9}'
    ),
    "key_naming_two_fields": '{"observation": "One key names two fields.", "safety_severity": "High"}',
    "unicode_observation": '{"observation": "Tür offen — two people at the “north” gate.", "safety": "OK", "severity": "LOW"}',
    # ── fenced and wrapped ────────────────────────────────────────────────────
    "fenced_json": "```json\n" + _FULL + "\n```",
    "fenced_no_language": '```\n{"observation": "Empty yard.", "safety": "OK", "severity": "LOW"}\n```',
    "prose_before_json": 'Here is the analysis you asked for:\n{"observation": "Empty yard.", "safety": "OK", "severity": "LOW"}',
    "prose_after_json": '{"observation": "Empty yard.", "safety": "OK", "severity": "LOW"}\nLet me know if you need more detail.',
    "prose_then_fenced_json": (
        'The frames show a quiet scene.\n\n```json\n{"observation": "Quiet scene.", "safety": "OK", '
        '"severity": "LOW"}\n```\nEnd of reply.'
    ),
    "thinking_block_then_json": (
        '<think>\nThe person is near the fence but not climbing.\n</think>\n'
        '{"observation": "A person stands near the fence.", "safety": "WARNING", "severity": "MEDIUM"}'
    ),
    "json_array_around_the_object": '[{"observation": "Wrapped in a list.", "safety": "DANGER", "severity": "HIGH"}]',
    "two_json_objects": (
        '{"observation": "First object.", "safety": "OK", "severity": "LOW"}\n'
        '{"observation": "Second object.", "safety": "DANGER", "severity": "HIGH"}'
    ),
    # ── damaged JSON ──────────────────────────────────────────────────────────
    "missing_commas_between_lines": (
        '{\n'
        '  "observation": "A truck is parked at the gate."\n'
        '  "activity": "parking"\n'
        '  "workers": 0\n'
        '  "safety": "OK"\n'
        '  "severity": "LOW"\n'
        '}'
    ),
    # The only reply the comma-heal step repairs: the comma is missing after an unquoted value.
    # (The reply above is not healed, its values are quoted; the line parser reads it.)
    "missing_comma_after_a_number_only": (
        '{\n'
        '  "observation": "Two people at the gate.",\n'
        '  "workers": 2\n'
        '  "priority_flags": ["Smoke"],\n'
        '  "safety": "DANGER",\n'
        '  "severity": "HIGH"\n'
        '}'
    ),
    "trailing_comma": '{\n  "observation": "Empty yard.",\n  "safety": "OK",\n  "severity": "LOW",\n}',
    "single_quoted_dict": "{'observation': 'Single quotes.', 'safety': 'WARNING', 'severity': 'MEDIUM'}",
    "cut_at_token_limit_inside_reasoning": (
        '{\n'
        '  "observation": "A person climbs over the perimeter fence while a second person waits below.",\n'
        '  "activity": "climbing",\n'
        '  "workers": "2",\n'
        '  "machinery": "None",\n'
        '  "priority_flags": ["Person climbing over the perimeter fence"],\n'
        '  "routine_flags": [],\n'
        '  "safety": "DANGER",\n'
        '  "severity": "HIGH",\n'
        '  "reasoning": "The first frame shows the person at the base of the fence and the later frames show'
    ),
    "cut_at_token_limit_high_without_flags": (
        '{\n'
        '  "observation": "Thick smoke-like haze drifts across the yard and a person runs towards the store.",\n'
        '  "activity": "running",\n'
        '  "priority_flags": [],\n'
        '  "routine_flags": [],\n'
        '  "safety": "DANGER",\n'
        '  "severity": "HIGH",\n'
        '  "reasoning": "The haze thickens from frame to frame and the person'
    ),
    "cut_at_token_limit_before_severity": (
        '{\n'
        '  "observation": "A long description of the scene that used up the reply budget before the fields '
        'that matter were written, with people, vehicles and weather all described in turn",\n'
        '  "activity": "mixed",\n'
        '  "safety": "DAN'
    ),
    "cut_at_token_limit_inside_flag_list": (
        '{"observation": "Smoke near the store.", "safety": "DANGER", "severity": "HIGH", '
        '"priority_flags": ["Smoke", "open fl'
    ),
    "cut_fenced_reply": '```json\n{\n  "observation": "Van at the gate.",\n  "safety": "OK",\n  "severity": "LOW",\n  "reasoning": "The van',
    # ── not JSON at all ───────────────────────────────────────────────────────
    "key_value_lines": (
        'Observation: Two people carry a ladder across the yard.\n'
        'Activity: carrying\n'
        'Workers: 2\n'
        'Safety: Warning\n'
        'Severity: Medium\n'
        'Verdict: Alert\n'
        'Keywords: ladder, yard\n'
        'Reasoning: The ladder is carried close to the fence.'
    ),
    "prose_with_inline_fields": (
        'The scene is calm overall. Severity is HIGH because a person is on the fence, and safety = DANGER. '
        'My verdict: alert.'
    ),
    # No colon anywhere: only the sweeps after the line parser read these three.
    "prose_safety_and_verdict_without_colon": (
        'A person is on the fence, so safety is DANGER and my verdict is alert.'
    ),
    "prose_observation_and_reasoning_without_colon": (
        'My observation is that two people walk along the fence\n'
        'The reasoning is that nothing from the list is visible'
    ),
    "prose_severity_extreme": 'The severity is EXTREME here.',
    "prose_without_fields": "The camera shows an empty yard with one parked van. Nothing unusual is happening.",
    "prose_with_braces": "Area {north} is clear and area {south} has one parked van.",
    "prose_longer_than_300_characters": " ".join(["The yard is quiet and nothing moves."] * 12),
    "json_string_only": '"just a string"',
    "empty": "",
    "whitespace_only": "  \n\t\n ",
}


def _dump(table: dict) -> str:
    return json.dumps(table, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def _current() -> dict:
    return {name: {"reply": raw, "parsed": _parse_response(raw, CAM)} for name, raw in REPLIES.items()}


def test_regenerate_when_asked():
    if not UPDATE:
        pytest.skip("set RA_UPDATE_GOLDEN=1 to rewrite the golden")
    GOLDEN.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN.write_bytes(_dump(_current()).encode("utf-8"))


def _golden() -> dict:
    assert GOLDEN.exists(), f"missing golden {GOLDEN}; see the docstring for the command"
    return json.loads(GOLDEN.read_text(encoding="utf-8"))


def test_golden_holds_exactly_these_replies():
    assert sorted(_golden()) == sorted(REPLIES)


@pytest.mark.parametrize("name", sorted(REPLIES))
def test_parsed_reply_equals_golden(name):
    entry = _golden()[name]
    assert entry["reply"] == REPLIES[name], "the reply text changed: regenerate on purpose"
    assert _parse_response(REPLIES[name], CAM) == entry["parsed"]


def test_golden_file_is_byte_identical_to_a_fresh_dump():
    assert GOLDEN.read_bytes() == _dump(_current()).encode("utf-8")


def test_every_result_has_the_same_keys_and_string_values():
    keys = {
        "cam", "observation", "activity", "workers", "machinery", "safety", "severity", "reasoning",
        "evolution", "procedure_checklist", "priority_flags", "routine_flags", "verdict", "keywords",
    }
    for name, raw in REPLIES.items():
        parsed = _parse_response(raw, CAM)
        assert set(parsed) == keys, name
        assert all(isinstance(v, str) for v in parsed.values()), name


def test_camera_name_is_copied_through_unchanged():
    assert _parse_response(_FULL, "Gate 1")["cam"] == "Gate 1"
