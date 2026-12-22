"""
Pins the two hot-apply lists of backend/main.py: what a changed setting is applied to while the system runs.

What is pinned (tests/golden/hot_apply.json)
    There are two paths, and they do not apply the same things:
      file watch   _config_sync_loop: when config/system.json changes on disk, after config_manager.load()
      API          api_update_system_config (POST/PATCH /api/config, /api/config/system), after
                   config_manager.update(updates), each line only when its key was sent
    For each path, in source order: the attribute that is assigned or the method that is called, the settings
    it is fed from, the condition, and the statement itself. Plus what only one of the two paths applies.

Which later step relies on it
    Step 9 (settings store): "apply.py holds the two key lists unchanged". The two lists are NOT to be merged
    or completed while they move; that would be a behaviour change with its own commit and sign-off.

How to regenerate the golden on purpose
    RA_UPDATE_GOLDEN=1 python3 -m pytest tests/characterisation/test_hot_apply_lists.py -q -p no:cacheprovider
    A golden may change only in a commit that carries the owner's sign-off.

The lists are read from the SOURCE TEXT with the ast module. backend.main is never imported (importing it
builds the services and opens the camera streams); this file imports nothing from backend at all.
"""
import ast
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MAIN = ROOT / "backend" / "main.py"
GOLDEN = ROOT / "tests" / "golden" / "hot_apply.json"
UPDATE = os.environ.get("RA_UPDATE_GOLDEN") == "1"

FILE_WATCH_FUNCTION = "_config_sync_loop"
API_FUNCTION = "api_update_system_config"


# ── Reading the source ───────────────────────────────────────────────

def dotted(node) -> str:
    """'scheduler.default_heartbeat_sec' for an attribute chain on a plain name; '' for anything else."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    return ".".join([node.id] + parts[::-1])


def find_function(tree, name):
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"backend/main.py has no top-level function {name}: the hot-apply code moved; "
                         f"point this test at its new home in the commit that moves it")


def statements_after(function, call_name):
    """
    The statements that follow `<name> = <call_name>(...)` in the same block, and that <name>.
    call_name is e.g. 'config_manager.load'.
    """
    for node in ast.walk(function):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if not isinstance(block, list):
                continue
            for i, statement in enumerate(block):
                if (isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Call)
                        and dotted(statement.value.func) == call_name and len(statement.targets) == 1
                        and isinstance(statement.targets[0], ast.Name)):
                    return statement.targets[0].id, block[i + 1:]
    raise AssertionError(f"{function.name} no longer holds `<name> = {call_name}(...)`")


def sources(node, settings_name):
    """The settings a statement is fed from: `<settings>.x` attributes and `<anything>.get('key')` look-ups, in order."""
    found = []
    for inner in ast.walk(node):
        text = None
        if isinstance(inner, ast.Attribute) and isinstance(inner.value, ast.Name) and inner.value.id == settings_name:
            text = f"{settings_name}.{inner.attr}"
        elif (isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute) and inner.func.attr == "get"
              and len(inner.args) == 1 and isinstance(inner.args[0], ast.Constant) and isinstance(inner.args[0].value, str)):
            text = ast.unparse(inner)
        if text and text not in found:
            found.append(text)
    # ast.walk is breadth-first; order by position in the source instead
    position = {}
    for inner in ast.walk(node):
        if isinstance(inner, (ast.Attribute, ast.Call)):
            text = (f"{settings_name}.{inner.attr}" if isinstance(inner, ast.Attribute) and isinstance(inner.value, ast.Name)
                    and inner.value.id == settings_name else ast.unparse(inner))
            position.setdefault(text, (inner.lineno, inner.col_offset))
    return sorted(found, key=lambda text: position[text])


def keys_tested(test, updates_name="updates"):
    """The keys of `"key" in updates` comparisons in a condition, in order."""
    keys = []
    for inner in ast.walk(test):
        if (isinstance(inner, ast.Compare) and len(inner.ops) == 1 and isinstance(inner.ops[0], ast.In)
                and isinstance(inner.left, ast.Constant) and isinstance(inner.left.value, str)
                and isinstance(inner.comparators[0], ast.Name) and inner.comparators[0].id == updates_name):
            keys.append((inner.lineno, inner.col_offset, inner.left.value))
    return [key for _, _, key in sorted(keys)]


def the_call(statement):
    """The call of an expression statement, with or without `await`; None for other statements."""
    if not isinstance(statement, ast.Expr):
        return None
    value = statement.value.value if isinstance(statement.value, ast.Await) else statement.value
    return value if isinstance(value, ast.Call) else None


# Block statements that applied() does not walk into: a hot-apply line inside one would be skipped unseen.
OTHER_BLOCKS = tuple(getattr(ast, name) for name in (
    "Try", "TryStar", "With", "AsyncWith", "For", "AsyncFor", "While", "Match") if hasattr(ast, name))


def applied(statements, settings_name, when=None, condition=None, inner_condition=None):
    """
    Walks a block in source order. Returns (what is applied, what else is called).
    Applied: an assignment to an attribute of another object, or a method call, fed from the settings or
    standing under an `if "<key>" in updates`. Everything else that is called is only named.
    """
    sets, others = [], []
    for statement in statements:
        if isinstance(statement, ast.If):
            keys = keys_tested(statement.test)
            if when is None and keys:
                inner_sets, inner_others = applied(statement.body, settings_name, when=keys, condition=ast.unparse(statement.test))
            else:
                inner_sets, inner_others = applied(statement.body, settings_name, when=when, condition=condition,
                                                   inner_condition=ast.unparse(statement.test))
            assert not statement.orelse, "an else branch in the hot-apply code: extend this reader before trusting it"
            sets += inner_sets
            others += inner_others
            continue
        assert not isinstance(statement, OTHER_BLOCKS), \
            "a try/with/loop/match block in the hot-apply code: extend this reader before trusting it"
        entry = None
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and dotted(statement.targets[0]).count("."):
            entry = {"applies_to": dotted(statement.targets[0]), "how": "assignment"}
        else:
            call = the_call(statement)
            if call is not None:
                name = dotted(call.func) or ast.unparse(call.func)
                fed = sources(statement, settings_name)
                if "." in name and (when is not None or any(text.startswith(settings_name + ".") for text in fed)):
                    entry = {"applies_to": name + "()", "how": "awaited call" if isinstance(statement.value, ast.Await) else "call"}
                else:
                    others.append(name)
        if entry is not None:
            entry["from"] = sources(statement, settings_name)
            entry["when_sent"] = when if when is not None else "always"
            if condition:
                entry["condition"] = condition
            if inner_condition:
                entry["inner_condition"] = inner_condition
            entry["statement"] = ast.unparse(statement)
            sets.append(entry)
    return sets, others


def extract(source: str) -> dict:
    tree = ast.parse(source)
    watch_name, watch_block = statements_after(find_function(tree, FILE_WATCH_FUNCTION), "config_manager.load")
    api_name, api_block = statements_after(find_function(tree, API_FUNCTION), "config_manager.update")
    watch_sets, watch_others = applied(watch_block, watch_name)
    api_sets, api_others = applied(api_block, api_name)
    watch_targets = [entry["applies_to"] for entry in watch_sets]
    api_targets = [entry["applies_to"] for entry in api_sets]
    return {
        "about": "What backend/main.py applies to the running system when a setting changes: once for a changed "
                 "config/system.json on disk (file_watch), once for the settings API (api). Read from the source "
                 "with ast; the two lists differ, see only_in_one_path.",
        "file_watch": {"function": FILE_WATCH_FUNCTION, "after": f"{watch_name} = config_manager.load()",
                       "applies": watch_sets, "then_calls": watch_others},
        "api": {"function": API_FUNCTION, "after": f"{api_name} = config_manager.update(updates)",
                "applies": api_sets, "then_calls": api_others},
        "only_in_one_path": {
            "api_only": [target for target in api_targets if target not in watch_targets],
            "file_watch_only": [target for target in watch_targets if target not in api_targets],
        },
    }


# ── Tests ────────────────────────────────────────────────────────────

def current() -> dict:
    return extract(MAIN.read_text(encoding="utf-8"))


def test_file_watch_path_applies_these_seven_always_and_in_this_order():
    document = current()["file_watch"]
    assert [(e["applies_to"], e["from"]) for e in document["applies"]] == [
        ("scene_trigger.set_default_threshold()", ["cfg.default_threshold"]),
        ("scene_trigger.set_thresholds()", ["cfg.dino_major_threshold", "cfg.dino_minor_threshold"]),
        ("scheduler.default_heartbeat_sec", ["cfg.default_heartbeat_sec"]),
        ("scene_trigger.event_cooldown", ["cfg.event_cooldown"]),
        ("scene_trigger.semantic_interval", ["cfg.semantic_interval"]),
        ("scheduler.followup_interval_sec", ["cfg.followup_interval_sec"]),
        ("scheduler.persistent_followup", ["cfg.persistent_followup"]),
    ]
    assert all(e["when_sent"] == "always" and "condition" not in e for e in document["applies"])
    assert document["then_calls"] == ["print", "ws_manager.broadcast"]


def test_api_path_applies_these_eleven_each_only_when_its_key_was_sent():
    document = current()["api"]
    assert [(e["applies_to"], e["when_sent"], e["from"]) for e in document["applies"]] == [
        ("scene_trigger.set_thresholds()", ["dino_major_threshold", "dino_minor_threshold"],
         ["cfg.dino_major_threshold", "cfg.dino_minor_threshold"]),
        ("scene_trigger.set_default_threshold()", ["default_threshold", "scene_threshold"], ["cfg.default_threshold"]),
        ("scheduler.default_heartbeat_sec", ["default_heartbeat_sec"], ["cfg.default_heartbeat_sec"]),
        ("scene_trigger.event_cooldown", ["event_cooldown"], ["cfg.event_cooldown"]),
        ("scene_trigger.semantic_interval", ["semantic_interval"], ["cfg.semantic_interval"]),
        ("scheduler.followup_interval_sec", ["followup_interval_sec"], ["cfg.followup_interval_sec"]),
        ("scheduler.persistent_followup", ["persistent_followup"], ["cfg.persistent_followup"]),
        ("scheduler.clip_retention_hours", ["clip_retention_hours"], ["cfg.clip_retention_hours"]),
        ("scheduler.clip_rolling_buffer_enabled", ["clip_rolling_buffer_enabled"], ["cfg.clip_rolling_buffer_enabled"]),
        ("alert_engine.clip_recorder.enabled", ["clip_recording_enabled"], ["cfg.clip_recording_enabled"]),
        ("network_service.update_config()", ["network"],
         ["net_u.get('hotspot_ssid')", "net_u.get('hotspot_password')", "net_u.get('hotspot_mode')"]),
    ]
    assert document["then_calls"] == ["ws_manager.broadcast"]
    by_target = {e["applies_to"]: e for e in document["applies"]}
    assert by_target["network_service.update_config()"]["how"] == "awaited call"
    assert by_target["alert_engine.clip_recorder.enabled"]["inner_condition"] == \
        "hasattr(alert_engine, 'clip_recorder') and alert_engine.clip_recorder"


def test_today_the_two_paths_differ():
    """As the code is today: four things reach the running system only through the API. A change of the same
    settings in the file on disk is loaded and shown, but not applied until a restart. The API converts each
    value (float, bool); the file path passes it as loaded."""
    document = current()
    assert document["only_in_one_path"] == {
        "api_only": ["scheduler.clip_retention_hours", "scheduler.clip_rolling_buffer_enabled",
                     "alert_engine.clip_recorder.enabled", "network_service.update_config()"],
        "file_watch_only": [],
    }
    api = {e["applies_to"]: e["statement"] for e in document["api"]["applies"]}
    watch = {e["applies_to"]: e["statement"] for e in document["file_watch"]["applies"]}
    assert api["scheduler.default_heartbeat_sec"] == "scheduler.default_heartbeat_sec = float(cfg.default_heartbeat_sec)"
    assert watch["scheduler.default_heartbeat_sec"] == "scheduler.default_heartbeat_sec = cfg.default_heartbeat_sec"
    assert api["scheduler.persistent_followup"] == "scheduler.persistent_followup = bool(cfg.persistent_followup)"
    assert watch["scheduler.persistent_followup"] == "scheduler.persistent_followup = cfg.persistent_followup"


def test_reader_sees_a_line_that_is_added_removed_or_changed():
    """The reader itself, on a small synthetic source: so a golden that still matches means the code still matches."""
    source = '''
async def _config_sync_loop():
    while True:
        if changed:
            cfg = config_manager.load()
            engine.set_level(cfg.level)
            worker.pace = cfg.pace
            print("reloaded")
            await bus.broadcast({"type": "x"})

async def api_update_system_config(body):
    updates = body.model_dump()
    try:
        cfg = config_manager.update(updates)
        if "level" in updates or "old_level" in updates:
            engine.set_level(float(cfg.level))
        if "pace" in updates:
            if worker.ready:
                worker.pace = float(cfg.pace)
        if "net" in updates and isinstance(updates["net"], dict):
            n = updates["net"]
            await net.update(mode=n.get("mode"))
        await bus.broadcast({"type": "x"})
    except Exception:
        pass
'''
    document = extract(source)
    assert [(e["applies_to"], e["how"], e["from"]) for e in document["file_watch"]["applies"]] == [
        ("engine.set_level()", "call", ["cfg.level"]), ("worker.pace", "assignment", ["cfg.pace"])]
    assert document["file_watch"]["then_calls"] == ["print", "bus.broadcast"]
    assert [(e["applies_to"], e["when_sent"], e.get("inner_condition")) for e in document["api"]["applies"]] == [
        ("engine.set_level()", ["level", "old_level"], None), ("worker.pace", ["pace"], "worker.ready"),
        ("net.update()", ["net"], None)]
    assert document["api"]["applies"][2]["from"] == ["n.get('mode')"]
    assert document["only_in_one_path"] == {"api_only": ["net.update()"], "file_watch_only": []}

    more = extract(source.replace("            worker.pace = cfg.pace\n",
                                  "            worker.pace = cfg.pace\n            worker.limit = cfg.limit\n"))
    assert [e["applies_to"] for e in more["file_watch"]["applies"]] == ["engine.set_level()", "worker.pace", "worker.limit"]
    assert more["only_in_one_path"]["file_watch_only"] == ["worker.limit"]
    fewer = extract(source.replace('        if "level" in updates or "old_level" in updates:\n            engine.set_level(float(cfg.level))\n', ""))
    assert [e["applies_to"] for e in fewer["api"]["applies"]] == ["worker.pace", "net.update()"]
    changed = extract(source.replace("float(cfg.pace)", "int(cfg.pace)"))
    assert changed != document and changed["api"]["applies"][1]["statement"] == "worker.pace = int(cfg.pace)"


def test_hot_apply_golden():
    document = current()
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    if UPDATE:
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(text, encoding="utf-8")
        return
    assert GOLDEN.exists(), f"{GOLDEN} is missing; see the top of this file for the command that writes it"
    golden = GOLDEN.read_text(encoding="utf-8")
    assert document == json.loads(golden)             # readable difference first
    assert text == golden
