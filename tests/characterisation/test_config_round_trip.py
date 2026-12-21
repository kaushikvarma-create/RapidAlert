"""
Pins that config/system.json goes through SystemConfig / ConfigManager (backend/core/config.py) and back
without losing a key, and writes down what today's code does with a file it cannot use.

What is pinned
    - A SYNTHETIC settings file that has every key name of the tracked config/system.json (invented values)
      is loaded and saved again with a zero difference: same keys, same values, same order, same text.
    - Keys the model does not declare at the top level survive a save (extra="allow").
    - As the code is today: keys it does not know INSIDE a model endpoint or inside "network" are dropped at
      the next save; the hotspot password moves from the file to .env; a file with one unusable value, or
      one that is not JSON, is served as the built-in defaults.
    - xfail(strict=True): an unusable file must not end as defaults on disk. It does today (load falls back
      to SystemConfig(), the next update() or save() writes that over the site's file).

Which later step relies on it
    Step 9 (the settings store that cannot destroy a site file): the round trip must stay a zero difference,
    and the xfail below is the target of that step. When it starts to pass, strict makes the run fail until
    the marker is removed in that step's commit.

Golden
    There is no golden file: the synthetic file below is input and expected output at once. Like a golden,
    it may change only in a commit that carries the owner's sign-off (a new key in config/system.json needs
    a line here; the first test says which).

    python3 -m pytest tests/characterisation/test_config_round_trip.py -q -p no:cacheprovider

Nothing here reads a VALUE of the real settings file (key names only), and .env is a file of the test's own.
"""
import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core import env as env_file  # noqa: E402
from backend.core.config import ConfigManager, SystemConfig  # noqa: E402

TRACKED_SETTINGS = ROOT / "config" / "system.json"


def endpoint(number: int) -> dict:
    return {
        "url": f"http://synthetic-model-{number}.invalid:99{number:02d}",
        "model": f"synthetic/model-{number}",
        "mig_uuid": f"SYNTHETIC-SLICE-{number}",
        "mig_profile": f"synthetic-profile-{number}",
        "sm_count": 3 + number,
        "weight": 5 + number,
        "max_concurrent": 7 + number,
        "queue_depth": 9 + number,
        "gpu_utilization": 0.41 + number / 100,
        "kv_cache_gb": 1.5 + number,
    }


# Every key name of config/system.json, in the order the code writes them, with invented values that differ
# from the built-in defaults (so a fallback to defaults cannot pass for a round trip).
SYNTHETIC = {
    "vllm_endpoints": [endpoint(1), endpoint(2)],
    "auto_start_vllm": False,
    "vllm_model": "synthetic/model-1",
    "vllm_port": 9901,
    "vllm_max_seqs": 3,
    "vllm_max_model_len": 1234,
    "vllm_gpu_utilization": 0.21,
    "vllm_instances": 2,
    "primary_model": "synthetic/model-1",
    "vllm_quantization": "synthetic-quantization",
    "vllm_port_start": 9901,
    "backend_mig_uuid": "SYNTHETIC-SLICE-0",
    "ingest_backend": "synthetic-ingest",
    "trigger_backend": "synthetic-trigger",
    "dinov2_model": "synthetic/trigger-model",
    "scene_threshold": 0.111,
    "default_threshold": 0.111,
    "dino_major_threshold": 0.222,
    "dino_minor_threshold": 0.055,
    "default_heartbeat_sec": 41.5,
    "semantic_interval": 0.75,
    "event_cooldown": 17.5,
    "followup_interval_sec": 12.5,
    "persistent_followup": False,
    "followup_max_cycles": 5,
    "clip_recording_enabled": False,
    "clip_rolling_buffer_enabled": False,
    "clip_retention_hours": 13.5,
    "incident_frames_max_sets": 4321,
    "incident_frames_max_gb": 2.5,
    "retention_important_days": 31.5,
    "retention_low_trigger_hours": 11.5,
    "retention_low_periodic_hours": 7.5,
    "retention_analysis_days": 61.5,
    "alert_severity_triggers": ["SYNTHETIC-SEVERITY"],
    "alert_safety_triggers": ["SYNTHETIC-SAFETY"],
    "initial_concurrency": 3,
    "max_concurrency": 5,
    "frame_width": 1111,
    "vlm_frame_width": 555,
    "vlm_frame_quality": 66,
    "jpeg_quality": 77,
    "dashboard_port": 7999,
    "network": {
        "hotspot_ssid": "synthetic-hotspot",
        "hotspot_mode": "disabled",
        "wifi_interface": "synthetic-wifi0",
        "ethernet_interface": "synthetic-eth0",
        "wifi_client_ssid": "synthetic-client-network",
    },
    "maintenance_restart_enabled": False,
    "maintenance_restart_interval_days": 9,
    "maintenance_stagger_delay_sec": 1234,
    "report_email_recipients": ["synthetic report recipient"],
    "watchdog_email_recipients": ["synthetic fault recipient"],
    "diagnostic_email_recipients": ["synthetic diagnostic recipient"],
}


def key_names(value, prefix=""):
    """Every key path of a JSON document; the entries of a list count as one shape."""
    names = set()
    if isinstance(value, dict):
        for key, inner in value.items():
            names.add(prefix + key)
            names |= key_names(inner, prefix + key + ".")
    elif isinstance(value, list):
        for inner in value:
            names |= key_names(inner, prefix + "[].")
    return names


def as_file_text(document) -> str:
    return json.dumps(document, indent=2)             # the way atomic_write_json writes


@pytest.fixture
def env_path(tmp_path, monkeypatch):
    """A .env of the test's own: the real one is neither read nor written."""
    path = tmp_path / ".env"
    monkeypatch.setattr(env_file, "ENV_PATH", path)
    monkeypatch.delenv("HOTSPOT_PASSWORD", raising=False)
    return path


def settings_file(tmp_path, document) -> Path:
    path = tmp_path / "system.json"
    path.write_text(document if isinstance(document, str) else as_file_text(document), encoding="utf-8")
    return path


# ── The round trip ───────────────────────────────────────────────────

def test_synthetic_file_has_every_key_name_of_the_tracked_settings_file():
    tracked = key_names(json.loads(TRACKED_SETTINGS.read_text(encoding="utf-8")))     # names only, no value
    synthetic = key_names(SYNTHETIC)
    assert tracked - synthetic == set(), "config/system.json has keys the synthetic file lacks: add them to SYNTHETIC"
    assert synthetic - tracked == set(), "the synthetic file has keys config/system.json no longer has"


def test_synthetic_values_are_not_the_built_in_defaults():
    defaults = SystemConfig().model_dump()
    same = [key for key, value in SYNTHETIC.items() if key in defaults and defaults[key] == value]
    assert same == []


def test_model_keeps_every_key_and_value_and_adds_only_the_password_field():
    dumped = SystemConfig(**copy.deepcopy(SYNTHETIC)).model_dump()
    assert dumped["network"].pop("hotspot_password") == ""
    assert dumped == SYNTHETIC
    assert list(dumped) == list(SYNTHETIC)                             # declared fields first, then the others


def test_load_then_save_is_a_zero_difference(tmp_path, env_path):
    path = settings_file(tmp_path, SYNTHETIC)
    before = path.read_text(encoding="utf-8")
    manager = ConfigManager(config_path=path)
    assert manager.save() is True
    after = path.read_text(encoding="utf-8")
    assert json.loads(after) == SYNTHETIC
    assert key_names(json.loads(after)) == key_names(SYNTHETIC)
    assert after == before                                             # same order, same number text, same layout
    assert not env_path.exists()                                       # no password in the file: .env is not written
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith("system.json")] == ["system.json"]   # no .tmp left


def test_update_changes_the_named_keys_and_keeps_the_rest(tmp_path, env_path):
    path = settings_file(tmp_path, SYNTHETIC)
    manager = ConfigManager(config_path=path)
    manager.update({"jpeg_quality": 78, "vllm_quantization": None,                 # None means "not sent"
                    "network": {"hotspot_mode": "always_on"}})                     # a part of "network"
    expected = copy.deepcopy(SYNTHETIC)
    expected["jpeg_quality"] = 78
    expected["network"]["hotspot_mode"] = "always_on"
    assert json.loads(path.read_text(encoding="utf-8")) == expected
    # the two names of the trigger threshold follow each other, whichever is sent
    manager.update({"default_threshold": 0.3})
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert (saved["default_threshold"], saved["scene_threshold"]) == (0.3, 0.3)
    manager.update({"scene_threshold": 0.4})
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert (saved["default_threshold"], saved["scene_threshold"]) == (0.4, 0.4)


def test_top_level_keys_the_model_does_not_declare_survive(tmp_path, env_path):
    document = dict(copy.deepcopy(SYNTHETIC), key_of_another_build={"nested": [1, 2, {"deep": True}]}, config_version=3)
    path = settings_file(tmp_path, document)
    manager = ConfigManager(config_path=path)
    manager.update({"jpeg_quality": 78})
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["key_of_another_build"] == {"nested": [1, 2, {"deep": True}]} and saved["config_version"] == 3
    assert key_names(document) - key_names(saved) == set()


# ── As the code is today ─────────────────────────────────────────────

def test_today_unknown_keys_inside_an_endpoint_or_inside_network_are_dropped_by_a_save(tmp_path, env_path):
    """Only the top level keeps unknown keys. The endpoint and network models do not, so a key written by
    hand into one of them (other code reads "container_name", "tokenizer" and "quantization" of an endpoint
    straight from the file) is gone after the first save."""
    document = copy.deepcopy(SYNTHETIC)
    document["vllm_endpoints"][0]["container_name"] = "synthetic_container"
    document["network"]["key_of_another_build"] = 1
    path = settings_file(tmp_path, document)
    assert ConfigManager(config_path=path).save() is True
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert key_names(document) - key_names(saved) == {"vllm_endpoints.[].container_name", "network.key_of_another_build"}
    assert saved == SYNTHETIC


def test_today_the_hotspot_password_moves_from_the_file_to_env_and_is_served_from_there(tmp_path, env_path):
    document = copy.deepcopy(SYNTHETIC)
    document["network"]["hotspot_password"] = "synthetic-password"
    path = settings_file(tmp_path, document)
    manager = ConfigManager(config_path=path)
    assert manager.as_dict()["network"]["hotspot_password"] == "synthetic-password"
    assert manager.save() is True
    assert json.loads(path.read_text(encoding="utf-8")) == SYNTHETIC                   # gone from the file
    assert env_path.read_text(encoding="utf-8") == "HOTSPOT_PASSWORD=synthetic-password\n"
    assert ConfigManager(config_path=path).as_dict()["network"]["hotspot_password"] == "synthetic-password"


def unusable_files():
    wrong_value = copy.deepcopy(SYNTHETIC)
    wrong_value["vllm_port"] = "not a number"
    return {
        "one value of the wrong kind": as_file_text(wrong_value),
        "not JSON (cut off in the middle)": as_file_text(SYNTHETIC)[:400],
    }


@pytest.mark.parametrize("kind", list(unusable_files()))
def test_today_an_unusable_file_is_served_as_the_built_in_defaults_and_overwritten_by_the_next_save(tmp_path, env_path, kind):
    text = unusable_files()[kind]
    path = settings_file(tmp_path, text)
    manager = ConfigManager(config_path=path)
    defaults = SystemConfig().model_dump()
    assert manager.as_dict() == defaults                  # every value, not only the unusable one
    assert path.read_text(encoding="utf-8") == text       # reading alone leaves the file as it is

    manager.update({"jpeg_quality": 78})                  # any change saved from the dashboard
    defaults["network"].pop("hotspot_password")
    assert json.loads(path.read_text(encoding="utf-8")) == dict(defaults, jpeg_quality=78)
    lost = key_names(SYNTHETIC) - key_names(json.loads(path.read_text(encoding="utf-8")))
    assert lost == {"maintenance_restart_enabled", "maintenance_restart_interval_days", "maintenance_stagger_delay_sec",
                    "report_email_recipients", "watchdog_email_recipients", "diagnostic_email_recipients"}


@pytest.mark.xfail(strict=True, reason="Today an unusable system.json ends as the built-in defaults on disk: load() falls "
                                       "back to SystemConfig() and the next update()/save() writes that over the site's "
                                       "file. Step 9 (settings store) makes this pass; remove the marker in that commit.")
@pytest.mark.parametrize("kind", list(unusable_files()))
def test_an_unusable_file_is_not_replaced_by_defaults_on_disk(tmp_path, env_path, kind):
    text = unusable_files()[kind]
    path = settings_file(tmp_path, text)
    manager = ConfigManager(config_path=path)
    try:
        manager.update({"jpeg_quality": 78})              # however the refusal is expressed
    except Exception:
        pass
    manager.save()
    assert path.read_text(encoding="utf-8") == text
