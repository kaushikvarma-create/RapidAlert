"""The path resolver (backend/core/paths.py): today's locations when nothing is set, everything
under RAPIDALERT_HOME, the installed table behind an INSTALLED marker, and stored absolute paths
that moved with the data folder (steps 6 and 7 of the restructure)."""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from backend.core import paths

REPO = Path(__file__).resolve().parent.parent          # the checkout, found the way the old code found it
STATE_NAMES = ("CONFIG_DIR", "DATA_DIR", "LOGS_DIR", "CLIPS_DIR", "DATABASE_PATH", "SYSTEM_CONFIG_PATH",
               "CAMERAS_CONFIG_PATH", "PROMPTS_CONFIG_PATH", "SCANNER_CONFIG_PATH")
CODE_NAMES = ("ROOT_DIR", "BACKEND_DIR", "FRONTEND_DIR")


def _without_path_variables():
    return {k: v for k, v in os.environ.items() if not k.startswith("RAPIDALERT_")}


# ── Step 6: no environment -> today's values ────────────────────────

# Every changed site: name -> (the old expression, evaluated here against the checkout).
OLD_SITES = {
    # core/config.py
    "config.ROOT_DIR": REPO,
    "config.BACKEND_DIR": REPO / "backend",
    "config.CONFIG_DIR": REPO / "config",
    "config.DATA_DIR": REPO / "data",
    "config.FRONTEND_DIR": REPO / "frontend",
    "config.LOGS_DIR": REPO / "logs",
    "config.SYSTEM_CONFIG_PATH": REPO / "config" / "system.json",
    "config.CAMERAS_CONFIG_PATH": REPO / "config" / "cameras.json",
    "config.PROMPTS_CONFIG_PATH": REPO / "config" / "prompts.json",
    "config.SCANNER_CONFIG_PATH": REPO / "config" / "scanner.json",
    "config.DATABASE_PATH": REPO / "data" / "analyses.db",
    "config.CLIPS_DIR": REPO / "data" / "clips",
    # core/env.py: ROOT_DIR / ".env"
    "env.ENV_PATH": REPO / ".env",
    # core/shutdown_logger.py: Path(__file__).resolve().parent.parent.parent / "logs" / ...
    "shutdown_logger.EVENTS_LOG_PATH": REPO / "logs" / "system_events.log",
    # services/reporting_service.py: Path(__file__).resolve().parent.parent / "templates" / ...
    "reporting_service.ASSETS_DIR": REPO / "backend" / "templates" / "assets",
    "reporting_service.template": REPO / "backend" / "templates" / "report_template.html",
    # services/container_manager.py: config_path.parent.parent / "scripts" / "start_vllm.sh"
    "container_manager.start_vllm": REPO / "config" / "system.json" / ".." / ".." / "scripts" / "start_vllm.sh",
    # services/mediamtx_service.py: ROOT_DIR / "stream" / ..., root_dir / "scripts" / "stream_transcode.sh"
    "mediamtx_service.STREAM_DIR": REPO / "stream",
    "mediamtx_service.MEDIAMTX_BIN": REPO / "stream" / "mediamtx",
    "mediamtx_service.MEDIAMTX_YML": REPO / "stream" / "mediamtx.yml",
    "mediamtx_service.transcode": REPO / "scripts" / "stream_transcode.sh",
    # services/watchdog.py: os.path.realpath(str(ROOT_DIR))
    "watchdog.project_root": REPO,
    # services/storage.py: Path("data") relative to the working directory, which run.sh sets to the checkout
    "storage.data": REPO / "data",
    # main.py: Path(__file__).resolve().parent.parent and Path(__file__).parent
    "main.ROOT": REPO,
    "main.backend": REPO / "backend",
}

_PRINT_NEW_SITES = r"""
import json
from backend.core import config, env, paths, shutdown_logger
from backend.services import mediamtx_service, reporting_service
out = {f"config.{n}": str(getattr(config, n)) for n in
       ("ROOT_DIR", "BACKEND_DIR", "CONFIG_DIR", "DATA_DIR", "FRONTEND_DIR", "LOGS_DIR", "SYSTEM_CONFIG_PATH",
        "CAMERAS_CONFIG_PATH", "PROMPTS_CONFIG_PATH", "SCANNER_CONFIG_PATH", "DATABASE_PATH", "CLIPS_DIR")}
out["env.ENV_PATH"] = str(env.ENV_PATH)
out["shutdown_logger.EVENTS_LOG_PATH"] = str(shutdown_logger.EVENTS_LOG_PATH)
out["reporting_service.ASSETS_DIR"] = str(reporting_service.ASSETS_DIR)
out["reporting_service.template"] = str(paths.templates_dir() / "report_template.html")
out["container_manager.start_vllm"] = str(paths.scripts_dir() / "start_vllm.sh")
out["mediamtx_service.STREAM_DIR"] = str(mediamtx_service.STREAM_DIR)
out["mediamtx_service.MEDIAMTX_BIN"] = str(mediamtx_service.MEDIAMTX_BIN)
out["mediamtx_service.MEDIAMTX_YML"] = str(mediamtx_service.MEDIAMTX_YML)
out["mediamtx_service.transcode"] = str(mediamtx_service.mediamtx_service.scripts_dir / "stream_transcode.sh")
out["watchdog.project_root"] = str(paths.code_root())
out["storage.data"] = str(paths.data_dir())
out["main.ROOT"] = str(paths.code_root())
out["main.backend"] = str(paths.backend_dir())
print("SITES " + json.dumps(out))
"""


def _sites_in_child(env):
    done = subprocess.run([sys.executable, "-c", _PRINT_NEW_SITES], cwd=str(REPO), env=env,
                          capture_output=True, text=True, timeout=120)
    line = next((l for l in done.stdout.splitlines() if l.startswith("SITES ")), None)
    assert line, done.stderr[-2000:]
    return {k: Path(v) for k, v in json.loads(line[6:]).items()}


def test_with_no_environment_every_site_has_todays_value():
    env = dict(_without_path_variables(), RAPIDALERT_TESTING="1")
    new = _sites_in_child(env)
    assert set(new) == set(OLD_SITES)
    for name, old in OLD_SITES.items():
        assert os.path.realpath(new[name]) == os.path.realpath(old), name
        assert new[name] == Path(os.path.normpath(old)), name           # the same text, not only the same file


def test_compute_with_no_environment_is_the_source_tree():
    lay = paths.compute(environ={})
    assert lay.code_root == REPO and not lay.installed and lay.legacy_roots == ()
    assert (lay.config_dir, lay.data_dir, lay.log_dir, lay.env_file) == (
        REPO / "config", REPO / "data", REPO / "logs", REPO / ".env")
    assert (lay.frontend_dir, lay.scripts_dir, lay.templates_dir) == (
        REPO / "frontend", REPO / "scripts", REPO / "backend" / "templates")
    assert (lay.run_dir, lay.mediamtx_bin, lay.mediamtx_yml) == (
        REPO / "stream", REPO / "stream" / "mediamtx", REPO / "stream" / "mediamtx.yml")
    assert (lay.clips_dir, lay.database_path) == (REPO / "data" / "clips", REPO / "data" / "analyses.db")


# ── Step 6: RAPIDALERT_HOME ─────────────────────────────────────────

def test_rapidalert_home_puts_every_state_location_under_it(tmp_path):
    lay = paths.compute(environ={"RAPIDALERT_HOME": str(tmp_path)})
    for value in (lay.config_dir, lay.data_dir, lay.log_dir, lay.env_file, lay.run_dir, lay.mediamtx_bin,
                  lay.mediamtx_yml, lay.clips_dir, lay.database_path):
        assert tmp_path in value.parents, value
    assert lay.code_root == REPO                                  # the code is not moved


def test_one_directory_variables_win_over_home(tmp_path):
    lay = paths.compute(environ={"RAPIDALERT_HOME": str(tmp_path / "h"), "RAPIDALERT_DATA_DIR": str(tmp_path / "d"),
                                 "RAPIDALERT_ENV_FILE": str(tmp_path / "s.env")})
    assert lay.data_dir == tmp_path / "d" and lay.database_path == tmp_path / "d" / "analyses.db"
    assert lay.env_file == tmp_path / "s.env" and lay.config_dir == tmp_path / "h" / "config"


def test_this_test_run_resolves_under_its_temporary_home():
    from backend.core import config, env
    home = Path(os.environ["RAPIDALERT_HOME"])
    for name in STATE_NAMES:
        assert home in getattr(config, name).parents, name
    assert env.ENV_PATH == home / ".env"
    for name in CODE_NAMES:
        assert getattr(config, name) in (REPO, REPO / "backend", REPO / "frontend"), name


def test_home_in_a_child_process_moves_every_state_constant(tmp_path):
    env = dict(_without_path_variables(), RAPIDALERT_TESTING="1", RAPIDALERT_HOME=str(tmp_path))
    new = _sites_in_child(env)
    code_sites = {"config.ROOT_DIR", "config.BACKEND_DIR", "config.FRONTEND_DIR", "reporting_service.ASSETS_DIR",
                  "reporting_service.template", "container_manager.start_vllm", "mediamtx_service.transcode",
                  "watchdog.project_root", "main.ROOT", "main.backend"}
    for name, value in new.items():
        if name in code_sites:
            assert value == Path(os.path.normpath(OLD_SITES[name])), name
        else:
            assert tmp_path in value.parents, name
    assert list(tmp_path.iterdir()) == []                         # importing created nothing


# ── Step 6: the installed layout ────────────────────────────────────

def _installed_tree(tmp_path, marker_text="rapidalert\n"):
    code = tmp_path / "opt" / "rapidalert" / "app"
    (code / "backend").mkdir(parents=True)
    (code / "INSTALLED").write_text(marker_text)
    return code


def test_installed_marker_without_paths_env_gives_the_installed_table(tmp_path):
    code = _installed_tree(tmp_path)
    lay = paths.compute(environ={}, code_root=code, system_root=tmp_path)
    assert lay.installed and lay.instance == "rapidalert"
    assert lay.config_dir == tmp_path / "etc" / "rapidalert"
    assert lay.env_file == tmp_path / "etc" / "rapidalert" / "secrets.env"
    assert lay.data_dir == tmp_path / "var" / "lib" / "rapidalert" / "data"
    assert lay.log_dir == tmp_path / "var" / "log" / "rapidalert"
    assert lay.run_dir == tmp_path / "run" / "rapidalert"
    assert lay.mediamtx_yml == tmp_path / "run" / "rapidalert" / "mediamtx.yml"
    assert lay.mediamtx_bin == tmp_path / "opt" / "rapidalert" / "vendor" / "mediamtx" / "mediamtx"
    assert (lay.frontend_dir, lay.scripts_dir) == (code / "frontend", code / "scripts")


def test_installed_paths_env_overrides_the_table_and_the_process_environment_wins(tmp_path):
    code = _installed_tree(tmp_path)
    etc = tmp_path / "etc" / "rapidalert"
    etc.mkdir(parents=True)
    old = tmp_path / "old" / "data"
    (etc / "paths.env").write_text(
        "# written by migrate\n"
        f"RAPIDALERT_DATA_DIR={tmp_path / 'srv' / 'data'}\n"
        f"RAPIDALERT_LOG_DIR='{tmp_path / 'srv' / 'logs'}'\n"
        f"RAPIDALERT_LEGACY_ROOTS={old}{os.pathsep}{tmp_path / 'older'}\n")
    lay = paths.compute(environ={"RAPIDALERT_LOG_DIR": str(tmp_path / "mine")}, code_root=code, system_root=tmp_path)
    assert lay.data_dir == tmp_path / "srv" / "data"
    assert lay.log_dir == tmp_path / "mine"
    assert lay.config_dir == etc
    assert lay.legacy_roots == (old, tmp_path / "older")


def test_the_marker_names_the_instance(tmp_path):
    code = _installed_tree(tmp_path, "rapidalert-stage\n")
    lay = paths.compute(environ={}, code_root=code, system_root=tmp_path)
    assert lay.instance == "rapidalert-stage" and lay.config_dir == tmp_path / "etc" / "rapidalert-stage"


def test_home_in_the_environment_wins_over_the_marker(tmp_path):
    code = _installed_tree(tmp_path)
    lay = paths.compute(environ={"RAPIDALERT_HOME": str(tmp_path / "h")}, code_root=code, system_root=tmp_path)
    assert lay.data_dir == tmp_path / "h" / "data"


# ── Helpers ─────────────────────────────────────────────────────────

def test_a_sibling_folder_with_a_longer_name_is_not_inside(tmp_path):
    (tmp_path / "RapidAlert" / "backend").mkdir(parents=True)
    (tmp_path / "RapidAlert2").mkdir()
    assert paths.is_inside(tmp_path / "RapidAlert" / "backend", tmp_path / "RapidAlert")
    assert paths.is_inside(tmp_path / "RapidAlert", tmp_path / "RapidAlert")
    assert not paths.is_inside(tmp_path / "RapidAlert2", tmp_path / "RapidAlert")


def test_ensure_runtime_dirs_makes_the_data_clips_and_log_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("RAPIDALERT_HOME", str(tmp_path))
    paths.reset()
    try:
        paths.ensure_runtime_dirs()
        assert (tmp_path / "data" / "clips").is_dir() and (tmp_path / "logs").is_dir()
    finally:
        monkeypatch.undo()
        paths.reset()


# ── Step 7: stored absolute paths ───────────────────────────────────

def _moved_tree(tmp_path):
    old = tmp_path / "old_root" / "data"                  # where the data used to be; gone now
    new = tmp_path / "new_root" / "data"
    lay = paths.compute(environ={"RAPIDALERT_DATA_DIR": str(new), "RAPIDALERT_LEGACY_ROOTS": str(old)})
    return old, new, lay


def test_a_report_pdf_stored_under_an_old_root_is_found_under_the_new_one(tmp_path):
    from backend.services.reporting_service import ReportingService
    old, new, lay = _moved_tree(tmp_path)
    service = ReportingService(db_path=new / "analyses.db")
    (new / "reports" / "site_report.pdf").write_bytes(b"%PDF-1.4")
    conn = sqlite3.connect(str(new / "analyses.db"))
    conn.execute("INSERT INTO reports (title, shift_type, period_start, period_end, generated_at, pdf_path, "
                 "summary_json, email_status) VALUES ('6h', '6h', 0, 1, 1, ?, '{}', 'sent')",
                 (str(old / "reports" / "site_report.pdf"),))
    conn.commit()
    stored = conn.execute("SELECT id, pdf_path FROM reports WHERE id = ?", (1,)).fetchone()[1]   # as the PDF route reads it
    conn.close()
    service._conn().close()
    assert not Path(stored).exists()
    assert paths.resolve_stored(stored, lay) == new / "reports" / "site_report.pdf"


def test_a_stored_path_that_exists_is_used_as_written(tmp_path):
    _old, _new, lay = _moved_tree(tmp_path)
    here = tmp_path / "elsewhere" / "file.pdf"
    here.parent.mkdir()
    here.write_bytes(b"x")
    assert paths.resolve_stored(str(here), lay) == here
    assert paths.resolve_stored(str(tmp_path / "missing.pdf"), lay) is None
    assert paths.resolve_stored("", lay) is None and paths.resolve_stored(None, lay) is None


def test_a_path_that_leaves_the_data_folder_after_the_move_is_refused(tmp_path):
    old, new, lay = _moved_tree(tmp_path)
    new.mkdir(parents=True)
    (new.parent / "secret.txt").write_text("not data")
    assert paths.resolve_stored(f"{old}/../secret.txt", lay) is None
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.mp4").write_bytes(b"x")
    (new / "clips").symlink_to(outside)                      # a link out of the data folder
    assert paths.resolve_stored(str(old / "clips" / "x.mp4"), lay) is None


def test_the_ticket_resend_sends_a_clip_that_moved_with_the_data_folder(tmp_path, monkeypatch):
    from backend.services.service_request import ServiceRequestNotifier
    old, new, lay = _moved_tree(tmp_path)
    (new / "clips" / "video").mkdir(parents=True)
    (new / "clips" / "video" / "GATE_1.mp4").write_bytes(b"mp4")
    monkeypatch.setattr(paths, "layout", lambda: lay)
    cfg = tmp_path / "service_request.json"
    cfg.write_text(json.dumps({"enabled": True, "url": "https://fm.example/Post", "enterprise_code": "E",
                               "property_id": "P"}))
    n = ServiceRequestNotifier(cfg, tmp_path / "log.jsonl", env_get=lambda name, default="": default)
    now = time.time()
    stored = str(old / "clips" / "video" / "GATE_1.mp4")
    n._write_pending([{"alert": {"id": "A", "cam": "GATE", "severity": "HIGH", "ts": now}, "clip_path": stored,
                       "until": now + 900}])
    sent = []

    def submit(alert, cfg, clip_path=None, dry_run=False, record_failure=True):
        sent.append(clip_path)
        return {"sent": True, "status": 200}

    n.submit = submit
    assert asyncio.run(n.resend_pending()) == 1
    assert sent == [str(new / "clips" / "video" / "GATE_1.mp4")]
