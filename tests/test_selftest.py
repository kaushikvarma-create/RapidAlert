"""
Step 11: the selftest profile, the only second backend process allowed on the production machine.

First the protections, each on its own: the selftest's tripwire (a connect to the live system's ports
or off the machine is refused and fails the run; a process start fails the run), the guard's selftest
branch, the profile's refusals. Then the whole run: `python3 -m backend.cli selftest` in a child process
(never in this one), which must pass every check of its own and report them.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from backend.app import guard
from backend.cli.selftest import Tripwire

ROOT = Path(__file__).resolve().parent.parent
LIVE = {7000, 8000, 8001, 554, 8554}
FORBIDDEN_CHILDREN = {"docker", "nmcli", "pkill", "fuser", "mediamtx"}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── the tripwire ──────────────────────────────────────────────────

def test_tripwire_lists_exactly_the_live_ports():
    assert guard.LIVE_PORTS == LIVE


@pytest.mark.parametrize("address", [("127.0.0.1", 7000), ("127.0.0.1", 8000), ("127.0.0.1", 8001),
                                     ("127.0.0.1", 554), ("127.0.0.1", 8554), ("::1", 8000),
                                     ("192.0.2.10", 80), ("8.8.8.8", 53)])
def test_tripwire_refuses_live_ports_and_other_machines(address):
    wire = Tripwire(guard.LIVE_PORTS)
    wire.active = True
    family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        with pytest.raises(PermissionError):
            wire.check(sock, address)                  # checked before any connect is made
    assert wire.refused == [f"{address[0]}:{address[1]}"]


def test_tripwire_lets_loopback_test_servers_through():
    wire = Tripwire(guard.LIVE_PORTS)
    wire.active = True
    with socket.socket() as sock:
        wire.check(sock, ("127.0.0.1", _free_port()))
        wire.check(sock, ("localhost", 7100))
    assert wire.refused == []


def test_tripwire_installed_in_a_process_refuses_and_records():
    """Installed for real in a child: a refused connect never reaches the listener; a process start is recorded."""
    code = r"""
import json, socket, subprocess, sys
from backend.cli.selftest import Tripwire
listener = socket.socket(); listener.bind(("127.0.0.1", 0)); listener.listen(1); port = listener.getsockname()[1]
wire = Tripwire({port}); wire.install()
refused = False
try:
    socket.create_connection(("127.0.0.1", port), timeout=1)
except PermissionError:
    refused = True
listener.settimeout(0.3)
try:
    listener.accept(); reached = True
except OSError:
    reached = False
subprocess.run([sys.executable, "-c", "pass"])
print(json.dumps({"refused": refused, "reached": reached, "recorded": wire.refused, "processes": wire.processes,
                  "unexpected": wire.unexpected_processes()}))
"""
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    report = json.loads(out.stdout.strip().splitlines()[-1])
    assert report["refused"] and not report["reached"] and len(report["recorded"]) == 1
    assert report["processes"] == [Path(sys.executable).name] == report["unexpected"]


@pytest.mark.parametrize("event,args,program", [
    ("subprocess.Popen", ("/usr/bin/nmcli", ["nmcli", "dev"], None, None), "nmcli"),
    ("subprocess.Popen", (None, ["pkill", "-f", "x"], None, None), "pkill"),
    ("subprocess.Popen", (None, "fuser -k 7000/tcp", None, None), "fuser"),
    ("os.system", ("mediamtx /tmp/x.yml",), "mediamtx"),
    ("os.posix_spawn", ("/usr/bin/docker", ["docker", "ps"], {}), "docker"),
    ("os.fork", (), "fork"),
])
def test_a_forbidden_program_is_named_and_is_never_expected(event, args, program):
    from backend.cli.selftest import EXPECTED_PROGRAMS, program_of
    assert program_of(event, args) == program
    assert program not in EXPECTED_PROGRAMS and program in FORBIDDEN_CHILDREN | {"fork"}


# ── the guard and the profile ─────────────────────────────────────

def test_guard_refuses_a_selftest_without_its_own_home(tmp_path):
    env = {guard.PROFILE_VARIABLE: "selftest", guard.HOME_VARIABLE: str(tmp_path),
           guard.SELFTEST_PORT_VARIABLE: str(_free_port())}
    assert "made itself" in guard.refusal(env, modules={})
    (tmp_path / guard.SELFTEST_MARKER).write_text("x")
    assert guard.refusal(env, modules={"pytest": object()}) is None       # allowed under a test run
    assert "live system" in guard.refusal(dict(env, **{guard.SELFTEST_PORT_VARIABLE: "8000"}), modules={})


def test_guard_refuses_a_taken_selftest_port(tmp_path):
    (tmp_path / guard.SELFTEST_MARKER).write_text("x")
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        env = {guard.PROFILE_VARIABLE: "selftest", guard.HOME_VARIABLE: str(tmp_path),
               guard.SELFTEST_PORT_VARIABLE: str(server.getsockname()[1])}
        assert "already answers" in guard.refusal(env, modules={})


def test_guard_refuses_an_unknown_profile():
    assert "unknown" in guard.refusal({guard.PROFILE_VARIABLE: "prod"}, modules={})


@pytest.mark.parametrize("url", ["http://localhost:8000", "http://127.0.0.1:8001", "http://10.0.0.5:18000",
                                 "http://example.org:18000", "http://127.0.0.1"])
def test_profile_refuses_a_model_endpoint_that_is_not_the_fake(url):
    from backend.app import profiles
    with pytest.raises(SystemExit):
        profiles.check_endpoints([{"url": url}])


def test_profile_accepts_the_fake_model_server():
    from backend.app import profiles
    profiles.check_endpoints([{"url": f"http://127.0.0.1:{_free_port()}"}])


def test_profile_refuses_a_home_it_did_not_make(tmp_path, monkeypatch):
    from backend.app import profiles
    with pytest.raises(SystemExit):
        profiles.check_home({guard.HOME_VARIABLE: str(tmp_path)})


def test_fake_model_server_answers_like_the_model_server_and_records():
    import httpx
    from backend.app.fakes.fake_vlm import FakeModelServer
    fake = FakeModelServer().start()
    try:
        assert fake.port not in LIVE
        assert httpx.get(f"{fake.url}/health").status_code == 200
        assert httpx.get(f"{fake.url}/v1/models").json()["data"][0]["id"] == fake.model
        reply = httpx.post(f"{fake.url}/v1/chat/completions", json={"model": fake.model, "messages": []}).json()
        assert json.loads(reply["choices"][0]["message"]["content"])["severity"] == "MEDIUM"
        assert fake.chat_requests() == [{"model": fake.model, "messages": []}]
    finally:
        fake.stop()


def test_command_line_never_names_the_asgi_target():
    """The black box, run.sh and stop.sh find the live backend by `uvicorn backend.main:app` in its command line."""
    text = (ROOT / "backend" / "cli" / "selftest.py").read_text(encoding="utf-8")
    assert "uvicorn backend.main:app" not in text


# ── the whole run ─────────────────────────────────────────────────

def test_selftest_run_passes_every_check(tmp_path):
    report_path = tmp_path / "report.json"
    env = dict(os.environ)
    env.pop("RAPIDALERT_PROFILE", None)
    out = subprocess.run([sys.executable, "-m", "backend.cli", "selftest", "--port", str(_free_port()),
                          "--report", str(report_path)],
                         cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=420)
    assert report_path.is_file(), out.stdout[-3000:] + out.stderr[-3000:]
    report = json.loads(report_path.read_text(encoding="utf-8"))
    detail = json.dumps(report, indent=1)[:6000] + "\n" + out.stderr[-3000:]
    assert out.returncode == 0 and report["passed"], detail
    for check in ("profile_is_selftest", "routes_equal_golden", "http_answers", "websocket_init", "websocket_alert",
                  "alert_in_engine", "database_row", "model_was_asked", "model_request_form", "clean_shutdown_mark",
                  "stop_in_time", "no_forbidden_connect", "no_unexpected_process", "no_child_left_running"):
        assert report["checks"].get(check) is True, (check, detail)
    assert report["refused_connects"] == [] and report["unexpected_processes"] == []
    assert not FORBIDDEN_CHILDREN & set(report["programs_started"] + report["child_processes"])
    assert not Path(report["home"]).exists(), "the temporary home is removed"
    print(json.dumps({k: report[k] for k in ("started_after_sec", "seconds_change_to_alert", "stop_sec", "routes",
                                              "programs_started", "model_request_form")}))
