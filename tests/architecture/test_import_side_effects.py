"""
Pins: principle P3 of the restructure design, "importing is inert": importing any backend module
except backend.main creates no file or directory, opens no database or socket, starts no thread
or process and builds no service object; torch, transformers and cv2 load only where allowed.
This test never imports backend itself. It has three parts:

1. The probe. Each module is imported once in its OWN child process (import_probe.py) under
   sys.addaudithook, with RAPIDALERT_HOME, RAPIDALERT_TESTING=1 and every temporary and cache
   location pointing into pytest's temporary directory, and with no GPU visible. The hook
   refuses sockets, processes, signals and thread starts, so a child can reach nothing.
   - `test_import_is_inert[module]` is the target of step 8. It is marked xfail (strict) for a
     module whose imports reach a file that import_side_effects_baseline.txt names as a known
     offender; the mark is computed from source, there is no second list. A module that reaches
     no offender carries no mark and must pass; a marked module that passes fails (strict).
   - import_side_effects_baseline.txt lists `kind | file` for every file under backend/ whose
     code causes an effect at import today. A new origin fails; a line that no longer occurs
     fails: the list only shrinks.
2. Modules that are NOT probed: backend.main (it builds every service and opens the camera
   streams at import) and, computed from source, every module whose import chain loads torch or
   transformers at module level (about five seconds of CPU each, and torch runs helper programs
   when it loads). Today that is all of backend.services, because its package initialiser imports
   scene_trigger. import_probe_left_out.txt lists them; the list only shrinks, and a module that
   leaves it is probed from then on (step 8: services.blackbox, services.watchdog_emailer).
3. A source rule for what the probe does not reach, on every file under backend/ but main.py:
   statements that run at import and build an object of a class of the same file (a singleton),
   are a bare call (mkdir, addHandler), or bind a name to the result of any other call that is
   not in the short list PURE_CALLS (a database, a process or a file opened at import).
   import_time_statements_baseline.txt lists `file | kind | count`; the list only shrinks.

Relied on by: step 6 (path resolver), step 8 (imports without side effects), step 27 (the last
commit makes backend.main inert as well).

Regenerate on purpose (from the checkout root; runs the probe):
    python3 -m tests.architecture.test_import_side_effects --regenerate
A baseline may change only in a commit that carries the owner's sign-off.
"""
from __future__ import annotations

import ast
import functools
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, FrozenSet, List, Sequence, Set, Tuple

import pytest

from . import ratchet

PROBE = ratchet.HERE / "import_probe.py"
REPORT = "IMPORT-PROBE-REPORT "
BASELINE = ratchet.HERE / "import_side_effects_baseline.txt"
LEFT_OUT = ratchet.HERE / "import_probe_left_out.txt"
STATEMENTS = ratchet.HERE / "import_time_statements_baseline.txt"
REGENERATE = "python3 -m tests.architecture.test_import_side_effects --regenerate"
WHAT = "import side effects (P3)"

NEVER_PROBED = {"backend.main": "builds every service and opens the camera streams at import"}
SLOW_LIBRARIES = ("torch", "transformers")      # a module whose import chain loads one is left out
HEAVY_LIBRARIES = ("torch", "transformers", "cv2")
WORKERS = 4                                      # child processes at a time (the machine is in production)
TIMEOUT_SEC = 90

BASELINE_HEADER = (
    "Files under backend/ whose code has an effect when a module is imported: `kind | file`.",
    "Kinds: mkdir, open-for-write, file-change, database, socket, process, signal, thread, loads-<library>.",
    "Seen by importing each probed module in its own child process under an audit hook.",
    "test_import_side_effects.py fails on a new origin and on a line that no longer occurs:",
    "this file only shrinks and is empty after step 8.",
    f"Rewritten with: {REGENERATE}",
    ratchet.SIGN_OFF,
)
LEFT_OUT_HEADER = (
    "Modules that the import probe does not import, because their import chain loads torch or",
    "transformers at module level (computed from source). backend.main is never probed.",
    "test_import_side_effects.py fails on a new name and on a name that no longer applies:",
    "this file only shrinks; a module that leaves it is probed.",
    f"Rewritten with: {REGENERATE}",
    ratchet.SIGN_OFF,
)
STATEMENTS_HEADER = (
    "Statements under backend/ (main.py excepted) that run at import: `file | kind | count`.",
    "builds-object: a name is bound to a new object of a class defined in the same file.",
    "bare-call: a call whose result is not used (mkdir, addHandler, setLevel).",
    "assigns-call: a name is bound to a value that holds a call outside PURE_CALLS of the test file.",
    "test_import_side_effects.py fails on a new one and on a line that no longer occurs:",
    "this file only shrinks.",
    f"Rewritten with: {REGENERATE}",
    ratchet.SIGN_OFF,
)


# ── What a module imports when it is imported (from source) ─────────

def _is_skipped_block(node: ast.AST) -> bool:
    """`if TYPE_CHECKING:` and `if __name__ == "__main__":` do not run at import."""
    if not isinstance(node, ast.If):
        return False
    test = ast.unparse(node.test).replace('"', "'")
    return test in ("TYPE_CHECKING", "typing.TYPE_CHECKING", "__name__ == '__main__'")


def _import_time_nodes(tree: ast.Module):
    """Statements that run at import: the module body and the blocks in it, not functions or classes."""
    stack: List[ast.AST] = list(reversed(tree.body))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield node
        if _is_skipped_block(node):
            stack.extend(reversed(node.orelse))
            continue
        for field in ("body", "orelse", "finalbody", "handlers"):
            stack.extend(reversed(getattr(node, field, []) or []))


def modules(root: Path) -> Dict[str, str]:
    """module name -> file, for every .py under backend/."""
    return {ratchet.module_name(ratchet.rel(root, f))[0]: ratchet.rel(root, f)
            for f in ratchet.python_files(root, ("backend",))}


@functools.lru_cache(maxsize=None)
def direct_imports(root: Path, file: str) -> Tuple[FrozenSet[str], FrozenSet[str]]:
    """(backend modules, other top-level names) that the file imports at module level.
    Remembered per file: the tree does not change while the tests run."""
    module, is_package = ratchet.module_name(file)
    inside: Set[str] = set()
    outside: Set[str] = set()
    for node in _import_time_nodes(ratchet.parse(root / file)):
        if isinstance(node, ast.Import):
            targets = [(alias.name, None) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                package = module.split(".") if is_package else module.split(".")[:-1]
                package = package[:len(package) - (node.level - 1)] if node.level > 1 else package
                base = ".".join(package + ([node.module] if node.module else []))
            targets = [(base, alias.name) for alias in node.names]
        else:
            continue
        for base, name in targets:
            if base.split(".")[0] != "backend":
                outside.add(base.split(".")[0])
                continue
            sub = f"{base}.{name}" if name and name != "*" else None
            inside.add(sub if sub and ratchet.module_file(root, sub) else base)
    return frozenset(inside), frozenset(outside)


@functools.lru_cache(maxsize=None)
def import_chain(root: Path, module: str) -> Tuple[str, ...]:
    """Files under backend/ that run when `module` is imported: its package initialisers, itself
    and everything they import at module level."""
    seen: List[str] = []
    queue = [module]
    while queue:
        name = queue.pop()
        parts = name.split(".")
        for depth in range(1, len(parts) + 1):
            file = ratchet.module_file(root, ".".join(parts[:depth]))
            if file and file not in seen:
                seen.append(file)
                queue.extend(direct_imports(root, file)[0])
    return tuple(sorted(seen))


def libraries_loaded(root: Path, module: str, libraries: Sequence[str]) -> Dict[str, List[str]]:
    """library -> the files of the import chain that import it at module level."""
    out: Dict[str, List[str]] = {}
    for file in import_chain(root, module):
        for library in set(direct_imports(root, file)[1]).intersection(libraries):
            out.setdefault(library, []).append(file)
    return out


def left_out(root: Path) -> Dict[str, str]:
    """module -> why it is not probed."""
    out: Dict[str, str] = {}
    for module in modules(root):
        if module in NEVER_PROBED:
            continue
        slow = libraries_loaded(root, module, SLOW_LIBRARIES)
        if slow:
            library = sorted(slow)[0]
            out[module] = f"loads {library} through {slow[library][0]}"
    return out


def probed_modules(root: Path) -> List[str]:
    skipped = set(left_out(root)) | set(NEVER_PROBED)
    return sorted(m for m in modules(root) if m not in skipped)


# ── The probe ───────────────────────────────────────────────────────

def _child_env(work: Path) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONSTARTUP", "PYTHONINSPECT")}
    for name in ("home", "tmp", "cache", "cwd"):
        (work / name).mkdir(parents=True, exist_ok=True)
    env.update({
        "RAPIDALERT_HOME": str(work / "home"),
        "RAPIDALERT_TESTING": "1",
        "TMPDIR": str(work / "tmp"), "TEMP": str(work / "tmp"), "TMP": str(work / "tmp"),
        "XDG_CACHE_HOME": str(work / "cache"), "HF_HOME": str(work / "cache" / "hf"),
        "TORCH_HOME": str(work / "cache" / "torch"), "MPLCONFIGDIR": str(work / "cache" / "mpl"),
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
        "CUDA_VISIBLE_DEVICES": "",                 # no GPU for the child
        "PYTHONDONTWRITEBYTECODE": "1",             # a .pyc written by the import is not the module's doing
    })
    return env


def run_probe(root: Path, module: str, work: Path) -> Dict[str, object]:
    env = _child_env(work)                           # makes the child's directories
    try:
        done = subprocess.run([sys.executable, str(PROBE), str(root), module], cwd=str(work / "cwd"), env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        return {"module": module, "events": [], "heavy": [], "error": f"no answer within {TIMEOUT_SEC} s"}
    for line in done.stdout.splitlines():
        if line.startswith(REPORT):
            return json.loads(line[len(REPORT):])
    return {"module": module, "events": [], "heavy": [],
            "error": f"the probe ended with code {done.returncode} and no report: {done.stderr.strip()[-300:]}"}


def run_probes(root: Path, names: Sequence[str], work: Path) -> Dict[str, Dict[str, object]]:
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        reports = pool.map(lambda item: run_probe(root, item[1], work / f"m{item[0]}"), enumerate(names))
        return dict(zip(names, reports))


def offences(root: Path, module: str, report: Dict[str, object]) -> Dict[str, List[str]]:
    """`kind | file` -> the events behind it, for one probed module."""
    out: Dict[str, List[str]] = {}
    for event in report["events"]:
        out.setdefault(ratchet.key(event["kind"], event["origin"]), []).append(event["event"])
    if report["heavy"]:
        where = libraries_loaded(root, module, report["heavy"])
        for library in report["heavy"]:
            for file in where.get(library) or ["(no import statement found)"]:
                out.setdefault(ratchet.key(f"loads-{library}", file), []).append("import")
    return out


def collect(root: Path, reports: Dict[str, Dict[str, object]]) -> Tuple[ratchet.Found, ratchet.Sites]:
    found: ratchet.Found = ratchet.Found()
    sites: ratchet.Sites = {}
    for module, report in sorted(reports.items()):
        for k in offences(root, module, report):
            found[k] = 1
            sites.setdefault(k, []).append(f"import {module}")
    return found, sites


def known_offenders(root: Path, module: str, baseline: ratchet.Found) -> List[str]:
    """Files of the module's import chain that the baseline names: why the import is not inert today."""
    named = {k.split(" | ", 1)[1] for k in baseline}
    return sorted(named.intersection(import_chain(root, module)))


# ── Statements that run at import (from source) ─────────────────────

# Calls that only compute a value or build a plain object: binding their result at import is inert.
PURE_CALLS = frozenset({
    "logging.getLogger", "getLogger", "logging.Formatter", "logging.StreamHandler", "logging.NullHandler",
    "re.compile", "Path", "PurePath", "pathlib.Path", ".resolve", ".absolute",
    "os.path.join", "os.path.dirname", "os.path.abspath", "os.path.realpath", "os.path.basename",
    "os.environ.get", "os.getenv", "os.getuid", "os.getpid", "time.time", "time.monotonic",
    "TypeVar", "NewType", "namedtuple", "collections.namedtuple", "field", "dataclasses.field",
    "object", "frozenset", "set", "dict", "tuple", "list", "str", "int", "float", "bool", "bytes",
    "len", "sorted", "min", "max", "range",
    "threading.Lock", "threading.RLock", "threading.Event", "threading.local",
    # the path resolver's locations (backend/core/paths.py): computed on first ask, nothing is created
    "paths.code_root", "paths.backend_dir", "paths.frontend_dir", "paths.scripts_dir", "paths.templates_dir",
    "paths.config_dir", "paths.data_dir", "paths.log_dir", "paths.env_file", "paths.clips_dir",
    "paths.database_path", "paths.run_dir", "paths.mediamtx_bin", "paths.mediamtx_yml",
})


def _callee(func: ast.AST) -> str:
    """'os.environ.get' for a call through names; '.resolve' for a method of a computed value."""
    parts: List[str] = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        return ".".join([func.id] + parts[::-1])
    return "." + parts[0] if parts else "(computed)"


def _calls_in(value: ast.AST):
    """The calls a value makes when it is evaluated (the body of a lambda does not run)."""
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Lambda):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def collect_statements(root: Path) -> Tuple[ratchet.Found, ratchet.Sites]:
    found: ratchet.Found = ratchet.Found()
    sites: ratchet.Sites = {}
    for file in ratchet.python_files(root, ("backend",)):
        path = ratchet.rel(root, file)
        if path == "backend/main.py":
            continue
        tree = ratchet.parse(file)
        classes = {node.name for node in tree.body if isinstance(node, ast.ClassDef)}
        for node in _import_time_nodes(tree):
            if _is_skipped_block(node):
                continue
            kind = None
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                kind = "bare-call"
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call) \
                    and isinstance(node.value.func, ast.Name) and node.value.func.id in classes:
                kind = "builds-object"
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None \
                    and any(_callee(call.func) not in PURE_CALLS for call in _calls_in(node.value)):
                kind = "assigns-call"
            if kind:
                ratchet.note(found, sites, ratchet.key(path, kind), f"{path}:{node.lineno}")
    return found, sites


# ── The gate on this checkout ───────────────────────────────────────

_BASELINE_NOW = ratchet.load_baseline(BASELINE)
_PROBED = probed_modules(ratchet.ROOT)


def _param(module: str):
    offenders = known_offenders(ratchet.ROOT, module, _BASELINE_NOW)
    if not offenders:
        return pytest.param(module)
    return pytest.param(module, marks=pytest.mark.xfail(
        strict=True, reason="known offender(s) in its import chain: " + ", ".join(offenders)))


@pytest.fixture(scope="module")
def reports(tmp_path_factory) -> Dict[str, Dict[str, object]]:
    return run_probes(ratchet.ROOT, _PROBED, tmp_path_factory.mktemp("import_probe"))


@pytest.mark.parametrize("module", [_param(m) for m in _PROBED])
def test_import_is_inert(module, reports):
    report = reports[module]
    found = offences(ratchet.ROOT, module, report)
    assert not found and not report["error"], (
        f"importing {module} is not inert: {sorted(found)}"
        + (f"; the import failed: {report['error']}" if report["error"] else ""))


def test_every_probed_module_can_be_imported_alone(reports):
    """Each module is imported first thing in a fresh process: a missing explicit import shows here.
    An import that the probe refused (socket, process, signal, thread) shows here as well."""
    failed = {module: report["error"] for module, report in reports.items() if report["error"]}
    assert not failed, failed


def test_no_new_origin_of_an_import_side_effect(reports):
    found, sites = collect(ratchet.ROOT, reports)
    ratchet.assert_no_new(found, sites, BASELINE, WHAT, REGENERATE)


def test_baseline_has_no_origin_that_no_longer_occurs(reports):
    found, _sites = collect(ratchet.ROOT, reports)
    ratchet.assert_no_stale(found, BASELINE, WHAT, REGENERATE)


def _left_out_found() -> Tuple[ratchet.Found, ratchet.Sites]:
    why = left_out(ratchet.ROOT)
    return ratchet.Found({m: 1 for m in why}), {m: [reason] for m, reason in why.items()}


def test_no_new_module_is_left_out_of_the_probe():
    found, sites = _left_out_found()
    ratchet.assert_no_new(found, sites, LEFT_OUT, "modules the import probe leaves out (P3)", REGENERATE)


def test_left_out_list_has_no_name_that_no_longer_applies():
    found, _sites = _left_out_found()
    ratchet.assert_no_stale(found, LEFT_OUT, "modules the import probe leaves out (P3)", REGENERATE)


def test_every_module_is_probed_or_listed():
    everything = set(modules(ratchet.ROOT))
    assert everything == set(_PROBED) | set(left_out(ratchet.ROOT)) | (set(NEVER_PROBED) & everything)
    assert "backend.main" not in _PROBED


def test_no_new_statement_that_runs_at_import():
    found, sites = collect_statements(ratchet.ROOT)
    ratchet.assert_no_new(found, sites, STATEMENTS, "statements that run at import (P3)", REGENERATE)


def test_statement_list_has_no_line_that_no_longer_occurs():
    found, _sites = collect_statements(ratchet.ROOT)
    ratchet.assert_no_stale(found, STATEMENTS, "statements that run at import (P3)", REGENERATE)


# ── Proof that the parts bite (a synthetic package, no product code) ─

_PACKAGE = {
    "backend/__init__.py": "",
    "backend/main.py": "raise SystemExit('the probe must never import this')\n",
    "backend/clean.py": "import json\nfrom backend import helper\nVALUE = json.dumps({})\n",
    "backend/helper.py": "import re\nPATTERN = re.compile('x')\n\ndef later():\n    import torch\n",
    "backend/makes_dir.py": "import os\nos.mkdir(os.path.join(os.environ['TMPDIR'], 'made'))\n",
    "backend/writes.py": "import os\nwith open(os.path.join(os.environ['TMPDIR'], 'f'), 'w') as f:\n    f.write('x')\n",
    "backend/opens_db.py": "import sqlite3\nconn = sqlite3.connect(':memory:')\n",
    "backend/dials.py": "import socket\ns = socket.socket()\ns.settimeout(0.2)\ns.connect(('127.0.0.1', 9))\n",
    "backend/spawns.py": "import subprocess\nsubprocess.run(['true'])\n",
    "backend/threads.py": "import threading\nthreading.Thread(target=print).start()\n",
    "backend/signals.py": "import os, signal\nos.kill(os.getpid(), 0)\n",
    "backend/uses_writes.py": "from backend import writes\n",
    "backend/broken.py": "import a_module_that_does_not_exist\n",
    "backend/asks_tmp.py": "import tempfile\nWHERE = tempfile.gettempdir()\n",
    "backend/heavy/__init__.py": "from backend.heavy import model\n",
    "backend/heavy/model.py": "import torch\n",
    "backend/heavy/light.py": "VALUE = 1\n",
    "backend/typed.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import torch\n"
                        "if __name__ == '__main__':\n    import transformers\n",
}


def test_the_probe_reports_each_kind_of_effect_and_refuses_the_dangerous_ones(tmp_path):
    root = ratchet.write_tree(tmp_path / "tree", _PACKAGE)
    names = ["backend.clean", "backend.makes_dir", "backend.writes", "backend.opens_db", "backend.dials",
             "backend.spawns", "backend.threads", "backend.signals", "backend.uses_writes", "backend.broken",
             "backend.asks_tmp"]
    got = run_probes(root, names, tmp_path / "work")
    kinds = {name: sorted(offences(root, name, got[name])) for name in names}
    assert kinds["backend.clean"] == [] and not got["backend.clean"]["error"]
    assert kinds["backend.makes_dir"] == ["mkdir | backend/makes_dir.py"]
    assert kinds["backend.writes"] == ["open-for-write | backend/writes.py"]
    assert kinds["backend.opens_db"] == ["database | backend/opens_db.py"]
    assert kinds["backend.uses_writes"] == ["open-for-write | backend/writes.py"]      # the origin, not the importer
    for name, kind in (("backend.dials", "socket"), ("backend.spawns", "process"),
                       ("backend.threads", "thread"), ("backend.signals", "signal")):
        assert kinds[name] == [f"{kind} | backend/{name.split('.')[1]}.py"]
        assert "refused by the import probe" in got[name]["error"], got[name]
    assert kinds["backend.broken"] == [] and "ModuleNotFoundError" in got["backend.broken"]["error"]
    # the standard library's own test that the temporary directory is writable is not the module's doing
    assert kinds["backend.asks_tmp"] == [] and not got["backend.asks_tmp"]["error"]
    assert {e["event"] for e in got["backend.asks_tmp"]["ignored"]} == {"open", "os.remove"}
    # nothing was written outside the directories handed to the children
    assert (tmp_path / "work" / "m1" / "tmp" / "made").is_dir()
    assert (tmp_path / "work" / "m2" / "tmp" / "f").is_file()


def test_modules_that_load_torch_are_left_out_and_main_is_never_probed(tmp_path):
    root = ratchet.write_tree(tmp_path, _PACKAGE)
    assert left_out(root) == {
        "backend.heavy": "loads torch through backend/heavy/model.py",
        "backend.heavy.light": "loads torch through backend/heavy/model.py",
        "backend.heavy.model": "loads torch through backend/heavy/model.py",
    }
    probed = probed_modules(root)
    assert "backend.main" not in probed and "backend.typed" in probed and "backend.helper" in probed
    assert import_chain(root, "backend.uses_writes") == ("backend/__init__.py", "backend/uses_writes.py", "backend/writes.py")


def test_the_xfail_mark_follows_the_baseline(tmp_path):
    root = ratchet.write_tree(tmp_path, _PACKAGE)
    baseline = ratchet.Found({"open-for-write | backend/writes.py": 1})
    assert known_offenders(root, "backend.uses_writes", baseline) == ["backend/writes.py"]
    assert known_offenders(root, "backend.clean", baseline) == []
    assert known_offenders(root, "backend.uses_writes", ratchet.Found()) == []


def test_a_new_origin_and_a_repaired_origin_both_fail(tmp_path):
    root = ratchet.write_tree(tmp_path / "tree", _PACKAGE)
    got = run_probes(root, ["backend.writes", "backend.clean"], tmp_path / "work")
    found, sites = collect(root, got)
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("")
    with pytest.raises(AssertionError, match="new violation"):
        ratchet.assert_no_new(found, sites, baseline, WHAT, REGENERATE)
    baseline.write_text("open-for-write | backend/writes.py\nmkdir | backend/clean.py\n")
    ratchet.assert_no_new(found, sites, baseline, WHAT, REGENERATE)
    with pytest.raises(AssertionError, match="no longer occur"):
        ratchet.assert_no_stale(found, baseline, WHAT, REGENERATE)


def test_statements_that_run_at_import_are_counted(tmp_path):
    root = ratchet.write_tree(tmp_path, {
        "backend/main.py": "class App:\n    pass\napp = App()\nprint('x')\n",
        "backend/store.py": (
            "import logging, os, re, sqlite3, subprocess, tempfile, threading\nfrom pathlib import Path\n"
            "class Store:\n    def __init__(self):\n        self.rows = []\n"
            "DATA = Path('x')\nPATTERN = re.compile('x')\nlogger = logging.getLogger('x')\n"
            "DATA.mkdir(exist_ok=True)\n"
            "if not logger.handlers:\n    logger.addHandler(logging.NullHandler())\n"
            "try:\n    logger.setLevel(10)\nexcept Exception:\n    pass\n"
            "store = Store()\nother: Store = Store()\n"
            "ROOT = Path(__file__).resolve().parent\nLOCK = threading.Lock()\nMODE = os.environ.get('X', 'y')\n"
            "LATER = lambda: sqlite3.connect('side.db')\nlimit: int\n"
            "_conn = sqlite3.connect('side.db')\n_proc = subprocess.Popen(['true'])\n_file = open('side.txt', 'w')\n"
            "TMP: Path = Path(tempfile.mkdtemp()) / 'x'\n"
            "def later():\n    DATA.mkdir()\n    return Store()\n"
            "if __name__ == '__main__':\n    print(Store())\n"),
    })
    found, _sites = collect_statements(root)
    assert dict(found) == {"backend/store.py | bare-call": 3, "backend/store.py | builds-object": 2,
                           "backend/store.py | assigns-call": 4}


def _regenerate(argv: Sequence[str]) -> int:
    names = probed_modules(ratchet.ROOT)
    with tempfile.TemporaryDirectory(prefix="import_probe_") as work:
        got = run_probes(ratchet.ROOT, names, Path(work))
    found, _sites = collect(ratchet.ROOT, got)
    why = left_out(ratchet.ROOT)
    statements, _s = collect_statements(ratchet.ROOT)
    outputs = [
        (BASELINE, ratchet.render_baseline(BASELINE_HEADER, found, counted=False)),
        (LEFT_OUT, ratchet.render_baseline(LEFT_OUT_HEADER, ratchet.Found({m: 1 for m in why}), counted=False, notes=why)),
        (STATEMENTS, ratchet.render_baseline(STATEMENTS_HEADER, statements)),
    ]
    failed = {m: r["error"] for m, r in got.items() if r["error"]}
    if failed:
        print(f"imports that failed in the probe: {failed}")
    for path, text in outputs:
        same = path.exists() and path.read_text(encoding="utf-8") == text
        if "--regenerate" in argv:
            path.write_text(text, encoding="utf-8")
            print(f"wrote {path}")
        else:
            print(f"{path.name}: {'unchanged' if same else 'would change'}")
    print(ratchet.SIGN_OFF if "--regenerate" in argv else "Pass --regenerate to rewrite the files.")
    return 0


if __name__ == "__main__":
    sys.exit(_regenerate(sys.argv[1:]))
