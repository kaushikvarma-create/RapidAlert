"""
The key names of every message the backend sends over the WebSocket, read from source.

Two ways a message leaves:
  direct      `ws.send_json({...})` to the one client that just connected (the `init`
              message, the stream count, the keep-alive ping)
  broadcast   a call of the broadcast function handed to the services
              (`ws_manager.broadcast`, `self.broadcast_fn`, `self._broadcast_fn`, `self.broadcast`)

For each message type (the constant under the key "type") the extractor records the KEY
NAMES only, never a value: the keys of the dict literal, the keys of dict literals inside
it, and, where a value is a local variable built in the same function (`"data": alert`),
the keys that function gives it. A `**spread` is recorded by the name of what is spread.

Every file under backend/ is searched, so a broadcast that moves to another file leaves
the result unchanged. Send calls are found by the NAME of what is called (SENDER). So that a
message cannot leave by a name this reader does not know, two forms are refused with an error:
a call of `send_text` or `send_bytes`, and a dict literal with a constant "type" handed as first
argument to a call of any other name (NOT_A_SEND lists the names that are not a send).
Nothing is imported and nothing is run.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from .common import REPO_ROOT, ContractError, FunctionNode, backend_files, const_str, dotted, last_segment, parse, rel

SENDER = re.compile(r"^(send_json|_?broadcast(_fn|er)?)$")
RAW_SENDERS = ("send_text", "send_bytes")
# A dict with a constant "type" goes to these without being sent over the WebSocket:
#   append   the parts of a model request and of a notifier message (`content.append({"type": "text", ...})`)
NOT_A_SEND = ("append",)
MAX_DEPTH = 4


def _spread_name(node: ast.AST) -> str:
    """What is spread or taken over: the function called, or the name."""
    if isinstance(node, ast.Call):
        return (last_segment(node.func) or ast.unparse(node.func)) + "()"
    return dotted(node) or ast.unparse(node)


class _Shapes:
    def __init__(self, func: Optional[FunctionNode]):
        self.func = func
        self.params: Set[str] = set()
        if func is not None:
            self.params = {a.arg for a in ast.walk(func.args) if isinstance(a, ast.arg)}

    def of_dict(self, node: ast.Dict, depth: int = 0, seen: Optional[Set[str]] = None) -> Dict[str, Any]:
        keys: Set[str] = set()
        spreads: Set[str] = set()
        nested: Dict[str, Any] = {}
        for key, value in zip(node.keys, node.values):
            if key is None:
                spreads.add(_spread_name(value))
                continue
            name = const_str(key)
            if name is None:
                spreads.add(f"<computed key {ast.unparse(key)}>")
                continue
            keys.add(name)
            inner = self.of_value(value, depth + 1, seen)
            if inner is not None:
                nested[name] = inner
        return self._shape(keys, spreads, nested)

    @staticmethod
    def _shape(keys: Set[str], spreads: Set[str], nested: Dict[str, Any]) -> Dict[str, Any]:
        shape: Dict[str, Any] = {"keys": sorted(keys)}
        if spreads:
            shape["spreads"] = sorted(spreads)
        if nested:
            shape["nested"] = {k: nested[k] for k in sorted(nested)}
        return shape

    def of_value(self, node: ast.AST, depth: int = 0, seen: Optional[Set[str]] = None) -> Optional[Dict[str, Any]]:
        if depth > MAX_DEPTH:
            return None
        if isinstance(node, ast.Dict):
            return self.of_dict(node, depth, seen)
        if isinstance(node, ast.Name):
            return self.of_name(node.id, depth, seen or set())
        return None

    def of_name(self, name: str, depth: int, seen: Set[str]) -> Optional[Dict[str, Any]]:
        """
        The keys a local variable gets in this function: from `name = {...}`, `name["k"] = ...`,
        `name.update({...})` and `name.setdefault("k", ...)`. None when the function gives it no
        key (a parameter handed through, a value that is not a dict).
        """
        if self.func is None or name in self.params or name in seen:
            return None
        seen = seen | {name}
        keys: Set[str] = set()
        spreads: Set[str] = set()
        nested: Dict[str, Any] = {}
        known = False

        def take(shape: Dict[str, Any]) -> None:
            keys.update(shape["keys"])
            spreads.update(shape.get("spreads", []))
            nested.update(shape.get("nested", {}))

        for node in ast.walk(self.func):
            targets: List[ast.AST] = []
            value: Optional[ast.AST] = None
            if isinstance(node, ast.Assign):
                targets, value = list(node.targets), node.value
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets, value = [node.target], node.value
            for target in targets:
                if isinstance(target, ast.Name) and target.id == name and value is not None:
                    if isinstance(value, ast.Dict):
                        known = True
                        take(self.of_dict(value, depth, seen))
                    else:
                        spreads.add(_spread_name(value))
                elif (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)
                      and target.value.id == name and const_str(target.slice) is not None):
                    known = True
                    keys.add(const_str(target.slice))                    # type: ignore[arg-type]
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == name and node.args):
                if node.func.attr == "update":
                    if isinstance(node.args[0], ast.Dict):
                        known = True
                        take(self.of_dict(node.args[0], depth, seen))
                    else:
                        spreads.add(_spread_name(node.args[0]))
                elif node.func.attr == "setdefault" and const_str(node.args[0]) is not None:
                    known = True
                    keys.add(const_str(node.args[0]))                    # type: ignore[arg-type]
        return self._shape(keys, spreads, nested) if known else None


def _message_type(node: ast.AST, func: Optional[FunctionNode]) -> Optional[str]:
    """The constant under "type" of a dict literal, or of the dict literal a local name was built from."""
    dicts: List[ast.Dict] = []
    if isinstance(node, ast.Dict):
        dicts = [node]
    elif isinstance(node, ast.Name) and func is not None:
        dicts = [n.value for n in ast.walk(func) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Dict)
                 and any(isinstance(t, ast.Name) and t.id == node.id for t in n.targets)]
    for d in dicts:
        for key, value in zip(d.keys, d.values):
            if const_str(key) == "type" and const_str(value) is not None:
                return const_str(value)
    return None


def _sends(tree: ast.Module):
    """Every send call of a file, with the innermost function it sits in."""
    def visit(node: ast.AST, func: Optional[FunctionNode]):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node
        if isinstance(node, ast.Call) and node.args and SENDER.match(last_segment(node.func) or ""):
            yield node, func
        for child in ast.iter_child_nodes(node):
            yield from visit(child, func)
    yield from visit(tree, None)


def _refuse_unknown_senders(root: Path, path: Path, tree: ast.Module) -> None:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func.attr if isinstance(node.func, ast.Attribute) else (dotted(node.func) or "")
        where = f"{rel(root, path)} line {node.lineno}"
        if callee in RAW_SENDERS:
            raise ContractError(f"{where}: `{callee}` sends a message this reader cannot read; use send_json")
        if (node.args and isinstance(node.args[0], ast.Dict) and _message_type(node.args[0], None) is not None
                and not SENDER.match(callee) and callee not in NOT_A_SEND):
            raise ContractError(f"{where}: a dict with a constant \"type\" is handed to `{callee or '<expression>'}`, "
                                "a name not known as a send (SENDER) and not listed in NOT_A_SEND")


def extract_ws_shapes(root: Path = REPO_ROOT) -> Dict[str, Any]:
    found: Dict[str, Dict[str, Set[str]]] = {"direct": {}, "broadcast": {}}
    passed_through: Set[str] = set()
    for path in backend_files(root):
        _refuse_unknown_senders(root, path, parse(path))
        for call, func in _sends(parse(path)):
            callee = last_segment(call.func) or ""
            way = "direct" if callee == "send_json" else "broadcast"
            arg = call.args[0]
            shape = _Shapes(func).of_value(arg)
            kind = _message_type(arg, func)
            if shape is None or kind is None:
                # Handed on as received (WSManager.broadcast sends what it was given), or built somewhere
                # this reader cannot see. Listed, so that a new site of this kind shows up in the golden.
                passed_through.add(f"{callee}({ast.unparse(arg) if isinstance(arg, ast.Name) else '<expression>'})")
                continue
            found[way].setdefault(kind, set()).add(json.dumps(shape, sort_keys=True))
    return {
        way: {kind: [json.loads(text) for text in sorted(found[way][kind])] for kind in sorted(found[way])}
        for way in ("direct", "broadcast")
    } | {"passed_through": sorted(passed_through)}
