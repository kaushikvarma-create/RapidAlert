"""The package lock (packaging/lock) and the script that writes it.

The script reads the running backend, so the tests here use only its pure parts and the
two files as committed. packaging/ has no __init__.py on purpose: with one it would hide
the installed `packaging` distribution that the script itself needs.
"""
import importlib.util
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LOCK_DIR = REPO / "packaging" / "lock"


def _script():
    spec = importlib.util.spec_from_file_location("write_lock", LOCK_DIR / "write_lock.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _rows(name):
    return [l for l in (LOCK_DIR / name).read_text().splitlines() if l and not l.startswith("#")]


def test_packaging_is_not_a_python_package():
    assert not (REPO / "packaging" / "__init__.py").exists()


def test_lock_rows_are_exact_pins_sorted_and_unique():
    rows = _rows("requirements.lock")
    assert rows, "the lock is empty"
    names = []
    for row in rows:
        match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.!+_-]*)", row)
        assert match, f"not an exact pin: {row!r}"
        names.append(re.sub(r"[-_.]+", "-", match.group(1)).lower())
    assert names == sorted(names)
    assert len(names) == len(set(names))


def test_what_the_backend_cannot_start_without_is_pinned():
    names = {row.split("==")[0].lower() for row in _rows("requirements.lock")}
    assert {"fastapi", "uvicorn", "aiohttp", "numpy", "torch", "transformers"} <= names
    # run.sh starts uvicorn with --loop asyncio; a uvloop in the package would be dead weight
    # and, without that flag, a different event loop.
    assert "uvloop" not in names


def test_apt_rows_name_a_package_a_version_and_what_it_gives():
    rows = _rows("apt-python.txt")
    assert rows
    for row in rows:
        package, version, provides = (part.strip() for part in row.split("|"))
        assert package.startswith("python3-") and version and version != "?" and provides


def test_nothing_from_this_machine_is_in_the_lock_files():
    for name in ("requirements.lock", "apt-python.txt"):
        text = (LOCK_DIR / name).read_text()
        assert "/home/" not in text and "file://" not in text


def test_imports_inside_functions_count_and_the_standard_library_does_not(tmp_path):
    (tmp_path / "a.py").write_text(
        "import os, json\nimport numpy.linalg\nfrom backend.core import paths\n"
        "from . import sibling\n"
        "def later():\n    from PIL import Image\n    import redis.asyncio as r\n")
    assert _script().imported_top_levels(tmp_path) == {"numpy", "PIL", "redis"}


def test_top_level_of_a_mapped_file():
    script = _script()
    base = "/usr/lib/python3/dist-packages/"
    assert script.top_level_of(base + "scipy/linalg/_fblas.cpython-312-aarch64-linux-gnu.so") == "scipy"
    assert script.top_level_of(base + "_brotli.cpython-312-aarch64-linux-gnu.so") == "_brotli"


def test_the_report_is_refused_inside_the_repository_before_anything_is_read(monkeypatch):
    import pytest
    script = _script()
    monkeypatch.setattr(script, "find_backend_pid", lambda: pytest.fail("looked for the backend"))
    monkeypatch.setattr(script, "collect", lambda *a, **k: pytest.fail("read the backend"))
    with pytest.raises(SystemExit, match="outside the repository"):
        script.main(["--report", str(REPO / "report.json")])
    assert not (REPO / "report.json").exists()
