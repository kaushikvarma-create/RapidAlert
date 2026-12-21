"""
The dashboard file server (class FastStaticFiles) serves only files inside the frontend folder.

What it pins: a request that tries to leave the folder is not answered with a file
('/../x', '/%2e%2e/x', '/..%2fx', a path given in full, a link inside the folder that points
outside it), while the normal files of the dashboard are served. Before commit e83d100 a
request for '/../.env' returned that file: any file the service user can read.

Which later steps rely on it: step 14 (the class answers GET and HEAD only and gets a cache
limit) and the step that moves the static mount out of backend/main.py last of all the routes.
After each of them this file must pass unchanged.

How it runs: backend.main is NOT imported (that builds the services and opens the camera
streams). The class is cut out of the source text with `ast`, together with the few import
lines it needs (none of them from backend), and executed on its own. Requests are handed to it
directly as ASGI calls on a temporary directory; no server is started and no socket is opened.

There is no golden file here: the expectations are the lines of this file. They may change
only in a commit that carries the owner's sign-off. To see what the class does today:
    python3 -m pytest tests/test_static_containment.py -q -p no:cacheprovider
"""
from __future__ import annotations

import ast
import asyncio
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[1]
CLASS_NAME = "FastStaticFiles"
SECRET = b"PASSWORD=this-must-never-leave"


# ── the class, taken from the source text ─────────────────────────

def _source_file() -> Path:
    """The file that defines the class: backend/main.py today, wherever a later step puts it."""
    files = [ROOT / "backend" / "main.py"] + sorted(
        p for p in (ROOT / "backend").rglob("*.py") if "__pycache__" not in p.parts and p.name != "main.py")
    for path in files:
        if path.is_file() and f"class {CLASS_NAME}" in path.read_text(encoding="utf-8"):
            return path
    raise AssertionError(f"class {CLASS_NAME} was not found under backend/")


def _load_class() -> type:
    path = _source_file()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == CLASS_NAME)
    used = {n.id for n in ast.walk(cls) if isinstance(n, ast.Name)}
    body: List[ast.stmt] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            if stmt.module == "__future__":
                body.insert(0, stmt)
                continue
            if stmt.level or (stmt.module or "").split(".")[0] == "backend":
                continue                                    # nothing of the product is loaded
            names = [a for a in stmt.names if (a.asname or a.name) in used]
            if names:
                body.append(ast.ImportFrom(module=stmt.module, names=names, level=0))
        elif isinstance(stmt, ast.Import):
            names = [a for a in stmt.names
                     if (a.asname or a.name.split(".")[0]) in used and a.name.split(".")[0] != "backend"]
            if names:
                body.append(ast.Import(names=names))
    body.append(cls)
    module = ast.fix_missing_locations(ast.Module(body=body, type_ignores=[]))
    namespace: Dict[str, Any] = {"__name__": "static_files_under_test"}
    exec(compile(module, str(path), "exec"), namespace)     # the class and its imports only
    return namespace[CLASS_NAME]


@pytest.fixture(scope="module")
def static_class() -> type:
    return _load_class()


# ── a temporary site ──────────────────────────────────────────────

@pytest.fixture
def site(tmp_path) -> Path:
    """
    tmp/frontend/            what may be served
        index.html  app.js  sub/a.css  x
        inside.js      -> app.js                (a link that stays inside)
        leak.env       -> ../secret.env         (a link to a file outside)
        outside/       -> ..                    (a link to a folder outside)
    tmp/secret.env  tmp/x    what must never be served
    """
    front = tmp_path / "frontend"
    (front / "sub").mkdir(parents=True)
    (front / "index.html").write_text("<html>dashboard</html>")
    (front / "app.js").write_text("console.log('app')")
    (front / "sub" / "a.css").write_text("body{}")
    (front / "x").write_text("x inside the folder")
    (tmp_path / "secret.env").write_bytes(SECRET)
    (tmp_path / "x").write_bytes(SECRET)
    os.symlink("app.js", front / "inside.js")
    os.symlink(tmp_path / "secret.env", front / "leak.env")
    os.symlink(tmp_path, front / "outside", target_is_directory=True)
    return tmp_path


def _get(app: Any, path: str, method: str = "GET") -> Tuple[Optional[int], bytes, Dict[str, str]]:
    """One ASGI request. A refusal raised as an HTTP error counts with its status code."""
    out: Dict[str, Any] = {"status": None, "body": b"", "headers": {}}

    async def send(message: Dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            out["status"] = message["status"]
            out["headers"] = {k.decode().lower(): v.decode() for k, v in message.get("headers", [])}
        elif message["type"] == "http.response.body":
            out["body"] += message.get("body", b"")

    async def receive() -> Dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def call() -> None:
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                 "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
                 "query_string": b"", "headers": [], "server": ("testserver", 80), "client": ("testclient", 1)}
        try:
            await app(scope, receive, send)
        except Exception as exc:                            # the file server refuses by raising
            status = getattr(exc, "status_code", None)
            if status is None:
                raise
            out["status"], out["body"] = status, b""

    asyncio.run(call())
    return out["status"], out["body"], out["headers"]


def _direct(static_class: type, site: Path) -> Any:
    return static_class(directory=str(site / "frontend"), html=True)


def _mounted(static_class: type, site: Path) -> Any:
    """Mounted at "/" behind a route table, as `app.mount("/", FastStaticFiles(...))` does."""
    from starlette.applications import Starlette
    from starlette.routing import Mount
    return Starlette(routes=[Mount("/", app=_direct(static_class, site), name="frontend")])


WAYS = {"direct": _direct, "mounted": _mounted}


@pytest.fixture(params=sorted(WAYS))
def app(request, static_class, site) -> Any:
    return WAYS[request.param](static_class, site)


# ── the class itself ──────────────────────────────────────────────

def test_the_class_is_read_from_source_without_importing_the_application(static_class):
    import sys
    assert static_class.__name__ == CLASS_NAME
    assert static_class.__module__ == "static_files_under_test"
    assert "backend.main" not in sys.modules, "the application must not be imported by this test"


def test_the_root_mount_uses_this_class():
    """What is tested here is what serves the dashboard: the mount at "/" names this class."""
    tree = ast.parse((ROOT / "backend" / "main.py").read_text(encoding="utf-8"))
    mounts = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and n.func.attr == "mount" and n.args and isinstance(n.args[0], ast.Constant) and n.args[0].value == "/"]
    assert len(mounts) == 1
    mounted = mounts[0].args[1]
    assert isinstance(mounted, ast.Call) and isinstance(mounted.func, ast.Name) and mounted.func.id == CLASS_NAME
    assert any(kw.arg == "html" and isinstance(kw.value, ast.Constant) and kw.value.value is True
               for kw in mounted.keywords)


# ── normal files are served ───────────────────────────────────────

NORMAL = {
    "/": b"<html>dashboard</html>",
    "/index.html": b"<html>dashboard</html>",
    "/app.js": b"console.log('app')",
    "/sub/a.css": b"body{}",
    "/sub/../app.js": b"console.log('app')",          # leaves a sub-folder but stays inside
    "/x": b"x inside the folder",
    "/inside.js": b"console.log('app')",              # a link that stays inside the folder
}


@pytest.mark.parametrize("path", sorted(NORMAL))
def test_normal_file_is_served(app, path):
    status, body, _headers = _get(app, path)
    assert (status, body) == (200, NORMAL[path])


def test_content_types_of_the_dashboard_files(app):
    assert _get(app, "/index.html")[2]["content-type"].startswith("text/html")
    assert "javascript" in _get(app, "/app.js")[2]["content-type"]
    assert _get(app, "/sub/a.css")[2]["content-type"].startswith("text/css")


def test_a_changed_file_is_served_new_not_from_memory(app, site):
    target = site / "frontend" / "app.js"
    assert _get(app, "/app.js")[1] == b"console.log('app')"
    target.write_text("console.log('new')")
    stamp = target.stat().st_mtime + 10                     # a later change time, whatever the clock's grain
    os.utime(target, (stamp, stamp))
    assert _get(app, "/app.js")[1] == b"console.log('new')"


def test_missing_file_is_404(app):
    assert _get(app, "/missing.js")[0] == 404


# ── nothing outside the folder is served ──────────────────────────

# As written in a request line. A web server hands the path on with %xx already decoded
# (uvicorn does), so each one is tried as written and decoded.
ESCAPES = [
    "/../x",
    "/%2e%2e/x",
    "/..%2fx",
    "/%2e%2e%2fx",
    "/../secret.env",
    "/sub/../../secret.env",
    "/..//secret.env",
    "//../secret.env",
    "/sub/%2e%2e/%2e%2e/secret.env",
    "/..%5cx",
    "/....//x",
]


def _forms(path: str) -> List[str]:
    return sorted({path, unquote(path)})


@pytest.mark.parametrize("path", ESCAPES)
def test_path_that_leaves_the_folder_is_not_served(app, path):
    for form in _forms(path):
        status, body, _headers = _get(app, form)
        assert SECRET not in body, f"{form!r} returned a file from outside the folder"
        assert status == 404, f"{form!r} was answered with {status}"


def test_a_path_given_in_full_is_not_served(app, site):
    for form in (str(site / "secret.env"), "/" + str(site / "secret.env")):
        status, body, _headers = _get(app, form)
        assert SECRET not in body and status == 404


@pytest.mark.parametrize("path", ["/leak.env", "/outside/secret.env", "/outside/x", "/outside/frontend/../secret.env"])
def test_a_link_that_points_outside_is_not_served(app, path):
    status, body, _headers = _get(app, path)
    assert SECRET not in body, f"{path!r} followed a link out of the folder"
    assert status == 404


def test_a_refused_path_is_not_kept_in_memory(static_class, site):
    """A refusal leaves nothing in the in-memory store that a later request could be answered from."""
    app = _direct(static_class, site)
    for path in ("/../x", "/leak.env", "/outside/secret.env"):
        _get(app, path)
    _get(app, "/app.js")
    assert all(SECRET not in entry[1] for entry in app._cache.values())
    assert set(app._cache) == {"app.js"}
