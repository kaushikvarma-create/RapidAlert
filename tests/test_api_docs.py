"""docs/api.md lists every route of the backend, and says rightly which ones need the login."""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _plain(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path)


def _documented() -> dict:
    """(method, path) -> needs the login. `/a/start`, `/stop` in one cell means /a/start and /a/stop."""
    found = {}
    for line in (ROOT / "docs" / "api.md").read_text(encoding="utf-8").split("## Part 2")[0].splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split(" | ")] if line.startswith("| `") else []
        if len(cells) < 4:
            continue
        paths = re.findall(r"`(/[^`]*)`", cells[1])
        full = [p if p.startswith("/api/") else paths[0].rsplit("/", 1)[0] + p for p in paths]
        for method in re.findall(r"`([A-Z]+)`", cells[0]):
            for path in full:
                found[(method, _plain(path))] = "✔" in line
    return found


def test_every_route_is_in_the_api_page_with_the_right_login_mark():
    routes = json.loads((ROOT / "tests" / "golden" / "routes.json").read_text(encoding="utf-8"))["routes"]
    real = {(r["method"], _plain(r["path"])): r["admin"] for r in routes
            if r["kind"] == "http" and r["path"].startswith("/api/")}
    assert _documented() == real


def test_links_between_the_documents_lead_somewhere():
    for page in [ROOT / "README.md", *(ROOT / "docs").glob("*.md")]:
        text = re.sub(r"`[^`\n]*`", "", page.read_text(encoding="utf-8"))       # an example in code is no link
        for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", text):
            if "://" not in target:
                assert (page.parent / target).exists(), f"{page.name}: {target}"
