"""The scanner part of the page (frontend/app.js), driven without a browser.

The checks themselves are in tests/scanner_frontend_harness.js. They run under
gjs, the JavaScript shell this machine has (there is no node); where gjs is
not installed the test is skipped. No network and no real page are involved.
"""
from __future__ import annotations

import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
HARNESS = ROOT / "tests" / "scanner_frontend_harness.js"
RUN_TIMEOUT_SEC = 120


def test_scanner_page_logic():
    gjs = shutil.which("gjs")
    if gjs is None:
        pytest.skip("gjs is not installed; the page checks need a JavaScript shell")
    done = subprocess.run([gjs, str(HARNESS), str(ROOT / "frontend")], capture_output=True, text=True,
                          timeout=RUN_TIMEOUT_SEC, check=False)
    report = done.stdout + done.stderr
    failed = [line for line in report.splitlines() if line.startswith(("FAIL", "HARNESS ERROR"))]
    assert done.returncode == 0 and not failed, report[-4000:]
    assert " checks, 0 failed" in done.stdout, report[-4000:]
