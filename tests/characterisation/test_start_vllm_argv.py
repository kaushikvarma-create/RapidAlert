"""Pins the `docker` command line that scripts/start_vllm.sh builds today.

WHAT IS PINNED
    For a SYNTHETIC config/system.json the script is run inside a temporary sandbox and the
    arguments it hands to `docker` (first `rm -f <name>`, then `run -d ...`) are compared, byte for
    byte, with tests/golden/start_vllm_argv/<case>.json: container name, port, --max-model-len,
    --max-num-seqs, the image limit, the mounts, the capability devices, the image reference, the
    environment given to the container, and the set of external commands the script calls.

HOW THE SCRIPT IS RUN WITHOUT EDITING IT
    The script finds its settings as `<directory of the script>/../config/system.json`, so a copy
    placed at <sandbox>/root/scripts/start_vllm.sh reads <sandbox>/root/config/system.json. HOME is
    a sandbox directory. PATH holds ONE directory, which contains only test stubs (docker, curl,
    nvidia-smi, sudo, systemctl, ...: they record their arguments and run nothing) and recording
    wrappers for the harmless commands the script needs (bash, dirname, mkdir, python3). Before the
    script is started the sandbox is checked: every guarded name must resolve inside that directory,
    otherwise the test refuses to run the script. The TEXT of the copy is checked too: a copy that
    sets PATH, uses `command -p`, `env -`, `exec -c`, names a DOCKER_* variable, has another
    interpreter line, or holds an absolute path other than the known data paths is refused and
    never started (escape_reasons). As a second line of defence DOCKER_HOST and DOCKER_CONFIG point
    into the sandbox, so a real docker client, if one were ever reached, finds no daemon. The real
    docker is therefore never reached; one test removes the docker stub and shows that the script
    then dies with "command not found".
    The only path the script reads that cannot be redirected is /dev/nvidia-caps (two mentions).
    The golden cases run a copy in which exactly that literal is replaced by a sandbox directory
    holding fake capability files; one further test runs the byte-identical copy and compares the
    device list with what this host's /dev/nvidia-caps holds (directory listing only).

WHICH LATER STEP RELIES ON IT
    Step 12 (scripts/start_vllm.sh takes its directories and the image reference from the
    environment; the Python launcher calls it): the goldens are byte-identical before and after,
    except no_settings_file_instance_0.json, whose behaviour step 12 changed on purpose: a settings
    file that is missing, not JSON or not a JSON object now stops the script with exit 1 before
    any docker command, instead of starting a container from the fallbacks 4096 / 0.2 / no model
    (owner sign-off line). Step 6 (the container manager's path to the script) relies on the
    script being directly executable.

HOW TO REGENERATE THE GOLDEN ON PURPOSE
    RAPIDALERT_REGEN_GOLDEN=1 python3 -m pytest tests/characterisation/test_start_vllm_argv.py -q -p no:cacheprovider
    A golden may change only in a commit that carries the owner's sign-off.
"""
from __future__ import annotations

import copy
import glob
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "start_vllm.sh"
GOLDEN_DIR = REPO / "tests" / "golden" / "start_vllm_argv"
REGEN = os.environ.get("RAPIDALERT_REGEN_GOLDEN") == "1"

CAPS_LITERAL = "/dev/nvidia-caps"
INTERPRETER_LINE = "#!/usr/bin/env bash"
STUB_CONTAINER_ID = "stub-container-id"

# Commands that must never run for real. Each gets a stub that records its arguments and exits 0.
# Only `docker` is expected to be called by the script; a call to any other one fails the tests.
STUBBED = ("docker", "curl", "nvidia-smi", "sudo", "systemctl", "pkill", "fuser", "nmcli",
           "pip", "pip3", "uv", "anydesk")
# Harmless commands the script needs. Each gets a wrapper that records the call and then runs the
# real program by its absolute path.
WRAPPED = ("bash", "dirname", "mkdir", "python3")

# Every value below is invented. The numbers 6144 and 4 are the calibrated values the design
# names for --max-model-len and --max-num-seqs; the port start is deliberately not a live port.
SETTINGS = {
    "vllm_port_start": 18000,
    "vllm_instances": 2,
    "vllm_model": "synthetic-org/global-model",
    "vllm_max_model_len": 6144,
    "vllm_max_seqs": 4,
    "vllm_gpu_utilization": 0.2,
    "vllm_quantization": "",
    "vllm_endpoints": [
        {
            "model": "synthetic-org/model-a",
            "tokenizer": "synthetic-org/tokenizer-a",
            "quantization": "awq",
            "mig_uuid": "MIG-00000000-0000-0000-0000-00000000000a",
            "sm_count": 12,
            "gpu_utilization": 0.31,
            "kv_cache_gb": 1.5,
        },
        {
            "model": "synthetic-org/model-b",
            "mig_uuid": "MIG-00000000-0000-0000-0000-00000000000b",
            "sm_count": 6,
            "gpu_utilization": 0.42,
        },
    ],
}

# Fake capability files, shaped like a host with two GPU slices plus one extra entry.
FAKE_CAP_FILES = ("nvidia-cap1", "nvidia-cap12", "nvidia-cap13",
                  "nvidia-cap2", "nvidia-cap21", "nvidia-cap22", "nvidia-cap3")

# An endpoint that states neither quantization nor gpu_utilization, with both global values set:
# the fallbacks of the script that SETTINGS never reaches.
GLOBALS_SETTINGS = dict(SETTINGS, vllm_quantization="awq", vllm_gpu_utilization=0.37,
                        vllm_endpoints=[{"model": "synthetic-org/model-c"}])

CASES = {
    "instance_0": {"settings": SETTINGS, "index": 0},
    "instance_1": {"settings": SETTINGS, "index": 1},
    "instance_2_beyond_endpoint_list": {"settings": SETTINGS, "index": 2},
    "instance_0_endpoint_uses_globals": {"settings": GLOBALS_SETTINGS, "index": 0},
    "instance_1_beyond_list_global_quantization": {"settings": GLOBALS_SETTINGS, "index": 1},
    "empty_settings_instance_0": {"settings": {}, "index": 0},
    "no_settings_file_instance_0": {"settings": None, "index": 0},
}

ABOUT = (
    "Arguments scripts/start_vllm.sh passes to docker for the synthetic settings shown here. "
    "<HOME> is the caller's home directory; <CAPS> is /dev/nvidia-caps (a fake directory in the "
    "test holding the files listed under capability_files). 'summary' is derived from the last "
    "docker call for reading; 'docker_calls' is the pinned data. Written by "
    "tests/characterisation/test_start_vllm_argv.py; change only with the owner's sign-off."
)


# ───────────────────────────── sandbox ─────────────────────────────

# Text that could take a copy of the script out of the sandbox. Such a copy is NOT started.
_ESCAPES = re.compile(r"\bPATH\+?=|\bcommand\s+-p\b|\benv\s+-|\bexec\s+-c\b"
                      r"|\bDOCKER_(?:HOST|CONFIG|CONTEXT)\b|/s?bin/")
# An absolute path: a slash that does not continue a word, a variable or a substitution.
_ABSOLUTE = re.compile(r"(?<![\w.$})])/[\w.+-]+(?:/[\w.+-]+)*")
# The absolute paths the script may hold: none of them is a program.
DATA_PATHS = ("/dev/null", CAPS_LITERAL, "/data/models/huggingface",
              "/root/.triton", "/root/.nv", "/root/.cache/vllm")


def escape_reasons(text: str, data_paths=DATA_PATHS) -> list:
    """Why this script text could run a program from outside the sandbox; [] when nothing is
    found. A static reading cannot be complete, which is why run_script also points DOCKER_HOST
    into the sandbox."""
    lines = text.splitlines()
    if not lines or lines[0] != INTERPRETER_LINE:
        return [f"line 1: the interpreter line is not {INTERPRETER_LINE!r}"]
    out = []
    for n, line in enumerate(lines[1:], start=2):
        hit = _ESCAPES.search(line)
        if hit:
            out.append(f"line {n}: {hit.group(0)!r}")
        if line.lstrip().startswith("#"):
            continue
        for path in _ABSOLUTE.findall(line):
            if not any(path == ok or path.startswith(ok + "/") for ok in data_paths):
                out.append(f"line {n}: absolute path {path!r} is not a known data path")
    return out


class Run:
    def __init__(self, returncode, stdout, stderr, calls, home_tree, root_tree):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.calls = calls              # [[command, arg, ...], ...] in call order, paths normalised
        self.home_tree = home_tree      # what exists under the sandbox home afterwards
        self.root_tree = root_tree      # what exists under the sandbox checkout afterwards

    def calls_of(self, name):
        return [c[1:] for c in self.calls if c[0] == name]

    @property
    def commands(self):
        return sorted({c[0] for c in self.calls})


def _real(name: str) -> str:
    path = shutil.which(name, path=os.environ.get("PATH", os.defpath))
    assert path and os.path.isabs(path), f"the test host has no '{name}'"
    return path


def _tree(base: Path) -> list:
    out = []
    for p in sorted(base.rglob("*")):
        out.append(str(p.relative_to(base)) + ("/" if p.is_dir() else ""))
    return out


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


def run_script(base: Path, *, settings, index=0, caps="fake", script_text=None, docker=True,
               extra_env=None, settings_text=None, args=None) -> Run:
    """Run a copy of start_vllm.sh in a fresh sandbox under `base` and return what it did.

    caps: 'fake'   the literal /dev/nvidia-caps is replaced by a sandbox directory with fake files
          'absent' ... replaced by a sandbox path that does not exist
          'host'   the copy is byte-identical; the script lists the host's /dev/nvidia-caps
    """
    assert "'" not in str(base) and " " not in str(base)
    base.mkdir(parents=True, exist_ok=False)
    root, home, bindir, capsdir, cwd = (base / n for n in ("root", "home", "bin", "caps", "cwd"))
    for d in (root / "scripts", root / "config", home, bindir, cwd):
        d.mkdir(parents=True)
    log = base / "calls.log"
    log.write_bytes(b"")

    text = SCRIPT.read_text() if script_text is None else script_text
    if caps in ("fake", "absent"):
        assert text.count(CAPS_LITERAL) == 2, (
            "start_vllm.sh no longer names /dev/nvidia-caps exactly twice; the sandbox "
            "redirection in this test must be reviewed")
        text = text.replace(CAPS_LITERAL, str(capsdir))
        if caps == "fake":
            capsdir.mkdir()
            for name in FAKE_CAP_FILES:
                (capsdir / name).write_bytes(b"")
    else:
        assert caps == "host"
    # Safety check of the TEXT before anything is written or started.
    reasons = escape_reasons(text, DATA_PATHS + (str(capsdir),))
    if reasons:
        raise RuntimeError("sandbox is not closed: the script text could leave it ("
                           + "; ".join(reasons) + "); the script was NOT started")
    script = root / "scripts" / "start_vllm.sh"
    script.write_text(text)
    script.chmod(stat.S_IMODE(SCRIPT.stat().st_mode))

    if settings_text is not None:
        (root / "config" / "system.json").write_text(settings_text)
    elif settings is not None:
        (root / "config" / "system.json").write_text(json.dumps(settings, indent=2))

    record = "{ printf '%s\\037' '{name}' \"$@\"; printf '\\036'; } >> '" + str(log) + "'\n"
    for name in STUBBED:
        if name == "docker" and not docker:
            continue
        body = "#!/bin/sh\n# test stub: records its arguments and runs nothing\n"
        body += record.replace("{name}", name)
        if name == "docker":
            body += "[ \"$1\" = run ] && printf '%s\\n' '" + STUB_CONTAINER_ID + "'\n"
        body += "exit 0\n"
        _write_exec(bindir / name, body)
    for name in WRAPPED:
        body = "#!/bin/sh\n# test wrapper: records the call, then runs the real program\n"
        body += record.replace("{name}", name)
        body += "exec '" + _real(name) + "' \"$@\"\n"
        _write_exec(bindir / name, body)

    env = {"PATH": str(bindir), "HOME": str(home), "LC_ALL": "C"}
    env.update(extra_env or {})
    # Second line of defence, set last so that nothing overrides it: a real docker client, if
    # one were ever reached, is pointed at a socket that does not exist.
    env["DOCKER_HOST"] = "unix://" + str(base / "no-docker.sock")
    env["DOCKER_CONFIG"] = str(base / "docker-config")

    # Safety check BEFORE the script runs: nothing guarded may resolve outside the sandbox.
    probe = "for n in \"$@\"; do p=$(command -v \"$n\") || p=; printf '%s=%s\\n' \"$n\" \"$p\"; done"
    names = list(STUBBED) + list(WRAPPED)
    out = subprocess.run([_real("bash"), "-c", probe, "probe", *names], env=env, cwd=str(cwd),
                         capture_output=True, text=True, timeout=30, check=True).stdout
    resolved = dict(line.split("=", 1) for line in out.splitlines())
    for name in names:
        expected = "" if (name == "docker" and not docker) else str(bindir / name)
        if resolved.get(name) != expected:
            raise RuntimeError(f"sandbox is not closed: '{name}' resolves to "
                               f"{resolved.get(name)!r}; the script was NOT started")
    log.write_bytes(b"")

    argv = [str(script)] + ([str(index)] if args is None else list(args))
    proc = subprocess.run(argv, env=env, cwd=str(cwd), capture_output=True, text=True, timeout=60)

    def norm(s: str) -> str:
        return s.replace(str(capsdir), "<CAPS>").replace(str(home), "<HOME>")

    calls = []
    for rec in log.read_bytes().decode().split("\x1e"):
        if rec:
            fields = rec.split("\x1f")
            assert fields[-1] == ""
            calls.append([norm(f) for f in fields[:-1]])
    result = Run(proc.returncode, proc.stdout, norm(proc.stderr), calls, _tree(home), _tree(root))
    result.env = env                    # the environment the script was given
    return result


# ───────────────────────────── reading the argv ─────────────────────────────

_DOCKER_VALUE_OPTIONS = ("--name", "--runtime", "--network", "-e", "-v", "--device")


def summarise(run_argv: list) -> dict:
    """Readable view of one `docker run` argument list. Fails on an option it does not know."""
    assert run_argv[0] == "run"
    s = {"detached": False, "container_name": None, "runtime": None, "network": None,
         "shm_size": None, "container_env": [], "capability_devices": [], "mounts": []}
    i = 1
    while i < len(run_argv) and run_argv[i].startswith("-"):
        a = run_argv[i]
        if a == "-d":
            s["detached"] = True
            i += 1
        elif a.startswith("--shm-size="):
            s["shm_size"] = a.split("=", 1)[1]
            i += 1
        elif a in _DOCKER_VALUE_OPTIONS:
            v = run_argv[i + 1]
            if a == "--name":
                s["container_name"] = v
            elif a == "--runtime":
                s["runtime"] = v
            elif a == "--network":
                s["network"] = v
            elif a == "-e":
                s["container_env"].append(v)
            elif a == "-v":
                s["mounts"].append(v)
            else:
                s["capability_devices"].append(v)
            i += 2
        else:
            raise AssertionError(f"docker option not known to this test: {a!r}")
    s["image"] = run_argv[i]
    command = run_argv[i + 1:]
    assert command[:2] == ["bash", "-c"] and len(command) == 3, command
    inner = command[2]
    assert inner.count("vllm serve ") == 1
    tokens = shlex.split(inner[inner.index("vllm serve ") + len("vllm serve "):])
    s["serve_model_argument"] = tokens[0]
    flags = []
    j = 1
    while j < len(tokens):
        assert tokens[j].startswith("--"), tokens[j]
        if j + 1 < len(tokens) and not tokens[j + 1].startswith("--"):
            flags.append([tokens[j], tokens[j + 1]])
            j += 2
        else:
            flags.append([tokens[j]])
            j += 1
    s["serve_flags"] = flags
    return s


def serve_flag(summary: dict, name: str):
    hits = [f for f in summary["serve_flags"] if f[0] == name]
    assert len(hits) <= 1
    if not hits:
        return None
    return hits[0][1] if len(hits[0]) == 2 else True


def device_pairs(run_argv: list) -> list:
    return [run_argv[i + 1] for i, a in enumerate(run_argv[:-1]) if a == "--device"]


def without_devices(run_argv: list) -> list:
    out, skip = [], False
    for a in run_argv:
        if skip:
            skip = False
        elif a == "--device":
            skip = True
        else:
            out.append(a)
    return out


def build_doc(case: str, run: Run) -> dict:
    spec = CASES[case]
    docker_calls = run.calls_of("docker")
    return {
        "about": ABOUT,
        "case": case,
        "instance": spec["index"],
        "settings": spec["settings"],
        "capability_files": list(FAKE_CAP_FILES),
        "exit_code": run.returncode,
        "stdout": run.stdout,
        "external_commands": run.commands,
        "created_under_home": run.home_tree,
        "docker_calls": docker_calls,
        "summary": summarise(docker_calls[-1]) if docker_calls else None,
    }


def doc_text(doc: dict) -> str:
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def golden_text(case: str) -> str:
    return (GOLDEN_DIR / f"{case}.json").read_text()


# ───────────────────────────── fixtures ─────────────────────────────

@pytest.fixture(scope="module")
def sandbox(tmp_path_factory):
    """Returns run(**kw): each call gets its own fresh sandbox directory."""
    base = tmp_path_factory.mktemp("start_vllm")
    counter = [0]

    def run(**kw) -> Run:
        counter[0] += 1
        return run_script(base / f"s{counter[0]}", **kw)
    return run


@pytest.fixture(scope="module")
def case_runs(sandbox):
    cache = {}

    def get(case: str) -> Run:
        if case not in cache:
            cache[case] = sandbox(**CASES[case])
        return cache[case]
    return get


# ───────────────────────────── the goldens ─────────────────────────────

@pytest.mark.parametrize("case", sorted(CASES))
def test_docker_argv_matches_golden(case, case_runs):
    text = doc_text(build_doc(case, case_runs(case)))
    path = GOLDEN_DIR / f"{case}.json"
    if REGEN:
        GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        pytest.skip(f"golden regenerated: {path}")
    assert path.exists(), f"missing golden {path}; see the module docstring"
    assert text == path.read_text(), f"docker argv differs from {path}"


def test_golden_directory_holds_exactly_the_known_cases():
    assert sorted(p.name for p in GOLDEN_DIR.glob("*")) == sorted(f"{c}.json" for c in CASES)


@pytest.mark.parametrize("index", [0, 1])
def test_calibrated_values_of_instance(index, case_runs):
    """The values the design names, asserted directly (not only through the golden file)."""
    run = case_runs(f"instance_{index}")
    assert run.returncode == 0, run.stderr
    rm, start = run.calls_of("docker")
    assert rm == ["rm", "-f", f"rapidalert_vllm_{index}"]
    s = summarise(start)
    assert s["container_name"] == f"rapidalert_vllm_{index}"
    assert s["detached"] is True
    assert serve_flag(s, "--port") == str(18000 + index)
    assert serve_flag(s, "--max-model-len") == "6144"
    assert serve_flag(s, "--max-num-seqs") == "4"
    assert serve_flag(s, "--limit-mm-per-prompt") == '{"image": 5}'
    assert s["mounts"] == [
        "<HOME>/huggingface:/data/models/huggingface",
        "<HOME>/.cache/rapidalert/vllm/triton:/root/.triton",
        "<HOME>/.cache/rapidalert/vllm/nv:/root/.nv",
        "<HOME>/.cache/rapidalert/vllm/vllm_cache:/root/.cache/vllm",
    ]
    # every capability file whose name starts with nvidia-cap<index+1>, in sorted order
    assert s["capability_devices"] == [
        ["<CAPS>/nvidia-cap1", "<CAPS>/nvidia-cap12", "<CAPS>/nvidia-cap13"],
        ["<CAPS>/nvidia-cap2", "<CAPS>/nvidia-cap21", "<CAPS>/nvidia-cap22"],
    ][index]
    assert f"EP_MODEL={SETTINGS['vllm_endpoints'][index]['model']}" in s["container_env"]
    assert s["image"] == "ghcr.io/nvidia-ai-iot/vllm:latest-jetson-thor"


def test_optional_flags_follow_the_endpoint_settings(case_runs):
    a = summarise(case_runs("instance_0").calls_of("docker")[-1])
    b = summarise(case_runs("instance_1").calls_of("docker")[-1])
    assert serve_flag(a, "--tokenizer") == "synthetic-org/tokenizer-a"
    assert serve_flag(a, "--quantization") == "awq"
    assert serve_flag(a, "--kv-cache-memory-bytes") == str(int(1.5 * 1024 ** 3))
    assert serve_flag(a, "--gpu-memory-utilization") == "0.31"
    for flag in ("--tokenizer", "--quantization", "--kv-cache-memory-bytes"):
        assert serve_flag(b, flag) is None
    assert serve_flag(b, "--gpu-memory-utilization") == "0.42"


def test_endpoint_without_own_values_takes_the_global_ones(case_runs):
    """quantization and gpu_utilization fall back to vllm_quantization and vllm_gpu_utilization,
    both for an endpoint that does not state them and for an index beyond the endpoint list."""
    for case in ("instance_0_endpoint_uses_globals", "instance_1_beyond_list_global_quantization"):
        run = case_runs(case)
        assert run.returncode == 0, run.stderr
        s = summarise(run.calls_of("docker")[-1])
        assert serve_flag(s, "--quantization") == "awq", case
        assert "EP_QUANTIZATION=awq" in s["container_env"], case
        assert serve_flag(s, "--gpu-memory-utilization") == "0.37", case
    first = summarise(case_runs("instance_0_endpoint_uses_globals").calls_of("docker")[-1])
    beyond = summarise(case_runs("instance_1_beyond_list_global_quantization").calls_of("docker")[-1])
    assert "EP_MODEL=synthetic-org/model-c" in first["container_env"]
    assert "EP_MODEL=synthetic-org/global-model" in beyond["container_env"]


@pytest.mark.parametrize("case,old,new", [
    ("instance_0_endpoint_uses_globals",
     "eps[$i].get('gpu_utilization', d.get('vllm_gpu_utilization', 0.95)) if",
     "eps[$i].get('gpu_utilization', 0.5) if"),
    ("instance_0_endpoint_uses_globals",
     "eps[$i].get('quantization', d.get('vllm_quantization', ''))",
     "eps[$i].get('quantization', '')"),
    ("instance_1_beyond_list_global_quantization",
     "if $i < len(eps) else d.get('vllm_quantization', ''))",
     "if $i < len(eps) else '')"),
])
def test_golden_fails_when_a_fallback_to_the_global_value_changes(case, old, new, sandbox):
    text = SCRIPT.read_text()
    assert text.count(old) == 1, f"mutation anchor not found exactly once: {old}"
    run = sandbox(script_text=text.replace(old, new), **CASES[case])
    assert run.returncode == 0, run.stderr
    assert doc_text(build_doc(case, run)) != golden_text(case)


def test_slice_uuid_from_settings_is_not_passed_to_docker(case_runs):
    """Today's behaviour: mig_uuid and sm_count are read by the script but never used. The slice
    is chosen by position only (capability files of slice number index+1), and the container
    always gets CUDA_VISIBLE_DEVICES=0 and NVIDIA_VISIBLE_DEVICES=all."""
    for index in (0, 1):
        start = case_runs(f"instance_{index}").calls_of("docker")[-1]
        joined = "\x00".join(start)
        assert SETTINGS["vllm_endpoints"][index]["mig_uuid"] not in joined
        env = summarise(start)["container_env"]
        assert "CUDA_VISIBLE_DEVICES=0" in env and "NVIDIA_VISIBLE_DEVICES=all" in env


# ───────────────────────────── what the script touches ─────────────────────────────

def test_script_is_executable_and_names_no_program_by_absolute_path():
    """run.sh and the container manager execute the file directly, so the mode is part of the
    contract. No program is named by an absolute path apart from the interpreter line, so a PATH
    made of stubs really does shadow everything the script runs."""
    assert os.access(SCRIPT, os.X_OK)
    text = SCRIPT.read_text()
    assert text.splitlines()[0] == INTERPRETER_LINE
    assert escape_reasons(text) == []
    assert escape_reasons(text.replace(INTERPRETER_LINE, "#!/bin/bash", 1)) != []


@pytest.mark.parametrize("line", [
    'PATH="/nonexistent-sandbox-escape:$PATH"',
    "export PATH=/nonexistent-sandbox-escape",
    "PATH+=:/nonexistent-sandbox-escape",
    "command -p true",
    "env -i true",
    "exec -c true",
    "/snap/bin/true",
    "$HOME/../usr/bin/true",
    '"${TOOL:-/opt/tool/tool}" --version',
    "unset DOCKER_HOST",
])
def test_a_copy_that_could_leave_the_sandbox_is_not_started(line, tmp_path):
    """A changed copy of the script (step 12 changes it) that could reach a program outside the
    stub directory is refused before it is written or started. The lines used here are harmless
    even if they ran."""
    anchor = "set -euo pipefail\n"
    text = SCRIPT.read_text()
    assert text.count(anchor) == 1
    base = tmp_path / "s"
    with pytest.raises(RuntimeError, match="NOT started"):
        run_script(base, settings=SETTINGS, index=0, script_text=text.replace(anchor, anchor + line + "\n"))
    assert not (base / "root" / "scripts" / "start_vllm.sh").exists()
    assert (base / "calls.log").read_bytes() == b""


def test_a_real_docker_client_would_find_no_daemon(sandbox):
    """Second line of defence: whatever the caller passes, the script's environment names a
    docker socket and a docker settings directory inside the sandbox, and neither exists."""
    run = sandbox(settings=SETTINGS, index=0,
                  extra_env={"DOCKER_HOST": "unix:///nonexistent-caller.sock", "DOCKER_CONFIG": "/nonexistent-caller"})
    assert run.returncode == 0, run.stderr
    bindir = Path(run.env["PATH"])
    assert os.pathsep not in run.env["PATH"] and bindir.name == "bin"
    assert run.env["DOCKER_HOST"] == "unix://" + str(bindir.parent / "no-docker.sock")
    assert run.env["DOCKER_CONFIG"] == str(bindir.parent / "docker-config")
    assert not (bindir.parent / "no-docker.sock").exists()
    assert not (bindir.parent / "docker-config").exists()
    assert "DOCKER_CONTEXT" not in run.env


def test_external_commands_and_side_effects(case_runs):
    """Every external command the script runs, and everything it creates."""
    run = case_runs("instance_0")
    assert run.returncode == 0, run.stderr
    assert run.commands == ["bash", "dirname", "docker", "mkdir", "python3"]
    for name in STUBBED:
        if name != "docker":
            assert run.calls_of(name) == [], f"start_vllm.sh called {name}"
    # two docker calls, in this order, and nothing else
    docker_calls = run.calls_of("docker")
    assert [c[:2] for c in docker_calls] == [["rm", "-f"], ["run", "-d"]]
    # the one mkdir, and what exists under the home directory afterwards
    assert run.calls_of("mkdir") == [[
        "-p",
        "<HOME>/.cache/rapidalert/vllm/triton",
        "<HOME>/.cache/rapidalert/vllm/nv",
        "<HOME>/.cache/rapidalert/vllm/vllm_cache",
    ]]
    assert run.home_tree == [
        ".cache/", ".cache/rapidalert/", ".cache/rapidalert/vllm/",
        ".cache/rapidalert/vllm/nv/", ".cache/rapidalert/vllm/triton/",
        ".cache/rapidalert/vllm/vllm_cache/",
    ]
    # nothing is written into the checkout; <HOME>/huggingface is mounted but not created
    assert run.root_tree == ["config/", "config/system.json", "scripts/", "scripts/start_vllm.sh"]
    # the id printed by `docker run` is the script's only output
    assert run.stdout == STUB_CONTAINER_ID + "\n"
    assert run.stderr == ""
    # python3 is used for nothing but reading the settings file
    python_calls = run.calls_of("python3")
    assert python_calls and all(c[0] == "-c" and "system.json" in c[1] for c in python_calls)


def test_real_docker_cannot_be_reached_from_the_sandbox(sandbox):
    """Proof that the sandbox is closed: with the docker stub taken away the script does not find
    any docker at all. (The sandbox check has already confirmed that before the script starts.)"""
    run = sandbox(settings=SETTINGS, index=0, docker=False)
    assert run.returncode == 127
    assert "docker: command not found" in run.stderr
    assert run.calls_of("docker") == []


def test_missing_argument_is_a_usage_error_before_any_command(sandbox):
    run = sandbox(settings=SETTINGS, args=[])
    assert run.returncode != 0
    assert "usage: start_vllm.sh <instance index>" in run.stderr
    assert run.commands == ["bash"]


# ───────────────────────────── variations around the goldens ─────────────────────────────

def test_byte_identical_copy_on_this_host(sandbox):
    """The unmodified script text: everything except the capability devices equals the golden,
    and the devices are the host's /dev/nvidia-caps/nvidia-cap<index+1>* in sorted order (none
    when the host has no such directory)."""
    for index in (0, 1):
        run = sandbox(settings=SETTINGS, index=index, caps="host")
        assert run.returncode == 0, run.stderr
        golden = json.loads(golden_text(f"instance_{index}"))
        rm, start = run.calls_of("docker")
        assert rm == golden["docker_calls"][0]
        assert without_devices(start) == without_devices(golden["docker_calls"][1])
        host = sorted(glob.glob(f"{CAPS_LITERAL}/nvidia-cap{index + 1}*")) \
            if os.path.isdir(CAPS_LITERAL) else []
        assert device_pairs(start) == host
        # the devices sit between the container environment and the mounts
        if host:
            first = start.index("--device")
            assert start[first - 2] == "-e" and start[first + 2 * len(host)] == "-v"


def test_host_without_capability_directory_gets_no_device(sandbox):
    run = sandbox(settings=SETTINGS, index=0, caps="absent")
    assert run.returncode == 0, run.stderr
    golden = json.loads(golden_text("instance_0"))
    start = run.calls_of("docker")[-1]
    assert device_pairs(start) == []
    assert start == without_devices(golden["docker_calls"][1])


def test_hf_token_of_the_caller_is_passed_on_the_command_line(sandbox, case_runs):
    """Today's behaviour: the caller's HF_TOKEN becomes a `-e HF_TOKEN=<value>` argument."""
    base = case_runs("instance_0").calls_of("docker")[-1]
    run = sandbox(settings=SETTINGS, index=0, extra_env={"HF_TOKEN": "synthetic-token"})
    start = run.calls_of("docker")[-1]
    assert "HF_TOKEN=" in base and "HF_TOKEN=synthetic-token" in start
    assert [a if a != "HF_TOKEN=synthetic-token" else "HF_TOKEN=" for a in start] == base


@pytest.mark.parametrize("settings_text", [None, "{ not json", "", "[1, 2]", "null"])
def test_unreadable_settings_are_refused_before_any_container_command(settings_text, sandbox):
    """Step 12 (on purpose, owner sign-off line): a settings file that is missing, not JSON or not
    a JSON object stops the script with exit 1. No docker command runs, nothing is created; it used
    to start a container from the fallbacks 4096 / 0.2 / no model name."""
    run = sandbox(settings=None, settings_text=settings_text, index=0)
    assert run.returncode == 1
    assert run.calls_of("docker") == []
    assert run.commands == ["bash", "dirname", "python3"]
    assert run.home_tree == []
    assert run.stdout == ""
    assert "cannot read" in run.stderr and "no container started" in run.stderr
    golden = json.loads(golden_text("no_settings_file_instance_0"))
    assert golden["exit_code"] == 1 and golden["docker_calls"] == [] and golden["summary"] is None


ENV_VARS = ("RAPIDALERT_CONFIG_DIR", "RAPIDALERT_MODELS_DIR", "RAPIDALERT_VLLM_CACHE_DIR", "RAPIDALERT_VLLM_IMAGE")


def test_empty_environment_values_give_todays_places(sandbox):
    """Each variable set but empty counts as unset: the argv is the golden's, byte for byte."""
    run = sandbox(settings=SETTINGS, index=0, extra_env={name: "" for name in ENV_VARS})
    assert run.returncode == 0, run.stderr
    assert doc_text(build_doc("instance_0", run)) == golden_text("instance_0")


def test_directories_and_image_come_from_the_environment(sandbox, tmp_path):
    """Settings directory, model directory, compile-cache directory and image reference from the
    environment; no settings file in the checkout, so the values can only come from there."""
    settings_dir, models_dir, cache_dir = (tmp_path / n for n in ("settings", "models", "cache"))
    settings_dir.mkdir()
    (settings_dir / "system.json").write_text(json.dumps(_mutated_settings(vllm_max_model_len=5120)))
    image = "registry.invalid/synthetic/model-server:test"
    run = sandbox(settings=None, index=1, extra_env={
        "RAPIDALERT_CONFIG_DIR": str(settings_dir), "RAPIDALERT_MODELS_DIR": str(models_dir),
        "RAPIDALERT_VLLM_CACHE_DIR": str(cache_dir), "RAPIDALERT_VLLM_IMAGE": image})
    assert run.returncode == 0, run.stderr
    rm, start = run.calls_of("docker")
    assert rm == ["rm", "-f", "rapidalert_vllm_1"]
    s = summarise(start)
    assert s["image"] == image
    assert serve_flag(s, "--max-model-len") == "5120"
    assert serve_flag(s, "--port") == "18001"
    assert f"EP_MODEL={SETTINGS['vllm_endpoints'][1]['model']}" in s["container_env"]
    assert s["mounts"] == [
        f"{models_dir}:/data/models/huggingface",
        f"{cache_dir}/triton:/root/.triton",
        f"{cache_dir}/nv:/root/.nv",
        f"{cache_dir}/vllm_cache:/root/.cache/vllm",
    ]
    assert sorted(p.name for p in cache_dir.iterdir()) == ["nv", "triton", "vllm_cache"]
    assert run.home_tree == []          # nothing under the caller's home
    python_calls = run.calls_of("python3")
    assert python_calls and all(str(settings_dir / "system.json") in c[1] for c in python_calls)


@pytest.mark.parametrize("name", ["it's", "back\\slash"])
def test_a_settings_path_that_cannot_be_quoted_is_refused(name, sandbox, tmp_path):
    settings_dir = tmp_path / name
    settings_dir.mkdir()
    (settings_dir / "system.json").write_text(json.dumps(SETTINGS))
    run = sandbox(settings=None, index=0, extra_env={"RAPIDALERT_CONFIG_DIR": str(settings_dir)})
    assert run.returncode == 1
    assert run.calls_of("docker") == [] and run.calls_of("python3") == []
    assert "may not contain a quote or a backslash" in run.stderr


def test_readable_settings_without_keys_use_other_fallbacks(case_runs):
    """Today's behaviour: an empty but valid settings file gives the model name 'None' and a GPU
    share of 0.95, not the '' and 0.2 of the unreadable-file path."""
    s = summarise(case_runs("empty_settings_instance_0").calls_of("docker")[-1])
    assert "EP_MODEL=None" in s["container_env"]
    assert serve_flag(s, "--gpu-memory-utilization") == "0.95"
    assert serve_flag(s, "--max-model-len") == "4096"
    assert serve_flag(s, "--max-num-seqs") == "4"
    assert serve_flag(s, "--port") == "8000"


# ───────────────────────────── proof that the golden bites ─────────────────────────────

def _mutated_settings(**changes) -> dict:
    s = copy.deepcopy(SETTINGS)
    s.update(changes)
    return s


@pytest.mark.parametrize("old,new", [
    ("'{\\\"image\\\": 5}'", "'{\\\"image\\\": 6}'"),
    ("--shm-size=4g", "--shm-size=8g"),
    ("--max-num-seqs \\\"${VLLM_MAX_SEQS}\\\"", "--max-num-seqs \\\"8\\\""),
    ("CNAME=\"rapidalert_vllm_${i}\"", "CNAME=\"rapidalert_model_${i}\""),
])
def test_golden_fails_when_the_script_changes(old, new, sandbox):
    """A changed copy of the script must NOT match the golden."""
    text = SCRIPT.read_text()
    assert text.count(old) == 1, f"mutation anchor not found exactly once: {old}"
    run = sandbox(settings=SETTINGS, index=0, script_text=text.replace(old, new))
    assert run.returncode == 0, run.stderr
    assert doc_text(build_doc("instance_0", run)) != golden_text("instance_0")


@pytest.mark.parametrize("changes", [
    {"vllm_max_model_len": 4096},
    {"vllm_max_seqs": 5},
    {"vllm_port_start": 18010},
])
def test_golden_fails_when_a_setting_changes(changes, sandbox):
    run = sandbox(settings=_mutated_settings(**changes), index=0)
    assert run.returncode == 0, run.stderr
    doc = build_doc("instance_0", run)
    doc["settings"] = SETTINGS      # same header as the golden: only the argv may differ
    assert doc_text(doc) != golden_text("instance_0")
    assert doc["docker_calls"] != json.loads(golden_text("instance_0"))["docker_calls"]
