"""
Pins: the first half of principle P5 of the restructure design, "machine code behind one
adapter": the words that belong to this board and its host (hwmon chip names, MIG,
/dev/nvidia-caps, the hardware decoder elements, nmcli, docker, loginctl, gdm, anydesk and
network interface names) appear only under backend/platform/thor, scripts/start_vllm.sh,
scripts/stream_transcode.sh and packaging/thor. The files are read as text (nothing from backend
is imported); Python comments and docstrings and `#` lines of scripts are not looked at.
platform_tokens_allowlist.txt lists today's occurrences elsewhere as `file | token | count`;
the test fails on an occurrence that is not listed (or more of them) AND on a listed occurrence
that is gone, so the list only shrinks.

Scanned: backend/, scripts/, packaging/, run.sh, stop.sh, rapidalert.service.

Relied on by: step 31 (platform adapter, one facet per commit) and step 24 (host add-ons move to
packaging/thor); every other step must not add machine words to a feature.

Regenerate on purpose (from the checkout root):
    python3 -m tests.architecture.test_platform_tokens --regenerate
An allow-list may change only in a commit that carries the owner's sign-off.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Dict, Tuple

from . import ratchet

ALLOWLIST = ratchet.HERE / "platform_tokens_allowlist.txt"
REGENERATE = "python3 -m tests.architecture.test_platform_tokens --regenerate"
WHAT = "platform words outside the adapter (P5)"
SCOPE = ("backend", "scripts", "packaging", "run.sh", "stop.sh", "rapidalert.service")
HOMES = ("backend/platform/thor/", "packaging/thor/", "scripts/start_vllm.sh", "scripts/stream_transcode.sh")
HEADER = (
    "Today's machine words outside the platform adapter: `file | token | count`.",
    "The tokens are the fixed list TOKENS in test_platform_tokens.py.",
    "The test fails on an occurrence that is not listed and on a listed occurrence that is gone:",
    "this file only shrinks.",
    f"Rewritten with: {REGENERATE}",
    ratchet.SIGN_OFF,
)

# The fixed word list of P5. Generic names of hardware parts and host tools; no site value.
TOKENS: Dict[str, "re.Pattern[str]"] = {
    "hwmon": re.compile(r"hwmon", re.IGNORECASE),
    "hwmon-chip": re.compile(r"\b(?:ina238|ina3221|tmp451|soctherm_oc|pwmfan|pwm_tach|pwm-fan)\b"),
    "mig": re.compile(r"(?<![A-Za-z])mig(?![A-Za-z])", re.IGNORECASE),       # MIG, mig_uuid; not "migrate"
    "nvidia-caps": re.compile(r"/dev/nvidia-caps"),
    "nv-decoder": re.compile(r"nvurisrcbin|nvv4l2"),
    "nmcli": re.compile(r"\bnmcli\b"),
    "docker": re.compile(r"docker", re.IGNORECASE),
    "loginctl": re.compile(r"\bloginctl\b"),
    "gdm": re.compile(r"\bgdm\d?\b"),
    "anydesk": re.compile(r"anydesk", re.IGNORECASE),
    # predictable interface names (enP2p1s0, wlp3s0), eth0, wlan0: a pattern, not a list of this machine's names
    "interface-name": re.compile(r"\b(?:en|wl|ww)[Pp]\d+[ps]\d+(?:[a-z]\d+)*\b|\b(?:eth|wlan)\d\b"),
}


def collect(root: Path) -> Tuple[ratchet.Found, ratchet.Sites]:
    found: ratchet.Found = ratchet.Found()
    sites: ratchet.Sites = {}
    for file in ratchet.files_under(root, SCOPE):
        path = ratchet.rel(root, file)
        if path.startswith(HOMES):
            continue
        for number, line in ratchet.code_lines(file):
            if not line.strip():
                continue
            for token, pattern in TOKENS.items():
                times = len(pattern.findall(line))
                if times:
                    ratchet.note(found, sites, ratchet.key(path, token), f"{path}:{number}", times)
    return found, sites


# ── The gate on this checkout ───────────────────────────────────────

def test_no_new_platform_word_outside_the_adapter():
    found, sites = collect(ratchet.ROOT)
    ratchet.assert_no_new(found, sites, ALLOWLIST, WHAT, REGENERATE)


def test_allowlist_has_no_line_that_no_longer_occurs():
    found, _sites = collect(ratchet.ROOT)
    ratchet.assert_no_stale(found, ALLOWLIST, WHAT, REGENERATE)


# ── Proof that the rule bites (a synthetic tree, no product code) ───

_CLEAN = {
    "backend/platform/thor/gpu.py": "CAPS = '/dev/nvidia-caps'\ncmd = ['docker', 'inspect']\nmig_uuid = 'MIG-0'\n",
    "packaging/thor/guard.sh": "nmcli radio wifi on\nloginctl list-sessions\n",
    "scripts/start_vllm.sh": "docker run --device /dev/nvidia-caps image\n",
    "scripts/stream_transcode.sh": "gst-launch-1.0 nvurisrcbin uri=$1 ! nvv4l2h264enc\n",
    "backend/ops/metrics.py": (
        '"""Reads what the platform adapter gives it; docker and MIG in a docstring are not code."""\n'
        "# nmcli in a comment is not code\n"
        "def migrate(settings):\n    return settings.migration, 'method', 'length'\n"),
    "scripts/other.sh": "#!/bin/bash\n# docker in a comment line\necho migrate\n",
}

_PLANTED = [
    ("backend/ops/metrics.py", "for hw in glob('/sys/class/hwmon/hwmon*'):\n    pass\n", "hwmon", 2),
    ("backend/ops/metrics.py", "if chip == 'ina3221' or chip == 'tmp451':\n    pass\n", "hwmon-chip", 2),
    ("backend/ops/metrics.py", "uuid = cfg.get('mig_uuid')\nlabel = 'MIG slice'\n", "mig", 2),
    ("backend/ops/metrics.py", "caps = '/dev/nvidia-caps/nvidia-cap1'\n", "nvidia-caps", 1),
    ("backend/ops/metrics.py", "pipe = 'nvurisrcbin uri=x ! nvv4l2decoder'\n", "nv-decoder", 2),
    ("backend/ops/metrics.py", "cmd = ['nmcli', '-t', 'dev']\n", "nmcli", 1),
    ("backend/ops/metrics.py", "cmd = ['docker', 'ps']\nhint = 'Docker is down'\n", "docker", 2),
    ("backend/ops/metrics.py", "cmd = ['loginctl', 'list-sessions']\n", "loginctl", 1),
    ("backend/ops/metrics.py", "unit = 'gdm3'\n", "gdm", 1),
    ("backend/ops/metrics.py", "cmd = ['anydesk', '--version']\n", "anydesk", 1),
    ("backend/ops/metrics.py", "eth = 'enP2p1s0'\nwifi = 'wlan0'\n", "interface-name", 2),
    ("scripts/other.sh", "docker ps -a\n", "docker", 1),
    ("run.sh", "nmcli dev status\n", "nmcli", 1),
]


def test_a_tree_with_the_words_in_their_homes_is_clean(tmp_path):
    ratchet.write_tree(tmp_path, _CLEAN)
    assert dict(collect(tmp_path)[0]) == {}


def test_each_token_reports_a_planted_word(tmp_path):
    for number, (file, source, token, times) in enumerate(_PLANTED):
        tree = ratchet.write_tree(tmp_path / str(number), {**_CLEAN, file: source})
        found, _sites = collect(tree)
        assert dict(found) == {f"{file} | {token}": times}, (source, dict(found))


def test_one_more_word_in_a_listed_file_fails(tmp_path):
    import pytest
    allow = tmp_path / "allow.txt"
    allow.write_text("backend/ops/metrics.py | docker | 1\n")
    tree = ratchet.write_tree(tmp_path / "t", {"backend/ops/metrics.py": "a = ['docker', 'ps']\nb = ['docker', 'logs']\n"})
    found, sites = collect(tree)
    with pytest.raises(AssertionError, match="new violation"):
        ratchet.assert_no_new(found, sites, allow, WHAT, REGENERATE)
    with pytest.raises(AssertionError, match="no longer occur"):
        ratchet.assert_no_stale(ratchet.Found(), allow, WHAT, REGENERATE)


if __name__ == "__main__":
    sys.exit(ratchet.regenerate_main(sys.argv[1:], collect, ALLOWLIST, HEADER))
