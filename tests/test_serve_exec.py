"""`serve` (backend/cli/serve.py) against tests/golden/serve_argv.json and run.sh, with a fake runner.

Nothing is executed: os.execve and the change of working directory are replaced in every test
that reaches them, and `nvidia-smi -L` is answered by the fake from invented identifiers.
"""
from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path
from typing import List

import pytest

from backend.cli import models, serve
from backend.core import paths
from backend.platform.thor import gpu
from backend.platform.thor.runner import Completed

REPO = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((REPO / "tests" / "golden" / "serve_argv.json").read_text())
CASES = GOLDEN["environment"]["CUDA_VISIBLE_DEVICES"]["cases"]


class FakeSmi:
    """The runner: answers `nvidia-smi -L` with recorded-style text; anything else fails."""

    def __init__(self, listed):
        self.listed = listed          # identifiers shown, or None when the command fails
        self.calls: List[list] = []

    def run(self, argv, *, timeout, env=None, discard_stdout=False):
        self.calls.append(list(argv))
        assert list(argv) == ["nvidia-smi", "-L"], argv
        if self.listed is None:
            return Completed(9, "", "NVIDIA-SMI has failed")
        lines = ["GPU 0: Synthetic GPU (UUID: GPU-00000000-0000-0000-0000-000000000000)"]
        lines += [f"  MIG 1g.10gb     Device  {n}: (UUID: {ident})" for n, ident in enumerate(self.listed)]
        return Completed(0, "\n".join(lines) + "\n")

    def http_get(self, *a, **k):
        raise AssertionError("serve asks no model server")


def _settings_file(tmp_path: Path, settings) -> Path:
    path = tmp_path / "system.json"
    if settings is not None:
        path.write_text(json.dumps(settings))
    return path


def _expected_argv(port: str) -> List[str]:
    return [sys.executable] + [port if a == GOLDEN["dashboard_port"]["placeholder"] else a for a in GOLDEN["argv"][1:]]


def _uvicorn_present(monkeypatch):
    """The checks see uvicorn whether or not this interpreter has it (only the lookup is replaced)."""
    real = serve.importlib.util.find_spec
    monkeypatch.setattr(serve.importlib.util, "find_spec",
                        lambda name, *a: object() if name == "uvicorn" else real(name, *a))


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_cuda_visible_devices_follows_the_rule_of_run_sh(case, tmp_path):
    runner = FakeSmi(case["nvidia_smi_lists"])
    argv, env, notes, problems = serve.plan(runner, _settings_file(tmp_path, case["settings"]),
                                            REPO / "backend" / "main.py", sys.executable, {"KEEP": "1"})
    assert env["CUDA_VISIBLE_DEVICES"] == case["expected"], case["name"]
    assert env["PYTHONWARNINGS"] == GOLDEN["environment"]["PYTHONWARNINGS"]["value"]
    assert env["KEEP"] == "1" and set(env) == {"KEEP", "CUDA_VISIBLE_DEVICES", "PYTHONWARNINGS"}
    assert argv == _expected_argv("7000")
    # nvidia-smi is asked only when there is an identifier to look for (run.sh: [[ -n ]] && ...)
    wanted = gpu.wanted_device(case["settings"])
    assert runner.calls == ([["nvidia-smi", "-L"]] if wanted else [])


def test_the_three_situations_the_design_names(tmp_path):
    by_name = {c["name"]: c for c in CASES}
    for name, expected in (("two_slices_backend_identifier_listed", "MIG-00000000-0000-0000-0000-00000000000b"),
                           ("no_slices_listed", "0"), ("stale_backend_identifier", "0")):
        case = by_name[name]
        value, _note = gpu.visible_devices(case["settings"], FakeSmi(case["nvidia_smi_lists"]))
        assert value == expected, name


def test_wanted_device_reads_like_the_python_of_run_sh():
    assert gpu.wanted_device(None) == ""
    assert gpu.wanted_device({"vllm_endpoints": {"a": 1}}) == ""            # eps[0] fails -> ''
    assert gpu.wanted_device({"vllm_endpoints": ["not a dict"]}) == ""
    assert gpu.wanted_device([]) == ""
    assert gpu.wanted_device({"vllm_endpoints": [{"mig_uuid": None}]}) == "None"   # print(None)


def test_argv_equals_the_uvicorn_line_of_run_sh():
    """Tied to run.sh itself, not only to the golden: everything after the program is run.sh's."""
    (line,) = re.findall(r"^UVICORN_CMD=\((.*)\)\s*$", (REPO / "run.sh").read_text(), flags=re.M)
    run_sh = shlex.split(line)
    argv = serve.uvicorn_argv("/venv/bin/python3", "7000")
    assert run_sh[0] == "python3" and argv[0] == "/venv/bin/python3"
    assert argv[1:] == [("7000" if a == "${DASHBOARD_PORT}" else a) for a in run_sh[1:]]
    assert serve.uvicorn_argv("python3", "7000", reload=True)[-1:] == GOLDEN["development_mode"]["appended"]


def test_dashboard_port_from_the_settings_and_default(tmp_path):
    argv, *_ = serve.plan(FakeSmi([]), _settings_file(tmp_path, {"dashboard_port": 7100}),
                          REPO / "backend" / "main.py", "python3", {})
    assert argv[argv.index("--port") + 1] == "7100"
    argv, _env, notes, _p = serve.plan(FakeSmi([]), tmp_path / "missing.json", REPO / "backend" / "main.py",
                                       "python3", {})
    assert argv[argv.index("--port") + 1] == "7000"
    assert any("cannot be read" in n for n in notes)


def test_print_exec_prints_and_does_not_exec(tmp_path, monkeypatch, capsys):
    _uvicorn_present(monkeypatch)
    settings = {"dashboard_port": 7100, "backend_mig_uuid": "MIG-00000000-0000-0000-0000-00000000000b"}
    monkeypatch.setattr(models, "settings_path", lambda: _settings_file(tmp_path, settings))
    monkeypatch.setattr(serve.os, "execve", lambda *a: pytest.fail("exec in a test"))
    monkeypatch.setattr(paths, "enter", lambda folder: pytest.fail("working directory changed in a test"))
    runner = FakeSmi(["MIG-00000000-0000-0000-0000-00000000000a", "MIG-00000000-0000-0000-0000-00000000000b"])
    assert serve.main(["--print-exec"], runner=runner) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[:3] == [f"cwd: {paths.code_root()}",
                       "env: PYTHONWARNINGS=ignore:resource_tracker:UserWarning",
                       "env: CUDA_VISIBLE_DEVICES=MIG-00000000-0000-0000-0000-00000000000b"]
    assert out[3].startswith("exec: ") and len(out) == 4
    assert shlex.split(out[3][len("exec: "):]) == _expected_argv("7100")


def test_serve_replaces_itself_with_the_command_line(tmp_path, monkeypatch):
    _uvicorn_present(monkeypatch)
    monkeypatch.setattr(models, "settings_path", lambda: _settings_file(tmp_path, {}))
    done = []
    monkeypatch.setattr(paths, "enter", lambda folder: done.append(("enter", folder)))
    monkeypatch.setattr(serve.os, "execve", lambda prog, argv, env: done.append(("exec", prog, argv, env)))
    assert serve.main(["--reload"], runner=FakeSmi([])) == 1          # 1 only because the fake exec returned
    (enter, (what, prog, argv, env)) = done
    assert enter == ("enter", paths.code_root())
    assert what == "exec" and prog == sys.executable == argv[0]
    assert argv == _expected_argv("7000") + ["--reload"]
    assert env["CUDA_VISIBLE_DEVICES"] == "0" and env["PYTHONWARNINGS"] == "ignore:resource_tracker:UserWarning"


def test_a_failed_check_refuses_without_exec(tmp_path, monkeypatch, capsys):
    real = serve.importlib.util.find_spec
    monkeypatch.setattr(serve.importlib.util, "find_spec", lambda name, *a: None if name == "uvicorn" else real(name, *a))
    monkeypatch.setattr(models, "settings_path", lambda: _settings_file(tmp_path, {}))
    monkeypatch.setattr(serve.os, "execve", lambda *a: pytest.fail("exec after a failed check"))
    monkeypatch.setattr(paths, "enter", lambda folder: pytest.fail("working directory changed"))
    assert serve.main([], runner=FakeSmi([])) == 1
    assert "refused: uvicorn cannot be imported" in capsys.readouterr().err
    _argv, _env, _notes, problems = serve.plan(FakeSmi([]), tmp_path / "s.json", tmp_path / "main.py", "python3", {})
    assert any("main.py is missing" in p for p in problems)
