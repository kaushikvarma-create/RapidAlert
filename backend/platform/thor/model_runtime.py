"""
The model containers as the launcher sees them: the read-only questions run.sh asks (does the
server answer and with which model, is the container running, since when, which containers
exist), the two changes it makes (remove a container, start one through scripts/start_vllm.sh)
and the environment the start script is given. Every command goes through the runner
(backend/platform/thor/runner.py); this module decides nothing, backend/cli/models.py does.

The container commands are the ones of run.sh, word for word:
    docker ps -aq --filter name=rapidalert_vllm_          list (with docker inspect --format '{{.Name}}')
    docker inspect -f '{{.State.Running}}' <name>         running / not running / missing
    docker inspect -f '{{.State.StartedAt}}' <name>       start time of a running container
    docker rm -f <name>                                   remove (output discarded, failure ignored)
    scripts/start_vllm.sh <i>                             start (stdout discarded)
One reading is stricter than run.sh: docker inspect counts as "missing" only when docker says
so ("No such object" / "No such container", as the container manager reads it), and a reply
other than true or false counts as "unknown". run.sh took every failure as missing and every
reply other than true as not running, which leads to `docker rm -f` of a container that may be
running.

Importing this module creates and opens nothing.
"""
from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

from backend.core import paths

PREFIX = "rapidalert_vllm_"
SCRIPT_NAME = "start_vllm.sh"
PROBE_PATH = "/v1/models"
PROBE_TIMEOUT_SEC = 10.0
INSPECT_TIMEOUT_SEC = 30.0
REMOVE_TIMEOUT_SEC = 120.0

RUNNING, NOT_RUNNING, MISSING, UNKNOWN = "running", "not_running", "missing", "unknown"

# Environment of the start script. The settings directory is always passed, so the script reads
# the same system.json as the Python side (paths.config_dir()); the other three are passed on
# from this process's environment when set, otherwise the script uses today's places.
CONFIG_DIR_VAR = paths.CONFIG_DIR_VAR           # RAPIDALERT_CONFIG_DIR
MODELS_DIR_VAR = "RAPIDALERT_MODELS_DIR"        # default $HOME/huggingface
VLLM_CACHE_DIR_VAR = "RAPIDALERT_VLLM_CACHE_DIR"  # default $HOME/.cache/rapidalert/vllm
VLLM_IMAGE_VAR = "RAPIDALERT_VLLM_IMAGE"        # default the image tag of start_vllm.sh

_STARTED_AT = re.compile(r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)$")


class RuntimeUnavailable(RuntimeError):
    """The container list could not be read (run.sh stops there: errexit)."""


def container_name(index: int) -> str:
    return f"{PREFIX}{index}"


def start_script() -> Path:
    return paths.scripts_dir() / SCRIPT_NAME


def start_script_env(base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """The environment for scripts/start_vllm.sh: `base` (default: this process's) with the
    settings directory of the path resolver. With no RAPIDALERT_* variable set that is
    <checkout>/config, the script's own default, so nothing changes."""
    env = dict(os.environ if base is None else base)
    env[CONFIG_DIR_VAR] = str(paths.config_dir())
    return env


def started_epoch(text: str, now: float) -> float:
    """State.StartedAt as `date -d <text> +%s` reads it in run.sh: an RFC 3339 time; the empty
    string is today 00:00 local time; anything else that cannot be read is 0."""
    text = text.strip()
    if not text:
        local = datetime.fromtimestamp(now).astimezone()
        return local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    m = _STARTED_AT.match(text)
    if not m:
        return 0.0
    year, month, day, hour, minute, second = (int(g) for g in m.groups()[:6])
    fraction = float("0." + m.group(7)) if m.group(7) else 0.0
    zone = m.group(8)
    if zone == "Z":
        tz = timezone.utc
    else:
        sign = 1 if zone[0] == "+" else -1
        digits = zone[1:].replace(":", "")
        tz = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:])))
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=tz).timestamp() + fraction
    except (ValueError, OverflowError):
        return 0.0


class ModelRuntime:
    def __init__(self, runner, script: Optional[Path] = None) -> None:
        self.runner = runner
        self.script = Path(script) if script is not None else start_script()

    # ── read-only ──────────────────────────────────────────────────

    def served_model(self, port: int) -> Tuple[bool, str]:
        """(answers, model). answers: GET /v1/models gave a reply below 400. model: data[0].id of
        the reply, or '' when it cannot be read (run.sh compares '' like any other name)."""
        body = self.runner.http_get(port, PROBE_PATH, PROBE_TIMEOUT_SEC)
        if body is None:
            return False, ""
        try:
            return True, str(json.loads(body)["data"][0]["id"])
        except (ValueError, KeyError, IndexError, TypeError):
            return True, ""

    def state(self, name: str) -> Tuple[str, str]:
        """(running | not_running | missing | unknown, what docker said when it was not a plain answer)."""
        done = self.runner.run(["docker", "inspect", "-f", "{{.State.Running}}", name],
                               timeout=INSPECT_TIMEOUT_SEC)
        if done.returncode == 0:
            answer = done.stdout.strip()
            if answer == "true":
                return RUNNING, ""
            if answer == "false":
                return NOT_RUNNING, ""
            return UNKNOWN, f"unexpected reply {answer[:80]!r}"
        said = done.stderr.strip()
        if "no such object" in said.lower() or "no such container" in said.lower():
            return MISSING, ""
        return UNKNOWN, f"inspect failed (exit {done.returncode}): {said[:200]}"

    def age_seconds(self, name: str) -> int:
        """Seconds since State.StartedAt, as run.sh computes it (a failed read is the empty string)."""
        done = self.runner.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", name],
                               timeout=INSPECT_TIMEOUT_SEC)
        text = done.stdout.strip() if done.returncode == 0 else ""
        now = self.runner.now()
        return int(math.floor(now)) - int(math.floor(started_epoch(text, now)))

    def names(self) -> List[str]:
        """Names of every container whose name contains the prefix (docker ps -a filter)."""
        listed = self.runner.run(["docker", "ps", "-aq", "--filter", f"name={PREFIX}"],
                                 timeout=INSPECT_TIMEOUT_SEC)
        if listed.returncode != 0:
            raise RuntimeUnavailable(f"container list failed (exit {listed.returncode}): {listed.stderr.strip()[:200]}")
        out = []
        for cid in listed.stdout.split():
            named = self.runner.run(["docker", "inspect", "--format", "{{.Name}}", cid], timeout=INSPECT_TIMEOUT_SEC)
            if named.returncode != 0:
                raise RuntimeUnavailable(f"name of {cid} could not be read: {named.stderr.strip()[:200]}")
            name = named.stdout.strip()
            out.append(name[1:] if name.startswith("/") else name)
        return out

    # ── changes ────────────────────────────────────────────────────

    def remove(self, name: str) -> None:
        """docker rm -f <name>; run.sh ignores the outcome (|| true)."""
        self.runner.run(["docker", "rm", "-f", name], timeout=REMOVE_TIMEOUT_SEC, discard_stdout=True)

    def start(self, index: int, env: Optional[Mapping[str, str]] = None):
        """scripts/start_vllm.sh <index>, stdout discarded; returns the runner's Completed."""
        return self.runner.run([str(self.script), str(index)], timeout=None,
                               env=start_script_env() if env is None else env, discard_stdout=True)
