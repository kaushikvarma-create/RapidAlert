"""
The external contracts of the backend, pinned as golden files that are read from SOURCE.

What it pins (tests/golden/):
  routes.json           every route: method, path, `def` or `async def`, admin guard yes or no, the order
                        a reader meets it and the order the framework registers it; the WebSocket route
                        and the two mounts in the same order; middleware and exception handlers
  lifecycle.json        the calls of the lifespan before its `yield` (start) and after it (stop), in order,
                        and the list a background task is kept in for the stop list to cancel
  ws_shapes.json        key names of the WebSocket `init` message and of every broadcast message type
  state_file_keys.json  key names the writers put into the four small state files, and which methods write
  calibration.json      the calibrated constants of the code and the calibrated keys of config/system.json

Each test runs the extractor of tools/contract/ on the source as it is now and compares the result
with the golden file. A route that is added, removed, re-ordered, changed between `def` and
`async def`, or that loses its admin guard makes the comparison fail; so does a start or stop call
that moves, a message key that appears or disappears, a state-file key, a calibrated number.
The second half proves that: it copies backend/ into a temporary directory, changes one thing in
the copy and checks that the extractor reports exactly that change.

Which later steps rely on it: step 9 (calibration lock), step 10 (route table and lifecycle order
of the moved composition root), step 13 (the route golden gains exactly two rows), step 14 (only the
admin column changes), and every step that moves routes, broadcasts or state-file writers.

Nothing here imports `backend` and nothing is started: the extractors read text with `ast`.

To write the goldens again ON PURPOSE (from the top of the checkout):
    python3 -m tools.contract.write_goldens --write
    python3 -m tools.contract.write_goldens            # check only; prints what differs
A golden file may change only in a commit that carries the owner's sign-off.
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.contract import common                                            # noqa: E402
from tools.contract.calibration_from_source import MODULE_CONSTANTS, SYSTEM_JSON_KEYS   # noqa: E402
from tools.contract.routes_from_ast import HTTP_METHODS                      # noqa: E402
from tools.contract.state_files_from_ast import RULES as STATE_RULES         # noqa: E402
from tools.contract.write_goldens import EXTRACTORS, differences             # noqa: E402

GOLDEN_NAMES = ("routes", "lifecycle", "ws_shapes", "state_file_keys", "calibration")
ENTRY = "backend/main.py"


def golden(name: str) -> Any:
    return common.read_golden(ROOT, name)


def extract(name: str, root: Path = ROOT) -> Any:
    # Through JSON, so that the comparison is between what a golden file can hold.
    return json.loads(json.dumps(EXTRACTORS[name](root)))


# ══════════════════════════════════════════════════════════════════
#  1. The source as it is now equals the golden files
# ══════════════════════════════════════════════════════════════════

def test_every_golden_of_this_step_has_an_extractor():
    assert set(GOLDEN_NAMES) == set(EXTRACTORS)


@pytest.mark.parametrize("name", GOLDEN_NAMES)
def test_source_equals_golden(name):
    found, pinned = extract(name), golden(name)
    lines = differences(pinned, found)
    assert found == pinned, (
        f"tests/golden/{name}.json no longer matches the source (golden -> source):\n  "
        + "\n  ".join(lines[:25])
        + "\nIf the change is intended and signed off: python3 -m tools.contract.write_goldens --write " + name
    )


@pytest.mark.parametrize("name", GOLDEN_NAMES)
def test_golden_file_is_in_the_written_form(name):
    """The file on disk is exactly what the writer produces: a hand edit that only looks right is caught."""
    text = common.golden_path(ROOT, name).read_text(encoding="utf-8")
    assert text == common.to_json(json.loads(text))


# ══════════════════════════════════════════════════════════════════
#  2. What the goldens say, in words (these would also fail on a bad regeneration)
# ══════════════════════════════════════════════════════════════════

def _routes() -> List[Dict[str, Any]]:
    return golden("routes")["routes"]


def _by_registration() -> List[Dict[str, Any]]:
    return sorted(_routes(), key=lambda r: r["registration_order"])


def _pattern(path: str) -> "re.Pattern[str]":
    parts = re.split(r"(\{[^}]+\})", path)
    return re.compile("^" + "".join((".*" if p.endswith(":path}") else "[^/]+") if p.startswith("{") else re.escape(p)
                                    for p in parts) + "$")


def test_orders_are_complete_and_without_gaps():
    routes = _routes()
    assert [r["source_order"] for r in routes] == list(range(len(routes)))
    assert sorted(r["registration_order"] for r in routes) == list(range(len(routes)))


def test_every_http_route_has_method_path_kind_and_admin_column():
    for route in _routes():
        if route["kind"] == "http":
            assert route["method"] in {m.upper() for m in HTTP_METHODS}
        if route["kind"] in ("http", "websocket"):
            assert route["path"].startswith("/")
            assert route["def"] in ("def", "async def")
            assert isinstance(route["admin"], bool)
    assert {(r["method"], r["path"]) for r in _routes() if r["kind"] == "http"}, "no http route at all"
    http = [(r["method"], r["path"]) for r in _routes() if r["kind"] == "http"]
    assert len(http) == len(set(http)), "the same method and path is registered twice"


def test_one_websocket_route():
    sockets = [r for r in _routes() if r["kind"] == "websocket"]
    assert [(r["path"], r["def"]) for r in sockets] == [("/ws", "async def")]


def test_mounts_come_last_and_clips_before_root():
    ordered = _by_registration()
    mounts = [r for r in ordered if r["kind"] == "mount"]
    assert [(m["path"], m["app"], m["name"]) for m in mounts] == [("/clips", "StaticFiles", "clips"),
                                                                  ("/", "FastStaticFiles", "frontend")]
    # The mount at "/" answers every path: anything registered after it would never be reached.
    assert ordered[-2:] == mounts
    assert mounts[1]["options"] == {"html": "True"}


def test_no_fixed_path_is_hidden_behind_an_earlier_path_with_a_parameter():
    """
    The framework takes the first route that matches. `/api/cameras/active-streams` has to be
    registered before any GET route whose pattern would also match it.
    """
    ordered = [r for r in _by_registration() if r["kind"] == "http"]
    for position, route in enumerate(ordered):
        if "{" in route["path"]:
            continue
        hidden_by = [e["path"] for e in ordered[:position]
                     if e["method"] == route["method"] and "{" in e["path"] and _pattern(e["path"]).match(route["path"])]
        assert not hidden_by, f"{route['method']} {route['path']} is never reached: {hidden_by} comes first"


def test_active_streams_is_registered_before_the_per_camera_stream_routes():
    order = {(r.get("method"), r["path"]): r["registration_order"] for r in _routes()}
    fixed = order[("GET", "/api/cameras/active-streams")]
    for path in ("/api/cameras/{name}/stream", "/api/cameras/{name}/stream-urls",
                 "/api/cameras/{name}/history", "/api/cameras/{name}/stats"):
        assert fixed < order[("GET", path)]


def test_the_settings_handler_carries_four_decorators_registered_bottom_up():
    four = [r for r in _routes() if r.get("handler") == "api_update_system_config"]
    assert [(r["method"], r["path"]) for r in four] == [
        ("POST", "/api/config"), ("PATCH", "/api/config"), ("POST", "/api/config/system"), ("PATCH", "/api/config/system")]
    assert all(r["admin"] and r["def"] == "async def" for r in four)
    registration = [r["registration_order"] for r in four]
    assert registration == sorted(registration, reverse=True), "decorators apply bottom-up"


def test_every_scanner_route_is_guarded():
    scanner = [r for r in _routes() if r["path"].startswith("/api/scanner/")]
    assert scanner and all(r["admin"] for r in scanner)


def _calls(entries: List[Dict[str, Any]]) -> List[str]:
    return [e["call"] for e in entries if "call" in e]


def test_stop_begins_with_the_clean_shutdown_mark():
    stop = golden("lifecycle")["stop"]
    assert stop[0] == {"set": "_is_shutting_down", "to": "True"}
    assert _calls(stop)[0] == "watchdog_emailer.mark_clean_shutdown"


def test_start_begins_with_crash_logging_and_the_flight_recorder():
    start = _calls(golden("lifecycle")["start"])
    assert [c for c in start if c != "time.monotonic"][:3] == [
        "_install_crash_logging", "blackbox.start", "watchdog_emailer.check_and_alert_prior_crash"]


def test_stop_is_not_the_reverse_of_start():
    """Why both lists are written out: nobody may derive one from the other."""
    life = golden("lifecycle")
    owners = lambda names: [n.split(".")[0] for n in names if "." in n]       # noqa: E731
    started = [o for o in owners(_calls(life["start"])) if o in owners(_calls(life["stop"]))]
    stopped = [o for o in owners(_calls(life["stop"])) if o in started]
    assert list(dict.fromkeys(stopped)) != list(dict.fromkeys(reversed(started)))


def test_init_message_is_sent_once_and_has_its_parts():
    direct = golden("ws_shapes")["direct"]
    assert len(direct["init"]) == 1
    assert "type" in direct["init"][0]["keys"]
    assert set(direct["init"][0]["nested"]) == {"metrics", "prompts"}


def _only_key_names(shape: Any) -> bool:
    return (isinstance(shape, dict) and set(shape) <= {"keys", "spreads", "nested"}
            and all(isinstance(k, str) for k in shape["keys"])
            and all(_only_key_names(v) for v in shape.get("nested", {}).values()))


def test_ws_shapes_hold_key_names_only():
    shapes = golden("ws_shapes")
    for way in ("direct", "broadcast"):
        for kind, variants in shapes[way].items():
            assert variants and all(_only_key_names(v) and "type" in v["keys"] for v in variants), kind


def test_calibration_lists_exactly_the_named_settings_and_only_numbers():
    settings = golden("calibration")["system_json"]
    assert list(settings) == list(SYSTEM_JSON_KEYS)
    for value in settings.values():
        for number in value if isinstance(value, list) else [value]:
            assert isinstance(number, (int, float)) and not isinstance(number, bool)


def test_state_file_golden_names_the_four_files():
    assert set(golden("state_file_keys")) == {"system_state.json", "diagnostics_state.json",
                                              "service_requests_pending.json", "watchdog_incidents.json"}


# ── no site value in a golden file (the repository is public) ─────

def _site_strings() -> Iterator[Tuple[str, str]]:
    """(where it is from, the value). Values are never printed: a failure names the source only."""
    def load(name: str) -> Any:
        try:
            return json.loads((ROOT / "config" / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    cameras = load("cameras.json")
    for camera in cameras if isinstance(cameras, list) else []:
        if isinstance(camera, dict):
            yield "a camera name of config/cameras.json", f'"{camera.get("name", "")}"'
            for host in re.findall(r"@([^/:@]+)", str(camera.get("url", ""))) + \
                    re.findall(r"//([^/:@]+)[:/]", str(camera.get("url", ""))):
                yield "a camera address of config/cameras.json", host
    system = load("system.json")
    if isinstance(system, dict):
        for key, value in (system.get("network") or {}).items():
            if isinstance(value, str):
                yield f"network.{key} of config/system.json", value
        for key, value in system.items():
            if key.endswith("_recipients") and isinstance(value, list):
                for item in value:
                    yield f"{key} of config/system.json", str(item)
            if "uuid" in key and isinstance(value, str):
                yield f"{key} of config/system.json", value
    env = ROOT / ".env"
    if env.is_file():
        for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                yield "a value of .env", line.split("=", 1)[1].strip().strip("'\"")


def _string_values(data: Any) -> Iterator[str]:
    """The text VALUES of a JSON document, without its key names (a key "admin" is structure, not a login)."""
    if isinstance(data, str):
        yield data
    elif isinstance(data, (dict, list)):
        for item in data.values() if isinstance(data, dict) else data:
            yield from _string_values(item)


def _site_sources_found_in(values: List[str]) -> List[str]:
    """Where the site values that occur in `values` are from. Returns labels only, so no value reaches a report."""
    leaves = "\n".join(json.dumps(value) for value in values)
    return sorted({source for source, value in _site_strings() if len(value.strip('"')) >= 5 and value in leaves})


@pytest.mark.parametrize("name", GOLDEN_NAMES)
def test_golden_holds_no_site_value(name):
    text = common.golden_path(ROOT, name).read_text(encoding="utf-8")
    assert "@" not in text, "a mail address or a login in a golden file"
    assert "://" not in text, "an address in a golden file"
    assert not re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", text), "a network address in a golden file"
    found = _site_sources_found_in(list(_string_values(json.loads(text))))
    assert not found, f"tests/golden/{name}.json contains: {found}"


def test_site_value_check_reads_values_not_key_names_and_reports_no_value(monkeypatch):
    """A login equal to a key name does not fail the check; a value that IS in a golden is named by its source only."""
    planted = [("a value of .env", "admin"), ("a value of .env", "zz-planted-secret")]
    monkeypatch.setattr(sys.modules[__name__], "_site_strings", lambda: iter(planted))
    assert any("admin" in route for route in _routes()), "this proof needs the key name `admin` in routes.json"
    assert _site_sources_found_in(list(_string_values(golden("routes")))) == []
    found = _site_sources_found_in(["/x", "prefix zz-planted-secret suffix"])
    assert found == ["a value of .env"] and "zz-planted-secret" not in repr(found)


# ══════════════════════════════════════════════════════════════════
#  3. Proof that the goldens bite: change one thing in a COPY of the source
# ══════════════════════════════════════════════════════════════════

def _synthetic_system_json() -> Dict[str, Any]:
    """Only the calibrated keys, with the golden's numbers: no site file is copied anywhere."""
    data: Dict[str, Any] = {}
    for name, value in golden("calibration")["system_json"].items():
        if "[]." in name:
            list_key, key = name.split("[].")
            rows = data.setdefault(list_key, [{} for _ in value])
            for row, number in zip(rows, value):
                row[key] = number
        else:
            data[name] = value
    return data


@pytest.fixture
def copy(tmp_path) -> Path:
    """backend/*.py and a synthetic config/system.json under tmp_path."""
    def skip(directory: str, names: List[str]) -> List[str]:
        return [n for n in names if n == "__pycache__"
                or (not n.endswith(".py") and not (Path(directory) / n).is_dir())]

    shutil.copytree(ROOT / "backend", tmp_path / "backend", ignore=skip)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "system.json").write_text(json.dumps(_synthetic_system_json()), encoding="utf-8")
    return tmp_path


def _files(root: Path) -> List[Path]:
    """The entry file first, then the rest: a change is made in the first file that has a place for it."""
    entry = root / ENTRY
    return [entry] + [p for p in common.backend_files(root) if p != entry]


def _change(root: Path, mutate: Callable[[ast.Module], bool], only: Optional[Path] = None) -> Path:
    """Applies `mutate` to the first file where it reports a change and writes that file back."""
    for path in [only] if only else _files(root):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if mutate(tree):
            path.write_text(ast.unparse(ast.fix_missing_locations(tree)) + "\n", encoding="utf-8")
            return path
    raise AssertionError("the place this proof changes was not found: the source has a new form, "
                         "bring the proof in tests/test_contract_goldens.py up to date")


def _route_decorators(func: ast.AST) -> List[ast.Call]:
    return [d for d in getattr(func, "decorator_list", [])
            if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in HTTP_METHODS
            and d.args and isinstance(d.args[0], ast.Constant) and str(d.args[0].value).startswith("/")]


def _route_functions(tree: ast.AST) -> List[ast.AST]:
    return [n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and _route_decorators(n)]


def _key(route: Dict[str, Any]) -> Tuple[Any, ...]:
    return (route["kind"], route.get("method"), route["path"])


def test_copy_without_a_change_gives_the_goldens(copy):
    """The copy is a faithful stand-in, also after a file went through parse and unparse."""
    _change(copy, lambda tree: True, only=copy / ENTRY)
    for name in GOLDEN_NAMES:
        assert extract(name, copy) == golden(name), name


def test_bites_route_removed(copy):
    removed: List[str] = []

    def mutate(tree: ast.Module) -> bool:
        for func in _route_functions(tree):
            deco = _route_decorators(func)[0]
            removed.append(deco.args[0].value)
            func.decorator_list.remove(deco)
            return True
        return False

    _change(copy, mutate)
    found, pinned = extract("routes", copy)["routes"], _routes()
    assert len(found) == len(pinned) - 1
    assert found != pinned and any(r["path"].endswith(removed[0]) for r in pinned)


def test_bites_route_added(copy):
    def mutate(tree: ast.Module) -> bool:
        for func in _route_functions(tree):
            extra = ast.parse(ast.unparse(_route_decorators(func)[0])).body[0].value      # type: ignore[attr-defined]
            extra.args[0] = ast.Constant("/zz-new-route")
            func.decorator_list.insert(0, extra)
            return True
        return False

    _change(copy, mutate)
    found = extract("routes", copy)["routes"]
    assert len(found) == len(_routes()) + 1
    assert [r["path"] for r in found if r["path"].endswith("/zz-new-route")]


def test_bites_def_changed_to_async_def(copy):
    changed: List[str] = []

    def mutate(tree: ast.Module) -> bool:
        for parent in ast.walk(tree):
            body = getattr(parent, "body", None)
            if not isinstance(body, list):
                continue
            for index, node in enumerate(body):
                if isinstance(node, ast.FunctionDef) and _route_decorators(node):
                    body[index] = ast.AsyncFunctionDef(**{f: getattr(node, f, None) for f in node._fields})
                    changed.append(node.name)
                    return True
        return False

    _change(copy, mutate)
    found, pinned = extract("routes", copy)["routes"], _routes()
    differing = [(a, b) for a, b in zip(pinned, found) if a != b]
    assert differing and len(found) == len(pinned)
    for before, after in differing:
        assert before["handler"] == changed[0]
        assert (before["def"], after["def"]) == ("def", "async def")
        assert {k: v for k, v in before.items() if k != "def"} == {k: v for k, v in after.items() if k != "def"}


def test_bites_admin_guard_lost_on_one_route(copy):
    def mutate(tree: ast.Module) -> bool:
        for func in _route_functions(tree):
            for deco in _route_decorators(func):
                guard = [kw for kw in deco.keywords if kw.arg == "dependencies" and "require_admin" in ast.unparse(kw)]
                if guard:
                    deco.keywords.remove(guard[0])
                    return True
        return False

    _change(copy, mutate)
    found, pinned = extract("routes", copy)["routes"], _routes()
    differing = [(a, b) for a, b in zip(pinned, found) if a != b]
    assert len(differing) == 1 and len(found) == len(pinned)
    before, after = differing[0]
    assert (before["admin"], after["admin"]) == (True, False)
    assert {k: v for k, v in before.items() if k != "admin"} == {k: v for k, v in after.items() if k != "admin"}


def test_bites_admin_guard_lost_in_a_handler_signature(copy):
    def mutate(tree: ast.Module) -> bool:
        for func in _route_functions(tree):
            args = func.args                                                 # type: ignore[attr-defined]
            for index, default in enumerate(args.defaults):
                if "Depends(require_admin)" in ast.unparse(default):
                    args.defaults[index] = ast.Constant(None)
                    return True
        return False

    _change(copy, mutate)
    found, pinned = extract("routes", copy)["routes"], _routes()
    differing = [(a, b) for a, b in zip(pinned, found) if a != b]
    assert differing and all((a["admin"], b["admin"]) == (True, False) for a, b in differing)
    assert len({a["handler"] for a, _ in differing}) == 1


def test_bites_admin_guard_lost_on_a_whole_router(copy):
    def mutate(tree: ast.Module) -> bool:
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and common.last_segment(node.func) == "APIRouter":
                guard = [kw for kw in node.keywords if kw.arg == "dependencies"]
                if guard:
                    node.keywords.remove(guard[0])
                    return True
        return False

    if not any(r["path"].startswith("/api/scanner/") for r in _routes()):
        pytest.skip("no included router in the tree")
    _change(copy, mutate)
    found, pinned = extract("routes", copy)["routes"], _routes()
    differing = [(a, b) for a, b in zip(pinned, found) if a != b]
    assert len(differing) > 1
    assert all((a["admin"], b["admin"]) == (True, False) for a, b in differing)


def test_bites_guard_handed_to_a_router_is_not_the_admin_guard(copy):
    """A router function gets its guard as an argument: handing it anything but require_admin opens its routes."""
    def mutate(tree: ast.Module) -> bool:
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and common.last_segment(node.func) == "include_router"
                    and node.args and isinstance(node.args[0], ast.Call)):
                builder = node.args[0]
                for index, arg in enumerate(builder.args):
                    if isinstance(arg, ast.Name) and arg.id == "require_admin":
                        builder.args[index] = ast.Name("anybody", ast.Load())
                        return True
        return False

    if not any(r["path"].startswith("/api/scanner/") for r in _routes()):
        pytest.skip("no router function in the tree")
    _change(copy, mutate)
    found, pinned = extract("routes", copy)["routes"], _routes()
    differing = [(a, b) for a, b in zip(pinned, found) if a != b]
    assert differing and all((a["admin"], b["admin"]) == (True, False) for a, b in differing)


def test_bites_two_routes_change_places(copy):
    def mutate(tree: ast.Module) -> bool:
        body = tree.body
        for index in range(len(body) - 1):
            if _route_decorators(body[index]) and _route_decorators(body[index + 1]):
                body[index], body[index + 1] = body[index + 1], body[index]
                return True
        return False

    _change(copy, mutate)
    found, pinned = extract("routes", copy)["routes"], _routes()
    assert found != pinned
    assert sorted(map(_key, found)) == sorted(map(_key, pinned)), "same routes, another order"
    assert {_key(r): r["registration_order"] for r in found} != {_key(r): r["registration_order"] for r in pinned}


def test_bites_mounts_change_places(copy):
    def is_mount(stmt: ast.stmt) -> bool:
        return (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
                and common.last_segment(stmt.value.func) == "mount")

    def mutate(tree: ast.Module) -> bool:
        places = [i for i, stmt in enumerate(tree.body) if is_mount(stmt)]
        if len(places) < 2:
            return False
        a, b = places[0], places[1]
        tree.body[a], tree.body[b] = tree.body[b], tree.body[a]
        return True

    _change(copy, mutate, only=copy / ENTRY)
    found = extract("routes", copy)["routes"]
    mounts = [r["path"] for r in sorted(found, key=lambda r: r["registration_order"]) if r["kind"] == "mount"]
    assert mounts == ["/", "/clips"] and found != _routes()


def _lifespan(tree: ast.Module) -> ast.AsyncFunctionDef:
    """The function named in FastAPI(lifespan=...)."""
    names = [kw.value.id for node in ast.walk(tree) if isinstance(node, ast.Call)
             and common.last_segment(node.func) == "FastAPI"
             for kw in node.keywords if kw.arg == "lifespan" and isinstance(kw.value, ast.Name)]
    return next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and names and n.name == names[0])


def _is_plain_call(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.Expr) and isinstance(stmt.value, (ast.Call, ast.Await))


def _yield_index(func: ast.AsyncFunctionDef) -> int:
    return next(i for i, s in enumerate(func.body) if isinstance(s, ast.Expr) and isinstance(s.value, ast.Yield))


def test_bites_two_stop_calls_change_places(copy):
    def mutate(tree: ast.Module) -> bool:
        func = _lifespan(tree)
        for index in range(_yield_index(func) + 1, len(func.body) - 1):
            if _is_plain_call(func.body[index]) and _is_plain_call(func.body[index + 1]):
                func.body[index], func.body[index + 1] = func.body[index + 1], func.body[index]
                return True
        return False

    _change(copy, mutate, only=copy / ENTRY)
    found, pinned = extract("lifecycle", copy), golden("lifecycle")
    assert found["start"] == pinned["start"]
    assert found["stop"] != pinned["stop"]
    assert sorted(map(json.dumps, found["stop"])) == sorted(map(json.dumps, pinned["stop"])), "same calls, another order"
    assert _calls(found["stop"])[0] != "watchdog_emailer.mark_clean_shutdown"


def test_bites_a_start_call_removed(copy):
    def mutate(tree: ast.Module) -> bool:
        func = _lifespan(tree)
        for index in range(_yield_index(func)):
            if _is_plain_call(func.body[index]):
                del func.body[index]
                return True
        return False

    _change(copy, mutate, only=copy / ENTRY)
    found, pinned = extract("lifecycle", copy), golden("lifecycle")
    assert len(found["start"]) == len(pinned["start"]) - 1
    assert found["stop"] == pinned["stop"]


def test_bites_await_changed_to_a_plain_call(copy):
    def mutate(tree: ast.Module) -> bool:
        func = _lifespan(tree)
        for stmt in func.body[:_yield_index(func)]:
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Await):
                stmt.value = stmt.value.value
                return True
        return False

    _change(copy, mutate, only=copy / ENTRY)
    found, pinned = extract("lifecycle", copy)["start"], golden("lifecycle")["start"]
    differing = [(a, b) for a, b in zip(pinned, found) if a != b]
    assert len(differing) == 1 and (differing[0][0]["how"], differing[0][1]["how"]) == ("await", "call")


def test_bites_background_task_no_longer_kept_for_the_stop_list(copy):
    """`_bg_tasks.append(asyncio.create_task(x()))` -> `asyncio.create_task(x())`: the stop list cannot cancel it."""
    def mutate(tree: ast.Module) -> bool:
        func = _lifespan(tree)
        for stmt in func.body[:_yield_index(func)]:
            call = stmt.value if isinstance(stmt, ast.Expr) else None
            if (isinstance(call, ast.Call) and common.last_segment(call.func) == "append" and call.args
                    and isinstance(call.args[0], ast.Call) and common.last_segment(call.args[0].func) == "create_task"):
                stmt.value = call.args[0]                                     # type: ignore[attr-defined]
                return True
        return False

    _change(copy, mutate, only=copy / ENTRY)
    found, pinned = extract("lifecycle", copy), golden("lifecycle")
    differing = [(a, b) for a, b in zip(pinned["start"], found["start"]) if a != b]
    assert len(differing) == 1 and len(found["start"]) == len(pinned["start"])
    assert differing[0][0] == {**differing[0][1], "kept_in": "_bg_tasks"}
    assert found["stop"] == pinned["stop"]


def _message_dicts(tree: ast.AST, kind: str) -> List[ast.Dict]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Dict)
            and any(isinstance(k, ast.Constant) and k.value == "type" and isinstance(v, ast.Constant) and v.value == kind
                    for k, v in zip(n.keys, n.values))]


def test_bites_key_added_to_the_init_message(copy):
    def mutate(tree: ast.Module) -> bool:
        for message in _message_dicts(tree, "init"):
            message.keys.append(ast.Constant("zz_new_key"))
            message.values.append(ast.Constant(None))
            return True
        return False

    _change(copy, mutate)
    found, pinned = extract("ws_shapes", copy), golden("ws_shapes")
    assert set(found["direct"]["init"][0]["keys"]) - set(pinned["direct"]["init"][0]["keys"]) == {"zz_new_key"}
    assert found["broadcast"] == pinned["broadcast"]


def test_bites_key_removed_from_a_broadcast_message(copy):
    def mutate(tree: ast.Module) -> bool:
        for message in _message_dicts(tree, "alert_linked"):
            index = next(i for i, k in enumerate(message.keys) if k.value != "type")       # type: ignore[union-attr]
            del message.keys[index], message.values[index]
            return True
        return False

    _change(copy, mutate)
    found, pinned = extract("ws_shapes", copy), golden("ws_shapes")
    assert len(found["broadcast"]["alert_linked"][0]["keys"]) == len(pinned["broadcast"]["alert_linked"][0]["keys"]) - 1
    assert {k: v for k, v in found["broadcast"].items() if k != "alert_linked"} == \
           {k: v for k, v in pinned["broadcast"].items() if k != "alert_linked"}


def test_bites_new_broadcast_message_type(copy):
    def mutate(tree: ast.Module) -> bool:
        for message in _message_dicts(tree, "sys_metrics"):
            message.values[next(i for i, k in enumerate(message.keys) if k.value == "type")] = ast.Constant("zz_new_type")  # type: ignore[union-attr]
            return True
        return False

    _change(copy, mutate)
    found, pinned = extract("ws_shapes", copy), golden("ws_shapes")
    assert "zz_new_type" in found["broadcast"] and "zz_new_type" not in pinned["broadcast"]


@pytest.mark.parametrize("source", [
    "async def zz(ws):\n    await ws.send_text('{\"type\": \"zz_new_type\"}')\n",
    "async def zz(ws, data):\n    await ws.send_bytes(data)\n",
    "async def zz(emit):\n    await emit({'type': 'zz_new_type', 'k': 1})\n",
    "class Zz:\n    async def zz(self):\n        await self._emit({'type': 'zz_new_type', 'k': 1})\n",
])
def test_a_message_sent_by_a_name_the_reader_does_not_know_is_refused(copy, source):
    """A new message type must not leave unseen through send_text, send_bytes or a send function of another name."""
    (copy / "backend" / "zz_new_sender.py").write_text(source, encoding="utf-8")
    with pytest.raises(common.ContractError, match="zz_new_sender.py"):
        extract("ws_shapes", copy)


def test_a_dict_with_a_type_appended_to_a_list_is_not_a_send(copy):
    """`parts.append({"type": "text", ...})` builds a model request: accepted, and not a message type."""
    (copy / "backend" / "zz_parts.py").write_text("def zz(parts):\n    parts.append({'type': 'zz_part'})\n",
                                                  encoding="utf-8")
    assert extract("ws_shapes", copy) == golden("ws_shapes")


def test_bites_key_inside_the_alert_record(copy):
    """`{"type": "alert", "data": alert}`: the keys of the alert record are followed into the function that builds it."""
    def mutate(tree: ast.Module) -> bool:
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)
                    and any(isinstance(t, ast.Name) and t.id == "alert" for t in node.targets)
                    and any(isinstance(k, ast.Constant) and k.value == "trigger_badge" for k in node.value.keys)):
                node.value.keys.append(ast.Constant("zz_new_key"))
                node.value.values.append(ast.Constant(None))
                return True
        return False

    _change(copy, mutate)
    found = extract("ws_shapes", copy)["broadcast"]["alert"][0]["nested"]["data"]["keys"]
    pinned = golden("ws_shapes")["broadcast"]["alert"][0]["nested"]["data"]["keys"]
    assert set(found) - set(pinned) == {"zz_new_key"}


def _method(tree: ast.Module, class_name: str, method_name: str) -> Optional[ast.AST]:
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name == class_name:
            for node in cls.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method_name:
                    return node
    return None


def _state_rule(file_name: str, label: str) -> Tuple[str, str]:
    return next((cls, meth) for f, lab, cls, meth, _what in STATE_RULES if (f, lab) == (file_name, label))


def test_bites_key_added_to_the_clean_shutdown_record(copy):
    class_name, method_name = _state_rule("system_state.json", "clean_shutdown")

    def mutate(tree: ast.Module) -> bool:
        func = _method(tree, class_name, method_name)
        for node in ast.walk(func) if func else []:
            if isinstance(node, ast.Dict):
                node.keys.append(ast.Constant("zz_new_key"))
                node.values.append(ast.Constant(None))
                return True
        return False

    _change(copy, mutate, only=common.find_class(copy, class_name)[0])
    found, pinned = extract("state_file_keys", copy), golden("state_file_keys")
    assert set(found["system_state.json"]["clean_shutdown"]["keys"]) \
        - set(pinned["system_state.json"]["clean_shutdown"]["keys"]) == {"zz_new_key"}
    found["system_state.json"]["clean_shutdown"] = pinned["system_state.json"]["clean_shutdown"]
    assert found == pinned


def test_bites_key_removed_from_the_record_written_at_start(copy):
    class_name, method_name = _state_rule("system_state.json", "written_at_start")

    def mutate(tree: ast.Module) -> bool:
        func = _method(tree, class_name, method_name)
        for node in ast.walk(func) if func else []:
            if isinstance(node, ast.Dict) and any(isinstance(k, ast.Constant) and k.value == "boot_id" for k in node.keys):
                index = next(i for i, k in enumerate(node.keys) if k.value == "boot_id")   # type: ignore[union-attr]
                del node.keys[index], node.values[index]
                return True
        return False

    _change(copy, mutate, only=common.find_class(copy, class_name)[0])
    found, pinned = extract("state_file_keys", copy), golden("state_file_keys")
    assert set(pinned["system_state.json"]["written_at_start"]["keys"]) \
        - set(found["system_state.json"]["written_at_start"]["keys"]) == {"boot_id"}


def test_bites_key_set_later_in_the_heartbeat(copy):
    class_name, method_name = _state_rule("system_state.json", "heartbeat")

    def mutate(tree: ast.Module) -> bool:
        func = _method(tree, class_name, method_name)
        if func is None:
            return False
        func.body.append(ast.parse("state['zz_new_key'] = 1").body[0])       # type: ignore[attr-defined]
        return True

    _change(copy, mutate, only=common.find_class(copy, class_name)[0])
    found, pinned = extract("state_file_keys", copy), golden("state_file_keys")
    assert set(found["system_state.json"]["heartbeat"]["keys_set_later"]) \
        - set(pinned["system_state.json"]["heartbeat"]["keys_set_later"]) == {"zz_new_key"}


def test_bites_key_copied_into_a_kept_service_request(copy):
    class_name, method_name = _state_rule("service_requests_pending.json", "entry.alert")

    def mutate(tree: ast.Module) -> bool:
        func = _method(tree, class_name, method_name)
        for node in ast.walk(func) if func else []:
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Tuple)
                    and any(isinstance(t, ast.Name) and t.id == "fields" for t in node.targets)):
                node.value.elts.append(ast.Constant("zz_new_key"))
                return True
        return False

    _change(copy, mutate, only=common.find_class(copy, class_name)[0])
    found, pinned = extract("state_file_keys", copy), golden("state_file_keys")
    where = ("service_requests_pending.json", "entry.alert", "keys_copied_if_present")
    assert set(found[where[0]][where[1]][where[2]]) - set(pinned[where[0]][where[1]][where[2]]) == {"zz_new_key"}


def test_bites_new_method_that_writes_a_state_file(copy):
    """A writer RULES does not name: its keys are not read, so its NAME has to show up as a difference."""
    class_name, _method_name = _state_rule("system_state.json", "clean_shutdown")
    new_method = ("def zz_mark_other(self):\n"
                  "    with open(self.state_file, 'w') as f:\n"
                  "        json.dump({'status': 'OTHER', 'zz_new_key': 1}, f)\n")

    def mutate(tree: ast.Module) -> bool:
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and cls.name == class_name:
                cls.body.append(ast.parse(new_method).body[0])
                return True
        return False

    _change(copy, mutate, only=common.find_class(copy, class_name)[0])
    found, pinned = extract("state_file_keys", copy), golden("state_file_keys")
    assert set(found["system_state.json"]["writer_methods"]) \
        - set(pinned["system_state.json"]["writer_methods"]) == {"zz_mark_other"}
    found["system_state.json"]["writer_methods"] = pinned["system_state.json"]["writer_methods"]
    assert found == pinned, "only the list of writers differs"


def test_bites_new_method_that_writes_through_the_class_helper(copy):
    """A new method that hands its record to the class's own writer (`self._write_pending(...)`) is listed too."""
    class_name, _method_name = _state_rule("service_requests_pending.json", "entry")
    helper = next(what["sink"] for f, lab, _c, _m, what in STATE_RULES
                  if (f, lab) == ("service_requests_pending.json", "entry"))

    def mutate(tree: ast.Module) -> bool:
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and cls.name == class_name:
                cls.body.append(ast.parse(f"def zz_other(self):\n    self.{helper}([{{'zz_new_key': 1}}])\n").body[0])
                return True
        return False

    _change(copy, mutate, only=common.find_class(copy, class_name)[0])
    found, pinned = extract("state_file_keys", copy), golden("state_file_keys")
    where = "service_requests_pending.json"
    assert set(found[where]["writer_methods"]) - set(pinned[where]["writer_methods"]) == {"zz_other"}


def _set_constant(name: str, new_value: Any) -> Callable[[ast.Module], bool]:
    def mutate(tree: ast.Module) -> bool:
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in stmt.targets):
                stmt.value = ast.Constant(new_value)
                return True
        return False
    return mutate


@pytest.mark.parametrize("name", MODULE_CONSTANTS)
def test_bites_calibrated_constant_changed(copy, name):
    _change(copy, _set_constant(name, 987654), only=common.find_top_level(copy, name)[0])
    found, pinned = extract("calibration", copy), golden("calibration")
    assert found["code_constants"][name] == 987654 != pinned["code_constants"][name]
    found["code_constants"][name] = pinned["code_constants"][name]
    assert found == pinned, "only that one value differs"


def test_bites_calibrated_class_attribute_changed(copy):
    def mutate(tree: ast.Module) -> bool:
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and cls.name == "DeadlineScheduler":
                return _set_constant("CHAIN_GRACE_SEC", 987654)(cls)         # type: ignore[arg-type]
        return False

    _change(copy, mutate, only=common.find_class(copy, "DeadlineScheduler")[0])
    found, pinned = extract("calibration", copy), golden("calibration")
    assert found["code_constants"]["DeadlineScheduler.CHAIN_GRACE_SEC"] == 987654
    found["code_constants"]["DeadlineScheduler.CHAIN_GRACE_SEC"] = pinned["code_constants"]["DeadlineScheduler.CHAIN_GRACE_SEC"]
    assert found == pinned


@pytest.mark.parametrize("name", ["TRIGGER_RESERVED_SLOTS", "INGEST_FPS"])   # one the class has today, one it has not
def test_class_attribute_that_overrides_a_calibrated_constant_is_refused(copy, name):
    """`NAME = NAME` in a class body hands the constant on; `NAME = 3` there is the value in force and is refused."""
    def mutate(tree: ast.Module) -> bool:
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and cls.name == "DeadlineScheduler":
                if not _set_constant(name, 3)(cls):                          # type: ignore[arg-type]
                    cls.body.insert(0, ast.parse(f"{name} = 3").body[0])
                return True
        return False

    _change(copy, mutate, only=common.find_class(copy, "DeadlineScheduler")[0])
    with pytest.raises(common.ContractError, match=name):
        extract("calibration", copy)


def test_class_attribute_that_hands_a_calibrated_constant_on_is_accepted():
    """Today's form, `TRIGGER_RESERVED_SLOTS = TRIGGER_RESERVED_SLOTS` in the scheduler class, is in the source."""
    _path, cls = common.find_class(ROOT, "DeadlineScheduler")
    assert any(isinstance(s, ast.Assign) and isinstance(s.value, ast.Name) and s.value.id == "TRIGGER_RESERVED_SLOTS"
               and any(isinstance(t, ast.Name) and t.id == "TRIGGER_RESERVED_SLOTS" for t in s.targets)
               for s in cls.body), "the form this proof was written for is gone: bring it up to date"
    assert extract("calibration")["code_constants"]["TRIGGER_RESERVED_SLOTS"] == \
        golden("calibration")["code_constants"]["TRIGGER_RESERVED_SLOTS"]


def _replace_number(old: Any, new: Any, inside: Callable[[ast.AST], bool]) -> Callable[[ast.Module], bool]:
    """Replaces the constant `old` by `new` inside the first node that `inside` accepts."""
    def mutate(tree: ast.Module) -> bool:
        for node in ast.walk(tree):
            if inside(node):
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Constant) and type(inner.value) is type(old) and inner.value == old:
                        inner.value = new
                        return True
        return False
    return mutate


def _call_named(name: str, *keywords: str) -> Callable[[ast.AST], bool]:
    return lambda node: (isinstance(node, ast.Call) and common.last_segment(node.func) == name
                         and all(common.keyword(node, k) is not None for k in keywords))


def _in_request_dict(node: ast.AST) -> bool:
    return isinstance(node, ast.Dict) and "repetition_penalty" in common.dict_keys(node)


def _is_night_assignment(node: ast.AST) -> bool:
    return isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "is_night" for t in node.targets)


INLINE_NUMBERS = {
    # name of the proof: (path to the value in the golden, old, new, class whose file holds it, where it sits)
    "routine frame span": (("routine_check_frames", "span_sec"), 10.0, 11.0, "DeadlineScheduler",
                           _call_named("get_temporal_frames", "count", "span_sec")),
    "routine frame count": (("routine_check_frames", "count"), 4, 3, "DeadlineScheduler",
                            lambda n: _call_named("get_temporal_frames", "count", "span_sec")(n)
                            and isinstance(common.keyword(n, "span_sec"), ast.Constant)),
    "queue floor": (("model_endpoint_queue_size", "floor"), 20, 21, "_EndpointShard",
                    _call_named("PriorityQueue", "maxsize")),
    "max tokens": (("model_request", "max_tokens"), 256, 257, "_EndpointShard", _in_request_dict),
    "temperature": (("model_request", "temperature"), 0.15, 0.16, "_EndpointShard", _in_request_dict),
    "repetition penalty": (("model_request", "repetition_penalty"), 1.15, 1.16, "_EndpointShard", _in_request_dict),
    "request time-out": (("model_http_timeout", "total"), 90, 91, "MIGAwareVLMPool",
                         _call_named("ClientTimeout", "total", "connect")),
    "connect time-out": (("model_http_timeout", "connect"), 5, 6, "MIGAwareVLMPool",
                         _call_named("ClientTimeout", "total", "connect")),
    "rate gate": (("frame_rate_gate", "numerator"), 0.75, 0.76, "FrameStore",
                  lambda n: isinstance(n, ast.Compare) and isinstance(n.comparators[0], ast.BinOp)
                  and isinstance(n.comparators[0].op, ast.Div)),
    "day from": (("night_hours", "day_from"), 6, 7, "PromptManager", _is_night_assignment),
    "day until": (("night_hours", "day_until"), 21, 22, "PromptManager", _is_night_assignment),
}


@pytest.mark.parametrize("label", sorted(INLINE_NUMBERS))
def test_bites_calibrated_inline_number_changed(copy, label):
    (group, key), old, new, class_name, inside = INLINE_NUMBERS[label]
    pinned = golden("calibration")
    assert pinned["code_literals"][group][key] == old, "this proof is written for the value in the golden"
    _change(copy, _replace_number(old, new, inside), only=common.find_class(copy, class_name)[0])
    found = extract("calibration", copy)
    assert found["code_literals"][group][key] == new
    found["code_literals"][group][key] = old
    assert found == pinned, "only that one value differs"


@pytest.mark.parametrize("name", SYSTEM_JSON_KEYS)
def test_bites_calibrated_setting_changed(copy, name):
    path = copy / "config" / "system.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if "[]." in name:
        list_key, key = name.split("[].")
        data[list_key][-1][key] = 987654
    else:
        data[name] = 987654
    path.write_text(json.dumps(data), encoding="utf-8")
    found, pinned = extract("calibration", copy), golden("calibration")
    assert found["system_json"][name] != pinned["system_json"][name]
    found["system_json"][name] = pinned["system_json"][name]
    assert found == pinned, "only that one value differs"


def test_a_constant_defined_twice_is_refused(copy):
    """Two definitions of one calibrated name: nobody can say which is in force, so the extractor stops."""
    (copy / "backend" / "zz_second_definition.py").write_text("INGEST_FPS = 5\n", encoding="utf-8")
    with pytest.raises(common.ContractError):
        extract("calibration", copy)


def test_site_text_in_a_calibrated_setting_is_refused(copy):
    """Only numbers leave config/system.json: text under a calibrated key never reaches a golden file."""
    path = copy / "config" / "system.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["max_concurrency"] = "text that must not be copied"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(common.ContractError):
        extract("calibration", copy)
