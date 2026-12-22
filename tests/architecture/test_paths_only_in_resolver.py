"""
Pins: principle P4 of the restructure design, "paths come from one resolver": `__file__`, the
working directory, '/home/', relative 'config/' or 'data/' literals and the other ways of
deriving a location appear only in backend/core/paths.py. Every .py under backend/ is read with
the ast module (nothing from backend is imported). paths_allowlist.txt lists today's offenders
as `file | kind | count`; the test fails on a finding that is not listed (or occurs more often)
AND on a listed finding that is gone, so the list only shrinks.

Kinds (docstrings and comments are not looked at):
  __file__              the name __file__
  cwd                   os.getcwd, os.getcwdb, os.chdir, Path.cwd
  home-literal          a string that contains '/home/'
  home-lookup           the home directory asked for: expanduser, Path.home(), the HOME variable
  argv0                 sys.argv[0]: the location of the program that was started
  relative-dir-literal  a string that names config/, data/ or logs/ relative to nothing, or one of
                        the tree's directory names used to build a path (Path("data"), x / "scripts")
                        or given to a file-system call (os.makedirs("data"), open("./logs"))
  absolute-literal      a string that starts with an installed location (/run/, /var/, /etc/, ...)
  parent-chain          .parent.parent, .parents[n] or dirname(dirname(...)): a location found by
                        walking up from another
  root-name             the names ROOT_DIR and BACKEND_DIR (the checkout root handed around)

Relied on by: step 6 (one path resolver) and step 7; later steps must not add a derivation.

Regenerate on purpose (from the checkout root):
    python3 -m tests.architecture.test_paths_only_in_resolver --regenerate
An allow-list may change only in a commit that carries the owner's sign-off.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from typing import Tuple

from . import ratchet

ALLOWLIST = ratchet.HERE / "paths_allowlist.txt"
REGENERATE = "python3 -m tests.architecture.test_paths_only_in_resolver --regenerate"
WHAT = "paths only in the resolver (P4)"
RESOLVER = "backend/core/paths.py"
HEADER = (
    "Today's path derivations outside backend/core/paths.py: `file | kind | count`.",
    "The kinds are explained at the top of test_paths_only_in_resolver.py.",
    "The test fails on a finding that is not listed and on a listed finding that is gone:",
    "this file only shrinks.",
    f"Rewritten with: {REGENERATE}",
    ratchet.SIGN_OFF,
)

_CWD = {"getcwd", "getcwdb", "chdir", "cwd"}
_ROOT_NAMES = {"ROOT_DIR", "BACKEND_DIR"}
_RELATIVE = re.compile(r"(?<![\w/.\-])(?:config|data|logs)/")
_TREE_DIRS = {"config", "data", "logs", "scripts", "stream", "frontend"}
_ABSOLUTE = re.compile(r"^/(?:run|var|etc|opt|tmp|usr|srv|root|mnt|media)/")
_PATH_BUILDERS = {"Path", "PurePath", "PosixPath", "join"}
# calls that take a location; a bare tree directory name handed to one is relative to the working directory
_FS_CALLS = {"makedirs", "mkdir", "open", "listdir", "scandir", "walk", "exists", "isdir", "isfile", "getsize",
             "rmtree", "rmdir", "unlink", "chdir", "glob", "abspath", "realpath", "copyfile", "copytree", "copy2"}


def _called(node: ast.Call) -> str:
    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _is_text(node: ast.AST, text: str) -> bool:
    return isinstance(node, ast.Constant) and node.value == text


def _asks_home_variable(node: ast.AST) -> bool:
    """os.environ['HOME'], os.environ.get('HOME'), os.getenv('HOME')"""
    if isinstance(node, ast.Subscript):
        return ast.unparse(node.value).endswith("environ") and _is_text(node.slice, "HOME")
    if isinstance(node, ast.Call) and node.args and _is_text(node.args[0], "HOME"):
        func = node.func
        return _called(node) == "getenv" or (isinstance(func, ast.Attribute) and func.attr == "get"
                                              and ast.unparse(func.value).endswith("environ"))
    return False


def _path_context_strings(tree: ast.AST) -> set:
    """ids of the string constants that are an operand of `/` or an argument of Path(...), join(...)
    or a file-system call."""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            operands = [node.left, node.right]
        elif isinstance(node, ast.Call):
            operands = list(node.args) if _called(node) in _PATH_BUILDERS | _FS_CALLS else []
        else:
            continue
        out.update(id(op) for op in operands if isinstance(op, ast.Constant) and isinstance(op.value, str))
    return out


def collect(root: Path) -> Tuple[ratchet.Found, ratchet.Sites]:
    found: ratchet.Found = ratchet.Found()
    sites: ratchet.Sites = {}
    for file in ratchet.python_files(root, ("backend",)):
        path = ratchet.rel(root, file)
        if path == RESOLVER:
            continue
        tree = ratchet.parse(file)
        docstrings = {id(node) for node in ratchet.docstring_nodes(tree)}
        in_path = _path_context_strings(tree)

        def hit(kind: str, node: ast.AST) -> None:
            ratchet.note(found, sites, ratchet.key(path, kind), f"{path}:{node.lineno}")

        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                if node.id == "__file__":
                    hit("__file__", node)
                elif node.id in _ROOT_NAMES:
                    hit("root-name", node)
                elif node.id == "expanduser":
                    hit("home-lookup", node)
            elif isinstance(node, ast.alias):
                if node.name in _ROOT_NAMES:
                    hit("root-name", node)
            elif isinstance(node, (ast.Call, ast.Subscript)):
                if _asks_home_variable(node):
                    hit("home-lookup", node)
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "home":
                    hit("home-lookup", node)
                elif isinstance(node, ast.Call) and _called(node) == "dirname" and node.args \
                        and isinstance(node.args[0], ast.Call) and _called(node.args[0]) == "dirname":
                    hit("parent-chain", node)
                elif isinstance(node, ast.Subscript) and ast.unparse(node.value) == "sys.argv" \
                        and isinstance(node.slice, ast.Constant) and node.slice.value == 0:
                    hit("argv0", node)
            elif isinstance(node, ast.Attribute):
                if node.attr in _CWD:
                    hit("cwd", node)
                elif node.attr == "expanduser":
                    hit("home-lookup", node)
                elif node.attr == "parents":
                    hit("parent-chain", node)
                elif node.attr == "parent" and isinstance(node.value, ast.Attribute) and node.value.attr == "parent":
                    hit("parent-chain", node)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                text = node.value
                if "/home/" in text:
                    hit("home-literal", node)
                if _RELATIVE.search(text) or (id(node) in in_path and text.strip("./") in _TREE_DIRS):
                    hit("relative-dir-literal", node)
                if _ABSOLUTE.match(text):
                    hit("absolute-literal", node)
    return found, sites


# ── The gate on this checkout ───────────────────────────────────────

def test_no_new_path_derivation():
    found, sites = collect(ratchet.ROOT)
    ratchet.assert_no_new(found, sites, ALLOWLIST, WHAT, REGENERATE)


def test_allowlist_has_no_line_that_no_longer_occurs():
    found, _sites = collect(ratchet.ROOT)
    ratchet.assert_no_stale(found, ALLOWLIST, WHAT, REGENERATE)


# ── Proof that the rule bites (a synthetic tree, no product code) ───

_CLEAN = {
    "backend/core/paths.py": (
        "import os\nfrom pathlib import Path\n"
        "ROOT_DIR = Path(__file__).resolve().parent.parent.parent\n"
        "home = '/home/someone'\ncwd = os.getcwd()\nconfig_dir = ROOT_DIR / 'config'\nrun_dir = '/run/product'\n"),
    "backend/ops/metrics.py": (
        '"""Reads data/ and config/system.json under /home/ (a docstring is not code)."""\n'
        "from backend.core import paths\n"
        "# Path(__file__).parent.parent in a comment is not code\n"
        "import os, sys\n"
        "def f(row, run):\n"
        "    argv = row.words\n"
        "    run('docker', 'logs'), row.get('data'), os.environ.get('LANG'), sys.argv[1], argv[0], os.path.dirname(row.name)\n"
        "    return paths.data_dir / row['data'], {'config': 1, 'logs': 2}, row.parent\n"),
}

_PLANTED = [
    ("here = __file__\n", "__file__"),
    ("import os\nhere = os.getcwd()\n", "cwd"),
    ("from pathlib import Path\nhere = Path.cwd()\n", "cwd"),
    ("log = '/home/someone/product/logs'\n", "home-literal"),
    ("name = 'config/system.json'\n", "relative-dir-literal"),
    ("hint = f'{key} is empty in data/file.json'\n", "relative-dir-literal"),
    ("from pathlib import Path\np = Path('data') / name\n", "relative-dir-literal"),
    ("script = root / 'scripts' / 'start.sh'\n", "relative-dir-literal"),
    ("status = '/run/product-guard.status'\n", "absolute-literal"),
    ("status = f'/var/log/{name}.log'\n", "absolute-literal"),
    ("scripts = config_path.parent.parent / name\n", "parent-chain"),
    ("top = here.parents[2]\n", "parent-chain"),
    ("import os\nhome = os.path.expanduser('~')\n", "home-lookup"),
    ("from pathlib import Path\nhome = Path.home()\n", "home-lookup"),
    ("import os\nhome = os.environ['HOME']\n", "home-lookup"),
    ("import os\nhome = os.environ.get('HOME', '')\n", "home-lookup"),
    ("import os\nhome = os.getenv('HOME')\n", "home-lookup"),
    ("import os\ntop = os.path.dirname(os.path.dirname(os.path.abspath(name)))\n", "parent-chain"),
    ("import os, sys\nhere = os.path.abspath(sys.argv[0])\n", "argv0"),
    ("import os\nos.makedirs('data')\n", "relative-dir-literal"),
    ("import os\nos.makedirs('./data', exist_ok=True)\n", "relative-dir-literal"),
    ("f = open('logs')\n", "relative-dir-literal"),
    ("from backend.core.config import ROOT_DIR\n", "root-name"),
    ("x = str(ROOT_DIR)\n", "root-name"),
]


def test_a_tree_that_uses_the_resolver_is_clean(tmp_path):
    ratchet.write_tree(tmp_path, _CLEAN)
    assert dict(collect(tmp_path)[0]) == {}


def test_each_kind_reports_a_planted_derivation(tmp_path):
    for number, (source, kind) in enumerate(_PLANTED):
        tree = ratchet.write_tree(tmp_path / str(number), {**_CLEAN, "backend/live/streams.py": source})
        found, _sites = collect(tree)
        assert found.get(f"backend/live/streams.py | {kind}", 0) >= 1, (source, dict(found))


def test_one_more_derivation_in_a_listed_file_fails(tmp_path):
    import pytest
    allow = tmp_path / "allow.txt"
    allow.write_text("backend/live/streams.py | __file__ | 1\n")
    tree = ratchet.write_tree(tmp_path / "t", {"backend/live/streams.py": "a = __file__\nb = __file__\n"})
    found, sites = collect(tree)
    with pytest.raises(AssertionError, match="new violation"):
        ratchet.assert_no_new(found, sites, allow, WHAT, REGENERATE)
    with pytest.raises(AssertionError, match="no longer occur"):
        ratchet.assert_no_stale(ratchet.Found(), allow, WHAT, REGENERATE)


if __name__ == "__main__":
    sys.exit(ratchet.regenerate_main(sys.argv[1:], collect, ALLOWLIST, HEADER))
