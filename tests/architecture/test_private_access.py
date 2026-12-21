"""
Pins: principle P7 of the restructure design, "no private reach across packages": no
`other._name` outside the package that defines `_name`. Read with the ast module from backend/
and scripts/*.py (nothing from backend is imported). private_access_allowlist.txt lists today's
reaches as `file | expression | count`; the test fails on a reach that is not listed (or occurs
more often) AND on a listed reach that is gone, so the list only shrinks.

What counts as a reach: `x._name`, `getattr/hasattr/setattr/delattr(x, "_name")` and
`from backend.<module> import _name` (also written as a relative import), where x is not self,
cls or super(), is not a module of the standard library or of a third party, and `_name` is
defined in the file's own future package (tests/architecture/layers.py) and in no other; a
script is a package of its own. A name that another package defines as well (`_lock`,
`_running`) is excused only on an object the same file built from one of its own classes.
The test files are not scanned: the characterisation tests of step 3 reach into private names on
purpose and the design keeps "the test files" on the list to the end.

Relied on by: step 25 (public accessors; the list shrinks to nothing for backend/ and scripts/),
steps 26 to 37 (no new reach while code moves).

Regenerate on purpose (from the checkout root):
    python3 -m tests.architecture.test_private_access --regenerate
An allow-list may change only in a commit that carries the owner's sign-off.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from . import layers, ratchet

ALLOWLIST = ratchet.HERE / "private_access_allowlist.txt"
REGENERATE = "python3 -m tests.architecture.test_private_access --regenerate"
WHAT = "private access across packages (P7)"
SCOPE = ("backend", "scripts")
HEADER = (
    "Today's reaches into another package's private names: `file | expression | count`.",
    "Scanned: backend/ and scripts/*.py. Not scanned: tests/ (see test_private_access.py).",
    "test_private_access.py fails on a reach that is not listed and on a listed reach that is gone:",
    "this file only shrinks.",
    f"Rewritten with: {REGENERATE}",
    ratchet.SIGN_OFF,
)
_ATTR_CALLS = ("getattr", "hasattr", "setattr", "delattr")
_PUBLIC_BY_CONVENTION = {"_asdict", "_replace", "_fields", "_make", "_field_defaults"}   # namedtuple


def _is_private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__") and name not in _PUBLIC_BY_CONVENTION


def _defined_private(tree: ast.AST) -> Set[str]:
    names: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) \
                and isinstance(node.value, ast.Name) and node.value.id in ("self", "cls"):
            names.add(node.attr)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
    return {name for name in names if _is_private(name)}


def _foreign_names(tree: ast.AST) -> Set[str]:
    """Names this file binds to modules or objects that do not come from backend."""
    out: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] != "backend":
                    out.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and not node.level:
            if (node.module or "").split(".")[0] != "backend":
                out.update(alias.asname or alias.name for alias in node.names)
    return out


def _root_name(node: ast.AST) -> Optional[str]:
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call, ast.Starred)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else None


def _is_own_object(base: ast.AST) -> bool:
    if isinstance(base, ast.Name) and base.id in ("self", "cls"):
        return True
    return isinstance(base, ast.Call) and isinstance(base.func, ast.Name) and base.func.id == "super"


def _own_instances(tree: ast.AST) -> Set[str]:
    """Names this file binds to a new object of a class the file defines (`box = BlackBox()`)."""
    classes = {node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
    out: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) \
                and isinstance(node.value.func, ast.Name) and node.value.func.id in classes:
            out.update(target.id for target in node.targets if isinstance(target, ast.Name))
    return out


def _import_base(path: str, node: ast.ImportFrom) -> str:
    """The module a `from ... import` names, a relative one resolved against the importing file."""
    if not node.level:
        return node.module or ""
    module, is_package = ratchet.module_name(path)
    package = module.split(".") if is_package else module.split(".")[:-1]
    package = package[:len(package) - (node.level - 1)] if node.level > 1 else package
    return ".".join(package + ([node.module] if node.module else []))


def _group(path: str) -> str:
    """Files that may share private names: the future package; a script or an unmapped file alone."""
    package = layers.package_of(path) if path.startswith("backend/") else None
    return package or path


def collect(root: Path) -> Tuple[ratchet.Found, ratchet.Sites]:
    files = [f for f in ratchet.python_files(root, SCOPE)
             if ratchet.rel(root, f).startswith("backend/") or f.parent == root / "scripts"]
    trees: Dict[str, ast.Module] = {ratchet.rel(root, f): ratchet.parse(f) for f in files}
    own: Dict[str, Set[str]] = {}
    definers: Dict[str, Set[str]] = {}               # private name -> the groups that define it
    for path, tree in trees.items():
        names = _defined_private(tree)
        own.setdefault(_group(path), set()).update(names)
        for name in names:
            definers.setdefault(name, set()).add(_group(path))

    found: ratchet.Found = ratchet.Found()
    sites: ratchet.Sites = {}
    for path, tree in trees.items():
        mine, foreign, built_here = own[_group(path)], _foreign_names(tree), _own_instances(tree)

        def reach(base: ast.AST, name: str, line: int) -> None:
            if not _is_private(name) or _is_own_object(base):
                return
            if name in mine and (len(definers[name]) == 1
                                 or (isinstance(base, ast.Name) and base.id in built_here)):
                return
            if _root_name(base) in foreign:
                return
            ratchet.note(found, sites, ratchet.key(path, f"{ast.unparse(base)}.{name}"), f"{path}:{line}")

        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                reach(node.value, node.attr, node.lineno)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _ATTR_CALLS \
                    and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) \
                    and isinstance(node.args[1].value, str):
                reach(node.args[0], node.args[1].value, node.lineno)
            elif isinstance(node, ast.ImportFrom) and _import_base(path, node).split(".")[0] == "backend":
                module = _import_base(path, node)
                target = module.replace(".", "/")
                target_file = next((c for c in (f"{target}.py", f"{target}/__init__.py") if (root / c).is_file()), "")
                same_package = bool(target_file) and _group(target_file) == _group(path)
                for alias in node.names:
                    if _is_private(alias.name) and not same_package:
                        ratchet.note(found, sites, ratchet.key(path, f"import {module}.{alias.name}"),
                                     f"{path}:{node.lineno}")
    return found, sites


# ── The gate on this checkout ───────────────────────────────────────

def test_no_new_private_reach():
    found, sites = collect(ratchet.ROOT)
    ratchet.assert_no_new(found, sites, ALLOWLIST, WHAT, REGENERATE)


def test_allowlist_has_no_line_that_no_longer_occurs():
    found, _sites = collect(ratchet.ROOT)
    ratchet.assert_no_stale(found, ALLOWLIST, WHAT, REGENERATE)


# ── Proof that the rule bites (a synthetic tree, no product code) ───

_TREE = {
    "backend/__init__.py": "",
    "backend/main.py": "from backend.pipeline.scheduler import Scheduler\nscheduler = Scheduler()\napp = None\n",
    "backend/pipeline/__init__.py": "",
    "backend/pipeline/scheduler.py": (
        "import sys\n"
        "class Scheduler:\n"
        "    def __init__(self):\n"
        "        self._queue = []\n"
        "        self._lock = None\n"
        "    def _drain(self):\n"
        "        return sys._getframe(0), super()._drain(), self._queue\n"
    ),
    "backend/pipeline/stage.py": ("from .scheduler import _tick\n"
                                  "def run(scheduler):\n    return scheduler._queue, scheduler._drain()\n"),
    "backend/ingest/__init__.py": "",
    # `_lock` is a name of two packages: here it is used on an object this file built itself
    "backend/ingest/registry.py": (
        "class Registry:\n"
        "    def __init__(self):\n"
        "        self._lock = None\n"
        "def _open():\n    return 1\n"
        "registry = Registry()\nstate = registry._lock\n"),
    "scripts/tool.py": "import os\n\ndef _helper():\n    return os._exit\n\nvalue = _helper()\n",
}


def _keys(tmp_path: Path, extra: Dict[str, str]) -> List[str]:
    ratchet.write_tree(tmp_path, {**_TREE, **extra})
    return sorted(collect(tmp_path)[0])


def test_access_inside_the_defining_package_is_not_a_reach(tmp_path):
    assert _keys(tmp_path, {}) == []


def test_each_form_of_reach_is_reported(tmp_path):
    planted = {
        "backend/main.py": (
            "from backend.pipeline.scheduler import Scheduler, _secret\n"
            "scheduler = Scheduler()\n"
            "a = scheduler._queue\n"
            "b = scheduler._queue\n"
            "c = getattr(scheduler, '_lock', None)\n"
            "d = scheduler.inner._drain()\n"
            "app = None\n"),
        "scripts/tool.py": "from backend.pipeline import scheduler\nx = scheduler.Scheduler()._queue\n",
    }
    ratchet.write_tree(tmp_path, {**_TREE, **planted})
    found, _sites = collect(tmp_path)
    assert dict(found) == {
        "backend/main.py | import backend.pipeline.scheduler._secret": 1,
        "backend/main.py | scheduler._queue": 2,
        "backend/main.py | scheduler._lock": 1,
        "backend/main.py | scheduler.inner._drain": 1,
        "scripts/tool.py | scheduler.Scheduler()._queue": 1,
    }


def test_a_name_that_two_packages_define_and_a_relative_import_are_reported(tmp_path):
    planted = {
        "backend/pipeline/stage.py": (
            "from .scheduler import _tick\n"
            "from ..ingest.registry import _open\n"
            "def run(scheduler, registry):\n"
            "    return scheduler._queue, registry._lock, scheduler._lock\n"),
    }
    ratchet.write_tree(tmp_path, {**_TREE, **planted})
    found, _sites = collect(tmp_path)
    assert dict(found) == {
        "backend/pipeline/stage.py | import backend.ingest.registry._open": 1,
        "backend/pipeline/stage.py | registry._lock": 1,
        # the spelling cannot tell whose object it is: a shared name counts on every object not built here
        "backend/pipeline/stage.py | scheduler._lock": 1,
    }


def test_one_more_use_of_a_listed_reach_fails(tmp_path):
    import pytest
    allow = tmp_path / "allow.txt"
    allow.write_text("backend/main.py | scheduler._queue | 2\n")
    sites = {"backend/main.py | scheduler._queue": ["backend/main.py:3"]}
    ratchet.assert_no_new(ratchet.Found({"backend/main.py | scheduler._queue": 2}), sites, allow, WHAT, REGENERATE)
    with pytest.raises(AssertionError, match="new violation"):
        ratchet.assert_no_new(ratchet.Found({"backend/main.py | scheduler._queue": 3}), sites, allow, WHAT, REGENERATE)
    with pytest.raises(AssertionError, match="no longer occur"):
        ratchet.assert_no_stale(ratchet.Found({"backend/main.py | scheduler._queue": 1}), allow, WHAT, REGENERATE)


if __name__ == "__main__":
    sys.exit(ratchet.regenerate_main(sys.argv[1:], collect, ALLOWLIST, HEADER))
