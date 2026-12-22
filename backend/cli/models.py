"""`python3 -m backend.cli models ensure [--dry-run] [--replace-mismatched]`

The container part of run.sh in Python: for each configured model server one decision, printed as
one line, then carried out. The decision table is tests/golden/ensure_table.json (run.sh today),
with ONE change, and a running container is never removed:

  state of instance i                                    action (default)          run.sh today
  answers with the configured model                      leave alone               leave
  answers with another model, or a name that cannot      leave alone and report    remove and start
    be read
  silent, running, started less than 600 s ago           leave alone               leave
  silent, running, started 600 s ago or longer           leave alone               leave
  silent, exited or dead (docker: not running)           remove and start          remove and start
  silent, no such container                              start                     start
  silent, state cannot be read                           leave alone and report    (start)
  index >= vllm_instances, running or unreadable         leave alone and report    remove
  index >= vllm_instances, not running                   remove                    remove

--replace-mismatched restores run.sh's removal of a container that answers with another model and
of a running container whose index is no longer configured (the unit does not use it).
--dry-run reads (GET /v1/models, container list and state) and prints, and changes nothing.

Exit status 1 when the settings hold an unusable instance count or port, when the container list
cannot be read, when a state cannot be read, or when the start script fails (run.sh stops at a
failing start: the remaining instances are not looked at). Otherwise 0.

Everything that reaches the host goes through one runner object (backend/platform/thor/runner.py);
the container commands are in backend/platform/thor/model_runtime.py.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from backend.core import paths
from backend.platform.thor import model_runtime as rt

# run.sh's own values (tests/golden/ensure_table.json)
DEFAULT_MODEL = "Qwen/Qwen3-VL-4B-Instruct"      # VLLM_MODEL when the settings do not say
DEFAULT_INSTANCES = 1
DEFAULT_PORT_START = 8000
BOOT_GRACE_SEC = 600
REPLACE_PAUSE_SEC = 2                             # the `sleep 2` after removing a mismatched server

LEAVE = "leave"
LEAVE_AND_REPORT = "leave_and_report"
REMOVE_AND_START = "remove_and_start"
START = "start"
REMOVE = "remove"
ACTION_TEXT = {LEAVE: "leave alone", LEAVE_AND_REPORT: "leave alone and report",
               REMOVE_AND_START: "remove and start", START: "start", REMOVE: "remove"}


@dataclass(frozen=True)
class Facts:
    answers: bool
    served_model: str = ""
    container: Optional[str] = None       # only when it does not answer: running | not_running | missing | unknown
    age: Optional[int] = None             # only for a running container that does not answer
    note: str = ""


@dataclass(frozen=True)
class Decision:
    row: str
    action: str
    reason: str


# ── settings, read as run.sh reads them ─────────────────────────────

def settings_path() -> Path:
    return paths.config_dir() / "system.json"


def read_settings(path: Path) -> Any:
    """The parsed file, or None when it is not a readable JSON file (run.sh then uses its defaults)."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def setting(d: Any, key: str, default: Any) -> str:
    """print(d.get(key, default)) of run.sh, with the default when that fails."""
    try:
        return str(d.get(key, default))
    except Exception:
        return str(default)


def endpoint_model(d: Any, index: int) -> str:
    """vllm_endpoints[i].model, or vllm_model when the list is shorter, or run.sh's VLLM_MODEL
    when that read fails."""
    try:
        eps = d.get("vllm_endpoints", [])
        return str(eps[index]["model"] if index < len(eps) else d.get("vllm_model"))
    except Exception:
        return setting(d, "vllm_model", DEFAULT_MODEL)


def _count(text: str, what: str) -> int:
    if not re.fullmatch(r"\s*\d+\s*", text):
        raise ValueError(f"{what} is {text!r}, not a whole number")
    return int(text)


# ── the decision table ──────────────────────────────────────────────

def decide(facts: Facts, configured: str, replace_mismatched: bool = False) -> Decision:
    if facts.answers:
        if facts.served_model == configured:
            return Decision("answers_with_configured_model", LEAVE,
                            f"answers with the configured model {configured!r}")
        shown = repr(facts.served_model) if facts.served_model else "a model name that cannot be read"
        if replace_mismatched:
            return Decision("answers_with_another_model", REMOVE_AND_START,
                            f"answers with {shown} instead of {configured!r}; replaced (--replace-mismatched)")
        return Decision("answers_with_another_model", LEAVE_AND_REPORT,
                        f"answers with {shown} instead of {configured!r}; not replaced "
                        "(remove it by hand, or run with --replace-mismatched)")
    if facts.container == rt.RUNNING:
        if facts.age is not None and facts.age < BOOT_GRACE_SEC:
            return Decision("running_and_young", LEAVE, f"running, still loading its model ({facts.age} s since start)")
        return Decision("running_old_and_silent", LEAVE,
                        f"running but has not answered for {facts.age} s; restart it by hand")
    if facts.container == rt.NOT_RUNNING:
        return Decision("exited_or_dead", REMOVE_AND_START, "not running (exited or dead)")
    if facts.container == rt.MISSING:
        return Decision("missing", START, "no such container")
    return Decision("state_unknown", LEAVE_AND_REPORT, f"its state cannot be read ({facts.note}); nothing done")


def decide_obsolete(state: str, replace_mismatched: bool = False) -> Decision:
    """A container whose index is no longer configured."""
    if replace_mismatched:
        return Decision("index_no_longer_configured", REMOVE, f"{state}; removed (--replace-mismatched)")
    if state in (rt.NOT_RUNNING, rt.MISSING):
        return Decision("index_no_longer_configured", REMOVE, state.replace("_", " "))
    return Decision("index_no_longer_configured", LEAVE_AND_REPORT,
                    f"{state.replace('_', ' ')}; not removed (remove it by hand, or run with --replace-mismatched)")


def _may_remove(facts: Facts, replace_mismatched: bool) -> bool:
    """The last check before a removal: never a container that answers, runs or cannot be read,
    unless the owner asked for run.sh's old behaviour."""
    return replace_mismatched or (not facts.answers and facts.container in (rt.NOT_RUNNING, rt.MISSING))


# ── ensure ──────────────────────────────────────────────────────────

def ensure(runtime: "rt.ModelRuntime", settings_file: Path, *, dry_run: bool = False,
           replace_mismatched: bool = False, out: Callable[[str], None] = print) -> int:
    prefix = "[dry run] " if dry_run else ""
    d = read_settings(settings_file)
    if d is None:
        out(f"{prefix}settings {settings_file} cannot be read; run.sh's defaults are used")
    if dry_run:
        out("[dry run] nothing is removed or started")
    if setting(d, "auto_start_vllm", True).lower() != "true":
        out(f"{prefix}model containers are not managed here (auto_start_vllm is not true)")
        return 0
    try:
        instances = _count(setting(d, "vllm_instances", DEFAULT_INSTANCES), "vllm_instances")
        port_start = _count(setting(d, "vllm_port_start", DEFAULT_PORT_START), "vllm_port_start")
    except ValueError as exc:
        out(f"{prefix}refused: {exc}; nothing done")
        return 1

    try:
        names = runtime.names()
    except rt.RuntimeUnavailable as exc:
        out(f"{prefix}refused: {exc}; nothing done")
        return 1
    status = 0
    for name in names:
        tail = re.search(r"[0-9]*$", name).group(0)
        if not tail or int(tail) < instances:
            continue
        state, note = runtime.state(name)
        decision = decide_obsolete(state, replace_mismatched)
        out(f"{prefix}{name} (index {int(tail)} >= vllm_instances {instances}): "
            f"{ACTION_TEXT[decision.action]} - {decision.reason}" + (f" [{note}]" if note else ""))
        if decision.action == REMOVE and not dry_run:
            if not (replace_mismatched or state in (rt.NOT_RUNNING, rt.MISSING)):
                raise AssertionError(f"refusing to remove {name} in state {state}")
            runtime.remove(name)

    for index in range(instances):
        port = port_start + index
        name = rt.container_name(index)
        configured = endpoint_model(d, index)
        answers, served = runtime.served_model(port)
        facts = Facts(answers=answers, served_model=served)
        if not answers:
            container, note = runtime.state(name)
            age = runtime.age_seconds(name) if container == rt.RUNNING else None
            facts = Facts(answers=False, container=container, age=age, note=note)
        decision = decide(facts, configured, replace_mismatched)
        out(f"{prefix}instance {index} ({name}, port {port}): {ACTION_TEXT[decision.action]} - {decision.reason}")
        if decision.row == "state_unknown":
            status = 1
        if dry_run or decision.action not in (REMOVE_AND_START, START):
            continue
        if decision.action == REMOVE_AND_START:
            if not _may_remove(facts, replace_mismatched):
                raise AssertionError(f"refusing to remove {name}: {facts}")
            runtime.remove(name)
            if facts.answers:
                runtime.runner.sleep(REPLACE_PAUSE_SEC)
        done = runtime.start(index)
        if done.returncode != 0:
            said = (done.stderr or "").strip()
            out(f"instance {index} ({name}): the start script failed (exit {done.returncode})"
                + (f": {said[-500:]}" if said else "") + "; the remaining instances are not looked at")
            return 1
        out(f"instance {index} ({name}): started")
    return status


# ── command line ────────────────────────────────────────────────────

USAGE = """python3 -m backend.cli models ensure [--dry-run] [--replace-mismatched]"""


def main(argv: Optional[List[str]] = None, runner: Any = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] in (["-h"], ["--help"]):
        print(__doc__)
        return 0
    if argv[:1] != ["ensure"]:
        print(f"usage: {USAGE}", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(prog="python3 -m backend.cli models ensure")
    parser.add_argument("--dry-run", action="store_true", help="read and print the decisions; change nothing")
    parser.add_argument("--replace-mismatched", action="store_true",
                        help="run.sh's old behaviour: remove a running container that serves another model "
                             "or whose index is no longer configured")
    args = parser.parse_args(argv[1:])
    if runner is None:
        from backend.platform.thor.runner import HostRunner
        runner = HostRunner()
    return ensure(rt.ModelRuntime(runner), settings_path(), dry_run=args.dry_run,
                  replace_mismatched=args.replace_mismatched)
