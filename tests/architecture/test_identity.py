"""
Pins: principle P1 of the restructure design, "keep the identities other programs match on":
the import name `backend`, the ASGI target `backend.main:app`, the unit name `rapidalert`, the
container names `rapidalert_vllm_<i>` and the black-box entry `python3 -m backend.services.blackbox`.
What can be asserted today is asserted from source text (nothing from backend is imported, no
command is run): backend/main.py defines `app` at module level, and the unit file, the launcher,
the guards and the matchers in the watchdog and the black box name these identities.

There is no golden file: the expected texts are the table IDENTITIES below, written down from
the files they are read from. A row is changed only together with every program that matches
on the identity, in a commit that carries the owner's sign-off.

Relied on by: step 12 (launcher in Python ends in the same uvicorn command), steps 16 to 24
(packaged unit and host add-ons keep the names), step 36 (black-box entry point stays as a shim
while the legacy unit exists). The part of P1 that needs `rapidalert serve --print-exec` and the
packaged unit is added by steps 12 and 17.
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import List, Tuple

from . import ratchet

UVICORN_CMD = ('UVICORN_CMD=(python3 -m uvicorn backend.main:app --host 0.0.0.0 --port "${DASHBOARD_PORT}" '
               '--loop asyncio --timeout-graceful-shutdown 2 --log-level info)')
BACKEND_PGREP = r"BACKEND_PGREP='^python3 -m uvicorn backend\.main:app '"

# (file, how, text, who matches on it)
#   line:  a line of the file, comments excluded, equals the text after stripping
#   has:   a line of the file, comments excluded, contains the text
#   str:   a string literal of the Python file equals the text
#   part:  a string literal (or a literal part of an f-string) of the Python file contains the text
IDENTITIES: List[Tuple[str, str, str, str]] = [
    ("run.sh", "line", UVICORN_CMD, "the service command line: watchdog rule B, black box, the three pgrep patterns"),
    ("run.sh", "line", BACKEND_PGREP, "run.sh finds an older backend by its exact command line"),
    ("stop.sh", "line", BACKEND_PGREP, "stop.sh finds the backend by its exact command line"),
    ("scripts/recreate_gpu_slice.sh", "line", BACKEND_PGREP, "the slice script finds the backend"),
    ("run.sh", "has", "systemctl stop rapidalert", "the launcher stops the unit by name"),
    ("stop.sh", "has", "systemctl stop rapidalert", "stop.sh stops the unit by name"),
    ("stop.sh", "has", "docker stop rapidalert_vllm_0 rapidalert_vllm_1", "stop.sh --all names the containers"),
    ("rapidalert.service", "line", "[Service]", "the unit file itself (its name is the unit name)"),
    ("scripts/setup_autostart.sh", "has", "/etc/systemd/system/rapidalert.service", "the unit is installed under this name"),
    ("scripts/autostart_wrapper.sh", "has", "systemctl is-active --quiet rapidalert", "the desktop wrapper asks for the unit"),
    ("scripts/rapidalert-thermal-guard.sh", "line", "SERVICE=rapidalert", "the thermal guard stops and starts the unit"),
    ("scripts/rapidalert-thermal-guard.sh", "line", 'CONTAINERS="rapidalert_vllm_0 rapidalert_vllm_1"',
     "the thermal guard stops and starts the containers"),
    ("scripts/rapidalert-boot-guard.sh", "has", "systemctl restart rapidalert", "the boot guard restarts the unit"),
    ("scripts/setup_always_on.sh", "line", "ExecStart=/usr/bin/python3 -m backend.services.blackbox",
     "the black-box unit runs the recorder by module name"),
    ("scripts/start_vllm.sh", "line", 'CNAME="rapidalert_vllm_${i}"', "the container name is derived here"),
    ("backend/services/blackbox.py", "str", "uvicorn backend.main:app", "the black box records the backend by this text"),
    ("backend/services/watchdog.py", "str", "uvicorn", "watchdog kill rule B"),
    ("backend/services/watchdog.py", "str", "backend.main:", "watchdog kill rule B"),
    ("backend/services/watchdog.py", "str", "run.sh", "watchdog kill rule C"),
    ("backend/services/watchdog.py", "part", "rapidalert_vllm_", "the container supervisor derives the name"),
    ("backend/services/container_manager.py", "part", "rapidalert_vllm_", "the container manager derives the name"),
    ("backend/services/vlm_client.py", "part", "rapidalert_vllm_", "the model pool derives the name"),
    ("backend/main.py", "part", "rapidalert_vllm_", "the container status route derives the name"),
]


def _strings(path: Path) -> List[str]:
    """The strings of the code; a docstring is not code and names nothing."""
    tree = ratchet.parse(path)
    docstrings = {id(node) for node in ratchet.docstring_nodes(tree)}
    return [node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings]


def missing(root: Path) -> List[str]:
    """The rows of IDENTITIES that the tree does not show."""
    out: List[str] = []
    for file, how, text, who in IDENTITIES:
        path = root / file
        if not path.is_file():
            out.append(f"{file}: the file is missing ({who})")
            continue
        if how in ("line", "has"):
            lines = [line.strip() for _number, line in ratchet.code_lines(path)]
            ok = text in lines if how == "line" else any(text in line for line in lines)
        else:
            strings = _strings(path)
            ok = text in strings if how == "str" else any(text in s for s in strings)
        if not ok:
            out.append(f"{file}: no longer shows `{text}` ({who})")
    return out


def app_definitions(root: Path) -> List[int]:
    """Line numbers of the module-level statements of backend/main.py that bind the name `app`."""
    lines: List[int] = []
    for node in ratchet.parse(root / "backend" / "main.py").body:
        targets = node.targets if isinstance(node, ast.Assign) else \
            [node.target] if isinstance(node, ast.AnnAssign) and node.value is not None else []
        if any(isinstance(t, ast.Name) and t.id == "app" for t in targets):
            lines.append(node.lineno)
    return lines


def unit_exec_start(root: Path) -> List[str]:
    return [line.strip().split("=", 1)[1] for _n, line in ratchet.code_lines(root / "rapidalert.service")
            if line.strip().startswith("ExecStart=")]


# ── The pins on this checkout ───────────────────────────────────────

def test_the_import_name_is_backend():
    assert (ratchet.ROOT / "backend" / "__init__.py").is_file()
    assert (ratchet.ROOT / "backend" / "main.py").is_file()


def test_backend_main_defines_app_once_at_module_level():
    assert len(app_definitions(ratchet.ROOT)) == 1, (
        "backend/main.py must bind `app` exactly once at module level: the unit, the watchdog and the "
        "black box match on `backend.main:app`")


def test_the_unit_file_is_named_rapidalert_and_starts_the_launcher():
    starts = unit_exec_start(ratchet.ROOT)
    assert len(starts) == 1 and starts[0].endswith("/run.sh"), starts


def test_the_black_box_module_can_be_run_by_name():
    tree = ratchet.parse(ratchet.ROOT / "backend" / "services" / "blackbox.py")
    guards = [node for node in tree.body if isinstance(node, ast.If)
              and ast.unparse(node.test).replace('"', "'") == "__name__ == '__main__'"]
    assert len(guards) == 1, "`python3 -m backend.services.blackbox` is what the black-box unit runs"


def test_every_identity_is_still_named():
    gone = missing(ratchet.ROOT)
    assert not gone, "identities other programs match on (P1) have changed:\n  " + "\n  ".join(gone)


# ── Proof that the pins bite (a synthetic tree built from the table) ─

def _tree(root: Path) -> Path:
    files = {}
    for file, how, text, _who in IDENTITIES:
        if file.endswith(".py"):
            line = f"x = {text!r}\n" if how == "str" else f"name = f{(text + '{index}')!r}\n"
        else:
            line = f"{text}\n" if how == "line" else f"if true; then {text}; fi\n"
        files[file] = files.get(file, "") + line
    files["backend/main.py"] += "app = object()\n"
    files["rapidalert.service"] += "ExecStart=/opt/product/run.sh\n"
    return ratchet.write_tree(root, files)


def test_a_tree_that_names_every_identity_passes(tmp_path):
    tree = _tree(tmp_path)
    assert missing(tree) == []
    assert len(app_definitions(tree)) == 1
    assert unit_exec_start(tree) == ["/opt/product/run.sh"]


def test_a_renamed_identity_is_reported(tmp_path):
    for number, (file, _how, text, _who) in enumerate(IDENTITIES):
        tree = _tree(tmp_path / str(number))
        target = tree / file
        changed = target.read_text().replace(text, text.replace("rapidalert", "product").replace("backend", "server")
                                             .replace("uvicorn", "hypercorn").replace("run.sh", "start.sh")
                                             .replace("[Service]", "[Unit]"))
        assert changed != target.read_text(), text
        target.write_text(changed)
        assert any(entry.startswith(f"{file}:") for entry in missing(tree)), (file, text)


def test_an_identity_that_is_only_in_a_comment_does_not_count(tmp_path):
    tree = _tree(tmp_path)
    (tree / "stop.sh").write_text("\n".join("# " + line for line in (tree / "stop.sh").read_text().splitlines()) + "\n")
    assert len([entry for entry in missing(tree) if entry.startswith("stop.sh:")]) == 3


def test_an_identity_that_is_only_in_a_docstring_does_not_count(tmp_path):
    tree = _tree(tmp_path)
    for file in sorted({file for file, how, _text, _who in IDENTITIES if how in ("str", "part")}):
        rows = len([row for row in IDENTITIES if row[0] == file])
        target = tree / file
        target.write_text("def f():\n    " + repr(target.read_text()) + "\n    return 1\n")
        assert len([entry for entry in missing(tree) if entry.startswith(f"{file}:")]) == rows, file


def test_a_renamed_or_doubled_app_is_reported(tmp_path):
    tree = _tree(tmp_path)
    main = tree / "backend" / "main.py"
    original = main.read_text()
    main.write_text(original.replace("app = object()", "application = object()"))
    assert app_definitions(tree) == []
    main.write_text(original.replace("app = object()", "def build():\n    app = object()\n    return app\n"))
    assert app_definitions(tree) == []
    main.write_text(original + "app = object()\n")
    assert len(app_definitions(tree)) == 2
