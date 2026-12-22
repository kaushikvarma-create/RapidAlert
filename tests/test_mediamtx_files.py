"""
MediaMTX's files and its child process (step 14).

What it pins:
  * generate_config() for a fixed camera list writes exactly what it wrote before step 14 (the text below
    was produced by the code before the change), now atomically (temp file + rename, no temp left) and with
    mode 0600: both files carry camera addresses with their logins;
  * the gateway left running by an earlier backend is found by pid (the pid file) or by its exact command
    line (this checkout's binary and settings file), never by a pattern: a gateway of another checkout is
    never touched. `pkill -f stream/mediamtx` matched the live system's gateway from any checkout.

Only scratch trees: no process is started and no signal is sent (os.kill is replaced).
"""
from __future__ import annotations

import os
import signal
from pathlib import Path

import pytest

from backend.services import mediamtx_service as mtx

ROOT = Path(__file__).resolve().parents[1]
CAMERAS = [{"name": "Gate 1", "url": "rtsp://u:p@cam-a/stream1", "enabled": True},
           {"name": "YARD-2", "url": "rtsp://cam-b/s", "enabled": True},
           {"name": "off", "url": "rtsp://c", "enabled": False}, {"name": "", "url": "rtsp://d"}]
EXPECTED_YML = """logLevel: warn
logDestinations:
- stdout
api: true
apiAddress: 127.0.0.1:9997
rtspAddress: :8554
rtmp: true
rtmpAddress: 127.0.0.1:1935
hls: true
hlsAddress: :8888
hlsAllowOrigin: '*'
hlsVariant: lowLatency
hlsSegmentCount: 5
hlsSegmentDuration: 1s
hlsPartDuration: 200ms
webrtc: true
webrtcAddress: :8889
webrtcAllowOrigin: '*'
webrtcHandshakeTimeout: 10s
rtpAddress: :8100
rtcpAddress: :8101
paths:
  gate_1_live:
    runOnDemand: /opt/x/scripts/stream_transcode.sh
    runOnDemandRestart: true
    runOnDemandStartTimeout: 15s
    runOnDemandCloseAfter: 10s
  gate_1:
    source: rtsp://u:p@cam-a/stream1
    sourceProtocol: tcp
    sourceOnDemand: true
    sourceOnDemandStartTimeout: 10s
    sourceOnDemandCloseAfter: 10s
  yard_2_live:
    runOnDemand: /opt/x/scripts/stream_transcode.sh
    runOnDemandRestart: true
    runOnDemandStartTimeout: 15s
    runOnDemandCloseAfter: 10s
  yard_2:
    source: rtsp://cam-b/s
    sourceProtocol: tcp
    sourceOnDemand: true
    sourceOnDemandStartTimeout: 10s
    sourceOnDemandCloseAfter: 10s
"""
EXPECTED_SOURCES = '{"gate_1_live": "rtsp://u:p@cam-a/stream1", "yard_2_live": "rtsp://cam-b/s"}'


def _service(tmp_path: Path, proc: Path = None) -> mtx.MediaMTXService:
    stream = tmp_path / "stream"
    return mtx.MediaMTXService(stream_dir=stream, bin_path=stream / "mediamtx", yml_path=stream / "mediamtx.yml",
                               scripts_dir=Path("/opt/x/scripts"), proc_root=proc or tmp_path / "proc")


def test_generate_config_writes_todays_text_privately(tmp_path):
    svc = _service(tmp_path)
    assert svc.generate_config(CAMERAS) == EXPECTED_YML
    assert svc.yml_path.read_text(encoding="utf-8") == EXPECTED_YML
    assert (svc.stream_dir / "live_sources.json").read_text(encoding="utf-8") == EXPECTED_SOURCES
    for name in ("mediamtx.yml", "live_sources.json"):
        assert (svc.stream_dir / name).stat().st_mode & 0o777 == 0o600, name
    assert sorted(p.name for p in svc.stream_dir.iterdir()) == ["live_sources.json", "mediamtx.yml"]   # no temp left


def test_an_existing_readable_file_becomes_private(tmp_path):
    svc = _service(tmp_path)
    svc.stream_dir.mkdir(parents=True)
    svc.yml_path.write_text("old")
    os.chmod(svc.yml_path, 0o664)
    svc.generate_config(CAMERAS[:1])
    assert svc.yml_path.stat().st_mode & 0o777 == 0o600


def test_a_failed_write_leaves_the_old_file(tmp_path, monkeypatch):
    target = tmp_path / "f.yml"
    target.write_text("old")

    def broken(fd):
        raise OSError("disk full")
    monkeypatch.setattr(mtx.os, "fsync", broken)
    with pytest.raises(OSError):
        mtx.write_private(target, "new")
    assert target.read_text() == "old" and [p.name for p in tmp_path.iterdir()] == ["f.yml"]


def _process(proc: Path, pid: int, argv) -> None:
    (proc / str(pid)).mkdir(parents=True)
    (proc / str(pid) / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")


def test_previous_gateway_found_by_pid_file_and_exact_command_line(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    svc = _service(tmp_path, proc)
    ours = [str(svc.bin_path), str(svc.yml_path)]
    _process(proc, 101, ours)                                           # left by a backend before the pid file
    _process(proc, 202, ours)                                           # named in the pid file
    _process(proc, 303, ["/other/checkout/stream/mediamtx", "/other/checkout/stream/mediamtx.yml"])
    _process(proc, 404, ["/bin/sh", "-c", f"tail -f {svc.bin_path}"])  # mentions it, is not it
    svc.stream_dir.mkdir(parents=True)
    svc.pid_file.write_text("202\n")
    assert sorted(svc.previous_gateway_pids()) == [101, 202]

    sent = []
    monkeypatch.setattr(mtx.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    svc._stop_previous()
    assert sorted(sent) == [(101, signal.SIGTERM), (202, signal.SIGTERM)]


def test_a_stale_pid_file_kills_nothing(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    svc = _service(tmp_path, proc)
    _process(proc, 202, ["/usr/bin/python3", "app.py"])                 # the pid was reused by another program
    svc.stream_dir.mkdir(parents=True)
    svc.pid_file.write_text("202\n")
    sent = []
    monkeypatch.setattr(mtx.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    svc._stop_previous()
    assert sent == []


def test_no_pattern_kill_in_the_source():
    source = (ROOT / "backend" / "services" / "mediamtx_service.py").read_text(encoding="utf-8")
    assert "pkill" not in source and "killall" not in source
