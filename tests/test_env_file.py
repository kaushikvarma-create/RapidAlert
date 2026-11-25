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
