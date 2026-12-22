"""
Pins: the second half of principle P5 of the restructure design, "site text in no code": what
belongs to one installation (a home directory, a mail address, an address of the site network,
the site's time zone, a phone number) appears nowhere under backend/, frontend/ or
packaging/defaults. The files are read as raw text, comments included, because the repository is
public (nothing from backend is imported).

The word list below holds NO site value: only generic tokens ('/home/', 'IST') and structural
patterns (the shape of a mail address, of a private-network address, of a time-zone name).
A site name, a provider name or an SSID cannot be recognised by its shape and is not covered.
site_tokens_allowlist.txt lists today's occurrences as `file | pattern | count`; neither that
file nor a failure message of this test shows the matched text, only the file and the line.
The test fails on an occurrence that is not listed (or more of them) AND on a listed occurrence
that is gone, so the list only shrinks.

Relied on by: step 30 (site strings move to a branding settings block), step 17 (the build gate
runs the same scan over a built package), every step that adds a file.

Regenerate on purpose (from the checkout root):
    python3 -m tests.architecture.test_site_tokens --regenerate
An allow-list may change only in a commit that carries the owner's sign-off.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Dict, Tuple

from . import ratchet

ALLOWLIST = ratchet.HERE / "site_tokens_allowlist.txt"
REGENERATE = "python3 -m tests.architecture.test_site_tokens --regenerate"
WHAT = "site text in code (P5)"
SCOPE = ("backend", "frontend", "packaging/defaults")
VENDORED = (".min.js", ".min.css")              # third-party files, not written here
HEADER = (
    "Today's site text under backend/, frontend/ and packaging/defaults: `file | pattern | count`.",
    "The patterns are the fixed list PATTERNS in test_site_tokens.py. The matched text is never",
    "written here: this file is public. Look at the lines the test names.",
    "The test fails on an occurrence that is not listed and on a listed occurrence that is gone:",
    "this file only shrinks.",
    f"Rewritten with: {REGENERATE}",
    ratchet.SIGN_OFF,
)

PATTERNS: Dict[str, "re.Pattern[str]"] = {
    "home-directory": re.compile(r"/home/"),
    "IST": re.compile(r"\bIST\b"),
    "mail-address": re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}"),
    "private-network-address": re.compile(
        r"(?<![\d.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\d.])"),
    "time-zone-name": re.compile(
        r"\b(?:Africa|America|Antarctica|Asia|Atlantic|Australia|Europe|Indian|Pacific)/[A-Z][A-Za-z_]+"),
    "utc-offset": re.compile(r"\b(?:UTC|GMT)\s?[+\-]\s?\d{1,2}(?::?\d{2})?"),
    # international form: +<10 to 14 digits>, +<country> <number>, or +<country> and two to four
    # groups of digits; not the right side of an addition
    "phone-number": re.compile(r"(?<![\w.)\]])(?<![\w)\]]\s)"
                               r"(?:\+\d{10,14}|\+\d{1,3}[ \-]\d{7,12}|\+\d{1,3}(?:[ \-]\d{2,6}){2,4})\b"),
}
# Addresses that are reserved for documentation are not site values.
_RESERVED_MAIL = re.compile(r"@(?:[A-Za-z0-9\-]+\.)*(?:example\.(?:com|org|net)|example|test|invalid|localhost)$",
                            re.IGNORECASE)


def _count(name: str, pattern: "re.Pattern[str]", line: str) -> int:
    if name == "mail-address":
        return sum(1 for match in pattern.finditer(line) if not _RESERVED_MAIL.search(match.group(0)))
    return len(pattern.findall(line))


def collect(root: Path) -> Tuple[ratchet.Found, ratchet.Sites]:
    found: ratchet.Found = ratchet.Found()
    sites: ratchet.Sites = {}
    for file in ratchet.files_under(root, SCOPE):
        path = ratchet.rel(root, file)
        if path.endswith(VENDORED):
            continue
        for number, line in ratchet.raw_lines(file):
            for name, pattern in PATTERNS.items():
                times = _count(name, pattern, line)
                if times:
                    ratchet.note(found, sites, ratchet.key(path, name), f"{path}:{number}", times)
    return found, sites


# ── The gate on this checkout ───────────────────────────────────────

def test_no_new_site_text():
    found, sites = collect(ratchet.ROOT)
    ratchet.assert_no_new(found, sites, ALLOWLIST, WHAT, REGENERATE)


def test_allowlist_has_no_line_that_no_longer_occurs():
    found, _sites = collect(ratchet.ROOT)
    ratchet.assert_no_stale(found, ALLOWLIST, WHAT, REGENERATE)


def test_allowlist_holds_no_matched_text():
    """The list is public: a line is a file, a pattern name and a count, nothing else."""
    for line in ALLOWLIST.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        fields = line.split(" | ")
        assert len(fields) == 3 and fields[1] in PATTERNS and fields[2].isdigit(), line
        for name, pattern in PATTERNS.items():
            assert not _count(name, pattern, fields[0]), f"a file name in {ALLOWLIST.name} matches '{name}'"


# ── Proof that the rule bites (synthetic text, no site value) ───────

_CLEAN = {
    "backend/outputs/mail/mailer.py": (
        "SENDER = 'reports@example.com'      # a documentation address is not a site value\n"
        "LOCAL = 'http://127.0.0.1:9997'\nPUBLIC = '8.8.8.8'\nVERSION = '10.2'\nLIST = 'a list, first'\n"),
    "frontend/app.js": "const zone = Intl.DateTimeFormat().resolvedOptions().timeZone; const n = a +1000000; const m = (b) +15550100199; const k = c +15550100199;\n",
    "frontend/vendor.min.js": "var a='/home/x 10.1.2.3 IST';\n",
    "tests/test_x.py": "ROOT = '/home/x'\n",
}

_PLANTED = [
    ("backend/ops/run_state.py", "LOG = '/home/operator/product/logs'\n", "home-directory", 1),
    ("backend/ops/run_state.py", "# times are IST\nlabel = f'{t} IST'\n", "IST", 2),
    ("backend/ops/run_state.py", "TO = ['owner@customer-company.zz', 'second.person@customer-company.zz']\n", "mail-address", 2),
    # the third block is put together here so that no address block a site could use stands in this file
    ("backend/ops/run_state.py", "GATEWAY = '10.1.2.3'\nNVR = 'rtsp://172.16.5.4:554/s'\nNET = '"
     + ".".join(("192", "168", "77", "0")) + "/24'\n", "private-network-address", 3),
    ("backend/ops/run_state.py", "ZONE = 'Atlantic/Reykjavik'\n", "time-zone-name", 1),
    ("backend/ops/run_state.py", "LABEL = 'UTC+1:00'\n", "utc-offset", 1),
    ("backend/ops/run_state.py", "CALL = '+15550100199'\n", "phone-number", 1),
    ("frontend/app.js", "const tel = '+99 55501 00199'; const tel2 = '+99-55501-00199';\n", "phone-number", 2),
    ("frontend/index.html", "<p>Reports go to owner@customer-company.zz</p>\n", "mail-address", 1),
    ("packaging/defaults/system.json", '{"ntp": "10.1.2.3"}\n', "private-network-address", 1),
]


def test_generic_text_is_clean(tmp_path):
    ratchet.write_tree(tmp_path, _CLEAN)
    assert dict(collect(tmp_path)[0]) == {}


def test_each_pattern_reports_planted_text(tmp_path):
    for number, (file, source, name, times) in enumerate(_PLANTED):
        tree = ratchet.write_tree(tmp_path / str(number), {**_CLEAN, file: source})
        found, sites = collect(tree)
        assert dict(found) == {f"{file} | {name}": times}, (file, name, dict(found))
        assert all(place.startswith(f"{file}:") for place in sites[f"{file} | {name}"])


def test_a_failure_message_does_not_show_the_matched_text(tmp_path):
    import pytest
    tree = ratchet.write_tree(tmp_path / "t", {"backend/x.py": "TO = 'owner@customer-company.zz'\n"})
    found, sites = collect(tree)
    allow = tmp_path / "allow.txt"
    allow.write_text("")
    with pytest.raises(AssertionError) as failure:
        ratchet.assert_no_new(found, sites, allow, WHAT, REGENERATE)
    message = str(failure.value)
    assert "backend/x.py:1" in message and "customer-company" not in message


def test_one_more_occurrence_in_a_listed_file_fails(tmp_path):
    import pytest
    allow = tmp_path / "allow.txt"
    allow.write_text("backend/x.py | IST | 1\n")
    tree = ratchet.write_tree(tmp_path / "t", {"backend/x.py": "a = 'IST'\nb = 'IST'\n"})
    found, sites = collect(tree)
    with pytest.raises(AssertionError, match="new violation"):
        ratchet.assert_no_new(found, sites, allow, WHAT, REGENERATE)
    with pytest.raises(AssertionError, match="no longer occur"):
        ratchet.assert_no_stale(ratchet.Found(), allow, WHAT, REGENERATE)


if __name__ == "__main__":
    sys.exit(ratchet.regenerate_main(sys.argv[1:], collect, ALLOWLIST, HEADER))
