"""
The layer table of the restructure: which FUTURE package every file under backend/ belongs to,
and which package may import which. Standard library only; nothing from backend is imported.

Source: the TARGET LAYOUT, MODULE CONTRACTS and DEPENDENCY ENFORCEMENT sections of the restructure
design. Today's files in backend/services/ are mapped one by one to the package they move to, so
the import rules can be checked before any file moves; a file that has moved is found by its new
directory. test_import_rules.py reads this table; steps 5 to 37 rely on it.

Changing this table changes the rules. It is edited only together with the design, in a commit
that carries the owner's sign-off.

CHOICES OUTSIDE THE DESIGN. Four entries are not in the design's text; each is marked
`OUTSIDE THE DESIGN` where it stands and needs the owner's sign-off (accept it into the design or
delete it here). No file uses the three import allowances today, so deleting them changes no baseline.
  1. ws_manager.py is placed in `api` (the design does not name the file).
  2. `api` may import `schemas` and `root` (design: "backend.api imports contracts and core only").
  3. `cli` may import `root` (design: "backend.cli imports core and platform at module level").
  4. A feature's router.py may import `schemas` (design: features import contracts, core, themselves).
Reason for 2 to 4: the request models stay in backend/schemas "as today" and the routes that use them
move into router files; the version string stays in backend/__init__.py and a version command reads it.
"""
from __future__ import annotations

import sys
from typing import Dict, FrozenSet, Optional, Tuple

# ── Today's files in backend/services/ -> future package ────────────
# (the module contract that names the file under `replaces_today`)
SERVICES_TODAY: Dict[str, str] = {
    "alert_engine.py":      "pipeline",          # pipeline/alert_engine.py
    "auth_service.py":      "auth",              # auth/service.py
    "blackbox.py":          "ops",               # ops/blackbox/ (the sensor readings go to platform/thor at step 31)
    "camera_manager.py":    "ingest",            # ingest/registry.py and supervisor.py
    "clip_recorder.py":     "outputs.clips",     # outputs/clips/
    "clip_service.py":      "outputs.clips",     # outputs/clips/
    "container_manager.py": "platform",          # platform/thor/model_runtime.py
    "diagnostics.py":       "ops",               # ops/diagnostics.py
    "frame_store.py":       "ingest",            # ingest/frame_store.py
    "mediamtx_service.py":  "live",              # live/mediamtx.py
    "metrics_monitor.py":   "ops",               # ops/metrics.py
    "network_service.py":   "ops",               # ops/network.py (the nmcli calls go to platform/thor/network_nm.py)
    "nvidia_ingest.py":     "ingest",            # ingest/sources.py (GPU selection goes to platform/thor/gpu.py)
    "priority_queue.py":    "pipeline",          # pipeline/priority_queue.py
    "prompt_manager.py":    "pipeline",          # pipeline/prompts.py
    "reporting_service.py": "outputs.reports",   # outputs/reports/
    "result_store.py":      "pipeline",          # pipeline/result_store.py
    "scene_trigger.py":     "trigger",           # trigger/scene_trigger.py and dino.py
    "scheduler.py":         "pipeline",          # pipeline/scheduler.py, stage.py, policy.py, followup.py
    "service_request.py":   "outputs.tickets",   # outputs/tickets/
    "storage.py":           "storage",           # storage/
    "video_encoder.py":     "outputs.clips",     # outputs/clips/ (shared by the two clip modules)
    "vlm_client.py":        "inference",         # inference/pool.py, request.py, parser.py, audit.py
    "watchdog.py":          "ops",               # ops/watchdog/
    "watchdog_emailer.py":  "outputs.mail",      # outputs/mail/ (the run state goes to ops/run_state.py)
    "whatsapp_notifier.py": "outputs.whatsapp",  # outputs/whatsapp/
    # OUTSIDE THE DESIGN (1): not named in the design; placed here: the WebSocket hub belongs to the
    # cross-feature routes.
    "ws_manager.py":        "api",               # api/ws.py
}

OUTPUT_PLUGINS = ("whatsapp", "tickets", "mail", "clips", "reports")

# Directories directly under backend/ in the target layout (services/ is handled by the table above).
TOP_PACKAGES = ("core", "contracts", "schemas", "platform", "ingest", "trigger", "inference", "pipeline",
                "storage", "outputs", "live", "ops", "scanner", "locations", "auth", "api", "app", "cli")

FEATURES = ("ingest", "trigger", "inference", "pipeline", "storage", "live", "ops", "auth", "outputs") \
    + tuple(f"outputs.{name}" for name in OUTPUT_PLUGINS)

# "root" is backend/__init__.py, "main" is backend/main.py, "services" is backend/services/__init__.py
PACKAGES: Tuple[str, ...] = ("root", "main", "services") + tuple(p for p in TOP_PACKAGES if p != "outputs") \
    + ("outputs",) + tuple(f"outputs.{name}" for name in OUTPUT_PLUGINS)


def package_of(path: str) -> Optional[str]:
    """Future package of a file given as 'backend/...py' (posix, relative to the checkout).
    None means the file has no place in the layout: the import test fails until it is mapped."""
    parts = path.split("/")
    if not parts or parts[0] != "backend" or not path.endswith(".py"):
        return None
    if len(parts) == 2:
        return {"__init__.py": "root", "main.py": "main"}.get(parts[1])
    top = parts[1]
    if top == "services":
        if len(parts) != 3:
            return None
        if parts[2] == "__init__.py":
            return "services"
        return SERVICES_TODAY.get(parts[2])
    if top == "outputs":
        if len(parts) >= 4 and parts[2] in OUTPUT_PLUGINS:
            return f"outputs.{parts[2]}"
        return "outputs"
    if top in TOP_PACKAGES:
        return top
    return None


# ── Who may import whom (packages of backend) ────────────────────────
# A package may always import itself. Listed is what else it may import.
_FOUNDATION = ("contracts", "core")

MAY_IMPORT: Dict[str, FrozenSet[str]] = {
    "root":      frozenset(),                           # backend/__init__.py: __version__ only, imports nothing
    "services":  frozenset(),                           # backend/services/__init__.py becomes empty
    "main":      frozenset({"app"}),                    # at the end only `app = create_app()`
    "core":      frozenset(),                           # imports nothing else from backend
    "contracts": frozenset(),                           # standard library only
    "schemas":   frozenset(),                           # "as today": pydantic models, nothing from backend
    "scanner":   frozenset(),                           # nothing from backend outside itself
    "locations": frozenset(),                           # like the scanner: nothing from backend outside itself
    "platform":  frozenset(_FOUNDATION),
    "storage":   frozenset({"core"}),                   # module contract: backend.core
    "auth":      frozenset({"core"}),                   # module contract: backend.core
    "api":       frozenset(_FOUNDATION + ("schemas", "root")),     # OUTSIDE THE DESIGN (2): schemas, root
    "cli":       frozenset(_FOUNDATION + ("platform", "root")),    # OUTSIDE THE DESIGN (3): root
    "app":       frozenset(p for p in PACKAGES if p not in ("main", "app")),
}
for _feature in FEATURES:
    MAY_IMPORT.setdefault(_feature, frozenset(_FOUNDATION))

# backend.cli: only inside the sub-command that needs them (an import inside a function)
CLI_INSIDE_FUNCTION = frozenset({"auth", "outputs.mail", "scanner", "app"})

# The scanner's router file is called api.py today (backend/scanner is the pattern for router.py).
ROUTER_FILES_BY_NAME = frozenset({"backend/scanner/api.py"})

# Third-party imports that have one home. Value: the rule's name in messages.
RESTRICTED_THIRD_PARTY: Dict[str, str] = {
    "fastapi": "fastapi only in */router.py, backend/api and backend/app",
    "starlette": "fastapi only in */router.py, backend/api and backend/app",
    "torch": "torch and transformers only in backend/trigger/dino.py",
    "transformers": "torch and transformers only in backend/trigger/dino.py",
    "gi": "gi only in backend/platform/thor",
}

STDLIB = frozenset(sys.stdlib_module_names) | {"__future__"}


def is_router_file(path: str) -> bool:
    return path.endswith("/router.py") or path in ROUTER_FILES_BY_NAME


def why_forbidden(src_path: str, src_pkg: str, dst_pkg: Optional[str], inside_function: bool) -> Optional[str]:
    """None when a file of src_pkg may import a backend module of dst_pkg, otherwise the reason."""
    if dst_pkg is None:
        return "the imported module has no place in the layout (or does not exist)"
    if dst_pkg == "main":
        return "nothing imports backend.main"
    if dst_pkg == src_pkg:
        return None
    allowed = MAY_IMPORT[src_pkg]
    if dst_pkg in allowed:
        return None
    if src_pkg == "cli" and inside_function and dst_pkg in CLI_INSIDE_FUNCTION:
        return None
    if dst_pkg == "schemas" and is_router_file(src_path) and src_pkg != "scanner":
        return None                                  # OUTSIDE THE DESIGN (4)
    names = ", ".join(sorted(allowed | {src_pkg}))
    return f"{src_pkg} may import only: {names}"


def why_third_party_forbidden(src_path: str, src_pkg: str, top: str) -> Optional[str]:
    """None when the file may import the third-party (or stdlib) module `top`, otherwise the reason."""
    if src_pkg == "contracts" and top not in STDLIB:
        return "backend.contracts imports the standard library only"
    rule = RESTRICTED_THIRD_PARTY.get(top)
    if rule is None:
        return None
    if top in ("fastapi", "starlette"):
        ok = is_router_file(src_path) or src_pkg in ("api", "app")
    elif top in ("torch", "transformers"):
        ok = src_path == "backend/trigger/dino.py"
    else:
        ok = src_path.startswith("backend/platform/thor/")
    return None if ok else rule
