"""
The settings store of step 9 (backend/core/settings/): a bad config/system.json is never written over, the
last good copy is served instead, the two feature switches mean "on" when absent, and the calibrated values
in force equal tests/golden/calibration.json.

Every settings file here is synthetic and lives in pytest's temporary directory, except that
test_calibration_lock reads the CALIBRATED keys of the tracked config/system.json (the golden holds them
already). No service is started; the watchdog sweep runs against a fake process table.

    python3 -m pytest tests/test_settings_store.py -q -p no:cacheprovider
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core import config as config_module  # noqa: E402
from backend.core import env as env_file  # noqa: E402
from backend.core import paths  # noqa: E402
from backend.core.config import SystemConfig  # noqa: E402
from backend.core.settings import apply, features, store  # noqa: E402
from backend.core.settings.store import SettingsFileInvalid, SettingsStore  # noqa: E402
from tests.characterisation.test_config_round_trip import SYNTHETIC, as_file_text, unusable_files  # noqa: E402

GOLDEN = ROOT / "tests" / "golden"


@pytest.fixture
def env_path(tmp_path, monkeypatch):
    """A .env of the test's own: the real one is neither read nor written."""
    path = tmp_path / ".env"
    monkeypatch.setattr(env_file, "ENV_PATH", path)
    monkeypatch.delenv("HOTSPOT_PASSWORD", raising=False)
    return path


def write(path: Path, document) -> Path:
    path.write_text(document if isinstance(document, str) else as_file_text(document), encoding="utf-8")
    return path


@pytest.fixture
def site(tmp_path, env_path):
    """A good synthetic settings file and where its last good copy goes."""
    path = write(tmp_path / "system.json", copy.deepcopy(SYNTHETIC))
    return path, tmp_path / "config_last_good" / "system.json"


# ── The last good copy ───────────────────────────────────────────────

def test_the_copy_of_the_start_up_load_is_written_by_finish_start_not_by_building_the_store(site):
    path, last_good = site
    manager = SettingsStore(config_path=path)
    assert manager.last_good_file == last_good
    assert not last_good.exists()                          # building the store (an import) writes nothing
    manager.finish_start()
    assert last_good.read_text(encoding="utf-8") == path.read_text(encoding="utf-8")


def test_a_later_good_load_and_every_save_refresh_the_copy(site):
    path, last_good = site
    manager = SettingsStore(config_path=path)
    changed = dict(copy.deepcopy(SYNTHETIC), jpeg_quality=71)
    write(path, changed)
    manager.load()                                         # what the file watch of the backend does
    assert json.loads(last_good.read_text(encoding="utf-8")) == changed
    manager.update({"jpeg_quality": 72})
    assert last_good.read_text(encoding="utf-8") == path.read_text(encoding="utf-8")
    assert json.loads(last_good.read_text(encoding="utf-8"))["jpeg_quality"] == 72
    assert sorted(p.name for p in last_good.parent.iterdir()) == ["system.json"]       # no temp file left


@pytest.mark.parametrize("kind", list(unusable_files()) + ["empty (power cut while writing)", "a JSON list"])
def test_a_broken_file_is_left_untouched_and_the_last_good_copy_is_served(site, kind):
    path, last_good = site
    manager = SettingsStore(config_path=path)
    manager.finish_start()
    good = manager.as_dict()
    text = {**unusable_files(), "empty (power cut while writing)": "", "a JSON list": "[1, 2]"}[kind]
    write(path, text)

    served = manager.load()
    assert manager.as_dict() == good and served.jpeg_quality == SYNTHETIC["jpeg_quality"]
    assert manager.problem() is not None
    assert manager.save() is False
    with pytest.raises(SettingsFileInvalid):
        manager.update({"jpeg_quality": 78})
    assert path.read_text(encoding="utf-8") == text                    # untouched
    assert json.loads(last_good.read_text(encoding="utf-8")) == SYNTHETIC   # the copy is not replaced either

    # a new process (backend restart) with the file still broken serves the copy too
    assert SettingsStore(config_path=path).as_dict() == good


def test_a_repaired_file_is_taken_up_by_the_next_save_or_update_without_a_restart(site):
    path, _last_good = site
    manager = SettingsStore(config_path=path)
    write(path, "{ not json")
    manager.load()
    assert manager.problem() is not None
    write(path, dict(copy.deepcopy(SYNTHETIC), jpeg_quality=70))      # repaired by hand
    manager.update({"vlm_frame_quality": 60})                           # no exception: the file is read again
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert (saved["jpeg_quality"], saved["vlm_frame_quality"]) == (70, 60)
    assert manager.problem() is None


def test_a_missing_file_is_not_a_problem_defaults_are_served_and_the_first_save_writes_it(tmp_path, env_path):
    path = tmp_path / "system.json"
    manager = SettingsStore(config_path=path)
    assert manager.problem() is None and manager.as_dict() == SystemConfig().model_dump()
    assert manager.save() is True and path.exists()


def test_a_partial_network_patch_keeps_the_client_network_and_the_hotspot_mode(site):
    """Losing wifi_client_ssid or hotspot_mode flips the radio to access-point mode (network_service.py)."""
    path, _ = site
    manager = SettingsStore(config_path=path)
    manager.update({"network": {"hotspot_ssid": "synthetic-renamed"}})
    network = json.loads(path.read_text(encoding="utf-8"))["network"]
    assert network["wifi_client_ssid"] == SYNTHETIC["network"]["wifi_client_ssid"]
    assert network["hotspot_mode"] == SYNTHETIC["network"]["hotspot_mode"]
    assert network["hotspot_ssid"] == "synthetic-renamed"
    manager.update({"network": {"hotspot_mode": "always_on"}})
    network = json.loads(path.read_text(encoding="utf-8"))["network"]
    assert network["wifi_client_ssid"] == SYNTHETIC["network"]["wifi_client_ssid"]
    assert network["hotspot_ssid"] == "synthetic-renamed"


def test_the_public_view_has_no_hotspot_password(site, monkeypatch):
    path, _ = site
    monkeypatch.setenv("HOTSPOT_PASSWORD", "synthetic-password")
    manager = SettingsStore(config_path=path)
    assert manager.as_admin_dict()["network"]["hotspot_password"] == "synthetic-password"
    public = manager.as_public_dict()
    assert "hotspot_password" not in public["network"]
    assert "synthetic-password" not in json.dumps(public)


def test_the_global_store_is_config_manager_and_lives_under_the_data_folder():
    assert config_module.config_manager is store.default()
    assert isinstance(config_module.config_manager, SettingsStore)
    assert store.last_good_path(config_module.SYSTEM_CONFIG_PATH) == paths.data_dir() / "config_last_good" / "system.json"


# ── The previous build reads what the store writes ───────────────────

def _legacy_config():
    spec = importlib.util.spec_from_file_location("legacy_config_6b64e81", ROOT / "tests" / "legacy" / "config_6b64e81.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module                    # pydantic resolves the annotations through it
    spec.loader.exec_module(module)
    return module


def test_the_previous_builds_config_manager_loads_a_file_written_by_the_store(site):
    path, _ = site
    manager = SettingsStore(config_path=path)
    manager.update({"jpeg_quality": 79, "network": {"hotspot_mode": "auto"}})
    legacy = _legacy_config().ConfigManager(config_path=path)
    assert legacy.as_dict() == manager.as_dict()
    assert legacy.get().jpeg_quality == 79


# ── read_fresh: the readers of raw keys ──────────────────────────────

def test_read_fresh_gives_the_file_as_written_then_the_last_good_copy_then_nothing(site):
    path, last_good = site
    document = dict(copy.deepcopy(SYNTHETIC), report_sender_email="synthetic sender")
    write(path, document)
    assert store.read_fresh(path) == document                         # every key, as written
    write(path, dict(document, report_sender_email="edited"))
    assert store.read_fresh(path)["report_sender_email"] == "edited"  # an edit is seen at once
    assert not last_good.exists()                                     # reading writes nothing

    write(path, "{ broken")
    assert store.read_fresh(path) == {}                               # no copy yet: what readers got before
    SettingsStore(config_path=write(path, document)).finish_start()
    write(path, "{ broken")
    assert store.read_fresh(path) == document                         # the last good copy
    assert store.read_fresh(path.with_name("absent.json")) == {}


def test_the_services_read_raw_keys_through_read_fresh(tmp_path, env_path):
    from backend.services.container_manager import ContainerManager
    from backend.services.watchdog_emailer import WatchdogEmailer

    path = write(tmp_path / "system.json", {"watchdog_email_recipients": ["synthetic fault recipient"]})
    emailer = WatchdogEmailer(db_path=tmp_path / "analyses.db", config_path=path)
    assert emailer._get_sys_config() == {"watchdog_email_recipients": ["synthetic fault recipient"]}
    assert ContainerManager(config_path=path)._get_sys_config() == emailer._get_sys_config()


# ── The hot-apply lists ──────────────────────────────────────────────

def test_the_hot_apply_key_lists_equal_the_golden():
    golden = json.loads((GOLDEN / "hot_apply.json").read_text(encoding="utf-8"))
    watch = [name.split(".", 1)[1] for entry in golden["file_watch"]["applies"] for name in entry["from"]]
    api = [key for entry in golden["api"]["applies"] for key in entry["when_sent"]]
    assert list(apply.FILE_WATCH_KEYS) == watch
    assert list(apply.API_KEYS) == api


# ── The two switches ─────────────────────────────────────────────────

@pytest.mark.parametrize("settings, on", [
    ({}, True),
    ({"features": {}}, True),
    ({"features": "not an object"}, True),
    ({"features": {"network_management": True, "host_process_cleanup": True}}, True),
    ({"features": {"network_management": "false", "host_process_cleanup": 0}}, True),   # only JSON false
    ({"features": {"network_management": False, "host_process_cleanup": False}}, False),
])
def test_a_switch_is_on_unless_it_is_false(settings, on):
    assert features.network_management(settings) is on
    assert features.host_process_cleanup(settings) is on


def test_the_switches_are_read_from_the_file_and_not_written_into_it(tmp_path, env_path):
    path = write(tmp_path / "system.json", copy.deepcopy(SYNTHETIC))
    assert features.network_management(config_path=path) is True
    write(path, dict(copy.deepcopy(SYNTHETIC), features={"network_management": False}))
    assert features.network_management(config_path=path) is False
    assert features.host_process_cleanup(config_path=path) is True
    # a save keeps a switch that is there and adds none that is not
    SettingsStore(config_path=path).update({"jpeg_quality": 70})
    assert json.loads(path.read_text(encoding="utf-8"))["features"] == {"network_management": False}
    write(path, copy.deepcopy(SYNTHETIC))
    SettingsStore(config_path=path).update({"jpeg_quality": 70})
    assert "features" not in json.loads(path.read_text(encoding="utf-8"))


def test_the_tracked_settings_file_has_no_switch():
    assert "features" not in json.loads((ROOT / "config" / "system.json").read_text(encoding="utf-8"))


def test_network_watchdog_is_not_started_when_network_management_is_false(monkeypatch):
    import asyncio
    from backend.services import network_service as module

    started = []
    monkeypatch.setattr(module.asyncio, "create_task", lambda coro, **kw: started.append(coro.close()) or "task")
    service = module.NetworkService(config_manager=None)
    monkeypatch.setattr(module.features, "network_management", lambda *a, **k: False)
    asyncio.run(service.start_watchdog(interval_sec=10.0))
    assert started == [] and service._watchdog_task is None
    monkeypatch.setattr(module.features, "network_management", lambda *a, **k: True)
    asyncio.run(service.start_watchdog(interval_sec=10.0))
    assert len(started) == 1


class _Recorder:
    def __init__(self):
        self.events = []

    def record_sanitation_event(self, **event):
        self.events.append(event)


@pytest.mark.parametrize("cleanup", [True, False])
def test_host_process_cleanup_false_leaves_apport_and_var_crash_alone(tmp_path, monkeypatch, cleanup):
    """A fake process table (one apport process) and a fake /var/crash: nothing real is listed,
    deleted or signalled whatever the switch says."""
    from backend.services import watchdog as module

    proc = tmp_path / "proc" / "4242"
    proc.mkdir(parents=True)
    (proc / "stat").write_text("4242 (apport) S 999999 4242 4242 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 0 0 100\n")
    (proc / "cmdline").write_bytes(b"/usr/share/apport/apport\x00")
    crash = tmp_path / "_usr_bin_python3.crash"
    crash.write_text("x")

    def fake_glob(pattern):
        if pattern == "/proc/[0-9]*":
            return [str(proc)]
        if pattern.startswith("/var/crash/"):
            return [str(crash)] if pattern.endswith("_usr_bin_python3*") else []
        raise AssertionError(f"unexpected glob {pattern}")

    signals, unlinked = [], []
    monkeypatch.setattr(module.glob, "glob", fake_glob)
    monkeypatch.setattr(module.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(module.os, "unlink", lambda p: unlinked.append(p))
    monkeypatch.setattr(module.time, "sleep", lambda s: None)
    monkeypatch.setattr(module.features, "host_process_cleanup", lambda *a, **k: cleanup)

    recorder = _Recorder()
    watchdog = module.SystemWatchdog(None, None, None, None, storage=recorder, container_mgr=object())
    watchdog.audit_and_sanitize_processes()
    if cleanup:                                          # today's behaviour
        assert unlinked == [str(crash)] and signals and signals[0][0] == 4242
        assert len(recorder.events) == 2
    else:
        assert unlinked == [] and signals == [] and recorder.events == []


# ── Calibration lock ─────────────────────────────────────────────────

def test_calibration_lock(env_path):
    """The calibrated values IN FORCE (the tracked config/system.json through the store, and the
    constants of backend/core/config.py) equal tests/golden/calibration.json."""
    golden = json.loads((GOLDEN / "calibration.json").read_text(encoding="utf-8"))
    cfg = SettingsStore(config_path=ROOT / "config" / "system.json").get()
    for name, value in golden["system_json"].items():
        if "[]." in name:
            list_key, key = name.split("[].")
            assert [getattr(row, key) for row in getattr(cfg, list_key)] == value, name
        else:
            assert getattr(cfg, name) == value, name
    for name, value in golden["code_constants"].items():
        if hasattr(config_module, name):
            assert getattr(config_module, name) == value, name
    assert os.environ.get("RAPIDALERT_TESTING") == "1"
