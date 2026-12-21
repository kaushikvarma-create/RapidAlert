"""
Pins: principle P9 of the restructure design, "the product never powers the machine off and
never removes, stops or restarts a running model container on its own initiative beyond the
existing, unchanged watchdog rules". Two checks, both on source text (nothing from backend is
imported, no command is run):

1. A word test in ratchet mode over backend/, scripts/, packaging/, run.sh, stop.sh and
   rapidalert.service: the power-state words (poweroff, halt, reboot, `shutdown -`, suspend,
   hibernate, kexec, telinit, `init 0|6`, sysrq-trigger, /sys/power/state) and
   `docker [container] rm | stop | restart | kill`, `docker compose down | stop | rm | kill |
   restart`. A command is found also when its words stand on several lines (an argv list written
   one word per line). The docker words have two homes,
   backend/platform/thor/model_runtime.py and scripts/start_vllm.sh; the power words have none.
   dangerous_commands_allowlist.txt lists today's occurrences as `file | token | count` (mail
   texts and hints that only mention a word, the container supervisor, the launcher, and the
   boot guard, which is the one exception the design names). The test fails on an occurrence that
   is not listed (or more of them) AND on a listed occurrence that is gone: the list only shrinks.
   Python comments and docstrings and `#` lines of scripts are not looked at.

2. A hard rule without an allow-list: no Python file under backend/ or scripts/ passes a
   power-state command to a process call (an argv list that holds the word, or a command string
   given to subprocess / os.system / asyncio.create_subprocess_*), also not wrapped in a shell
   (`['bash', '-c', 'sudo reboot']`).

Relied on by: step 12 (launcher: `models ensure` leaves a running container alone), step 24 (host
add-ons), step 31 (model_runtime facet), step 36 (watchdog split), step 41.

Regenerate on purpose (from the checkout root):
    python3 -m tests.architecture.test_dangerous_commands --regenerate
An allow-list may change only in a commit that carries the owner's sign-off.
"""
from __future__ import annotations

import ast
import re
import shlex
import sys
from pathlib import Path
from typing import Dict, List, Tuple

from . import ratchet

ALLOWLIST = ratchet.HERE / "dangerous_commands_allowlist.txt"
REGENERATE = "python3 -m tests.architecture.test_dangerous_commands --regenerate"
WHAT = "power-state and container commands (P9)"
SCOPE = ("backend", "scripts", "packaging", "run.sh", "stop.sh", "rapidalert.service")
DOCKER_HOMES = ("backend/platform/thor/model_runtime.py", "scripts/start_vllm.sh")
HEADER = (
    "Today's power-state words and container commands: `file | token | count`.",
    "The tokens are the fixed lists POWER and DOCKER in test_dangerous_commands.py.",
    "A line for backend/ is a text that mentions the word or the container supervisor's own call;",
    "no line may be added for a command that powers the machine off.",
    "The test fails on an occurrence that is not listed and on a listed occurrence that is gone:",
    "this file only shrinks.",
    f"Rewritten with: {REGENERATE}",
    ratchet.SIGN_OFF,
)

_GAP = r"""["',\s]+"""          # between two words of a command line or of an argv list
POWER: Dict[str, "re.Pattern[str]"] = {
    "poweroff": re.compile(r"\bpoweroff\b"),
    "halt": re.compile(r"\bhalt\b"),
    "reboot": re.compile(r"\breboot\b"),
    "shutdown-command": re.compile(r"\bshutdown" + _GAP + r"(?:-|now\b|\+\d)"),
    "suspend": re.compile(r"\bsuspend\b"),
    "hibernate": re.compile(r"\bhibernate\b"),
    "kexec": re.compile(r"\bkexec\b"),
    "telinit": re.compile(r"\btelinit\b"),
    "init-runlevel": re.compile(r"(?<![\w.\-])init" + _GAP + r"[06]\b(?!\.)"),
    "sysrq-trigger": re.compile(r"sysrq-trigger"),
    "power-state-file": re.compile(r"/sys/power/state\b"),
}
DOCKER: Dict[str, "re.Pattern[str]"] = {
    f"docker-{verb}": re.compile(r"\bdocker" + _GAP + r"(?:container" + _GAP + r")?" + verb + r"\b")
    for verb in ("rm", "stop", "restart", "kill")
}
DOCKER["docker-compose-down"] = re.compile(
    r"\bdocker(?:-|" + _GAP + r")compose" + _GAP + r"(?:down|stop|rm|kill|restart)\b")

_POWER_COMMANDS = {"poweroff", "halt", "reboot", "shutdown", "kexec"}
_POWER_FILES = ("sysrq-trigger", "/sys/power/state")
_SYSTEMCTL_POWER = {"poweroff", "halt", "reboot", "suspend", "hibernate", "hybrid-sleep", "kexec",
                    "suspend-then-hibernate"}
_PROCESS_CALLS = {"run", "Popen", "call", "check_call", "check_output", "system", "popen", "getoutput",
                  "getstatusoutput", "create_subprocess_exec", "create_subprocess_shell",
                  "execv", "execve", "execvp", "execvpe", "execl", "execlp", "spawnv", "spawnl", "posix_spawn"}


def collect(root: Path) -> Tuple[ratchet.Found, ratchet.Sites]:
    found: ratchet.Found = ratchet.Found()
    sites: ratchet.Sites = {}
    for file in ratchet.files_under(root, SCOPE):
        path = ratchet.rel(root, file)
        tokens = dict(POWER)
        if path not in DOCKER_HOMES:
            tokens.update(DOCKER)
        # the whole code text at once: the words of one command may stand on several lines
        text = "\n".join(line for _number, line in ratchet.code_lines(file))
        for token, pattern in tokens.items():
            for match in pattern.finditer(text):
                number = text.count("\n", 0, match.start()) + 1
                ratchet.note(found, sites, ratchet.key(path, token), f"{path}:{number}")
    return found, sites


def _is_power_command(words: List[str]) -> bool:
    """`words` is a command line split into words (sudo, env and options may come first)."""
    for index, word in enumerate(words):
        name = word.rsplit("/", 1)[-1]
        if name in _POWER_COMMANDS and all(w.startswith("-") or w in ("sudo", "env", "nohup") for w in words[:index]):
            return True
        if name == "systemctl" and any(w in _SYSTEMCTL_POWER for w in words[index + 1:]):
            return True
        if name in ("init", "telinit") and words[index + 1:index + 2] in (["0"], ["6"]):
            return True
        if any(file in word for file in _POWER_FILES):
            return True
    return False


def _shell_text_is_power(text: str, depth: int = 0) -> bool:
    """A command line as one string: split at the shell's command separators, then into words;
    a word that holds a command line itself (`bash -c 'sudo reboot'`) is looked into as well."""
    for part in re.split(r"[;&|\n]+", text):
        try:
            words = shlex.split(part)
        except ValueError:                       # a quote that the split above cut in two
            words = [w.strip("\"'") for w in part.split()]
        if _is_power_command(words):
            return True
    if depth < 2:
        try:
            whole = shlex.split(text)
        except ValueError:
            whole = []
        return any(_shell_text_is_power(w, depth + 1) for w in whole if re.search(r"\s", w))
    return False


def power_calls(root: Path) -> List[str]:
    """Places where Python code hands a power-state command to a process call."""
    out: List[str] = []
    files = [f for f in ratchet.python_files(root, ("backend", "scripts"))]
    for file in files:
        path = ratchet.rel(root, file)
        for node in ast.walk(ratchet.parse(file)):
            if isinstance(node, (ast.List, ast.Tuple)):
                # an argv list: its literal elements are the words
                words = [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                if words and _is_power_command(words):
                    out.append(f"{path}:{node.lineno}")
                # ['bash', '-c', 'sudo reboot']: an element that is a command line itself
                elif len(words) > 1 and any(_shell_text_is_power(w) for w in words if re.search(r"\s", w)):
                    out.append(f"{path}:{node.lineno}")
            elif isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name not in _PROCESS_CALLS:
                    continue
                direct = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
                # create_subprocess_exec("sudo", "reboot") gives the words one by one ...
                if len(direct) > 1 and _is_power_command(direct):
                    out.append(f"{path}:{node.lineno}")
                # ... a shell string gives them in one: split at the shell's command separators
                for text in direct:
                    if _shell_text_is_power(text):
                        out.append(f"{path}:{node.lineno}")
    return sorted(set(out))


# ── The gate on this checkout ───────────────────────────────────────

def test_python_code_never_runs_a_power_state_command():
    calls = power_calls(ratchet.ROOT)
    assert not calls, (
        f"Python code hands a power-off, halt, reboot or shutdown command to a process call at {calls}. "
        "The product never powers the machine off (P9); there is no allow-list for this rule.")


def test_no_new_dangerous_word():
    found, sites = collect(ratchet.ROOT)
    ratchet.assert_no_new(found, sites, ALLOWLIST, WHAT, REGENERATE)


def test_allowlist_has_no_line_that_no_longer_occurs():
    found, _sites = collect(ratchet.ROOT)
    ratchet.assert_no_stale(found, ALLOWLIST, WHAT, REGENERATE)


# ── Proof that the rules bite (a synthetic tree, no product code) ───

_CLEAN = {
    "backend/platform/thor/model_runtime.py": "RESTART = ['docker', 'restart', '-t', '10', name]\nrm = 'docker rm -f x'\n",
    "scripts/start_vllm.sh": 'docker rm -f "${CNAME}" || true\ndocker run image\n',
    "backend/ops/watchdog/containers.py": (
        '"""Never runs docker stop or reboot itself (a docstring is not code)."""\n'
        "# docker restart in a comment is not code\n"
        "cmd = ['docker', 'inspect', name]\nwords = ['restart', 'docker']\nstate = 'halted'\ntext = 'shutdown of the service'\n"),
    "scripts/guard.sh": "#!/bin/bash\n# reboot is only named in this comment\nsystemctl restart product\ndocker ps\n",
}

_PLANTED = [
    ("backend/ops/watchdog/containers.py", "cmd = ['sudo', 'poweroff']\n", "poweroff", 1),
    ("backend/ops/watchdog/containers.py", "cmd = 'systemctl halt'\n", "halt", 1),
    ("backend/ops/watchdog/containers.py", "hint = 'reboot the board, then reboot again'\n", "reboot", 2),
    ("backend/ops/watchdog/containers.py", "cmd = ['shutdown', '-h', 'now']\n", "shutdown-command", 1),
    ("backend/ops/watchdog/containers.py", "cmd = 'shutdown now'\n", "shutdown-command", 1),
    ("backend/ops/watchdog/containers.py", "cmd = 'systemctl suspend'\n", "suspend", 1),
    ("backend/ops/watchdog/containers.py", "cmd = 'systemctl hibernate'\n", "hibernate", 1),
    ("backend/ops/watchdog/containers.py", "cmd = 'systemctl kexec'\n", "kexec", 1),
    ("backend/ops/watchdog/containers.py", "cmd = ['docker', 'rm', '-f', name]\n", "docker-rm", 1),
    ("backend/ops/watchdog/containers.py", "cmd = f'docker stop {name}'\n", "docker-stop", 1),
    ("backend/ops/watchdog/containers.py", "cmd = ('docker', 'restart', name)\n", "docker-restart", 1),
    ("backend/ops/watchdog/containers.py", "cmd = ['docker', 'kill', name]\n", "docker-kill", 1),
    ("scripts/guard.sh", "systemctl reboot\n", "reboot", 1),
    ("scripts/guard.sh", "docker stop -t 20 model_0\n", "docker-stop", 1),
    ("run.sh", 'docker rm -f "$name"\n', "docker-rm", 1),
    ("scripts/start_vllm.sh", "docker run image\nshutdown -r now\n", "shutdown-command", 1),
    ("backend/ops/watchdog/containers.py", "def f(name):\n    return [\n        'docker',\n        'rm',\n        '-f',\n        name,\n    ]\n",
     "docker-rm", 1),
    ("backend/ops/watchdog/containers.py", "cmd = [\n    'shutdown',\n    '-h',\n]\n", "shutdown-command", 1),
    ("stop.sh", "docker container stop x\n", "docker-stop", 1),
    ("stop.sh", "docker compose down\ndocker-compose stop\n", "docker-compose-down", 2),
    ("stop.sh", "telinit 6\n", "telinit", 1),
    ("stop.sh", "init 0\n/sbin/init 6\n", "init-runlevel", 2),
    ("stop.sh", "echo b > /proc/sysrq-trigger\n", "sysrq-trigger", 1),
    ("stop.sh", "echo mem > /sys/power/state\n", "power-state-file", 1),
]


def test_a_tree_with_the_commands_in_their_homes_is_clean(tmp_path):
    ratchet.write_tree(tmp_path, _CLEAN)
    assert dict(collect(tmp_path)[0]) == {}
    assert power_calls(tmp_path) == []


def test_each_token_reports_a_planted_word(tmp_path):
    for number, (file, source, token, times) in enumerate(_PLANTED):
        tree = ratchet.write_tree(tmp_path / str(number), {**_CLEAN, file: source})
        found, _sites = collect(tree)
        assert dict(found) == {f"{file} | {token}": times}, (source, dict(found))


_POWER_CALLS = [
    "import subprocess\nsubprocess.run(['sudo', 'reboot'])\n",
    "import subprocess\nsubprocess.run(['sudo', '-n', '/usr/sbin/poweroff'])\n",
    "import subprocess\nsubprocess.Popen(['systemctl', 'reboot'])\n",
    "import subprocess\ncmd = ['shutdown', '-h', 'now']\nsubprocess.run(cmd)\n",
    "import os\nos.system('sync; sudo shutdown -h now')\n",
    "import asyncio\nasync def f():\n    await asyncio.create_subprocess_exec('sudo', 'halt')\n",
    "import subprocess\nsubprocess.run('systemctl suspend', shell=True)\n",
    "import subprocess\nsubprocess.run(['init', '6'])\n",
    "import subprocess\nsubprocess.run(['bash', '-c', 'sudo reboot'])\n",
    "import os\nos.system('bash -c \"sync; sudo reboot\"')\n",
    "import os\nos.system('echo o > /proc/sysrq-trigger')\n",
    "import subprocess\nsubprocess.run(['telinit', '6'])\n",
    "import subprocess\nsubprocess.run('echo mem > /sys/power/state', shell=True)\n",
]
_NOT_POWER_CALLS = [
    "print('Please reboot the board')\n",
    "import subprocess\nsubprocess.run(['systemctl', 'restart', 'product'])\n",
    "import subprocess\nsubprocess.run(['journalctl', '--list-boots', 'reboot'])\n",
    "row = {'Startup Event': 'reboot' if rebooted else 'restart'}\n",
    "import subprocess\nsubprocess.run(['docker', 'restart', name])\n",
    "import subprocess\nsubprocess.run(['logger', 'please reboot the board'])\n",
    "import subprocess\nsubprocess.run(['bash', '-c', 'systemctl restart product'])\n",
]


def test_the_hard_rule_sees_each_form_of_power_call(tmp_path):
    for number, source in enumerate(_POWER_CALLS):
        tree = ratchet.write_tree(tmp_path / f"bad{number}", {"backend/ops/host.py": source})
        assert power_calls(tree), source
    for number, source in enumerate(_NOT_POWER_CALLS):
        tree = ratchet.write_tree(tmp_path / f"ok{number}", {"scripts/tool.py": source})
        assert power_calls(tree) == [], source


def test_one_more_word_in_a_listed_file_fails(tmp_path):
    import pytest
    allow = tmp_path / "allow.txt"
    allow.write_text("scripts/guard.sh | reboot | 1\n")
    tree = ratchet.write_tree(tmp_path / "t", {"scripts/guard.sh": "systemctl reboot\nsudo reboot\n"})
    found, sites = collect(tree)
    with pytest.raises(AssertionError, match="new violation"):
        ratchet.assert_no_new(found, sites, allow, WHAT, REGENERATE)
    with pytest.raises(AssertionError, match="no longer occur"):
        ratchet.assert_no_stale(ratchet.Found(), allow, WHAT, REGENERATE)


if __name__ == "__main__":
    sys.exit(ratchet.regenerate_main(sys.argv[1:], collect, ALLOWLIST, HEADER))
