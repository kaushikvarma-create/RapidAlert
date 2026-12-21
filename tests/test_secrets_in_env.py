"""
Passwords are kept in .env (not in git), never in the code or in config/*.json:
the camera login, the hotspot password and the first admin password.
"""
import json
import re
import subprocess
from pathlib import Path

import pytest

from backend.core import env as env_file
from backend.core.config import ConfigManager, ROOT_DIR


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A .env of the test's own, with every name this file uses absent from the process environment."""
    path = tmp_path / ".env"
    monkeypatch.setattr(env_file, "ENV_PATH", path)
    for name in ("CAMERA_USERNAME", "CAMERA_PASSWORD", "HOTSPOT_PASSWORD", "ADMIN_INITIAL_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    return path


FULL = "rtsp://viewer:s3cret%21@10.0.0.8:554/Streaming/Channels/101"
STORED = "rtsp://${CAMERA_USERNAME}:${CAMERA_PASSWORD}@10.0.0.8:554/Streaming/Channels/101"


def test_camera_login_is_hidden_for_the_file_and_put_back_for_the_stream(env):
    env_file.set_values({"CAMERA_USERNAME": "viewer", "CAMERA_PASSWORD": "s3cret%21"})
    assert env_file.hide_login(FULL) == STORED
    assert env_file.expand(STORED) == FULL
    assert env_file.hide_login(STORED) == STORED and env_file.expand(FULL) == FULL


def test_another_login_or_none_stays_as_written(env):
    env_file.set_values({"CAMERA_USERNAME": "viewer", "CAMERA_PASSWORD": "s3cret%21"})
    other, none = "rtsp://guest:other@10.0.0.9/live", "rtsp://10.0.0.9/live"
    assert env_file.hide_login(other) == other and env_file.hide_login(none) == none
    assert env_file.expand(none) == none            # an address without a login gets none


def test_a_name_without_a_value_is_left_as_written(env):
    assert env_file.expand(STORED) == STORED and env_file.hide_login(FULL) == FULL
    assert env_file.expand(None) is None and env_file.hide_login("") == ""


def test_camera_list_is_complete_in_memory_and_without_the_login_in_the_file(env, tmp_path):
    from backend.services.camera_manager import CameraManager
    from backend.services.frame_store import FrameStore
    env_file.set_values({"CAMERA_USERNAME": "viewer", "CAMERA_PASSWORD": "s3cret%21"})
    path = tmp_path / "cameras.json"
    path.write_text(json.dumps([{"name": "A", "url": STORED, "enabled": False},
                                {"name": "B", "url": "rtsp://guest:other@10.0.0.9/live", "enabled": False}]))
    manager = CameraManager(path, FrameStore())
    manager.sync()
    assert [c["url"] for c in manager.get_config()] == [FULL, "rtsp://guest:other@10.0.0.9/live"]
    manager.update_camera({"name": "C", "url": FULL.replace("101", "201"), "enabled": False})     # typed in the dashboard
    assert [c["url"] for c in manager.config_for_file()] == [STORED, "rtsp://guest:other@10.0.0.9/live",
                                                             STORED.replace("101", "201")]
    assert manager.get_config()[2]["url"] == FULL.replace("101", "201")


def test_hotspot_password_comes_from_env_and_is_never_written_to_system_json(env, tmp_path):
    env_file.set_values({"HOTSPOT_PASSWORD": "from-the-env-file"})
    path = tmp_path / "system.json"
    path.write_text(json.dumps({"network": {"hotspot_ssid": "site", "hotspot_mode": "auto"}, "report_windows_hours": [24]}))
    manager = ConfigManager(path)
    assert manager.get().network.hotspot_password == "from-the-env-file"
    manager.update({"network": {"hotspot_password": "changed-in-dashboard"}})
    saved = json.loads(path.read_text())
    assert "hotspot_password" not in saved["network"] and saved["network"]["hotspot_ssid"] == "site"
    assert saved["report_windows_hours"] == [24]                       # keys the model does not know are kept
    assert env_file.get("HOTSPOT_PASSWORD") == "changed-in-dashboard"
    assert ConfigManager(path).get().network.hotspot_password == "changed-in-dashboard"


def test_hotspot_password_of_an_older_file_is_used_and_moves_to_env_at_the_next_save(env, tmp_path):
    path = tmp_path / "system.json"
    path.write_text(json.dumps({"network": {"hotspot_password": "in-the-old-file"}}))
    manager = ConfigManager(path)
    assert manager.get().network.hotspot_password == "in-the-old-file"
    manager.save()
    assert "hotspot_password" not in json.loads(path.read_text())["network"]
    assert env_file.get("HOTSPOT_PASSWORD") == "in-the-old-file"


def test_no_password_gives_no_hotspot_profile_change(env):
    import asyncio
    from backend.services.network_service import NetworkService
    service = NetworkService.__new__(NetworkService)
    ran = []

    async def run(*cmd):
        ran.append(cmd)
        return 0, "", ""
    service._run_cmd = run
    assert asyncio.run(service.ensure_hotspot_profile("site", "")) is False and ran == []
    assert asyncio.run(service.ensure_hotspot_profile("site", "short")) is False and ran == []


def test_first_admin_password_is_taken_from_env(env, tmp_path):
    from backend.services.auth_service import AuthService
    env_file.set_values({"ADMIN_INITIAL_PASSWORD": "first-pass-for-tests"})
    auth = AuthService(tmp_path / "auth.db")
    assert auth.authenticate("admin", "first-pass-for-tests")[0] is True
    assert auth.authenticate("admin", "admin")[0] is True               # accepted while the first one is in use
    assert auth.authenticate("admin", "something-else")[0] is False
    assert auth.change_password("admin", "first-pass-for-tests", "Chosen#Later1")[0] is True
    assert auth.authenticate("admin", "admin")[0] is False and auth.authenticate("admin", "first-pass-for-tests")[0] is False
    assert auth.authenticate("admin", "Chosen#Later1")[0] is True


def test_first_admin_password_is_made_up_and_written_to_env_when_none_is_set(env, tmp_path):
    from backend.services.auth_service import AuthService
    auth = AuthService(tmp_path / "auth.db")
    made = env_file.get("ADMIN_INITIAL_PASSWORD")
    assert len(made) >= 12 and auth.authenticate("admin", made)[0] is True
    assert oct(env.stat().st_mode & 0o777) == "0o600"


def test_nothing_in_git_holds_a_login():
    """Every file git tracks: no address with a password in it, no password among the settings."""
    files = subprocess.run(["git", "ls-files"], cwd=ROOT_DIR, capture_output=True, text=True).stdout.split()
    if not files:
        pytest.skip("not a git checkout")
    with_login = re.compile(r"[a-z][a-z0-9+.-]*://[^/\s:@\"'${}<>]+:[^/\s@\"'${}<>]+@[0-9A-Za-z]")
    found = []
    for name in files:
        path = ROOT_DIR / name
        if name.startswith("tests/") or path.suffix in (".png", ".jpg", ".jpeg", ".ico", ".woff", ".woff2") or not path.is_file():
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if len(line) < 2000 and with_login.search(line):
                found.append(f"{name}:{number}")
    assert found == []
    assert ".env" not in files
    assert "hotspot_password" not in json.loads((ROOT_DIR / "config" / "system.json").read_text()).get("network", {})
