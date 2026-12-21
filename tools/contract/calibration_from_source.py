"""
The calibrated values, read from the code by name and from config/system.json by key.

These numbers were tuned on the running system (concurrency, queue sizes, thresholds,
frame counts, time-outs). A restructuring step may MOVE them; it may not change them.

  code_constants   module constants and class attributes, found by name anywhere in backend/
  code_literals    numbers written inline in a call or an expression, found by what they sit in
                   (the call `get_temporal_frames(count=, span_sec=)`, the request dict that has
                   `repetition_penalty`, ...), never by line number
  system_json      the calibrated keys of config/system.json. ONLY the keys listed in
                   SYSTEM_JSON_KEYS are read: the file also holds site data (network names,
                   mail addresses) and none of that may reach a golden file.

Nothing is imported and nothing is run.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any, Dict, Sequence, Tuple

from .common import (
    REPO_ROOT, ContractError, assigned_value, backend_files, dict_keys, exactly_one, find_class, find_top_level,
    is_literal, keyword, last_segment, literal, parse, rel, statements,
)

# Module constants (backend/core/config.py, scene_trigger.py, vlm_client.py today).
MODULE_CONSTANTS: Sequence[str] = (
    "TRIGGER_RESERVED_SLOTS", "FEED_TICK_SEC", "IDLE_TICK_SEC", "TUNE_INTERVAL_SEC",
    "LATENCY_UP_THRESH_SEC", "LATENCY_DN_THRESH_SEC",
    "CAMERA_RETRY_DELAY_SEC", "CAMERA_READ_TIMEOUT_SEC", "CAMERA_BUFFER_SIZE",
    "INGEST_FPS", "FRAME_HISTORY_SEC",
    "PRE_TRIGGER_OFFSETS", "POST_TRIGGER_OFFSETS", "MAX_TRIGGER_FRAMES",
    "_RETRY_COUNT",
)

# Class attributes (scheduler.py today).
CLASS_CONSTANTS: Sequence[Tuple[str, str]] = (
    ("DeadlineScheduler", "PLACEHOLDER_RETRY_SEC"),
    ("DeadlineScheduler", "STALE_FRAME_SEC"),
    ("DeadlineScheduler", "CHAIN_GRACE_SEC"),
)

# Keys of config/system.json. A name ending in `[]` is read from every entry of that list.
SYSTEM_JSON_KEYS: Sequence[str] = (
    "max_concurrency",
    "vllm_endpoints[].max_concurrent",
    "vllm_endpoints[].queue_depth",
    "dino_major_threshold", "dino_minor_threshold", "scene_threshold", "default_threshold",
    "vllm_max_seqs", "vllm_max_model_len",
    "vlm_frame_width", "vlm_frame_quality",
)

MODEL_REQUEST_KEYS = ("max_tokens", "temperature", "repetition_penalty", "chat_template_kwargs")


def _module_of_class(root: Path, class_name: str) -> ast.Module:
    path, _cls = find_class(root, class_name)
    return parse(path)


def _class_constant(root: Path, class_name: str, name: str) -> Any:
    _path, cls = find_class(root, class_name)
    values = [stmt.value for stmt in cls.body if isinstance(stmt, ast.Assign)
              and any(isinstance(t, ast.Name) and t.id == name for t in stmt.targets)]
    return literal(exactly_one(values, f"assignment of {class_name}.{name}"))


def _refuse_class_copies_with_another_value(root: Path) -> None:
    """
    `TRIGGER_RESERVED_SLOTS = TRIGGER_RESERVED_SLOTS` in a class body hands the module constant on as a
    class attribute, and the code reads `self.TRIGGER_RESERVED_SLOTS`. That form is accepted; a class
    attribute of a calibrated name with any other value is the value in force and is not the pinned one.
    """
    for path in backend_files(root):
        for cls in ast.walk(parse(path)):
            if not isinstance(cls, ast.ClassDef):
                continue
            for stmt in statements(cls.body):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else \
                    [stmt.target] if isinstance(stmt, (ast.AnnAssign, ast.AugAssign)) else []
                for target in targets:
                    if not (isinstance(target, ast.Name) and target.id in MODULE_CONSTANTS):
                        continue
                    value = getattr(stmt, "value", None)
                    if not (isinstance(stmt, (ast.Assign, ast.AnnAssign)) and isinstance(value, ast.Name)
                            and value.id == target.id):
                        raise ContractError(
                            f"{rel(root, path)}: class {cls.name} gives the calibrated name {target.id} a value "
                            f"of its own (line {stmt.lineno}); only `{target.id} = {target.id}` is understood")


def _routine_check_frames(root: Path) -> Dict[str, Any]:
    """`get_temporal_frames(cam, count=4, span_sec=10.0)`: the routine check (the follow-up passes a variable span)."""
    calls = [node for node in ast.walk(_module_of_class(root, "DeadlineScheduler"))
             if isinstance(node, ast.Call) and last_segment(node.func) == "get_temporal_frames"
             and keyword(node, "count") is not None and keyword(node, "span_sec") is not None
             and is_literal(keyword(node, "count")) and is_literal(keyword(node, "span_sec"))]   # type: ignore[arg-type]
    call = exactly_one(calls, "get_temporal_frames(count=<number>, span_sec=<number>) call")
    return {"count": literal(keyword(call, "count")), "span_sec": literal(keyword(call, "span_sec"))}  # type: ignore[arg-type]


def _shard_queue_size(root: Path) -> Dict[str, Any]:
    """`asyncio.PriorityQueue(maxsize=max(queue_depth, 20))` of one model endpoint."""
    calls = [node for node in ast.walk(_module_of_class(root, "_EndpointShard"))
             if isinstance(node, ast.Call) and last_segment(node.func) == "PriorityQueue"
             and keyword(node, "maxsize") is not None]
    size = keyword(exactly_one(calls, "PriorityQueue(maxsize=...) call"), "maxsize")
    floors = [literal(arg) for arg in getattr(size, "args", []) if is_literal(arg)]
    if not (isinstance(size, ast.Call) and last_segment(size.func) == "max" and len(floors) == 1):
        raise ContractError(f"queue size is no longer max(<setting>, <number>): {ast.unparse(size)}")   # type: ignore[arg-type]
    return {"function": "max", "floor": floors[0]}


def _model_request(root: Path) -> Dict[str, Any]:
    """The sampling settings of the analysis request: the one dict literal that has all four keys."""
    dicts = [node for node in ast.walk(_module_of_class(root, "_EndpointShard"))
             if isinstance(node, ast.Dict) and set(MODEL_REQUEST_KEYS) <= set(dict_keys(node))]
    request = exactly_one(dicts, "request dict with " + ", ".join(MODEL_REQUEST_KEYS))
    values = {key.value: value for key, value in zip(request.keys, request.values)      # type: ignore[union-attr]
              if isinstance(key, ast.Constant)}
    return {name: literal(values[name]) for name in MODEL_REQUEST_KEYS}


def _model_http_timeout(root: Path) -> Dict[str, Any]:
    """`aiohttp.ClientTimeout(total=90, connect=5)` of the session all model requests go through."""
    calls = [node for node in ast.walk(_module_of_class(root, "MIGAwareVLMPool"))
             if isinstance(node, ast.Call) and last_segment(node.func) == "ClientTimeout"
             and keyword(node, "total") is not None and keyword(node, "connect") is not None]
    call = exactly_one(calls, "ClientTimeout(total=..., connect=...) call")
    return {"total": literal(keyword(call, "total")), "connect": literal(keyword(call, "connect"))}   # type: ignore[arg-type]


def _frame_rate_gate(root: Path) -> Dict[str, Any]:
    """`ts - newest < 0.75 / INGEST_FPS`: a frame closer than this to the last kept one is dropped."""
    gates = [node for node in ast.walk(_module_of_class(root, "FrameStore"))
             if isinstance(node, ast.Compare) and len(node.comparators) == 1
             and isinstance(node.comparators[0], ast.BinOp) and isinstance(node.comparators[0].op, ast.Div)
             and isinstance(node.comparators[0].right, ast.Name) and is_literal(node.comparators[0].left)]
    gate = exactly_one(gates, "comparison with <number> / <constant>")
    return {"compare": type(gate.ops[0]).__name__, "numerator": literal(gate.comparators[0].left),
            "divided_by": gate.comparators[0].right.id}


def _night_hours(root: Path) -> Dict[str, Any]:
    """`is_night = not (6 <= hour < 21)`: which hours get the night context of a camera."""
    values = [node.value for node in ast.walk(_module_of_class(root, "PromptManager"))
              if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "is_night"
                                                      for t in node.targets)]
    value = exactly_one(values, "assignment of is_night")
    negated = isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.Not)
    compare = value.operand if negated else value
    if not (isinstance(compare, ast.Compare) and len(compare.comparators) == 2
            and is_literal(compare.left) and is_literal(compare.comparators[1])):
        raise ContractError(f"is_night is no longer <hour> <= x < <hour>: {ast.unparse(value)}")
    return {"day_from": literal(compare.left), "compare": [type(op).__name__ for op in compare.ops],
            "day_until": literal(compare.comparators[1]), "night_is_the_rest": negated}


def _system_json(root: Path) -> Dict[str, Any]:
    data = json.loads((root / "config" / "system.json").read_text(encoding="utf-8"))
    out: Dict[str, Any] = {}
    for name in SYSTEM_JSON_KEYS:
        if "[]." in name:
            list_key, key = name.split("[].")
            out[name] = [entry[key] for entry in data[list_key]]
        else:
            out[name] = data[name]
    bad = [name for name, value in out.items()
           if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                      for v in (value if isinstance(value, list) else [value]))]
    if bad:
        # A calibrated key holds a number. Anything else is not written to a golden file.
        raise ContractError(f"not a number in config/system.json: {', '.join(bad)}")
    return out


def extract_calibration(root: Path = REPO_ROOT) -> Dict[str, Any]:
    constants: Dict[str, Any] = {}
    for name in MODULE_CONSTANTS:
        _path, stmt = find_top_level(root, name, ast.stmt)
        constants[name] = literal(assigned_value(stmt))
    _refuse_class_copies_with_another_value(root)
    for class_name, name in CLASS_CONSTANTS:
        constants[f"{class_name}.{name}"] = _class_constant(root, class_name, name)
    return {
        "code_constants": constants,
        "code_literals": {
            "routine_check_frames": _routine_check_frames(root),
            "model_endpoint_queue_size": _shard_queue_size(root),
            "model_request": _model_request(root),
            "model_http_timeout": _model_http_timeout(root),
            "frame_rate_gate": _frame_rate_gate(root),
            "night_hours": _night_hours(root),
        },
        "system_json": _system_json(root),
    }
