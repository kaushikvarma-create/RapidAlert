"""
The read-only commands of step 13: `version`, `paths`, `config get|validate`, `status`, `doctor --offline`.

What it pins:
  * `version` loads neither torch nor cv2 nor fastapi (a child process lists its sys.modules);
  * `config get` prints a setting as the backend would use it and never the hotspot password;
    `config validate` tells a usable file from one the store would refuse;
  * `status` reads the unit and GET /api/health/ready through the runner, and nothing else;
  * `doctor --offline` on a scratch site and a scratch host root: the only program it runs is
    `nvidia-smi -L`, it makes no HTTP request, it changes no file of the site (the database included:
    opened with mode=ro), it never prints a secret's value, and it reports the facts of the tree;
  * the calibrated keys the doctor prints are the list of tools/contract/calibration_from_source.py.

Only fakes and scratch trees: nothing here reaches the live system.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

from backend.cli import config_cmd, doctor, status
from backend.platform.thor import host_facts
from backend.platform.thor.runner import Completed

ROOT = Path(__file__).resolve().parents[1]
SECRET_VALUE = "value-that-must-never-be-printed"


# ── version ───────────────────────────────────────────────────────

def test_version_loads_neither_torch_nor_cv2_nor_fastapi():
    code = ("import sys\n"
            "from backend.cli.__main__ import main\n"
            "rc = main(['version'])\n"
            "print('LOADED', sorted(m for m in ('torch', 'cv2', 'fastapi', 'starlette', 'transformers') if m in sys.modules))\n"
            "sys.exit(rc)\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    from backend import __version__
    assert f"RapidAlert {__version__}" in out.stdout
    assert "LOADED []" in out.stdout


# ── paths and config ──────────────────────────────────────────────

def test_paths_lists_every_location(capsys):
    assert config_cmd.paths_main([]) == 0
    out = capsys.readouterr().out
    for name in config_cmd.LOCATIONS:
        assert out.count(f"\n{name} ") + out.startswith(f"{name} ") == 1


def _settings(tmp_path: Path, data) -> Path:
    path = tmp_path / "system.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def test_config_get_prints_the_value_with_defaults(tmp_path, capsys):
    path = _settings(tmp_path, {"max_concurrency": 3, "network": {"hotspot_mode": "auto", "hotspot_password": SECRET_VALUE}})
    assert config_cmd.config_main(["get", "max_concurrency", "--file", str(path)]) == 0
    assert capsys.readouterr().out.strip() == "3"
    assert config_cmd.config_main(["get", "network.hotspot_mode", "--file", str(path)]) == 0
    assert capsys.readouterr().out.strip() == '"auto"'
    assert config_cmd.config_main(["get", "dashboard_port", "--file", str(path)]) == 0     # a default
    assert capsys.readouterr().out.strip().isdigit()


def test_config_get_never_prints_the_hotspot_password(tmp_path, capsys):
    path = _settings(tmp_path, {"network": {"hotspot_password": SECRET_VALUE}})
    assert config_cmd.config_main(["get", "network.hotspot_password", "--file", str(path)]) == 2
    assert config_cmd.config_main(["get", "network", "--file", str(path)]) == 0
    captured = capsys.readouterr()
    assert SECRET_VALUE not in captured.out + captured.err


def test_config_validate(tmp_path, capsys):
    good = _settings(tmp_path, {"max_concurrency": 4})
    assert config_cmd.config_main(["validate", "--file", str(good)]) == 0
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert config_cmd.config_main(["validate", "--file", str(bad)]) == 1
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"max_concurrency": "many"}), encoding="utf-8")
    assert config_cmd.config_main(["validate", "--file", str(wrong)]) == 1
    assert config_cmd.config_main(["get", "max_concurrency", "--file", str(wrong)]) == 1
    out = capsys.readouterr().out
    assert "OK" in out and out.count("INVALID") == 2
    assert bad.read_text(encoding="utf-8") == "{not json"            # nothing written over a bad file


# ── a fake runner ─────────────────────────────────────────────────

class FakeRunner:
    def __init__(self, programs: Optional[Dict[str, Completed]] = None,
                 http: Optional[Tuple[Optional[int], str]] = None):
        self.programs = programs or {}
        self.http = http
        self.ran: List[List[str]] = []
        self.asked: List[Tuple[int, str]] = []

    def run(self, argv, *, timeout, env=None, discard_stdout=False):
        self.ran.append(list(argv))
        return self.programs.get(argv[0], Completed(127, "", f"{argv[0]}: not found"))

    def http_get(self, port, path, timeout):
        self.asked.append((port, path))
        raise AssertionError("http_get was called")

    def http_get_status(self, port, path, timeout):
        self.asked.append((port, path))
        if self.http is None:
            raise AssertionError("http_get_status was called")
        return self.http


UNIT_OUT = "ActiveState=active\nSubState=running\nMainPID=42\nWorkingDirectory=/srv/x\n"


def test_status_ready(capsys):
    ready = {"ready": True, "version": "2", "profile": "production", "cameras": 3, "cameras_live": 3,
             "shards": 2, "shards_ok": 2, "last_check_age_s": 4, "reasons": []}
    runner = FakeRunner({"systemctl": Completed(0, UNIT_OUT)}, http=(200, json.dumps(ready)))
    assert status.main(["--port", "7999"], runner=runner) == 0
    assert runner.asked == [(7999, "/api/health/ready")]
    assert runner.ran == [["systemctl", "show", "rapidalert", "-p", "ActiveState", "-p", "SubState", "-p", "MainPID",
                           "-p", "WorkingDirectory"]]
    out = capsys.readouterr().out
    assert "active (running)" in out and "READY" in out and "3 of 3" in out


def test_status_not_ready_and_no_answer(capsys):
    not_ready = {"ready": False, "reasons": ["no model server is healthy"], "shards": 2, "shards_ok": 0}
    assert status.main(["--port", "7999"], runner=FakeRunner(http=(503, json.dumps(not_ready)))) == 1
    assert status.main(["--port", "7999"], runner=FakeRunner(http=(None, "ConnectionRefusedError"))) == 1
    out = capsys.readouterr().out
    assert "NOT READY" in out and "no model server is healthy" in out and "no answer" in out


# ── doctor --offline on scratch trees ─────────────────────────────

def _host(tmp_path: Path) -> Path:
    root = tmp_path / "host"
    (root / "etc").mkdir(parents=True)
    (root / "etc" / "nv_tegra_release").write_text("# R39 (release), REVISION: 2.1, GCID: 1, BOARD: generic\n")
    (root / "etc" / "os-release").write_text('NAME="Ubuntu"\nPRETTY_NAME="Ubuntu 24.04.5 LTS"\n')
    (root / "etc" / "docker").mkdir()
    (root / "etc" / "docker" / "daemon.json").write_text(json.dumps({"runtimes": {"nvidia": {"path": "x"}}}))
    plugins = root / "usr" / "lib" / f"{host_facts.machine()}-linux-gnu" / "gstreamer-1.0"
    (plugins / "deepstream").mkdir(parents=True)
    for element, name in host_facts.GST_ELEMENTS.items():
        if element != "x264enc":
            (plugins / "deepstream" / name).write_text("")
    (root / "usr" / "local" / "sbin").mkdir(parents=True)
    (root / "usr" / "local" / "sbin" / "rapidalert-boot-guard").write_text("#!/bin/sh\necho old\n")
    net = root / "proc" / "net"
    net.mkdir(parents=True)
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    listen_7000 = "   0: 00000000:1B58 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 555 1\n"
    (net / "tcp").write_text(header + listen_7000)
    (net / "tcp6").write_text(header)
    return root


def _site(tmp_path: Path) -> Path:
    site = tmp_path / "site"
    (site / "config").mkdir(parents=True)
    (site / "data").mkdir()
    (site / "scripts").mkdir()
    (site / "scripts" / "rapidalert-boot-guard.sh").write_text("#!/bin/sh\necho new\n")
    (site / "config" / "system.json").write_text(json.dumps({"max_concurrency": 4, "dino_major_threshold": 0.06}))
    (site / "config" / "cameras.json").write_text(json.dumps([
        {"name": "A", "url": "rtsp://${CAM_USER}:${CAM_PASS}@cam-a/s"}, {"name": "B", "url": "rtsp://${CAM_MISSING}@b/s"}]))
    (site / ".env").write_text(f"CAM_USER=u\nCAM_PASS={SECRET_VALUE}\n")
    os.chmod(site / ".env", 0o644)
    with sqlite3.connect(site / "data" / "analyses.db") as conn:
        conn.execute("CREATE TABLE analyses (id INTEGER PRIMARY KEY, cam TEXT)")
        conn.execute("CREATE TABLE reports (id INTEGER PRIMARY KEY, pdf_path TEXT)")
        conn.execute("PRAGMA user_version = 0")
    return site


def _snapshot(folder: Path) -> Dict[str, Tuple[int, bytes]]:
    return {str(p.relative_to(folder)): (p.stat().st_mode, p.read_bytes()) for p in sorted(folder.rglob("*")) if p.is_file()}


def test_doctor_offline_reads_and_changes_nothing(tmp_path, monkeypatch):
    root, site = _host(tmp_path), _site(tmp_path)
    for var in ("CAM_USER", "CAM_PASS", "CAM_MISSING", "GST_PLUGIN_PATH", "GST_PLUGIN_SYSTEM_PATH"):
        monkeypatch.delenv(var, raising=False)
    before = _snapshot(site)
    slices = Completed(0, "GPU 0: NVIDIA Thor (UUID: GPU-x)\n  MIG 1g (UUID: MIG-a)\n  MIG 1g (UUID: MIG-b)\n")
    runner = FakeRunner({"nvidia-smi": slices})
    lines: List[str] = []
    code = doctor.run_offline(site, runner, root, environ={}, out=lines.append)
    text = "\n".join(lines)

    assert runner.ran == [["nvidia-smi", "-L"]]               # the only program; no container command
    assert runner.asked == []                                 # no HTTP request at all
    assert _snapshot(site) == before                          # nothing written, the database included
    assert not list(site.rglob("*-journal")) and not list(site.rglob("*-wal"))
    assert SECRET_VALUE not in text

    assert code == 1                                          # CAM_MISSING has no value
    assert "R39.2.1" in text and "Ubuntu 24.04.5 LTS" in text
    assert "2 listed" in text
    assert "boot guard" in text and "differs" in text
    assert "no value for CAM_MISSING (of 3 names)" in text
    assert "mode 0644: readable by others" in text
    assert "opens read-only, 2 tables, schema version 0" in text
    assert "listening" in text and "port 8000" in text
    assert "x264enc" in text and "plugin file not found" in text
    assert "calibrated max_concurrency" in text and "calibrated dino_major_threshold" in text


def test_doctor_without_offline_does_nothing(capsys):
    runner = FakeRunner()
    assert doctor.main([], runner=runner) == 2
    assert runner.ran == [] and runner.asked == []


def test_doctor_calibrated_keys_are_the_contract_list():
    from tools.contract.calibration_from_source import SYSTEM_JSON_KEYS
    assert tuple(doctor.CALIBRATED_SETTINGS) == tuple(SYSTEM_JSON_KEYS)


@pytest.mark.parametrize("path", ["backend/cli/doctor.py", "backend/cli/status.py", "backend/platform/thor/host_facts.py"])
def test_no_health_probe_route_and_no_remote_desktop_status_in_code(path):
    """The routes that write shard health and the remote-desktop status command appear only in docstrings."""
    import ast
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs]
    for forbidden in ("/api/health/vlm", "/api/vlm/health", "/api/vlm/probe", "/api/vlm/containers", "--get-status"):
        assert not any(forbidden in s for s in strings), f"{path} names {forbidden}"
