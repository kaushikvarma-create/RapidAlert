"""The .env file: parsing, precedence, reload on change, and writing without losing other lines."""
import os
import time

from backend.core import env as env_file


def test_parse_skips_comments_and_strips_quotes():
    values = env_file.parse("# note\nA=1\n\nexport B = two words \nC=\"q=x\"\nbroken line\nD=\n")
    assert values == {"A": "1", "B": "two words", "C": "q=x", "D": ""}


def test_get_prefers_process_environment_then_file_then_default(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("ENVTEST_A=file\n")
    monkeypatch.delenv("ENVTEST_A", raising=False)
    assert env_file.get("ENVTEST_A", path=path) == "file"
    assert env_file.get("ENVTEST_MISSING", "fallback", path=path) == "fallback"
    monkeypatch.setenv("ENVTEST_A", "process")
    assert env_file.get("ENVTEST_A", path=path) == "process"
    assert env_file.get("ENVTEST_X", "d", path=tmp_path / "no-such-file") == "d"


def test_file_is_read_again_when_it_changes(tmp_path):
    path = tmp_path / ".env"
    path.write_text("ENVTEST_R=one\n")
    assert env_file.get("ENVTEST_R", path=path) == "one"
    path.write_text("ENVTEST_R=two\n")
    os.utime(path, (time.time() + 5, time.time() + 5))
    assert env_file.get("ENVTEST_R", path=path) == "two"


def test_set_values_replaces_and_appends_and_keeps_the_rest(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# header\nA=1\nB=2\n")
    env_file.set_values({"B": "new", "C": "3"}, path=path)
    assert path.read_text() == "# header\nA=1\nB=new\nC=3\n"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    fresh = tmp_path / "sub.env"
    env_file.set_values({"X": "y"}, path=fresh)
    assert fresh.read_text() == "X=y\n" and oct(fresh.stat().st_mode & 0o777) == "0o600"


# ── Camera logins: numbered pairs ────────────────────────────────

import pytest  # noqa: E402


@pytest.fixture
def logins_file(tmp_path, monkeypatch):
    """A .env of the test's own; no camera login comes from the process environment."""
    path = tmp_path / ".env"
    monkeypatch.setattr(env_file, "ENV_PATH", path)
    for number in range(1, env_file.MAX_CAMERA_LOGINS + 1):
        for name in env_file.camera_login_names(number):
            monkeypatch.delenv(name, raising=False)
    return path


def test_camera_login_pairs_are_numbered_and_pair_one_has_no_number():
    assert env_file.camera_login_names(1) == ("CAMERA_USERNAME", "CAMERA_PASSWORD") == env_file.CAMERA_LOGIN
    assert env_file.camera_login_names(2) == ("CAMERA_USERNAME_2", "CAMERA_PASSWORD_2")
    assert env_file.camera_login_label(3) == "stored login 3"


def test_camera_logins_lists_complete_pairs_decoded(logins_file):
    assert env_file.camera_logins() == []
    env_file.set_values({
        "CAMERA_USERNAME": "viewer", "CAMERA_PASSWORD": "s3cret%21",
        "CAMERA_USERNAME_2": "half", "CAMERA_PASSWORD_2": "",                 # half a login: never offered
        "CAMERA_USERNAME_3": "${SOMETHING_UNSET}", "CAMERA_PASSWORD_3": "x",  # an unfilled ${NAME}: never offered
        "CAMERA_USERNAME_5": "gu%40rd", "CAMERA_PASSWORD_5": "p%40ss%2Fword",
    })
    assert env_file.camera_logins() == [("stored login 1", "viewer", "s3cret!"),
                                        ("stored login 5", "gu@rd", "p@ss/word")]


def test_process_environment_wins_for_camera_logins_too(logins_file, monkeypatch):
    env_file.set_values({"CAMERA_USERNAME": "viewer", "CAMERA_PASSWORD": "from-file"})
    monkeypatch.setenv("CAMERA_PASSWORD", "from-process")
    assert env_file.camera_logins() == [("stored login 1", "viewer", "from-process")]


def test_login_placeholder_finds_the_pair_that_holds_the_login(logins_file):
    env_file.set_values({"CAMERA_USERNAME": "viewer", "CAMERA_PASSWORD": "s3cret%21",
                         "CAMERA_USERNAME_2": "guard", "CAMERA_PASSWORD_2": "two words"})
    before = logins_file.read_text()
    assert env_file.login_placeholder("viewer", "s3cret!") == "${CAMERA_USERNAME}:${CAMERA_PASSWORD}"
    assert env_file.login_placeholder("guard", "two words") == "${CAMERA_USERNAME_2}:${CAMERA_PASSWORD_2}"
    assert logins_file.read_text() == before                                  # found: nothing is written


def test_login_placeholder_stores_a_new_login_in_the_first_free_pair(logins_file):
    env_file.set_values({"CAMERA_USERNAME": "viewer", "CAMERA_PASSWORD": "one",
                         "CAMERA_USERNAME_2": "unfinished"})                  # somebody's half-typed pair
    placeholder = env_file.login_placeholder("gu@rd", "p@ss/w:rd %1")
    assert placeholder == "${CAMERA_USERNAME_3}:${CAMERA_PASSWORD_3}"
    stored = env_file.load()
    assert stored["CAMERA_USERNAME_3"] == "gu%40rd" and stored["CAMERA_PASSWORD_3"] == "p%40ss%2Fw%3Ard%20%251"
    assert stored["CAMERA_USERNAME_2"] == "unfinished" and "CAMERA_PASSWORD_2" not in stored
    assert oct(logins_file.stat().st_mode & 0o777) == "0o600"
    # Asking again finds it; the address built from it opens the stream and is hidden again when saved.
    assert env_file.login_placeholder("gu@rd", "p@ss/w:rd %1") == placeholder
    full = env_file.expand(f"rtsp://{placeholder}@10.0.0.8:554/live")
    assert full == "rtsp://gu%40rd:p%40ss%2Fw%3Ard%20%251@10.0.0.8:554/live"
    assert env_file.hide_login(full) == f"rtsp://{placeholder}@10.0.0.8:554/live"
    assert ("stored login 3", "gu@rd", "p@ss/w:rd %1") in env_file.camera_logins()


def test_login_placeholder_on_an_empty_file_uses_pair_one(logins_file):
    assert env_file.login_placeholder("viewer", "first") == "${CAMERA_USERNAME}:${CAMERA_PASSWORD}"
    assert env_file.camera_logins() == [("stored login 1", "viewer", "first")]


def test_login_placeholder_refuses_half_a_login_and_a_full_file(logins_file):
    for user, password in (("", "x"), ("x", ""), (None, None)):
        with pytest.raises(ValueError):
            env_file.login_placeholder(user, password)
    assert not logins_file.exists()
    values = {}
    for number in range(1, env_file.MAX_CAMERA_LOGINS + 1):
        names = env_file.camera_login_names(number)
        values[names[0]], values[names[1]] = f"user{number}", f"pass{number}"
    env_file.set_values(values)
    with pytest.raises(ValueError) as full:
        env_file.login_placeholder("one", "more")
    assert "more" not in str(full.value) and "in use" in str(full.value)
    assert env_file.login_placeholder("user20", "pass20") == "${CAMERA_USERNAME_20}:${CAMERA_PASSWORD_20}"


def test_hide_login_knows_every_pair_and_compares_decoded_values(logins_file):
    env_file.set_values({"CAMERA_USERNAME": "viewer", "CAMERA_PASSWORD": "s3cret%21",
                         "CAMERA_USERNAME_2": "guard", "CAMERA_PASSWORD_2": "p%40ss"})
    second = "rtsp://${CAMERA_USERNAME_2}:${CAMERA_PASSWORD_2}@10.0.0.9:554/live?x=a@b"
    assert env_file.hide_login("rtsp://guard:p%40ss@10.0.0.9:554/live?x=a@b") == second
    # The same login, written another way in the address.
    assert env_file.hide_login("rtsp://viewer:s3cret!@10.0.0.8/a") == "rtsp://${CAMERA_USERNAME}:${CAMERA_PASSWORD}@10.0.0.8/a"
    assert env_file.hide_login("rtsp://%76iewer:s3cret%21@10.0.0.8/a") == "rtsp://${CAMERA_USERNAME}:${CAMERA_PASSWORD}@10.0.0.8/a"
    # Another login, half a match, no login, not an address: unchanged.
    for other in ("rtsp://guard:s3cret%21@10.0.0.8/a", "rtsp://viewer@10.0.0.8/a", "rtsp://10.0.0.8/a?u=viewer:x@y",
                  "/data/clip.mp4", "", second):
        assert env_file.hide_login(other) == other
    assert env_file.hide_login(None) is None


def test_hide_login_still_takes_out_a_login_stored_with_a_slash_in_it(logins_file):
    # Stored unencoded (as an older file may hold it): the address cannot be taken apart, the exact text still matches.
    env_file.set_values({"CAMERA_USERNAME": "viewer", "CAMERA_PASSWORD": "pa/ss"})
    assert (env_file.hide_login("rtsp://viewer:pa/ss@10.0.0.8:554/live")
            == "rtsp://${CAMERA_USERNAME}:${CAMERA_PASSWORD}@10.0.0.8:554/live")
