"""
The key names the backend writes into its small state files, read from the writer code.

  system_state.json              run state: decides at the next start between clean restart, crash and power loss
  diagnostics_state.json         which start the boot report was already mailed for
  service_requests_pending.json  service requests kept for a resend
  watchdog_incidents.json        open model-container incidents

A file written by one build is read by the next (and by the previous one after a rollback),
so the key names are a contract. The table RULES says where each record is built TODAY
(class, method, variable). The labels on the left are what the golden holds: when a later
step renames a class or a method, RULES is edited and the golden stays as it is, except for
`writer_methods`: per state file, the names of the methods of its class(es) that write a file
(WRITE_CALLS, or a call of such a method of the same class). RULES reads the writers it names;
that list is what makes a NEW writer show up as a difference.

Key names only, never a value. Nothing is imported and nothing is run.
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict, Iterator, List, Sequence, Set, Tuple

from .common import (
    REPO_ROOT, ContractError, FunctionNode, backend_files, const_str, dict_keys, dotted, find_class, method, parse,
)

# (state file, label in the golden, class, method or "*" for every method, what to read there)
#   sink    keys of the dict literals handed to this call (json.dump({...}), self._write_pending([... {...}]))
#   var     keys of `var = {...}` and of `var["key"] = ...`
#   tuple   text constants of the tuple `tuple = ("a", "b")`: keys copied one by one when present
#   dropped text constants compared with `!=` in the method: keys left out when the file is written
RULES: Sequence[Tuple[str, str, str, str, Dict[str, str]]] = (
    ("system_state.json", "written_at_start", "WatchdogEmailer", "check_and_alert_prior_crash", {"sink": "json.dump"}),
    ("system_state.json", "heartbeat", "WatchdogEmailer", "heartbeat_tick", {"var": "state"}),
    ("system_state.json", "clean_shutdown", "WatchdogEmailer", "mark_clean_shutdown", {"var": "state"}),
    ("diagnostics_state.json", "state", "Diagnostics", "*", {"var": "state"}),
    ("service_requests_pending.json", "entry", "ServiceRequestNotifier", "_keep", {"sink": "_write_pending"}),
    ("service_requests_pending.json", "entry.alert", "ServiceRequestNotifier", "_keep",
     {"var": "kept", "tuple": "fields"}),
    ("service_requests_pending.json", "entry_marks", "ServiceRequestNotifier", "*", {"var": "item"}),
    ("watchdog_incidents.json", "incident", "SystemWatchdog", "*", {"var": "inc"}),
    ("watchdog_incidents.json", "incident_not_saved", "SystemWatchdog", "_save_incidents", {"dropped": "!="}),
)


WRITE_CALLS = ("json.dump", "atomic_write_json", "write_text")


def _writer_methods(cls: ast.ClassDef) -> Set[str]:
    """Methods that write a file themselves, and methods that call one of those on `self`."""
    calls = {func.name: {dotted(node.func) or "" for node in ast.walk(func) if isinstance(node, ast.Call)}
             for func in _functions(cls, "*")}
    direct = {name for name, called in calls.items() if any(c.endswith(WRITE_CALLS) for c in called)}
    return direct | {name for name, called in calls.items() if called & {f"self.{d}" for d in direct}}


def _functions(cls: ast.ClassDef, name: str) -> List[FunctionNode]:
    if name == "*":
        return [s for s in cls.body if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return [method(cls, name)]


def _outer_dicts(node: ast.AST) -> Iterator[ast.Dict]:
    """Dict literals that are not inside another dict literal."""
    if isinstance(node, ast.Dict):
        yield node
        return
    for child in ast.iter_child_nodes(node):
        yield from _outer_dicts(child)


def _sink_keys(funcs: Sequence[FunctionNode], sink: str) -> Set[str]:
    keys: Set[str] = set()
    for func in funcs:
        for node in ast.walk(func):
            if isinstance(node, ast.Call) and (dotted(node.func) or "").endswith(sink):
                for arg in node.args:
                    for literal in _outer_dicts(arg):
                        keys.update(dict_keys(literal))
    return keys


def _literal_keys(funcs: Sequence[FunctionNode], var: str) -> Set[str]:
    keys: Set[str] = set()
    for func in funcs:
        for node in ast.walk(func):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
                if any(isinstance(t, ast.Name) and t.id == var for t in node.targets):
                    keys.update(dict_keys(node.value))
    return keys


def _stored_keys(funcs: Sequence[FunctionNode], var: str) -> Set[str]:
    keys: Set[str] = set()
    for func in funcs:
        for node in ast.walk(func):
            targets: List[ast.AST] = []
            if isinstance(node, ast.Assign):
                # `count = item["unanswered"] = ...` has two targets
                targets = list(node.targets)
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]
            for target in targets:
                if (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)
                        and target.value.id == var and const_str(target.slice) is not None):
                    keys.add(const_str(target.slice))                    # type: ignore[arg-type]
    return keys


def _tuple_strings(funcs: Sequence[FunctionNode], var: str) -> Set[str]:
    for func in funcs:
        for node in ast.walk(func):
            if (isinstance(node, ast.Assign) and isinstance(node.value, (ast.Tuple, ast.List))
                    and any(isinstance(t, ast.Name) and t.id == var for t in node.targets)):
                return {const_str(e) for e in node.value.elts if const_str(e) is not None}   # type: ignore[misc]
    raise ContractError(f"no tuple of key names called `{var}` found")


def _dropped(funcs: Sequence[FunctionNode]) -> Set[str]:
    keys: Set[str] = set()
    for func in funcs:
        for node in ast.walk(func):
            if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.NotEq):
                for side in (node.left, node.comparators[0]):
                    if const_str(side) is not None:
                        keys.add(const_str(side))                        # type: ignore[arg-type]
    return keys


def _file_names_in_source(root: Path) -> Set[str]:
    """Every text constant of backend/ that looks like a JSON file name (one pass over the source)."""
    return {node.value for path in backend_files(root) for node in ast.walk(parse(path))
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.endswith(".json")}


def extract_state_file_keys(root: Path = REPO_ROOT) -> Dict[str, Any]:
    result: Dict[str, Dict[str, Any]] = {}
    writers: Dict[str, Set[str]] = {}
    named_in_source = _file_names_in_source(root)
    for file_name, label, class_name, method_name, what in RULES:
        if file_name not in result:
            if file_name not in named_in_source:
                raise ContractError(f"the file name {file_name} no longer occurs in backend/")
            result[file_name] = {}
        _path, cls = find_class(root, class_name)
        writers.setdefault(file_name, set()).update(_writer_methods(cls))
        funcs = _functions(cls, method_name)
        record: Dict[str, List[str]] = {}
        if "sink" in what:
            record["keys"] = sorted(_sink_keys(funcs, what["sink"]))
        if "var" in what:
            literal, stored = _literal_keys(funcs, what["var"]), _stored_keys(funcs, what["var"])
            if literal:
                record["keys"] = sorted(literal | set(record.get("keys", [])))
            if stored:
                record["keys_set_later"] = sorted(stored)
        if "tuple" in what:
            record["keys_copied_if_present"] = sorted(_tuple_strings(funcs, what["tuple"]))
        if "dropped" in what:
            record["keys"] = sorted(_dropped(funcs))
        if not any(record.values()):
            raise ContractError(f"{class_name}.{method_name}: nothing found for `{label}` of {file_name}; "
                                "the writer has changed form, edit RULES on purpose")
        result[file_name][label] = record
    for file_name, names in writers.items():
        result[file_name]["writer_methods"] = sorted(names)
    return result
