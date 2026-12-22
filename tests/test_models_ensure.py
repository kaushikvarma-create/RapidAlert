"""`models ensure` (backend/cli/models.py) against a fake host: no docker, no HTTP, no start script runs.

The decision table is read from tests/golden/ensure_table.json (what run.sh does today). Every
combination of the observable facts is played through the real code (decision, container
commands, start call) with a fake runner. The fake fails the test as soon as a container is
removed, stopped, killed or restarted where the table says leave, or when any program other than
the known read commands, `docker rm -f` and the start script is asked for.

Expected, per row of the golden (run_sh_commands):
  * with --replace-mismatched: exactly the golden's commands, in order (run.sh's behaviour);
  * by default: the same, except 'answers_with_another_model', which is left alone and reported.
And always: a container that runs (or answers) is never removed unless --replace-mismatched.
"""
from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from backend.cli import models
from backend.platform.thor import model_runtime as rt
from backend.platform.thor.runner import Completed, HostRunner

REPO = Path(__file__).resolve().parents[1]
ENSURE = json.loads((REPO / "tests" / "golden" / "ensure_table.json").read_text())
DIMENSIONS = {
    "answers": [True, False],
    "served_model": ["configured", "other", "unreadable"],
    "container": ["running", "not_running", "missing"],
    "age": ["lt_600", "ge_600"],
}
NOW = 1_900_000_000.0
SCRIPT = "/opt/synthetic/scripts/start_vllm.sh"
CONFIGURED = "synthetic-org/model-a"
SETTINGS = {
    "vllm_instances": 2,
    "vllm_port_start": 18000,
    "vllm_model": "synthetic-org/global-model",
    "vllm_endpoints": [{"model": CONFIGURED}, {"model": "synthetic-org/model-b"}],
}
NO_SUCH = "Error: No such object: {name}"
READ_VERBS = {("docker", "ps"), ("docker", "inspect")}


class LeftAloneViolation(AssertionError):
    pass


class FakeHost:
    """The runner. servers: {port: reply body or None}; containers: {name: (running reply or None
    for missing, StartedAt)}. protected: names that must not be removed."""

    def __init__(self, servers=None, containers=None, protected=(), start_rc=0, ps_rc=0,
                 inspect_override: Optional[Dict[str, Completed]] = None):
        self.servers = dict(servers or {})
        self.containers = dict(containers or {})
        self.protected = set(protected)
        self.start_rc = start_rc
        self.ps_rc = ps_rc
        self.inspect_override = dict(inspect_override or {})
        self.calls: List[list] = []
        self.envs: List[dict] = []

    # the runner interface
    def run(self, argv, *, timeout, env=None, discard_stdout=False):
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "docker":
            verb = argv[1]
            if verb in ("stop", "kill", "restart", "container", "compose", "run", "start", "pause"):
                raise LeftAloneViolation(f"forbidden container command {argv}")
            if verb == "rm":
                name = argv[-1]
                if name in self.protected:
                    raise LeftAloneViolation(f"{name} removed where the table says leave: {argv}")
                assert argv == ["docker", "rm", "-f", name] and discard_stdout
                self.containers.pop(name, None)
                return Completed(0)
            if verb == "ps":
                assert argv == ["docker", "ps", "-aq", "--filter", "name=rapidalert_vllm_"]
                if self.ps_rc:
                    return Completed(self.ps_rc, "", "Cannot connect to the daemon")
                return Completed(0, "".join(f"id-{n}\n" for n in self.containers))
            if verb == "inspect":
                target = argv[-1]
                if argv[2:4] == ["--format", "{{.Name}}"]:
                    return Completed(0, "/" + target[3:] + "\n")
                assert argv[2] == "-f"
                if target in self.inspect_override and argv[3] == "{{.State.Running}}":
                    return self.inspect_override[target]
                if target not in self.containers or self.containers[target][0] is None:
                    return Completed(1, "", NO_SUCH.format(name=target) + "\n")
                running, started = self.containers[target]
                if argv[3] == "{{.State.Running}}":
                    return Completed(0, running + "\n")
                if argv[3] == "{{.State.StartedAt}}":
                    return Completed(0, started + "\n")
            raise AssertionError(f"unexpected container command {argv}")
        if argv[0] == SCRIPT:
            assert len(argv) == 2 and discard_stdout and timeout is None
            self.envs.append(dict(env))
            if self.start_rc == 0:
                self.containers[rt.container_name(int(argv[1]))] = ("true", "2030-01-01T00:00:00Z")
            return Completed(self.start_rc, "", "synthetic start failure" if self.start_rc else "")
        raise AssertionError(f"unexpected program {argv}")

    def http_get(self, port, path, timeout):
        self.calls.append(["GET", port, path])
        assert path == "/v1/models"
        return self.servers.get(port)

    def now(self):
        return NOW

    def sleep(self, seconds):
        self.calls.append(["sleep", seconds])

    # reading what happened
    def changes(self) -> List[list]:
        return [c for c in self.calls if c[0] in ("sleep", SCRIPT) or (c[0] == "docker" and (c[0], c[1]) not in READ_VERBS)]


def reply(model) -> str:
    return json.dumps({"object": "list", "data": [{"id": model, "object": "model"}]})


def write_settings(tmp_path: Path, settings) -> Path:
    path = tmp_path / "system.json"
    if settings is not None:
        path.write_text(json.dumps(settings))
    return path


def run_ensure(host: FakeHost, settings_file: Path, **kw):
    lines: List[str] = []
    status = models.ensure(rt.ModelRuntime(host, script=Path(SCRIPT)), settings_file, out=lines.append, **kw)
    return status, lines


def host_for(facts: dict, protected=()) -> FakeHost:
    """A fake host where instance 0 of SETTINGS shows `facts` (instance 1 answers correctly)."""
    servers = {18001: reply("synthetic-org/model-b")}
    if facts["answers"]:
        servers[18000] = {"configured": reply(CONFIGURED), "other": reply("synthetic-org/another"),
                          "unreadable": '{"data": []}'}[facts["served_model"]]
    containers = {"rapidalert_vllm_1": ("true", "2030-01-01T00:00:00Z")}
    age = {"lt_600": 100, "ge_600": 900}[facts["age"]]
    started = _iso(NOW - age)
    if facts["container"] == "running":
        containers["rapidalert_vllm_0"] = ("true", started)
    elif facts["container"] == "not_running":
        containers["rapidalert_vllm_0"] = ("false", started)
    return FakeHost(servers, containers, protected=protected)


def _iso(epoch: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


def golden_row(facts: dict) -> dict:
    hits = [row for row in ENSURE["rows"]
            if all(row["when"][d] == "any" or facts[d] in row["when"][d] for d in DIMENSIONS)]
    assert len(hits) == 1
    return hits[0]


def notation(calls: List[list]) -> List[str]:
    """Executed changes in the notation of the golden's run_sh_commands (instance 0)."""
    out = []
    for c in calls:
        if c[0] == "docker":
            out.append(" ".join(c[:3] + ["<name>" if c[3] == "rapidalert_vllm_0" else c[3]]))
        elif c[0] == "sleep":
            out.append(f"sleep {c[1]}")
        else:
            out.append("scripts/start_vllm.sh " + ("<i>" if c[1] == "0" else c[1]))
    return out


ALL_FACTS = [dict(zip(DIMENSIONS, values)) for values in itertools.product(*DIMENSIONS.values())]


def _id(facts):
    return "-".join(str(v) for v in facts.values())


# ── the table ───────────────────────────────────────────────────────

@pytest.mark.parametrize("facts", ALL_FACTS, ids=_id)
def test_with_replace_mismatched_every_row_runs_exactly_the_commands_of_run_sh(facts, tmp_path):
    row = golden_row(facts)
    host = host_for(facts)
    status, lines = run_ensure(host, write_settings(tmp_path, SETTINGS), replace_mismatched=True)
    assert status == 0, lines
    assert notation(host.changes()) == row["run_sh_commands"], (facts, lines)


@pytest.mark.parametrize("facts", ALL_FACTS, ids=_id)
def test_default_decisions(facts, tmp_path):
    """Today's table with ONE change: answers with another model (or an unreadable name) -> leave
    alone and report. The fake fails on any removal where the result is 'leave'."""
    row = golden_row(facts)
    expected_action = "leave_and_report" if row["id"] == "answers_with_another_model" else row["action"]
    protected = {"rapidalert_vllm_1"}
    if expected_action in ("leave", "leave_and_report"):
        protected.add("rapidalert_vllm_0")
    host = host_for(facts, protected=protected)
    status, lines = run_ensure(host, write_settings(tmp_path, SETTINGS))
    assert status == 0, lines
    expected = [] if expected_action == "leave_and_report" else row["run_sh_commands"]
    assert notation(host.changes()) == expected, (facts, lines)
    first = [line for line in lines if line.startswith("instance 0 ")][0]
    assert f": {models.ACTION_TEXT[expected_action]} - " in first
    # instance 1 answers with its model: left alone, docker not asked about it
    assert any(line.startswith("instance 1 (rapidalert_vllm_1, port 18001): leave alone - ") for line in lines)
    assert not [c for c in host.calls if c[0] == "docker" and c[-1] == "rapidalert_vllm_1" and c[1] != "ps"]
    # a server that answers is judged by its reply alone: docker is not asked about it
    if facts["answers"]:
        assert not [c for c in host.calls if c[:2] == ["docker", "inspect"] and c[-1] == "rapidalert_vllm_0"]


def test_every_running_state_is_left_alone(tmp_path):
    """P9: by default no state in which the container runs or answers leads to a removal."""
    for facts in ALL_FACTS:
        if not (facts["answers"] or facts["container"] == "running"):
            continue
        host = host_for(facts, protected={"rapidalert_vllm_0", "rapidalert_vllm_1"})
        status, lines = run_ensure(host, write_settings(tmp_path, SETTINGS))
        assert status == 0 and host.changes() == [], (facts, lines)
        decision = models.decide(models.Facts(answers=facts["answers"],
                                              served_model={"configured": CONFIGURED, "other": "x", "unreadable": ""}[facts["served_model"]],
                                              container=None if facts["answers"] else "running",
                                              age=100 if facts["age"] == "lt_600" else 900), CONFIGURED)
        assert decision.action in (models.LEAVE, models.LEAVE_AND_REPORT), facts


def test_the_fake_fails_when_a_protected_container_is_removed(tmp_path):
    """Proof that the fake bites: the old behaviour (--replace-mismatched) on a protected server."""
    facts = {"answers": True, "served_model": "other", "container": "running", "age": "ge_600"}
    host = host_for(facts, protected={"rapidalert_vllm_0"})
    with pytest.raises(LeftAloneViolation):
        run_ensure(host, write_settings(tmp_path, SETTINGS), replace_mismatched=True)


def test_the_last_check_refuses_a_removal_the_table_never_asks_for(tmp_path, monkeypatch):
    """Even a wrong table cannot remove a running container: ensure checks the facts once more."""
    monkeypatch.setattr(models, "decide", lambda facts, configured, replace=False:
                        models.Decision("exited_or_dead", models.REMOVE_AND_START, "planted"))
    host = host_for({"answers": False, "served_model": "configured", "container": "running", "age": "ge_600"})
    with pytest.raises(AssertionError, match="refusing to remove rapidalert_vllm_0"):
        run_ensure(host, write_settings(tmp_path, SETTINGS))
    assert host.changes() == []


@pytest.mark.parametrize("facts", ALL_FACTS, ids=_id)
def test_dry_run_executes_nothing(facts, tmp_path):
    host = host_for(facts, protected={"rapidalert_vllm_0", "rapidalert_vllm_1"})
    status, lines = run_ensure(host, write_settings(tmp_path, SETTINGS), dry_run=True)
    assert status == 0
    assert host.changes() == []
    assert {c[0] if c[0] != "docker" else (c[0], c[1]) for c in host.calls} <= {"GET", *READ_VERBS}
    assert lines[0] == "[dry run] nothing is removed or started"
    assert len([line for line in lines if line.startswith("[dry run] instance ")]) == 2
    # the same decisions as a real run
    real = host_for(facts)
    _status, real_lines = run_ensure(real, write_settings(tmp_path, SETTINGS))
    decisions = [line for line in real_lines if line.startswith("instance ") and " - " in line]
    assert [line[len("[dry run] "):] for line in lines if line.startswith("[dry run] instance ")] == decisions


def test_dry_run_with_replace_mismatched_executes_nothing(tmp_path):
    host = host_for({"answers": True, "served_model": "other", "container": "running", "age": "ge_600"},
                    protected={"rapidalert_vllm_0", "rapidalert_vllm_1"})
    status, lines = run_ensure(host, write_settings(tmp_path, SETTINGS), dry_run=True, replace_mismatched=True)
    assert status == 0 and host.changes() == []
    assert any("remove and start" in line for line in lines)


def test_the_six_states_print_one_line_each(tmp_path):
    expected = {
        ("configured", "running", "ge_600", True): "leave alone - answers with the configured model 'synthetic-org/model-a'",
        ("other", "running", "ge_600", True): "leave alone and report - answers with 'synthetic-org/another' instead of 'synthetic-org/model-a'; not replaced",
        ("unreadable", "running", "ge_600", True): "leave alone and report - answers with a model name that cannot be read",
        ("configured", "running", "lt_600", False): "leave alone - running, still loading its model (100 s since start)",
        ("configured", "running", "ge_600", False): "leave alone - running but has not answered for 900 s; restart it by hand",
        ("configured", "not_running", "ge_600", False): "remove and start - not running (exited or dead)",
        ("configured", "missing", "ge_600", False): "start - no such container",
    }
    for (served, container, age, answers), text in expected.items():
        host = host_for({"answers": answers, "served_model": served, "container": container, "age": age})
        _status, lines = run_ensure(host, write_settings(tmp_path, SETTINGS))
        first = [line for line in lines if line.startswith("instance 0 ")][0]
        assert first.startswith("instance 0 (rapidalert_vllm_0, port 18000): " + text), first


# ── states that cannot be read, failures ────────────────────────────

@pytest.mark.parametrize("result", [
    Completed(1, "", "Error response from daemon: i/o timeout"),
    Completed(124, "", "docker: no answer within 30.0 s"),
    Completed(127, "", "No such file or directory: 'docker'"),
    Completed(0, "\n", ""),
    Completed(0, "paused\n", ""),
])
def test_a_state_that_cannot_be_read_is_left_alone_and_fails_the_run(result, tmp_path):
    """Stricter than run.sh (which took every failure as 'missing' and started, i.e. `docker rm -f`
    in the start script): nothing is removed or started and the exit status is 1."""
    host = FakeHost({18001: reply("synthetic-org/model-b")}, {"rapidalert_vllm_1": ("true", "")},
                    protected={"rapidalert_vllm_0", "rapidalert_vllm_1"},
                    inspect_override={"rapidalert_vllm_0": result})
    status, lines = run_ensure(host, write_settings(tmp_path, SETTINGS))
    assert status == 1
    assert host.changes() == []
    assert any(line.startswith("instance 0 (rapidalert_vllm_0, port 18000): leave alone and report - its state cannot be read")
               for line in lines)


@pytest.mark.parametrize("said", ["Error: No such object: rapidalert_vllm_0",
                                  "Error response from daemon: No such container: rapidalert_vllm_0"])
def test_both_ways_docker_says_missing(said, tmp_path):
    host = FakeHost({18001: reply("synthetic-org/model-b")}, {"rapidalert_vllm_1": ("true", "")},
                    protected={"rapidalert_vllm_0", "rapidalert_vllm_1"},
                    inspect_override={"rapidalert_vllm_0": Completed(1, "", said)})
    status, _lines = run_ensure(host, write_settings(tmp_path, SETTINGS))
    assert status == 0
    assert notation(host.changes()) == ["scripts/start_vllm.sh <i>"]


def test_a_failing_start_stops_the_run_like_errexit(tmp_path):
    host = FakeHost({}, {}, start_rc=1)
    status, lines = run_ensure(host, write_settings(tmp_path, SETTINGS))
    assert status == 1
    assert notation(host.changes()) == ["scripts/start_vllm.sh <i>"]
    assert not [c for c in host.calls if c[:2] == ["GET", 18001]]       # instance 1 not looked at
    assert "the start script failed (exit 1): synthetic start failure" in lines[-1]


def test_container_list_that_cannot_be_read_changes_nothing(tmp_path):
    host = FakeHost({}, {}, ps_rc=1)
    status, lines = run_ensure(host, write_settings(tmp_path, SETTINGS))
    assert status == 1 and host.changes() == []
    assert [c for c in host.calls if c[0] == "GET"] == []
    assert lines[-1].startswith("refused: container list failed")


def test_start_script_gets_the_settings_directory(tmp_path):
    host = FakeHost({}, {})
    run_ensure(host, write_settings(tmp_path, SETTINGS))
    from backend.core import paths
    assert [env["RAPIDALERT_CONFIG_DIR"] for env in host.envs] == [str(paths.config_dir())] * 2


# ── containers whose index is no longer configured ──────────────────

@pytest.mark.parametrize("state,replace,removed", [
    ("true", False, False),
    ("false", False, True),
    ("true", True, True),
])
def test_index_no_longer_configured(state, replace, removed, tmp_path):
    containers = {"rapidalert_vllm_0": ("true", ""), "rapidalert_vllm_1": ("true", ""),
                  "rapidalert_vllm_2": (state, "")}
    servers = {18000: reply(CONFIGURED), 18001: reply("synthetic-org/model-b")}
    protected = {"rapidalert_vllm_0", "rapidalert_vllm_1"} | (set() if removed else {"rapidalert_vllm_2"})
    host = FakeHost(servers, containers, protected=protected)
    status, lines = run_ensure(host, write_settings(tmp_path, SETTINGS), replace_mismatched=replace)
    assert status == 0
    assert host.changes() == ([["docker", "rm", "-f", "rapidalert_vllm_2"]] if removed else [])
    assert lines[0].startswith("rapidalert_vllm_2 (index 2 >= vllm_instances 2): "
                               + ("remove" if removed else "leave alone and report"))


def test_names_without_a_trailing_number_or_below_the_count_are_not_obsolete(tmp_path):
    containers = {"rapidalert_vllm_0": ("false", ""), "rapidalert_vllm_1": ("true", ""),
                  "rapidalert_vllm_1_old": ("false", "")}
    host = FakeHost({18001: reply("synthetic-org/model-b")}, containers, protected={"rapidalert_vllm_1", "rapidalert_vllm_1_old"})
    status, _lines = run_ensure(host, write_settings(tmp_path, SETTINGS))
    assert status == 0
    assert notation(host.changes()) == ["docker rm -f <name>", "scripts/start_vllm.sh <i>"]


# ── settings as run.sh reads them ───────────────────────────────────

def test_auto_start_off_touches_nothing(tmp_path):
    host = FakeHost()
    status, lines = run_ensure(host, write_settings(tmp_path, dict(SETTINGS, auto_start_vllm=False)))
    assert status == 0 and host.calls == []
    assert "not managed" in lines[-1]


@pytest.mark.parametrize("key,value", [("vllm_instances", None), ("vllm_instances", "two"),
                                       ("vllm_instances", 1.5), ("vllm_port_start", "")])
def test_an_unusable_count_or_port_is_refused_before_anything_runs(key, value, tmp_path):
    """run.sh's arithmetic would read None as 0 instances (and then remove every container as
    'no longer configured'); here nothing runs."""
    host = FakeHost()
    status, lines = run_ensure(host, write_settings(tmp_path, dict(SETTINGS, **{key: value})))
    assert status == 1 and host.calls == []
    assert lines[-1].startswith("refused: ")


def test_unreadable_settings_use_the_defaults_of_run_sh(tmp_path):
    host = FakeHost({8000: reply(models.DEFAULT_MODEL)}, {}, protected={"rapidalert_vllm_0"})
    status, lines = run_ensure(host, write_settings(tmp_path, None))
    assert status == 0 and host.changes() == []
    assert "cannot be read" in lines[0]
    assert lines[-1].startswith("instance 0 (rapidalert_vllm_0, port 8000): leave alone - answers with the configured model")
    assert [c for c in host.calls if c[0] == "GET"] == [["GET", 8000, "/v1/models"]]


def test_endpoint_model_as_run_sh_reads_it():
    d = {"vllm_model": "g", "vllm_endpoints": [{"model": "a"}, {"tokenizer": "t"}]}
    assert models.endpoint_model(d, 0) == "a"
    assert models.endpoint_model(d, 1) == "g"            # no 'model': the read fails -> VLLM_MODEL
    assert models.endpoint_model(d, 2) == "g"            # beyond the list -> vllm_model
    assert models.endpoint_model({"vllm_endpoints": []}, 0) == "None"     # print(d.get('vllm_model'))
    assert models.endpoint_model({"vllm_endpoints": [{}]}, 0) == models.DEFAULT_MODEL
    assert models.endpoint_model(None, 0) == models.DEFAULT_MODEL
    assert models.endpoint_model([], 0) == models.DEFAULT_MODEL


def test_main_prints_the_decisions(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(models, "settings_path", lambda: write_settings(tmp_path, SETTINGS))
    monkeypatch.setattr(rt, "start_script", lambda: Path(SCRIPT))
    host = FakeHost({18000: reply(CONFIGURED), 18001: reply("synthetic-org/model-b")},
                    protected={"rapidalert_vllm_0", "rapidalert_vllm_1"})
    assert models.main(["ensure", "--dry-run"], runner=host) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "[dry run] nothing is removed or started",
        "[dry run] instance 0 (rapidalert_vllm_0, port 18000): leave alone - answers with the configured model 'synthetic-org/model-a'",
        "[dry run] instance 1 (rapidalert_vllm_1, port 18001): leave alone - answers with the configured model 'synthetic-org/model-b'",
    ]
    assert host.changes() == []
    assert models.main(["bogus"], runner=host) == 2


# ── the pieces of the runtime adapter ───────────────────────────────

def test_started_at_is_read_like_date_d():
    assert rt.started_epoch("2030-03-17T12:00:00.5Z", NOW) == pytest.approx(1899979200.5)
    assert rt.started_epoch("2030-03-17T14:00:00+02:00", NOW) == pytest.approx(1899979200.0)
    assert rt.started_epoch("not a time", NOW) == 0.0
    assert rt.started_epoch("0001-01-01T00:00:00Z", NOW) < 0
    midnight = rt.started_epoch("", NOW)
    assert 0 <= NOW - midnight < 86400


def test_unparsable_start_time_counts_as_old(tmp_path):
    host = FakeHost({18001: reply("synthetic-org/model-b")},
                    {"rapidalert_vllm_0": ("true", "garbage"), "rapidalert_vllm_1": ("true", "")},
                    protected={"rapidalert_vllm_0", "rapidalert_vllm_1"})
    status, lines = run_ensure(host, write_settings(tmp_path, SETTINGS))
    assert status == 0 and host.changes() == []
    assert "running but has not answered" in lines[0]


def test_served_model_reads_data_0_id():
    class Replies:
        def __init__(self, body):
            self.body = body

        def http_get(self, port, path, timeout):
            return self.body
    for body, expected in [(reply("m"), (True, "m")), ('{"data": []}', (True, "")), ("not json", (True, "")),
                           ('{"data": [{"id": 7}]}', (True, "7")), (None, (False, ""))]:
        assert rt.ModelRuntime(Replies(body), script=Path(SCRIPT)).served_model(1) == expected


def test_host_runner_on_this_machine_only_harmless_programs(tmp_path):
    """The real runner, with the test interpreter as the program (no docker, no network)."""
    import sys
    runner = HostRunner()
    done = runner.run([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"], timeout=30)
    assert (done.returncode, done.stdout, done.stderr) == (0, "out\n", "err\n")
    assert runner.run([sys.executable, "-c", "print('x')"], timeout=30, discard_stdout=True).stdout == ""
    assert runner.run([str(tmp_path / "no-such-program")], timeout=30).returncode == 127
    assert runner.run([sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.5).returncode == 124


def test_host_runner_http_get_on_a_loopback_test_server():
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            code = 200 if self.path == "/v1/models" else 404
            body = reply("m").encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        runner = HostRunner()
        assert runner.http_get(port, "/v1/models", 5) == reply("m")
        assert runner.http_get(port, "/other", 5) is None
    finally:
        server.shutdown()
        server.server_close()
    assert HostRunner().http_get(port, "/v1/models", 2) is None      # nothing listens any more
