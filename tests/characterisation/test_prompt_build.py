"""
Pins the text of the prompt sent with every analysis.

What: `PromptManager.get_prompt` (backend/services/prompt_manager.py) on a SYNTHETIC prompts
file and a synthetic camera list, both created here: hours 5, 6, 20 and 21 (night is "not
6 <= hour < 21"), a camera with and without context, with and without a night text, with a
per-camera template, a camera that is not configured, no camera list at all, and follow-up
checks for several cycles with and without the previous observation. Each built prompt is
compared byte for byte with tests/golden/prompts/<case>.txt. No template or checklist of a
real site is read into a golden: the test first proves the manager holds only the synthetic
texts.

Relied on by: every later step that moves the prompt manager or changes how settings and
camera records reach it.

Regenerate on purpose:
    RA_UPDATE_GOLDEN=1 python3 -m pytest tests/characterisation/test_prompt_build.py -q -p no:cacheprovider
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

import backend.services.prompt_manager as prompt_manager_module  # noqa: E402
from backend.services.prompt_manager import PromptManager  # noqa: E402

GOLDEN_DIR = ROOT / "tests" / "golden" / "prompts"
UPDATE = os.environ.get("RA_UPDATE_GOLDEN") == "1"

# ── Synthetic prompts file: every placeholder the code replaces appears once ─────
PLACEHOLDER_LINES = (
    "camera: {cam_name}\n"
    "scene: {master_scene_context}\n"
    "background: {scene_background}\n"
    "global: {global_context}\n"
    "--- normal_context ---\n"
    "{normal_context}\n"
    "--- baseline_context ---\n"
    "{baseline_context}\n"
    "--- threat_checklist ---\n"
    "{threat_checklist}\n"
    "--- routine_checklist ---\n"
    "{routine_checklist}\n"
    "--- followup_context ---\n"
    "{followup_context}\n"
    "--- unknown placeholder stays: {not_a_placeholder} ---\n"
)
PROMPTS = {
    "master_scene_context": "  Synthetic test yard with two gates and one store.  ",
    "master": "SYNTHETIC MASTER TEMPLATE\n" + PLACEHOLDER_LINES + "Reply with JSON only.",
    "followup": "SYNTHETIC FOLLOW-UP TEMPLATE\n" + PLACEHOLDER_LINES + "Reply with JSON only.",
    "cameras": {
        "Gate 1": "SYNTHETIC TEMPLATE OF GATE 1 for {cam_name}\n{baseline_context}\n{threat_checklist}\n{routine_checklist}",
    },
}

CAMERAS = [
    {   # everything set; checklists as text with lines
        "name": "CAM_A",
        "normal_context": "  Day view of the north fence and the store door.  ",
        "night_context": "  Night view: floodlight on, the store is locked.  ",
        "night_context_enabled": True,
        "severe_incidents": "Person climbing over the perimeter fence\n\n  Smoke, open flame  ",
        "low_incidents": "Delivery van parked at the gate\nPeople walking",
    },
    {   # a night text that is switched off; checklists as lists
        "name": "CAM_B",
        "normal_context": "Day view of the loading bay.",
        "night_context": "Night text that must not be used.",
        "night_context_enabled": False,
        "severe_incidents": ["Vehicle blocking the emergency exit", "", "  Person lying on the ground  "],
        "low_incidents": [],
    },
    {   # has its own template in the prompts file
        "name": "Gate 1",
        "normal_context": "Day view of gate 1.",
        "night_context": "Night view of gate 1.",
        "night_context_enabled": True,
        "severe_incidents": "Gate forced open",
        "low_incidents": "Guard at the gate",
    },
    {"name": "CAM_BARE"},   # configured, but no context and no checklists
]

LONG_OBSERVATION = (
    "A person   stands near\n the north fence\tand looks at the store door. " * 8
)

# case -> (which manager, keyword arguments of get_prompt)
CASES = {
    # hours: 5 and 21 are night, 6 and 20 are day
    "CAM_A_hour_05": ("main", dict(cam_name="CAM_A", hour=5)),
    "CAM_A_hour_06": ("main", dict(cam_name="CAM_A", hour=6)),
    "CAM_A_hour_20": ("main", dict(cam_name="CAM_A", hour=20)),
    "CAM_A_hour_21": ("main", dict(cam_name="CAM_A", hour=21)),
    "CAM_B_hour_05_night_text_off": ("main", dict(cam_name="CAM_B", hour=5)),
    "CAM_B_hour_20": ("main", dict(cam_name="CAM_B", hour=20)),
    "Gate_1_hour_06_own_template": ("main", dict(cam_name="Gate 1", hour=6)),
    "Gate_1_hour_21_own_template": ("main", dict(cam_name="Gate 1", hour=21)),
    # without camera context
    "CAM_BARE_hour_06_no_context": ("main", dict(cam_name="CAM_BARE", hour=6)),
    "CAM_UNKNOWN_hour_06_not_configured": ("main", dict(cam_name="CAM_UNKNOWN", hour=6)),
    "CAM_A_hour_06_no_camera_list": ("no_cameras", dict(cam_name="CAM_A", hour=6)),
    "CAM_A_hour_06_empty_scene_text": ("empty_scene", dict(cam_name="CAM_A", hour=6)),
    # follow-up checks
    "followup_CAM_A_cycle_1_hour_20_defaults": ("main", dict(cam_name="CAM_A", hour=20, is_followup=True)),
    "followup_CAM_A_cycle_2_hour_21_previous_high": ("main", dict(
        cam_name="CAM_A", hour=21, is_followup=True, cycle=2, interval_sec=30.0,
        prev_observation="A person climbs over the north fence.", prev_severity="high")),
    "followup_CAM_A_cycle_5_hour_05_long_previous_no_severity": ("main", dict(
        cam_name="CAM_A", hour=5, is_followup=True, cycle=5, interval_sec=45.4,
        prev_observation=LONG_OBSERVATION, prev_severity=None)),
    "followup_CAM_A_cycle_3_hour_06_severity_without_observation": ("main", dict(
        cam_name="CAM_A", hour=6, is_followup=True, cycle=3, interval_sec=10.5, prev_severity="MEDIUM")),
    "followup_Gate_1_cycle_1_hour_06_own_template_not_used": ("main", dict(
        cam_name="Gate 1", hour=6, is_followup=True, cycle=1, interval_sec=10.0,
        prev_observation="The gate stands open.", prev_severity="MEDIUM")),
    "followup_CAM_UNKNOWN_cycle_1_hour_21_not_configured": ("main", dict(
        cam_name="CAM_UNKNOWN", hour=21, is_followup=True, cycle=1, interval_sec=10.0,
        prev_observation="Movement near the store.", prev_severity="LOW")),
}


def _manager(tmp_path: Path, prompts: dict, cameras) -> PromptManager:
    path = tmp_path / "prompts.json"
    path.write_text(json.dumps(prompts), encoding="utf-8")
    provider = (lambda: [dict(c) for c in cameras]) if cameras is not None else None
    manager = PromptManager(prompts_path=path, cameras_config_provider=provider)
    # The constructor first reads the prompts file of the checkout. Prove none of it is left.
    assert manager.get_master() == prompts["master"]
    assert manager.get_master_scene_context() == prompts["master_scene_context"]
    assert manager._followup == prompts["followup"]
    assert manager.get_cam_overrides() == prompts["cameras"]
    return manager


@pytest.fixture(scope="module")
def managers(tmp_path_factory):
    base = tmp_path_factory.mktemp("prompts")
    made = {}
    for name, prompts, cameras in (
        ("main", PROMPTS, CAMERAS),
        ("no_cameras", PROMPTS, None),
        ("empty_scene", dict(PROMPTS, master_scene_context=""), CAMERAS),
    ):
        folder = base / name
        folder.mkdir()
        made[name] = _manager(folder, prompts, cameras)
    return made


def _file_name(case: str) -> str:
    return f"{case}.txt"


@pytest.mark.parametrize("case", sorted(CASES))
def test_prompt_equals_golden(case, managers):
    which, kwargs = CASES[case]
    text = managers[which].get_prompt(**kwargs)
    path = GOLDEN_DIR / _file_name(case)
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    assert path.exists(), f"missing golden {path}; see the docstring for the command"
    assert path.read_bytes() == text.encode("utf-8")


def test_golden_folder_holds_exactly_the_cases():
    assert sorted(p.name for p in GOLDEN_DIR.glob("*")) == sorted(_file_name(c) for c in CASES)


def test_night_is_before_6_and_from_21(managers):
    m = managers["main"]
    by_hour = {hour: m.get_prompt("CAM_A", hour=hour) for hour in range(24)}
    night, day = by_hour[5], by_hour[6]
    assert night != day
    assert all(by_hour[h] == night for h in (0, 1, 2, 3, 4, 5, 21, 22, 23))
    assert all(by_hour[h] == day for h in range(6, 21))
    assert "Night view: floodlight on" in night and "Day view of the north fence" in day


def test_night_text_that_is_switched_off_is_not_used(managers):
    m = managers["main"]
    assert m.get_prompt("CAM_B", hour=5) == m.get_prompt("CAM_B", hour=20)
    assert "Night text that must not be used." not in m.get_prompt("CAM_B", hour=5)


def test_hour_left_out_means_the_clock_hour(managers, monkeypatch):
    # The scheduler never passes an hour. The clock is replaced here, so the test does not depend on it.
    class _At21:
        @staticmethod
        def now():
            return type("T", (), {"hour": 21})()

    monkeypatch.setattr(prompt_manager_module, "datetime", _At21)
    m = managers["main"]
    assert m.get_prompt("CAM_A") == m.get_prompt("CAM_A", hour=21)
    assert m.get_prompt("CAM_A", is_followup=True, cycle=2) == m.get_prompt("CAM_A", hour=21, is_followup=True, cycle=2)


def test_followup_ignores_the_cameras_own_template(managers):
    text = managers["main"].get_prompt("Gate 1", hour=6, is_followup=True)
    assert text.startswith("SYNTHETIC FOLLOW-UP TEMPLATE") and "SYNTHETIC TEMPLATE OF GATE 1" not in text


def test_routine_prompt_leaves_the_followup_placeholder_in_place(managers):
    assert "{followup_context}" in managers["main"].get_prompt("CAM_A", hour=6)
    assert "{followup_context}" not in managers["main"].get_prompt("CAM_A", hour=6, is_followup=True)


def test_get_followup_prompt_is_cycle_1_with_the_defaults(managers):
    m = managers["main"]
    assert m.get_followup_prompt("CAM_A", hour=20) == m.get_prompt("CAM_A", hour=20, is_followup=True)


def test_previous_observation_is_flattened_and_cut_at_300_characters(managers):
    text = managers["main"].get_prompt(
        "CAM_A", hour=5, is_followup=True, cycle=5, interval_sec=45.4, prev_observation=LONG_OBSERVATION)
    flat = " ".join(LONG_OBSERVATION.split())
    assert len(flat) > 300
    assert f'rated the scene UNKNOWN and observed: "{flat[:300]}"\n' in text
    assert flat[:301] not in text
    assert "FOLLOW-UP CHECK #5, 45s after the previous check." in text
