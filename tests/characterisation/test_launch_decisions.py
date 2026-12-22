"""Pins, as written-down data, what run.sh decides at start-up. run.sh is NEVER executed here.

WHAT IS PINNED
    tests/golden/ensure_table.json  the decision of run.sh for one model container, by state:
        answers with the configured model -> leave; answers with another model -> remove and
        start; running and young -> leave; running, old and silent -> leave; exited or dead ->
        remove and start; missing -> start. Plus the 600 s load window and the removal of
        containers whose index is no longer configured.
    tests/golden/serve_argv.json    the exact uvicorn command line run.sh starts, its working
        directory, and the environment run.sh sets for it (PYTHONWARNINGS and the rule that
        chooses CUDA_VISIBLE_DEVICES).
    Both files were written by a person reading run.sh. Every statement quotes the source lines it
    was read from. The tests below fail when a quoted line is no longer in run.sh, when the code of
    a pinned block changes (comments, blank lines and indentation do not count; line numbers do
    not count), or when a value that can be read mechanically from run.sh (the uvicorn argument
    list, the 600, the port default, the exported names) differs from the golden. Each golden
    pins ONE block: the whole container section (from the AUTO_START_VLLM test to its else
    branch) and the whole backend start (from the GPU choice to the last line of run.sh). What
    lies outside the blocks is held by counts: how often the names that decide (AUTO_START_VLLM,
    VLLM_BOOT_GRACE_SEC, DEV_MODE, CUDA_VISIBLE_DEVICES, PYTHONWARNINGS) are written, that docker
    is used nowhere outside the container section, the one `cd`, and that a file run.sh sources
    sets none of this. So the golden goes stale loudly when run.sh changes.

WHICH LATER STEP RELIES ON IT
    Step 12 (launcher in Python with the same decisions as run.sh): test_models_ensure_decisions
    is written from ensure_table.json and test_serve_exec from serve_argv.json.

HOW TO REGENERATE THE GOLDEN ON PURPOSE
    The rows are not generated: re-read run.sh, correct the rows and their quoted lines by hand,
    then renew the line numbers and block fingerprints with
        python3 tests/characterisation/test_launch_decisions.py --refresh
    A golden may change only in a commit that carries the owner's sign-off.

This file uses the standard library only and imports nothing from backend.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import re
import shlex
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RUN_SH = REPO / "run.sh"
GOLDEN_DIR = REPO / "tests" / "golden"
ENSURE = GOLDEN_DIR / "ensure_table.json"
SERVE = GOLDEN_DIR / "serve_argv.json"


# ───────────────────────────── reading run.sh as text ─────────────────────────────

def stripped_lines(text: str) -> list:
    return [line.strip() for line in text.splitlines()]


def code_lines(lines: list) -> list:
    """Stripped lines without blank lines and whole-line comments."""
    return [s for s in (line.strip() for line in lines) if s and not s.startswith("#")]


def find_block(text: str, first_line: str, last_line: str):
    """(start index, end index) of the block that begins at the only line equal to first_line and
    ends at the next line equal to last_line; None when it cannot be located."""
    lines = stripped_lines(text)
    starts = [i for i, s in enumerate(lines) if s == first_line]
    if len(starts) != 1:
        return None
    for j in range(starts[0], len(lines)):
        if lines[j] == last_line:
            return starts[0], j
    return None


def fingerprint(lines: list) -> str:
    return hashlib.sha256("\n".join(code_lines(lines)).encode()).hexdigest()


def iter_sources(node, path=""):
    """Every list stored under a key named 'source', with the place it was found."""
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}.{key}" if path else key
            if key == "source":
                yield here, value
            else:
                yield from iter_sources(value, here)
    elif isinstance(node, list):
        for n, value in enumerate(node):
            label = value.get("id", n) if isinstance(value, dict) else n
            yield from iter_sources(value, f"{path}[{label}]")


def _file_lines(golden: dict, quote: dict, texts: dict) -> list:
    name = quote.get("file", golden["source_file"])
    return stripped_lines(texts[name])


def problems(golden: dict, texts: dict) -> list:
    """Everything in `golden` that no longer agrees with the source texts ({file name: text})."""
    out = []
    for where, quotes in iter_sources(golden):
        if not quotes:
            out.append(f"{where}: no source line quoted")
            continue
        position = {}
        for q in quotes:
            name = q.get("file", golden["source_file"])
            lines = _file_lines(golden, q, texts)
            start = position.get(name, 0)
            try:
                position[name] = lines.index(q["text"], start) + 1
            except ValueError:
                state = "moved before the previous quote" if q["text"] in lines else "gone"
                out.append(f"{where}: quoted line is {state} in {name}: {q['text']!r}")
    for block in golden.get("pinned_blocks", []):
        text = texts[block.get("file", golden["source_file"])]
        span = find_block(text, block["first_line"], block["last_line"])
        if span is None:
            out.append(f"block {block['name']}: its first or last line cannot be located")
            continue
        body = text.splitlines()[span[0]:span[1] + 1]
        if len(code_lines(body)) != block["code_line_count"] or fingerprint(body) != block["sha256"]:
            out.append(f"block {block['name']}: the code between its first and last line changed")
    return out


def text_of_block(golden: dict, text: str, outside: bool = False) -> str:
    """Code lines of the golden's one pinned block, or of everything outside it."""
    (block,) = golden["pinned_blocks"]
    first, last = find_block(text, block["first_line"], block["last_line"])
    lines = text.splitlines()
    chosen = lines[:first] + lines[last + 1:] if outside else lines[first:last + 1]
    return "\n".join(code_lines(chosen))


SOURCED = re.compile(r'source "\$(?:RAPIDALERT_TREE|SCRIPT_DIR)/([\w/-]+\.sh)"')
DECIDING_NAMES = ("AUTO_START_VLLM", "VLLM_BOOT_GRACE_SEC", "VLLM_INSTANCES", "VLLM_PORT_START",
                  "DEV_MODE", "DASHBOARD_PORT", "UVICORN_CMD", "CUDA_VISIBLE_DEVICES",
                  "PYTHONWARNINGS", "SCRIPT_DIR")


def sourced_code(text: str) -> dict:
    """{relative path: code lines} of every file run.sh sources. Fails on a source line it cannot
    follow, so a new way of pulling in code has to be looked at."""
    out = {}
    for line in code_lines(text.splitlines()):
        if re.match(r"(source|\.)\s", line):
            m = SOURCED.fullmatch(line)
            assert m, f"run.sh sources a file in a way this test cannot follow: {line}"
            out[m.group(1)] = code_lines((REPO / m.group(1)).read_text().splitlines())
    return out


def sourced_problems(text: str) -> list:
    """Lines of the sourced files that could change what the two goldens state."""
    bad = []
    for name, lines in sourced_code(text).items():
        for line in lines:
            if (re.match(r"(export|cd|pushd|ulimit|source|\.|declare -x)\s", line)
                    or re.search(r"\b(docker|curl|start_vllm)\b", line)
                    or any(n in line for n in DECIDING_NAMES)):
                bad.append(f"{name}: {line}")
    return bad


def source_texts() -> dict:
    return {"run.sh": RUN_SH.read_text(),
            "scripts/start_vllm.sh": (REPO / "scripts" / "start_vllm.sh").read_text()}


def load(path: Path) -> dict:
    return json.loads(path.read_text())


# ───────────────────────────── the quoted lines are still there ─────────────────────────────

def test_every_quoted_line_and_pinned_block_of_the_ensure_table_is_in_run_sh():
    assert problems(load(ENSURE), source_texts()) == []


def test_every_quoted_line_and_pinned_block_of_the_serve_golden_is_in_run_sh():
    assert problems(load(SERVE), source_texts()) == []


def test_every_statement_carries_a_quote():
    expected = {
        ENSURE: {
            "applies_when.source", "per_instance.source", "constants.source",
            *(f"rows[{state}].source" for state in STATES),
            "other_rules[index_no_longer_configured].source",
            "other_rules[start_script_removes_first].source",
            "other_rules[endpoint_model].source",
        },
        SERVE: {
            "argv_source.source", "dashboard_port.source", "development_mode.source",
            "process.source", "environment.PYTHONWARNINGS.source",
            "environment.CUDA_VISIBLE_DEVICES.source",
        },
    }
    for path, places in expected.items():
        sources = dict(iter_sources(load(path)))
        assert set(sources) == places, path.name
        for quotes in sources.values():
            assert quotes
            for q in quotes:
                assert set(q) <= {"file", "line", "text"} and q["text"] == q["text"].strip() != ""


# ───────────────────────────── the decision table ─────────────────────────────

STATES = {      # the six states the design names (step 12) and what run.sh does today
    "answers_with_configured_model": "leave",
    "answers_with_another_model": "remove_and_start",
    "running_and_young": "leave",
    "running_old_and_silent": "leave",
    "exited_or_dead": "remove_and_start",
    "missing": "start",
}

DIMENSIONS = {
    "answers": [True, False],
    "served_model": ["configured", "other", "unreadable"],
    "container": ["running", "not_running", "missing"],
    "age": ["lt_600", "ge_600"],
}


def matching_rows(golden: dict, facts: dict) -> list:
    hits = []
    for row in golden["rows"]:
        if all(row["when"][dim] == "any" or facts[dim] in row["when"][dim] for dim in DIMENSIONS):
            hits.append(row)
    return hits


def test_the_six_states_and_their_actions():
    golden = load(ENSURE)
    assert {row["id"]: row["action"] for row in golden["rows"]} == STATES
    assert [row["id"] for row in golden["rows"]] == list(STATES)
    for row in golden["rows"]:
        assert set(row["when"]) == set(DIMENSIONS), row["id"]
        commands = row["run_sh_commands"]
        removes = "docker rm -f <name>" in commands
        starts = "scripts/start_vllm.sh <i>" in commands
        assert (removes, starts) == {
            "leave": (False, False), "remove_and_start": (True, True), "start": (False, True),
        }[row["action"]], row["id"]
    # the full command list of every row, in order (step 12 writes its decisions test from it)
    assert {row["id"]: row["run_sh_commands"] for row in golden["rows"]} == {
        "answers_with_configured_model": [],
        "answers_with_another_model": ["docker rm -f <name>", "sleep 2", "scripts/start_vllm.sh <i>"],
        "running_and_young": [],
        "running_old_and_silent": [],
        "exited_or_dead": ["docker rm -f <name>", "scripts/start_vllm.sh <i>"],
        "missing": ["scripts/start_vllm.sh <i>"],
    }
    block = text_of_block(golden, RUN_SH.read_text())
    assert block.count("sleep ") == 1 and "sleep 2" in block


def test_the_table_is_total_and_unambiguous():
    """Every combination of the observable facts is decided by exactly one row."""
    golden = load(ENSURE)
    assert set(golden["inputs"]) == set(DIMENSIONS)
    for values in itertools.product(*DIMENSIONS.values()):
        facts = dict(zip(DIMENSIONS, values))
        hits = matching_rows(golden, facts)
        assert len(hits) == 1, (facts, [row["id"] for row in hits])


def test_decisions_read_from_the_table():
    golden = load(ENSURE)

    def action(**facts):
        base = {"answers": False, "served_model": "configured", "container": "missing",
                "age": "ge_600"}
        base.update(facts)
        (row,) = matching_rows(golden, base)
        return row["action"]

    # a server that answers is judged by the model it names, whatever docker would say
    for container in DIMENSIONS["container"]:
        assert action(answers=True, served_model="configured", container=container) == "leave"
        assert action(answers=True, served_model="other", container=container) == "remove_and_start"
        # today: a reply whose model name cannot be read counts as another model
        assert action(answers=True, served_model="unreadable", container=container) == "remove_and_start"
    # a running container is never removed while it is silent, young or old
    assert action(container="running", age="lt_600") == "leave"
    assert action(container="running", age="ge_600") == "leave"
    assert action(container="not_running") == "remove_and_start"
    assert action(container="missing") == "start"


def test_values_of_the_table_that_run_sh_states_literally():
    golden, text = load(ENSURE), RUN_SH.read_text()
    grace = re.findall(r"^VLLM_BOOT_GRACE_SEC=(\d+)\s*$", text, flags=re.M)
    assert grace == [str(golden["constants"]["boot_grace_seconds"])] == ["600"]
    assert text.count("(( C_AGE < VLLM_BOOT_GRACE_SEC ))") == 1
    assert golden["constants"]["container_name"] == "rapidalert_vllm_<i>"
    assert text.count('CNAME="rapidalert_vllm_${i}"') == 1
    assert golden["constants"]["probe_url"] == "http://localhost:<vllm_port_start + i>/v1/models"
    assert text.count('C_API_URL="http://localhost:${PORT}/v1/models"') == 1
    assert text.count("PORT=$(( VLLM_PORT_START + i ))") == 1
    # the only docker commands of run.sh: list, inspect, remove. It never runs `docker run`,
    # `docker stop`, `docker restart` or `docker kill` itself.
    verbs = sorted(set(re.findall(r"\bdocker\s+([a-z]+)\b", "\n".join(code_lines(text.splitlines())))))
    assert verbs == ["inspect", "not", "ps", "rm"]      # "not" is from the text "docker not found"
    assert golden["docker_verbs_used_by_run_sh"] == ["inspect", "ps", "rm"]
    # the names that decide are written exactly where the golden quotes them, and nowhere else
    code = "\n".join(code_lines(text.splitlines()))
    assert code.count("AUTO_START_VLLM=") == 3      # default, settings, --no-vllm
    assert code.count("VLLM_BOOT_GRACE_SEC=") == 1
    assert code.count("VLLM_INSTANCES=") == 2       # default, settings
    assert code.count("VLLM_PORT_START=") == 2      # default, settings
    # outside the pinned container section run.sh does not touch docker, does not probe a model
    # server and does not call the start script
    outside = text_of_block(golden, text, outside=True)
    assert [s for s in outside.splitlines() if re.search(r"\bdocker\b", s)] == [
        'command -v docker >/dev/null 2>&1 || die "docker not found. Required for vLLM."']
    assert "curl" not in outside and "start_vllm.sh" not in outside
    assert sourced_problems(text) == []


# ───────────────────────────── the backend command line ─────────────────────────────

def test_uvicorn_argv_equals_the_line_in_run_sh():
    golden, text = load(SERVE), RUN_SH.read_text()
    found = re.findall(r"^UVICORN_CMD=\((.*)\)\s*$", text, flags=re.M)
    assert len(found) == 1
    argv = [golden["dashboard_port"]["placeholder"] if a == "${DASHBOARD_PORT}" else a
            for a in shlex.split(found[0])]
    assert argv == golden["argv"]
    assert golden["argv"] == [
        "python3", "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0",
        "--port", "<dashboard_port>", "--loop", "asyncio",
        "--timeout-graceful-shutdown", "2", "--log-level", "info",
    ]
    appended = re.findall(r"^\s*UVICORN_CMD\+=\((.*)\)\s*$", text, flags=re.M)
    assert [shlex.split(a) for a in appended] == [golden["development_mode"]["appended"]] == [["--reload"]]
    assert text.count('"${UVICORN_CMD[@]}" &') == 1


def test_port_default_and_exported_environment():
    golden, text = load(SERVE), RUN_SH.read_text()
    assert re.findall(r"^DASHBOARD_PORT=(\d+)\s*$", text, flags=re.M) == ["7000"]
    assert "d.get('dashboard_port', 7000))\" 2>/dev/null || echo 7000)" in text
    assert golden["dashboard_port"]["default"] == 7000
    assert golden["dashboard_port"]["settings_key"] == "dashboard_port"
    exports = re.findall(r"^\s*export\s+([A-Za-z_][A-Za-z0-9_]*)=(.*)$", text, flags=re.M)
    assert sorted({name for name, _ in exports}) == golden["exported_names"] \
        == sorted(golden["environment"])
    assert exports == [
        ("PYTHONWARNINGS", '"ignore:resource_tracker:UserWarning"'),
        ("CUDA_VISIBLE_DEVICES", '"${BACKEND_MIG_UUID}"'),
        ("CUDA_VISIBLE_DEVICES", "0"),
    ]
    assert golden["environment"]["PYTHONWARNINGS"]["value"] == "ignore:resource_tracker:UserWarning"
    assert golden["process"]["core_dump_limit"] == 0
    assert re.findall(r"^ulimit -c (\d+)\s*$", text, flags=re.M) == ["0"]
    # the statements about the process that no quoted line can carry alone
    assert golden["process"]["working_directory"] == "the directory that holds run.sh"
    assert golden["process"]["started_as"] == (
        "a background child of the shell (not exec); run.sh waits for it, then runs its cleanup")
    lines = code_lines(text.splitlines())
    code = "\n".join(lines)
    assert [s for s in lines if re.match(r"(cd|pushd)\s", s)] == ['cd "$SCRIPT_DIR"']
    assert [s for s in lines if "SCRIPT_DIR=" in s] == [
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"']
    assert code.count("DEV_MODE=") == 2             # default, --reload / --dev
    assert code.count("CUDA_VISIBLE_DEVICES") == 2  # the two exports
    assert code.count("PYTHONWARNINGS") == 1        # the one export
    assert code.count("DASHBOARD_PORT=") == 2       # default, settings
    assert code.count("UVICORN_CMD=") == 1 and code.count("UVICORN_CMD+=") == 1
    assert "declare -x" not in code and not re.search(r"\bunset\b", code)
    assert not re.search(r"\bexec\b(?! 200>)", code)   # the lock file descriptor is the only exec
    assert code.count("ulimit") == 1
    assert sourced_problems(text) == []


def cuda_visible_devices(settings, listed):
    """The rule as written down in serve_argv.json, for checking its own cases.
    settings: the parsed settings, or None when the file cannot be read.
    listed:   the identifiers `nvidia-smi -L` shows, or None when the command fails."""
    wanted = ""
    if settings is not None:
        endpoints = settings.get("vllm_endpoints", [])
        wanted = settings.get("backend_mig_uuid") or (endpoints[0].get("mig_uuid", "") if endpoints else "")
    if wanted and listed is not None and any(wanted in shown for shown in listed):
        return wanted
    return "0"


def test_cuda_cases_agree_with_the_written_rule():
    rule = load(SERVE)["environment"]["CUDA_VISIBLE_DEVICES"]
    cases = rule["cases"]
    assert len(cases) >= 9 and len({c["name"] for c in cases}) == len(cases)
    for case in cases:
        assert cuda_visible_devices(case["settings"], case["nvidia_smi_lists"]) == case["expected"], case["name"]
    by_name = {c["name"]: c["expected"] for c in cases}
    # the three situations step 12 names: two slices, no slices, stale identifier
    assert by_name["two_slices_backend_identifier_listed"].startswith("MIG-")
    assert by_name["no_slices_listed"] == "0"
    assert by_name["stale_backend_identifier"] == "0"


# ───────────────────────────── proof that the golden bites ─────────────────────────────

def _with(text: str, old: str, new: str) -> dict:
    assert text.count(old) >= 1, f"mutation anchor not in run.sh: {old}"
    texts = source_texts()
    texts["run.sh"] = text.replace(old, new)
    return texts


def test_golden_goes_stale_when_run_sh_changes():
    text = RUN_SH.read_text()
    ensure, serve = load(ENSURE), load(SERVE)
    # a changed number, a changed comparison, a changed command: each is reported
    assert problems(ensure, _with(text, "VLLM_BOOT_GRACE_SEC=600", "VLLM_BOOT_GRACE_SEC=300"))
    assert problems(ensure, _with(text, "(( C_AGE < VLLM_BOOT_GRACE_SEC ))", "(( C_AGE <= VLLM_BOOT_GRACE_SEC ))"))
    assert problems(ensure, _with(text, 'elif [[ "$C_RUNNING" != "missing" ]]; then', 'elif [[ "$C_RUNNING" == "false" ]]; then'))
    assert problems(serve, _with(text, "--loop asyncio", "--loop uvloop"))
    assert problems(serve, _with(text, "export CUDA_VISIBLE_DEVICES=0", "export CUDA_VISIBLE_DEVICES=1"))
    assert problems(serve, _with(text, 'grep -q "${BACKEND_MIG_UUID}"', 'grep -qx "${BACKEND_MIG_UUID}"'))
    # a NEW line of code inside a pinned block (every quoted line still present) is reported
    added = _with(text, 'warn "Found dead/unresponsive container',
                  'docker rm -f "${CNAME}_old" || true\n                warn "Found dead/unresponsive container')
    report = problems(ensure, added)
    assert report and all("block container_section" in line for line in report)
    # a removed line inside a pinned block is reported
    assert problems(serve, _with(text, '"${UVICORN_CMD[@]}" &\n', ""))
    # a NEW line anywhere in the container section: before the loop, after the start call
    start_call = '"${SCRIPT_DIR}/scripts/start_vllm.sh" "$i" >/dev/null\n'
    for old, new in (
        ("    # Boot instances SEQUENTIALLY", "    docker rm -f rapidalert_vllm_0 || true\n    # Boot instances SEQUENTIALLY"),
        (start_call, start_call + '            docker rm -f "${CNAME}" >/dev/null 2>&1 || true\n'),
        (start_call, start_call + '            until curl -sf "${C_API_URL}" >/dev/null; do sleep 5; done\n'),
        ('    log "Checking ${VLLM_INSTANCES} vLLM container(s) ..."', '    VLLM_INSTANCES=0'),
    ):
        assert problems(ensure, _with(text, old, new)), new
    # a NEW line anywhere from the GPU choice to the end of run.sh
    for old, new in (
        ("UVICORN_CMD=(python3", "cd /tmp\nUVICORN_CMD=(python3"),
        ("UVICORN_CMD=(python3", 'DEV_MODE="true"\nUVICORN_CMD=(python3'),
        ("LAN_IPS=$(hostname -I", "declare -x CUDA_VISIBLE_DEVICES=1\nLAN_IPS=$(hostname -I"),
        ("LAN_IPS=$(hostname -I", "unset PYTHONWARNINGS\nLAN_IPS=$(hostname -I"),
    ):
        assert problems(serve, _with(text, old, new)), new


def _fails_on(check, text: str) -> bool:
    """True when `check` (a test of this file that reads run.sh) fails for the changed text."""
    global RUN_SH

    class Changed:
        @staticmethod
        def read_text():
            return text
    real, RUN_SH = RUN_SH, Changed
    try:
        check()
    except AssertionError:
        return True
    finally:
        RUN_SH = real
    return False


def test_changes_outside_the_pinned_blocks_are_caught_by_the_counts():
    text = RUN_SH.read_text()
    table, env = test_values_of_the_table_that_run_sh_states_literally, test_port_default_and_exported_environment
    assert not _fails_on(table, text) and not _fails_on(env, text)

    def changed(old, new):
        assert text.count(old) == 1, old
        return text.replace(old, new)
    # the switch forced on after the arguments were read; the load window set a second time;
    # a docker command, a probe or a start call before the container section
    assert _fails_on(table, changed("# Exact command line of the backend.", 'AUTO_START_VLLM="true"\n# Exact command line of the backend.'))
    assert _fails_on(table, changed("declare -a LOG_PIDS=()", "declare -a LOG_PIDS=(); VLLM_BOOT_GRACE_SEC=60"))
    for line in ("docker rm -f rapidalert_vllm_0 || true", 'curl -sf "http://localhost:${VLLM_PORT_START}/v1/models"',
                 '"${SCRIPT_DIR}/scripts/start_vllm.sh" 0', "VLLM_INSTANCES=3"):
        assert _fails_on(table, changed("# Exact command line of the backend.", line + "\n# Exact command line of the backend.")), line
    # working directory, development mode and environment changed before the pinned backend start
    for line in ("cd /tmp", 'DEV_MODE="true"', "declare -x CUDA_VISIBLE_DEVICES=1", "CUDA_VISIBLE_DEVICES=1 true",
                 "unset PYTHONWARNINGS", "DASHBOARD_PORT=7100", 'SCRIPT_DIR="/tmp"', "ulimit -c unlimited",
                 "UVICORN_CMD+=(--workers 2)"):
        assert _fails_on(env, changed("# Exact command line of the backend.", line + "\n# Exact command line of the backend.")), line


def test_a_sourced_file_that_sets_what_the_goldens_state_is_reported():
    global REPO
    text = RUN_SH.read_text()
    assert set(sourced_code(text)) <= {"scripts/tree_guard.sh"} and sourced_problems(text) == []
    run_sh = 'source "$RAPIDALERT_TREE/scripts/tree_guard.sh"\n'
    real = REPO
    with tempfile.TemporaryDirectory() as scratch:
        REPO = Path(scratch)
        try:
            sourced = REPO / "scripts" / "tree_guard.sh"
            sourced.parent.mkdir()
            for line in ("export CUDA_VISIBLE_DEVICES=1", "cd /tmp", "ulimit -c unlimited",
                         "docker rm -f rapidalert_vllm_0", 'AUTO_START_VLLM="true"', "source other.sh"):
                sourced.write_text("# a comment\n_guard() { return 0; }\n" + line + "\n")
                assert sourced_problems(run_sh) == [f"scripts/tree_guard.sh: {line}"]
            sourced.write_text("_guard() { return 0; }\n_guard || exit 1\n")
            assert sourced_problems(run_sh) == []
        finally:
            REPO = real
    try:
        sourced_problems("source /etc/profile\n")
    except AssertionError:
        pass
    else:
        raise AssertionError("a source line that cannot be followed was accepted")


def test_golden_does_not_depend_on_line_numbers_or_comments():
    """Step 1 adds a guard at the top of run.sh: that must not make these goldens fail."""
    text = RUN_SH.read_text()
    ensure, serve = load(ENSURE), load(SERVE)
    head, rest = text.split("\n", 1)
    shifted = source_texts()
    shifted["run.sh"] = head + "\n" + "# a new guard\nif false; then exit 1; fi\n" * 10 + rest
    assert problems(ensure, shifted) == [] and problems(serve, shifted) == []
    commented = _with(text, "            C_AGE=999999\n", "            # a new remark\n\n            C_AGE=999999\n")
    assert problems(ensure, commented) == []


def test_a_wrong_golden_is_reported():
    """The other direction: a golden edited away from run.sh is reported too."""
    texts = source_texts()
    ensure = load(ENSURE)
    ensure["rows"][2]["source"][0]["text"] = ensure["rows"][2]["source"][0]["text"].replace("Running", "Paused")
    assert problems(ensure, texts)
    serve = load(SERVE)
    serve["pinned_blocks"][0]["sha256"] = "0" * 64
    assert problems(serve, texts)


# ───────────────────────────── refresh of line numbers and fingerprints ─────────────────────────────

def refresh(path: Path) -> None:
    golden = load(path)
    texts = source_texts()
    for where, quotes in iter_sources(golden):
        position = {}
        for q in quotes:
            name = q.get("file", golden["source_file"])
            lines = stripped_lines(texts[name])
            if q["text"] not in lines[position.get(name, 0):]:
                raise SystemExit(f"{path.name}: {where}: quoted line not found in {name}: {q['text']!r}")
            position[name] = lines.index(q["text"], position.get(name, 0)) + 1
            q["line"] = position[name]
    for block in golden.get("pinned_blocks", []):
        text = texts[block.get("file", golden["source_file"])]
        span = find_block(text, block["first_line"], block["last_line"])
        if span is None:
            raise SystemExit(f"{path.name}: block {block['name']} cannot be located")
        body = text.splitlines()[span[0]:span[1] + 1]
        block["lines"] = [span[0] + 1, span[1] + 1]
        block["code_line_count"] = len(code_lines(body))
        block["sha256"] = fingerprint(body)
    path.write_text(json.dumps(golden, indent=2, ensure_ascii=False) + "\n")
    print(f"refreshed {path}")


if __name__ == "__main__":
    if sys.argv[1:] != ["--refresh"]:
        raise SystemExit(__doc__)
    for golden_path in (ENSURE, SERVE):
        refresh(golden_path)
