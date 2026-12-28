"""
Every HTTP route is either open or admin, and the running application agrees (step 14).

What it pins:
  * TARGET below names every route of tests/golden/routes.json as OPEN or ADMIN; it must list exactly
    the golden's HTTP routes and agree with the golden's admin column. Closed in step 14: POST
    /api/reports/generate (makes a PDF and mails it), POST /api/watchdog/sweep-processes (ends
    processes), POST /api/vlm/probe (sets the model servers' health flags), GET /api/network/wifi/scan
    (switches the Wi-Fi radio on and starts a scan). (GET /api/scanner/subnet of the design no longer
    exists: the scanner's routes were admin already.)
  * Against the selftest application (fixture selftest_app): every ADMIN route answers 401 without a
    token; every OPEN route that the selftest profile can serve answers without asking for one.
  * The rest of step 14 that the running application shows: the open GET /api/vlm/health answers from
    the health flags (no ping), no CORS permission for another origin, the API pages on in the selftest
    profile and off in production, the dashboard's file server answers GET and HEAD only,
    change-password ends the other sessions of the user and keeps the one that made the change, and
    the open answers of /api/reports/stats and /api/watchdog/status carry no mail address.

Before login the dashboard (frontend/app.js) loads /, /app.js, /style.css, /hls.min.js, opens /ws and
calls GET /api/status and GET /api/cameras/{name}/stream (and /frame); all of them stay OPEN here.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
OPEN, ADMIN = "open", "admin"

TARGET = {
    ("GET", "/favicon.ico"): OPEN,
    ("GET", "/api/auth/status"): OPEN,
    ("POST", "/api/auth/login"): OPEN,
    ("POST", "/api/auth/setup"): OPEN,
    ("POST", "/api/auth/logout"): OPEN,
    ("POST", "/api/auth/change-password"): ADMIN,
    ("GET", "/api/cameras"): OPEN,
    ("GET", "/api/drifts"): OPEN,
    ("POST", "/api/cameras"): ADMIN,
    ("POST", "/api/cameras/validate-context"): ADMIN,
    ("POST", "/api/cameras/batch"): ADMIN,
    ("DELETE", "/api/cameras/{name}"): ADMIN,
    ("GET", "/api/config"): OPEN,
    ("POST", "/api/config"): ADMIN,
    ("PATCH", "/api/config"): ADMIN,
    ("POST", "/api/config/system"): ADMIN,
    ("PATCH", "/api/config/system"): ADMIN,
    ("GET", "/api/cameras/{name}/frame"): OPEN,
    ("GET", "/api/cameras/active-streams"): OPEN,
    ("GET", "/api/cameras/{name}/stream"): OPEN,
    ("GET", "/api/cameras/{name}/stream-urls"): OPEN,
    ("GET", "/api/status"): OPEN,
    ("GET", "/api/cameras/{name}/history"): OPEN,
    ("GET", "/api/history"): OPEN,
    ("GET", "/api/storage/stats"): OPEN,
    ("GET", "/api/archive/stats"): OPEN,
    ("GET", "/api/incidents/{incident_id}/frames"): OPEN,
    ("GET", "/api/incidents/{incident_id}/frame/{frame_idx}"): OPEN,
    ("GET", "/api/cameras/{name}/stats"): OPEN,
    ("GET", "/api/prompts"): OPEN,
    ("POST", "/api/prompts"): ADMIN,
    ("GET", "/api/alerts"): OPEN,
    ("GET", "/api/clips"): OPEN,
    ("POST", "/api/clips/{name}/export"): ADMIN,
    ("POST", "/api/cameras/{name}/clip"): ADMIN,
    ("GET", "/api/alerts/{alert_id}"): OPEN,
    ("DELETE", "/api/alerts"): ADMIN,
    ("POST", "/api/alerts/test"): ADMIN,
    ("GET", "/api/errors"): OPEN,
    ("GET", "/api/errors/summary"): OPEN,
    ("DELETE", "/api/errors"): ADMIN,
    ("GET", "/api/metrics"): OPEN,
    ("GET", "/api/blackbox/app-state"): OPEN,
    ("GET", "/api/errors/journal"): ADMIN,
    ("GET", "/api/health/vlm"): OPEN,
    ("GET", "/api/scanner/networks"): ADMIN,
    ("POST", "/api/scanner/scans"): ADMIN,
    ("GET", "/api/scanner/scans/{job_id}"): ADMIN,
    ("POST", "/api/scanner/scans/{job_id}/cancel"): ADMIN,
    ("GET", "/api/scanner/scans/{job_id}/preview"): ADMIN,
    ("POST", "/api/scanner/scans/{job_id}/add"): ADMIN,
    ("GET", "/api/locations"): ADMIN,
    ("GET", "/api/locations/template"): ADMIN,
    ("POST", "/api/locations/import"): ADMIN,
    ("POST", "/api/locations/cameras"): ADMIN,
    ("DELETE", "/api/locations"): ADMIN,
    ("GET", "/api/mail/recipients"): ADMIN,
    ("PUT", "/api/mail/recipients"): ADMIN,
    ("GET", "/api/network/status"): OPEN,
    ("POST", "/api/network/hotspot/start"): ADMIN,
    ("POST", "/api/network/hotspot/stop"): ADMIN,
    ("POST", "/api/network/hotspot/config"): ADMIN,
    ("GET", "/api/network/wifi/scan"): ADMIN,
    ("POST", "/api/network/wifi/connect"): ADMIN,
    ("POST", "/api/network/wifi/disconnect"): ADMIN,
    ("POST", "/api/network/wifi/forget"): ADMIN,
    ("GET", "/api/vlm/stats"): OPEN,
    ("GET", "/api/vlm/containers"): OPEN,
    ("POST", "/api/vlm/containers/restart/{container_name}"): ADMIN,
    ("POST", "/api/vlm/probe"): ADMIN,
    ("GET", "/api/vlm/health"): OPEN,
    ("GET", "/api/reports"): OPEN,
    ("GET", "/api/reports/{report_id}/pdf"): OPEN,
    ("POST", "/api/reports/generate"): ADMIN,
    ("GET", "/api/reports/stats"): OPEN,
    ("GET", "/api/watchdog/status"): OPEN,
    ("POST", "/api/watchdog/test-alert"): ADMIN,
    ("POST", "/api/watchdog/send-daily-digest"): ADMIN,
    ("POST", "/api/watchdog/sweep-processes"): ADMIN,
    ("POST", "/api/watchdog/audit-containers"): ADMIN,
    ("GET", "/api/version"): OPEN,
    ("GET", "/api/health/ready"): OPEN,
    ("GET", "/"): OPEN,
}

# Open routes not called here, with the reason; their open state is pinned by TARGET, the golden and the
# selftest's comparison of the running route table with the golden.
NOT_CALLED = {
    ("GET", "/api/cameras/{name}/stream"): "an endless MJPEG stream",
    ("GET", "/api/vlm/containers"): "runs `docker ps`, a program the selftest's tripwire refuses",
    ("GET", "/api/network/status"): "no network service in the selftest profile",
    ("GET", "/api/reports"): "no report service in the selftest profile",
    ("GET", "/api/reports/{report_id}/pdf"): "no report service in the selftest profile",
    ("GET", "/api/reports/stats"): "no report service in the selftest profile",
    ("GET", "/api/watchdog/status"): "no watchdog in the selftest profile",
}
PARAMS = {"{name}": "SELFTEST_CAM", "{incident_id}": "none", "{frame_idx}": "0", "{alert_id}": "none",
          "{report_id}": "1", "{job_id}": "none", "{container_name}": "none"}
# Before login the dashboard loads these (frontend/app.js: init, connectWS, _fetchStatusSnapshot, the camera grid).
DASHBOARD_BEFORE_LOGIN = [("GET", "/"), ("GET", "/api/status"), ("GET", "/api/cameras/{name}/stream"),
                          ("GET", "/api/cameras/{name}/frame")]


def _golden_http():
    routes = json.loads((ROOT / "tests" / "golden" / "routes.json").read_text(encoding="utf-8"))["routes"]
    return {(r["method"], r["path"]): r["admin"] for r in routes if r["kind"] == "http"}


def _url(path: str) -> str:
    for name, value in PARAMS.items():
        path = path.replace(name, value)
    return path


def test_target_lists_every_route_of_the_golden():
    assert set(TARGET) == set(_golden_http())


def test_target_agrees_with_the_admin_column():
    golden = _golden_http()
    assert {k: (ADMIN if golden[k] else OPEN) for k in golden} == TARGET


def test_routes_closed_in_step_14_are_admin():
    for key in [("POST", "/api/reports/generate"), ("POST", "/api/watchdog/sweep-processes"),
                ("POST", "/api/vlm/probe"), ("GET", "/api/network/wifi/scan")]:
        assert TARGET[key] == ADMIN


def test_the_dashboard_needs_no_login_to_load():
    for key in DASHBOARD_BEFORE_LOGIN:
        assert TARGET[key] == OPEN
    app_js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    assert "fetch('/api/status')" in app_js and "`/api/cameras/${encodeURIComponent(name)}/stream" in app_js


@pytest.mark.live_app
@pytest.mark.parametrize("key", sorted(k for k, v in TARGET.items() if v == ADMIN))
def test_admin_route_refuses_without_token(selftest_app, key):
    method, path = key
    with selftest_app.client() as client:
        kwargs = {} if method == "GET" else {"json": {}}
        res = client.request(method, _url(path), **kwargs)
    assert res.status_code == 401, f"{method} {path} answered {res.status_code} without a token"


@pytest.mark.live_app
@pytest.mark.parametrize("key", sorted(k for k, v in TARGET.items() if v == OPEN and k not in NOT_CALLED))
def test_open_route_answers_without_token(selftest_app, key):
    method, path = key
    with selftest_app.client() as client:
        kwargs = {} if method == "GET" else {"json": {}}
        res = client.request(method, _url(path), **kwargs)
    assert res.status_code != 401, f"{method} {path} asked for a login"


@pytest.mark.live_app
def test_open_vlm_health_answers_from_the_flags(selftest_app):
    with selftest_app.client() as client:
        health = client.get("/api/health/vlm").json()
        probe = client.get("/api/vlm/health").json()
    assert health and all(isinstance(v, bool) for v in health.values())
    assert probe["probe"] and all(p["ping_ms"] is None for p in probe["probe"])
    assert probe["health"] == health


@pytest.mark.live_app
def test_no_cors_permission_for_another_origin(selftest_app):
    other = {"Origin": "http://elsewhere.example"}
    with selftest_app.client() as client:
        simple = client.get("/api/status", headers=other)
        preflight = client.options("/api/config", headers={**other, "Access-Control-Request-Method": "POST"})
    assert simple.status_code == 200
    for res in (simple, preflight):
        assert "access-control-allow-origin" not in res.headers
        assert "access-control-allow-credentials" not in res.headers


@pytest.mark.live_app
def test_api_pages_on_in_the_selftest_profile(selftest_app):
    with selftest_app.client() as client:
        assert client.get("/openapi.json").status_code == 200


def test_api_pages_off_in_production():
    """FastAPI(...) gets docs_url, redoc_url and openapi_url None unless the profile is not production."""
    tree = ast.parse((ROOT / "backend" / "main.py").read_text(encoding="utf-8"))
    pages = next(n for n in tree.body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "_api_pages")
    assert isinstance(pages.value, ast.IfExp)
    assert ast.unparse(pages.value.test) == "services.profile == PRODUCTION"
    assert ast.literal_eval(pages.value.body) == {"docs_url": None, "redoc_url": None, "openapi_url": None}
    assert ast.literal_eval(pages.value.orelse) == {}
    app = next(n for n in tree.body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "app")
    assert any(k.arg is None and ast.unparse(k.value) == "_api_pages" for k in app.value.keywords)


@pytest.mark.live_app
def test_file_server_answers_get_and_head_only(selftest_app):
    with selftest_app.client() as client:
        assert client.get("/app.js").status_code == 200
        assert client.head("/app.js").status_code == 200
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            assert client.request(method, "/app.js").status_code == 405, method
            assert client.request(method, "/index.html").status_code == 405, method


@pytest.mark.live_app
def test_change_password_ends_the_other_sessions(selftest_app):
    first, temporary = selftest_app.password, selftest_app.password + "-changed"
    with selftest_app.client() as client:
        def login(password):
            res = client.post("/api/auth/login", json={"username": "admin", "password": password})
            assert res.status_code == 200, res.text
            return {"Authorization": f"Bearer {res.json()['token']}"}

        def signed_in(headers):
            return client.get("/api/auth/status", headers=headers).json()["authenticated"]

        changer, other = login(first), login(first)
        res = client.post("/api/auth/change-password", headers=changer,
                          json={"old_password": first, "new_password": temporary})
        try:
            assert res.status_code == 200, res.text
            assert signed_in(changer) is True
            assert signed_in(other) is False
        finally:
            if res.status_code == 200:            # the other tests sign in with the first password
                back = client.post("/api/auth/change-password", headers=changer,
                                   json={"old_password": temporary, "new_password": first})
                assert back.status_code == 200, back.text
        client.post("/api/auth/logout", headers=changer)


def _function(name: str) -> ast.AST:
    tree = ast.parse((ROOT / "backend" / "main.py").read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)


def test_open_report_and_watchdog_answers_carry_no_mail_address():
    """The addresses go out only after _is_admin(); the selftest profile has neither service, so this is
    read from source."""
    stats = ast.unparse(_function("api_get_reporting_stats"))
    assert "if not _is_admin(credentials, request):\n        answer.pop('recipients')\n        answer.pop('sender_email')" in stats
    status = _function("api_get_watchdog_status")
    first_dict = next(n for n in ast.walk(status) if isinstance(n, ast.Dict))
    assert "recipients" not in [k.value for k in first_dict.keys if isinstance(k, ast.Constant)]
    assert "if _is_admin(credentials, request):\n        answer['recipients'] = " in ast.unparse(status)


def test_change_password_route_keeps_the_callers_session():
    source = ast.unparse(_function("api_auth_change_password"))
    assert "keep_token=_request_token(credentials, request)" in source


def test_auth_service_change_password_revokes_other_sessions(tmp_path, monkeypatch):
    from backend.services.auth_service import AuthService
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "first-pass-for-tests")
    service = AuthService(tmp_path / "auth.db")
    _ok, keep, _ = service.authenticate("admin", "first-pass-for-tests")
    _ok, other, _ = service.authenticate("admin", "first-pass-for-tests")
    assert service.change_password("admin", "wrong", "x" * 12) == (False, "Current password incorrect")
    assert service.validate_session(other) == "admin"             # a refused change ends nothing
    assert service.change_password("admin", "first-pass-for-tests", "second-pass-for-tests", keep_token=keep) == (True, None)
    assert service.validate_session(keep) == "admin"
    assert service.validate_session(other) is None
    _ok, third, _ = service.authenticate("admin", "second-pass-for-tests")
    assert service.change_password("admin", "second-pass-for-tests", "third-pass-for-tests") == (True, None)
    assert service.validate_session(keep) is None and service.validate_session(third) is None
