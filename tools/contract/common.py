"""
Helpers shared by the contract extractors. Standard library only.

Everything is found BY CONTENT (a class name, a constant name, a call name), never by
line number and never by file path where it can be avoided, so that a later step that
moves code to another file leaves the extracted data, and with it the golden, unchanged.
"""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

REPO_ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = Path("tests") / "golden"
ENTRY_MODULE = "backend/main.py"          # the file that holds the `app` object (run as backend.main:app)

FunctionNode = Union[ast.FunctionDef, ast.AsyncFunctionDef]


class ContractError(RuntimeError):
    """The source no longer has the form the extractor understands: extend the extractor on purpose."""


# ── reading source ────────────────────────────────────────────────

_PARSE_CACHE: Dict[str, ast.Module] = {}


def parse(path: Path) -> ast.Module:
    """
    The syntax tree of one file. Cached by the TEXT of the file, not by its name or its
    change time: a file that was rewritten is read again, and the same text is parsed once
    however many copies of the tree are read. Callers must not change the tree they get.
    """
    data = path.read_bytes()
    key = hashlib.sha1(data).hexdigest()
    tree = _PARSE_CACHE.get(key)
    if tree is None:
        tree = ast.parse(data.decode("utf-8"), filename=path.name)
        _PARSE_CACHE[key] = tree
    return tree


def clear_cache() -> None:
    """Forget the parsed files."""
    _PARSE_CACHE.clear()


def backend_files(root: Path) -> List[Path]:
    """Every Python file of the product, in a fixed order."""
    return sorted(p for p in (root / "backend").rglob("*.py") if "__pycache__" not in p.parts)


def rel(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


# ── small syntax helpers ──────────────────────────────────────────

def dotted(node: Optional[ast.AST]) -> Optional[str]:
    """`a.b.c` for a name or attribute chain, None for anything else."""
    parts: List[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def last_segment(node: Optional[ast.AST]) -> Optional[str]:
    name = dotted(node)
    return name.rsplit(".", 1)[-1] if name else None


def literal(node: ast.AST) -> Any:
    """The value of a literal, with tuples as lists (JSON has no tuple)."""
    try:
        value = ast.literal_eval(node)
    except (ValueError, SyntaxError) as exc:
        raise ContractError(f"not a literal: {ast.unparse(node)}") from exc
    return _jsonable(value)


def _jsonable(value: Any) -> Any:
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return value


def is_literal(node: ast.AST) -> bool:
    try:
        ast.literal_eval(node)
        return True
    except (ValueError, SyntaxError):
        return False


def const_str(node: Optional[ast.AST]) -> Optional[str]:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def dict_keys(node: ast.Dict) -> List[str]:
    """The constant text keys of a dict literal, in source order (a `**spread` has no key)."""
    return [k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]


def keyword(call: ast.Call, name: str) -> Optional[ast.AST]:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def functions_in(node: ast.AST) -> Iterator[FunctionNode]:
    for child in ast.walk(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield child


def statements(body: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    """
    The statements of a body in source order, looking inside if / try / with / for / while
    blocks but never inside a function or a class (those run later, or not at all).
    """
    for stmt in body:
        yield stmt
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for field in ("body", "orelse", "finalbody"):
            inner = getattr(stmt, field, None)
            if isinstance(inner, list) and inner and isinstance(inner[0], ast.stmt):
                yield from statements(inner)
        for handler in getattr(stmt, "handlers", []) or []:
            yield from statements(handler.body)


# ── finding things by name anywhere in backend/ ───────────────────

def _top_level_names(tree: ast.Module) -> Iterator[Tuple[str, ast.AST]]:
    for stmt in tree.body:
        if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            yield stmt.name, stmt
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    yield target.id, stmt
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            yield stmt.target.id, stmt


def find_top_level(root: Path, name: str, kind: type = ast.AST) -> Tuple[Path, ast.AST]:
    """
    The one top-level definition called `name` in backend/ (a class, a function or an
    assignment). Fails when there is none or more than one: then nobody can say which
    value is the one in force, and that has to be decided by a person.
    """
    found = [(path, node) for path in backend_files(root)
             for found_name, node in _top_level_names(parse(path))
             if found_name == name and isinstance(node, kind)]
    if len(found) != 1:
        where = ", ".join(rel(root, p) for p, _ in found) or "nowhere"
        raise ContractError(f"`{name}` must be defined at top level exactly once in backend/; found in: {where}")
    return found[0]


def find_class(root: Path, name: str) -> Tuple[Path, ast.ClassDef]:
    path, node = find_top_level(root, name, ast.ClassDef)
    return path, node  # type: ignore[return-value]


def method(cls: ast.ClassDef, name: str) -> FunctionNode:
    for stmt in cls.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == name:
            return stmt
    raise ContractError(f"class {cls.name} has no method {name}")


def assigned_value(stmt: ast.AST) -> ast.AST:
    if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
        return stmt.value
    raise ContractError("not an assignment with a value")


def exactly_one(items: List[Any], what: str) -> Any:
    if len(items) != 1:
        raise ContractError(f"expected exactly one {what}, found {len(items)}")
    return items[0]


# ── golden files ──────────────────────────────────────────────────

def to_json(data: Any, width: int = 240) -> str:
    """
    JSON a person can read and review: a list or object that fits on one line stays on
    one line (one route per line), anything longer is opened up. Key order is kept.
    """
    def render(value: Any, indent: int) -> str:
        flat = json.dumps(value, ensure_ascii=True)
        if not isinstance(value, (dict, list)) or not value or len(flat) + indent <= width:
            return flat
        pad, inner = " " * indent, " " * (indent + 2)
        if isinstance(value, dict):
            rows = [f"{inner}{json.dumps(str(k))}: {render(v, indent + 2)}" for k, v in value.items()]
            return "{\n" + ",\n".join(rows) + "\n" + pad + "}"
        if all(not isinstance(v, (dict, list)) for v in value):
            # A long list of plain values (key names): filled lines instead of one value per line.
            rows, line = [], inner
            for position, item in enumerate(value):
                piece = json.dumps(item, ensure_ascii=True) + ("," if position < len(value) - 1 else "")
                if len(line) + len(piece) > width and line.strip():
                    rows.append(line.rstrip())
                    line = inner
                line += piece + " "
            rows.append(line.rstrip())
            return "[\n" + "\n".join(rows) + "\n" + pad + "]"
        rows = [inner + render(v, indent + 2) for v in value]
        return "[\n" + ",\n".join(rows) + "\n" + pad + "]"

    return render(data, 0) + "\n"


def golden_path(root: Path, name: str) -> Path:
    return root / GOLDEN_DIR / f"{name}.json"


def read_golden(root: Path, name: str) -> Any:
    return json.loads(golden_path(root, name).read_text(encoding="utf-8"))
