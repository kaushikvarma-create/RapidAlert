"""
Shared helpers of the architecture gate (tests/architecture/). Standard library only; nothing
from backend is imported, the product code is read as text or through the ast module.

What it holds: the list of files a rule looks at, "code text" (comments and docstrings blanked),
and the ratchet: a rule's findings are compared with a text file of today's known findings. A
finding that is not in the file fails the test (a new violation); a line of the file that no
longer occurs fails the test too (it must be deleted), so the file can only shrink.

File format of a baseline or allow-list: one finding per line, `key` or `key | count`; `#` at the
start of a line and everything after two spaces and a `#` is a comment. A finding never holds
the matched text of a site value, only the file, the rule name and how often it occurs.
"""
from __future__ import annotations

import ast
import io
import tokenize
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent                      # the checkout this file lies in
SIGN_OFF = "A baseline may be rewritten only in a commit that carries the owner's sign-off."

_SKIP_DIRS = {"__pycache__", ".git", "node_modules"}

# key -> count, and key -> the places it was seen ("file:line")
Found = Counter
Sites = Dict[str, List[str]]


# ── Files ────────────────────────────────────────────────────────────

def rel(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def files_under(root: Path, tops: Sequence[str], suffixes: Optional[Sequence[str]] = None) -> List[Path]:
    """Every regular file under the given top entries (a directory or one file), sorted by its
    path; a top entry that does not exist is skipped (packaging/ does not exist yet)."""
    out: List[Path] = []
    for top in tops:
        start = root / top
        if start.is_file():
            candidates: Iterable[Path] = [start]
        elif start.is_dir():
            candidates = (p for p in start.rglob("*") if p.is_file())
        else:
            continue
        for p in candidates:
            if _SKIP_DIRS.intersection(p.relative_to(root).parts):
                continue
            if suffixes is not None and p.suffix not in suffixes:
                continue
            out.append(p)
    return sorted(set(out), key=lambda p: rel(root, p))


def python_files(root: Path, tops: Sequence[str]) -> List[Path]:
    return files_under(root, tops, suffixes=(".py",))


def read_text(path: Path) -> Optional[str]:
    """The file as text, or None for a file that is not text (an image)."""
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def module_name(path: str) -> Tuple[str, bool]:
    """'backend/a/b.py' -> ('backend.a.b', False); a package initialiser -> ('backend.a', True)."""
    parts = path[:-3].split("/")
    if parts[-1] == "__init__":
        return ".".join(parts[:-1]), True
    return ".".join(parts), False


def module_file(root: Path, module: str) -> Optional[str]:
    """The file of a module of this checkout ('backend/a/b.py' or 'backend/a/b/__init__.py'), or None."""
    base = module.replace(".", "/")
    for candidate in (f"{base}.py", f"{base}/__init__.py"):
        if (root / candidate).is_file():
            return candidate
    return None


# ── Code text ────────────────────────────────────────────────────────

def docstring_nodes(tree: ast.AST) -> List[ast.Constant]:
    out: List[ast.Constant] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                    and isinstance(first.value.value, str):
                out.append(first.value)
    return out


def split_lines(text: str) -> List[str]:
    """Lines as Python and the editors count them (str.splitlines also splits at form feeds)."""
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]


def _chars(line: str, byte_offset: int) -> int:
    """ast gives columns in UTF-8 bytes; the lines held here are counted in characters."""
    return len(line.encode("utf-8")[:byte_offset].decode("utf-8", errors="ignore"))


def _blank(lines: List[str], row0: int, col0: int, row1: int, col1: int) -> None:
    """Replace the span (1-based rows, 0-based columns, end exclusive) by spaces."""
    for row in range(row0, row1 + 1):
        if not 1 <= row <= len(lines):
            continue
        line = lines[row - 1]
        start = col0 if row == row0 else 0
        end = col1 if row == row1 else len(line)
        lines[row - 1] = line[:start] + " " * max(0, end - start) + line[end:]


def code_lines(path: Path) -> List[Tuple[int, str]]:
    """(line number, text) of a file with what is not code blanked out.
    Python: comments and docstrings. Everything else: lines whose first character is `#`
    (shell, unit files). The line numbers stay those of the file."""
    text = read_text(path)
    if text is None:
        return []
    lines = split_lines(text)
    if path.suffix == ".py":
        tree = ast.parse(text, filename=str(path))
        for doc in docstring_nodes(tree):
            _blank(lines, doc.lineno, _chars(lines[doc.lineno - 1], doc.col_offset),
                   doc.end_lineno, _chars(lines[doc.end_lineno - 1], doc.end_col_offset))
        raw = text.encode("utf-8")
        for tok in tokenize.tokenize(io.BytesIO(raw).readline):
            if tok.type == tokenize.COMMENT:
                # tokenize counts columns in characters, like the lines held here
                _blank(lines, tok.start[0], tok.start[1], tok.end[0], tok.end[1])
    else:
        for i, line in enumerate(lines):
            if line.lstrip().startswith("#"):
                lines[i] = ""
    return [(i + 1, line) for i, line in enumerate(lines)]


def raw_lines(path: Path) -> List[Tuple[int, str]]:
    text = read_text(path)
    if text is None:
        return []
    return [(i + 1, line) for i, line in enumerate(split_lines(text))]


# ── The ratchet ──────────────────────────────────────────────────────

def key(*fields: str) -> str:
    return " | ".join(fields)


def note(found: Found, sites: Sites, k: str, where: str, times: int = 1) -> None:
    found[k] += times
    sites.setdefault(k, []).append(where)


def load_baseline(path: Path) -> Found:
    out: Found = Counter()
    if not path.exists():
        return out
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("  #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        head, sep, tail = line.rpartition(" | ")
        if sep and tail.isdigit():
            k, count = head, int(tail)
        else:
            k, count = line, 1
        if count < 1:
            raise ValueError(f"{path.name}:{number}: a count below 1 is not a finding")
        if k in out:
            raise ValueError(f"{path.name}:{number}: '{k}' is listed twice")
        out[k] = count
    return out


def render_baseline(header: Sequence[str], found: Found, counted: bool = True,
                    notes: Optional[Dict[str, str]] = None) -> str:
    lines = [f"# {h}" if h else "#" for h in header]
    for k in sorted(found):
        if found[k] < 1:
            continue
        line = f"{k} | {found[k]}" if counted else k
        if notes and notes.get(k):
            line += f"  # {notes[k]}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def new_violations(found: Found, baseline: Found) -> List[str]:
    """Findings that are not in the baseline, or occur more often than it allows."""
    return sorted(k for k, n in found.items() if n > baseline.get(k, 0))


def stale_lines(found: Found, baseline: Found) -> List[str]:
    """Baseline lines that no longer occur, or occur less often than listed."""
    return sorted(k for k, n in baseline.items() if found.get(k, 0) < n)


def _where(sites: Sites, k: str, limit: int = 6) -> str:
    places = sites.get(k, [])
    shown = ", ".join(places[:limit])
    return shown + (f", ... ({len(places)} places)" if len(places) > limit else "")


def assert_no_new(found: Found, sites: Sites, baseline_path: Path, what: str, regenerate: str) -> None:
    baseline = load_baseline(baseline_path)
    new = new_violations(found, baseline)
    if new:
        rows = [f"  + {k}   (now {found[k]}, allowed {baseline.get(k, 0)})  at {_where(sites, k)}" for k in new]
        raise AssertionError(
            f"{what}: {len(new)} new violation(s) that {baseline_path.name} does not allow:\n"
            + "\n".join(rows)
            + f"\nRemove the violation. The list is not meant to grow; it is rewritten with\n  {regenerate}\n{SIGN_OFF}")


def assert_no_stale(found: Found, baseline_path: Path, what: str, regenerate: str) -> None:
    baseline = load_baseline(baseline_path)
    stale = stale_lines(found, baseline)
    if stale:
        rows = [f"  - {k}   (listed {baseline[k]}, now {found.get(k, 0)})" for k in stale]
        raise AssertionError(
            f"{what}: {len(stale)} line(s) of {baseline_path.name} no longer occur. Delete or lower them, "
            f"so that the violation cannot come back:\n" + "\n".join(rows)
            + f"\nThe list is rewritten with\n  {regenerate}\n{SIGN_OFF}")


def regenerate_main(argv: Sequence[str], collect: Callable[[Path], Tuple[Found, Sites]], baseline_path: Path,
                    header: Sequence[str], counted: bool = True,
                    notes: Optional[Callable[[Path], Dict[str, str]]] = None) -> int:
    """`python3 -m tests.architecture.<test module> --regenerate` rewrites the list from the tree;
    without the flag it only prints what would change."""
    found, _sites = collect(ROOT)
    baseline = load_baseline(baseline_path)
    new, stale = new_violations(found, baseline), stale_lines(found, baseline)
    if "--regenerate" not in argv:
        print(f"{baseline_path.name}: {len(new)} new, {len(stale)} no longer occurring "
              f"({sum(found.values())} findings in the tree). Pass --regenerate to rewrite the file.")
        for k in new:
            print(f"  + {k}")
        for k in stale:
            print(f"  - {k}")
        return 1 if (new or stale) else 0
    text = render_baseline(header, found, counted=counted, notes=notes(ROOT) if notes else None)
    baseline_path.write_text(text, encoding="utf-8")
    print(f"wrote {baseline_path} ({len(found)} lines). {SIGN_OFF}")
    return 0


def write_tree(root: Path, files: Dict[str, str]) -> Path:
    """A small synthetic tree for the tests that prove a rule bites."""
    for name, text in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


def unknown_names(names: Iterable[str], known: Set[str]) -> List[str]:
    return sorted(set(names) - known)
