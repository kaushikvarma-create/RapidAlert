"""
Pins: the import rules of the target layout (principle P2 and "DEPENDENCY ENFORCEMENT" of the
restructure design), checked on today's tree in ratchet mode. Every .py under backend/ is read
with the ast module (nothing from backend is imported); each import, also one inside a function
and a literal importlib.import_module / __import__, becomes an edge `file -> module`; the edge is
judged by the table in layers.py. import_baseline.txt lists today's violating edges.

The test fails on a violating edge that is not in the baseline AND on a baseline line that no
longer occurs, so the baseline can only shrink; it is empty at step 37.

Relied on by: every step that moves code (5 to 37); step 37 requires the empty baseline.

Regenerate on purpose (from the checkout root):
    python3 -m tests.architecture.test_import_rules --regenerate
A baseline may change only in a commit that carries the owner's sign-off.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Dict, List, Tuple

from . import layers, ratchet

BASELINE = ratchet.HERE / "import_baseline.txt"
REGENERATE = "python3 -m tests.architecture.test_import_rules --regenerate"
WHAT = "import rules (P2)"
HEADER = (
    "Today's imports that break the rules of tests/architecture/layers.py: `file -> imported module`.",
    "The text after the two spaces and the hash is the rule that is broken (a comment).",
    "test_import_rules.py fails on an edge that is not listed and on a listed edge that is gone:",
    "this file only shrinks and is empty at step 37.",
    f"Rewritten with: {REGENERATE}",
    ratchet.SIGN_OFF,
)
DYNAMIC = "<import of a name that is not a literal>"


def _imports(tree: ast.Module, module: str, is_package: bool):
    """Yield (line, inside_function, base module, imported names or None, is_dynamic_unknown)."""
    def walk(node: ast.AST, inside: bool):
        for child in ast.iter_child_nodes(node):
            deeper = inside or isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
            if isinstance(child, ast.Import):
                for alias in child.names:
                    yield child.lineno, inside, alias.name, None, False
            elif isinstance(child, ast.ImportFrom):
                base = child.module or ""
                if child.level:
                    package = module.split(".") if is_package else module.split(".")[:-1]
                    package = package[:len(package) - (child.level - 1)] if child.level > 1 else package
                    base = ".".join(package + ([child.module] if child.module else []))
                yield child.lineno, inside, base, [alias.name for alias in child.names], False
            elif isinstance(child, ast.Call):
                func = child.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name in ("import_module", "__import__") and child.args:
                    arg = child.args[0]
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        yield child.lineno, inside, arg.value, None, False
                    else:
                        yield child.lineno, inside, "", None, True
            yield from walk(child, deeper)
    yield from walk(tree, False)


def collect_edges(root: Path) -> Tuple[Dict[str, str], ratchet.Sites, List[str]]:
    """({violating edge: reason}, where each was seen, files that have no place in the layout)."""
    reasons: Dict[str, str] = {}
    sites: ratchet.Sites = {}
    unmapped: List[str] = []

    def bad(src: str, target: str, why: str, line: int) -> None:
        edge = f"{src} -> {target}"
        reasons.setdefault(edge, why)
        sites.setdefault(edge, []).append(f"{src}:{line}")

    for file in ratchet.python_files(root, ("backend",)):
        src = ratchet.rel(root, file)
        src_pkg = layers.package_of(src)
        if src_pkg is None:
            unmapped.append(src)
            continue
        module, is_package = ratchet.module_name(src)
        for line, inside, base, names, unknown in _imports(ratchet.parse(file), module, is_package):
            if unknown:
                bad(src, DYNAMIC, "an import that cannot be checked", line)
                continue
            top = base.split(".")[0]
            if top != "backend":
                why = layers.why_third_party_forbidden(src, src_pkg, top)
                if why:
                    bad(src, top, why, line)
                continue
            # `from backend.core import env` names a module; `from backend.core import ROOT_DIR` does not
            targets = []
            for name in names or [None]:
                sub = f"{base}.{name}" if name and name != "*" else None
                targets.append(sub if sub and ratchet.module_file(root, sub) else base)
            for target in dict.fromkeys(targets):
                target_file = ratchet.module_file(root, target)
                dst_pkg = layers.package_of(target_file) if target_file else None
                why = layers.why_forbidden(src, src_pkg, dst_pkg, inside)
                if why:
                    bad(src, target, why, line)
    return reasons, sites, sorted(unmapped)


def collect(root: Path) -> Tuple[ratchet.Found, ratchet.Sites]:
    reasons, sites, _unmapped = collect_edges(root)
    return ratchet.Found({edge: 1 for edge in reasons}), sites


def _notes(root: Path) -> Dict[str, str]:
    return collect_edges(root)[0]


# ── The gate on this checkout ───────────────────────────────────────

def test_every_backend_file_has_a_place_in_the_layout():
    _reasons, _sites, unmapped = collect_edges(ratchet.ROOT)
    assert not unmapped, (
        "files under backend/ that tests/architecture/layers.py does not map to a package of the target "
        f"layout: {unmapped}. Put the file into a package of the layout, or add it to the table together "
        "with the design.")


def test_services_table_lists_only_files_that_exist():
    here = {p.name for p in (ratchet.ROOT / "backend" / "services").glob("*.py")} \
        if (ratchet.ROOT / "backend" / "services").is_dir() else set()
    gone = sorted(set(layers.SERVICES_TODAY) - here)
    assert not gone, (
        f"layers.SERVICES_TODAY names files that are no longer in backend/services/: {gone}. "
        "Delete the entries: the table only shrinks.")


def test_layer_table_is_consistent():
    known = set(layers.PACKAGES)
    assert set(layers.MAY_IMPORT) == known
    for package, allowed in layers.MAY_IMPORT.items():
        assert not ratchet.unknown_names(allowed, known), package
        assert "main" not in allowed, f"{package}: nothing imports backend.main"
    assert not ratchet.unknown_names(layers.SERVICES_TODAY.values(), known)
    assert not ratchet.unknown_names(layers.CLI_INSIDE_FUNCTION, known)


def test_no_new_violating_import():
    found, sites = collect(ratchet.ROOT)
    ratchet.assert_no_new(found, sites, BASELINE, WHAT, REGENERATE)


def test_baseline_has_no_line_that_no_longer_occurs():
    found, _sites = collect(ratchet.ROOT)
    ratchet.assert_no_stale(found, BASELINE, WHAT, REGENERATE)


# ── Proof that the rules bite (a synthetic tree, no product code) ───

_CLEAN = {
    "backend/__init__.py": "__version__ = '0'\n",
    "backend/main.py": "from backend.app.factory import create_app\napp = create_app()\n",
    "backend/app/__init__.py": "",
    "backend/app/factory.py": "from fastapi import FastAPI\nfrom backend.pipeline import stage\nfrom backend.ingest import router\n"
                              "def create_app():\n    return FastAPI()\n",
    "backend/core/__init__.py": "",
    "backend/core/paths.py": "import os\n",
    "backend/contracts/__init__.py": "import dataclasses\n",
    "backend/pipeline/__init__.py": "",
    "backend/pipeline/stage.py": "from backend.core import paths\nfrom backend.contracts import Alert\nfrom . import policy\n",
    "backend/pipeline/policy.py": "",
    "backend/ingest/__init__.py": "",
    "backend/ingest/router.py": "from fastapi import APIRouter\nfrom backend.schemas import CameraBody\n",
    "backend/schemas/__init__.py": "import pydantic\n",
    "backend/trigger/__init__.py": "",
    "backend/trigger/dino.py": "import torch\nfrom transformers import AutoModel\n",
    "backend/platform/__init__.py": "",
    "backend/platform/thor/__init__.py": "",
    "backend/platform/thor/video.py": "def f():\n    import gi\n",
    "backend/cli/__init__.py": "",
    "backend/cli/notify.py": "from backend.core import paths\nfrom backend.platform import thor\n"
                             "def run():\n    from backend.outputs.mail import mailer\n",
    "backend/outputs/__init__.py": "",
    "backend/outputs/mail/__init__.py": "",
    "backend/outputs/mail/mailer.py": "from backend.core import paths\n",
    "backend/outputs/whatsapp/__init__.py": "",
    "backend/scanner/__init__.py": "from .models import Device\n",
    "backend/scanner/models.py": "import requests\n",
    "backend/scanner/api.py": "from fastapi import APIRouter\nfrom backend.scanner import models\n",
}


def _edges(tmp_path: Path, extra: Dict[str, str]) -> Dict[str, str]:
    ratchet.write_tree(tmp_path, {**_CLEAN, **extra})
    reasons, _sites, unmapped = collect_edges(tmp_path)
    assert not unmapped, unmapped
    return reasons


def test_a_tree_in_the_target_layout_has_no_violation(tmp_path):
    assert _edges(tmp_path, {}) == {}


_PLANTED = [
    # (file, source, the edge that must be reported)
    ("backend/pipeline/policy.py", "from backend.ingest import router\n", "backend/pipeline/policy.py -> backend.ingest.router"),
    ("backend/pipeline/policy.py", "def f():\n    import backend.trigger.dino\n", "backend/pipeline/policy.py -> backend.trigger.dino"),
    ("backend/pipeline/policy.py", "import importlib\nm = importlib.import_module('backend.ingest.router')\n",
     "backend/pipeline/policy.py -> backend.ingest.router"),
    ("backend/pipeline/policy.py", "import importlib\nm = importlib.import_module(name)\n", f"backend/pipeline/policy.py -> {DYNAMIC}"),
    ("backend/pipeline/policy.py", "from ..ingest import router\n", "backend/pipeline/policy.py -> backend.ingest.router"),
    ("backend/pipeline/policy.py", "from fastapi import APIRouter\n", "backend/pipeline/policy.py -> fastapi"),
    ("backend/pipeline/policy.py", "import torch\n", "backend/pipeline/policy.py -> torch"),
    ("backend/pipeline/policy.py", "from gi.repository import Gst\n", "backend/pipeline/policy.py -> gi"),
    ("backend/pipeline/policy.py", "from backend.main import app\n", "backend/pipeline/policy.py -> backend.main"),
    ("backend/pipeline/policy.py", "from backend.schemas import CameraBody\n", "backend/pipeline/policy.py -> backend.schemas"),
    ("backend/pipeline/policy.py", "from backend.nowhere import thing\n", "backend/pipeline/policy.py -> backend.nowhere"),
    ("backend/core/paths.py", "from backend.contracts import Alert\n", "backend/core/paths.py -> backend.contracts"),
    ("backend/core/paths.py", "from backend.pipeline import stage\n", "backend/core/paths.py -> backend.pipeline.stage"),
    ("backend/contracts/__init__.py", "import pydantic\n", "backend/contracts/__init__.py -> pydantic"),
    ("backend/contracts/__init__.py", "from backend.core import paths\n", "backend/contracts/__init__.py -> backend.core.paths"),
    ("backend/scanner/models.py", "from backend.core import paths\n", "backend/scanner/models.py -> backend.core.paths"),
    ("backend/scanner/models.py", "from fastapi import APIRouter\n", "backend/scanner/models.py -> fastapi"),
    ("backend/outputs/mail/mailer.py", "import backend.outputs.whatsapp\n", "backend/outputs/mail/mailer.py -> backend.outputs.whatsapp"),
    ("backend/cli/notify.py", "from backend.outputs.mail import mailer\n", "backend/cli/notify.py -> backend.outputs.mail.mailer"),
    ("backend/cli/notify.py", "def run():\n    from backend.pipeline import stage\n", "backend/cli/notify.py -> backend.pipeline.stage"),
    ("backend/platform/thor/video.py", "from backend.ingest import router\n", "backend/platform/thor/video.py -> backend.ingest.router"),
    ("backend/__init__.py", "from backend.core import paths\n", "backend/__init__.py -> backend.core.paths"),
    ("backend/main.py", "from backend.pipeline import stage\napp = None\n", "backend/main.py -> backend.pipeline.stage"),
    ("backend/app/factory.py", "import backend.main\n", "backend/app/factory.py -> backend.main"),
]


def test_each_rule_reports_a_planted_violation(tmp_path):
    for number, (file, source, edge) in enumerate(_PLANTED):
        reasons = _edges(tmp_path / str(number), {file: source})
        assert edge in reasons, f"planted `{source.strip()}` in {file}: expected {edge}, got {sorted(reasons)}"


def test_a_file_outside_the_layout_is_reported(tmp_path):
    ratchet.write_tree(tmp_path, {**_CLEAN, "backend/helpers.py": "", "backend/services/new_thing.py": ""})
    assert collect_edges(tmp_path)[2] == ["backend/helpers.py", "backend/services/new_thing.py"]


def test_the_ratchet_fails_both_ways(tmp_path):
    import pytest
    baseline = tmp_path / "baseline.txt"
    found = ratchet.Found({"a.py -> x": 1, "b.py -> y": 1})
    sites = {"a.py -> x": ["a.py:1"], "b.py -> y": ["b.py:2"]}
    baseline.write_text(ratchet.render_baseline(HEADER, found, counted=False, notes={"a.py -> x": "why"}))
    ratchet.assert_no_new(found, sites, baseline, WHAT, REGENERATE)
    ratchet.assert_no_stale(found, baseline, WHAT, REGENERATE)
    grown = ratchet.Found({**found, "c.py -> z": 1})
    with pytest.raises(AssertionError, match="new violation"):
        ratchet.assert_no_new(grown, {**sites, "c.py -> z": ["c.py:3"]}, baseline, WHAT, REGENERATE)
    shrunk = ratchet.Found({"a.py -> x": 1})
    with pytest.raises(AssertionError, match="no longer occur"):
        ratchet.assert_no_stale(shrunk, baseline, WHAT, REGENERATE)


if __name__ == "__main__":
    sys.exit(ratchet.regenerate_main(sys.argv[1:], collect, BASELINE, HEADER, counted=False, notes=_notes))
