"""
The dashboard file server (FastStaticFiles) answers GET and HEAD only and keeps a bounded cache (step 14).

tests/test_static_containment.py pins what may be served and stays unchanged; this file uses its way of
cutting the class out of the source (backend.main is not imported) and its temporary site.

What it pins: POST, PUT, DELETE, PATCH and OPTIONS get 405 (before, a POST for an existing file returned
the file); HEAD answers 200; a file larger than CACHE_MAX_FILE_BYTES is served but not kept; at most
CACHE_MAX_ENTRIES files are kept; different spellings of one path share one entry.
"""
from __future__ import annotations

import pytest

from tests.test_static_containment import WAYS, _direct, _get, _load_class, site  # noqa: F401  (site: a fixture)


@pytest.fixture(scope="module")
def static_class() -> type:
    return _load_class()


@pytest.mark.parametrize("way", sorted(WAYS))
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
def test_other_methods_are_refused(static_class, site, way, method):
    app = WAYS[way](static_class, site)
    for path in ("/app.js", "/", "/index.html", "/missing.js"):
        status, body, _headers = _get(app, path, method=method)
        assert status == 405, f"{method} {path} answered {status}"
        assert b"dashboard" not in body and b"console.log" not in body


@pytest.mark.parametrize("way", sorted(WAYS))
def test_head_is_answered(static_class, site, way):
    assert _get(WAYS[way](static_class, site), "/app.js", method="HEAD")[0] == 200


def test_spellings_of_one_file_share_one_entry(static_class, site):
    app = _direct(static_class, site)
    for path in ("/app.js", "/sub/../app.js", "/./app.js", "/inside.js"):
        assert _get(app, path)[0] == 200
    assert len(app._cache) == 1


def test_a_large_file_is_served_but_not_kept(static_class, site):
    app = _direct(static_class, site)
    app.CACHE_MAX_FILE_BYTES = 10
    (site / "frontend" / "big.js").write_bytes(b"x" * 11)
    assert _get(app, "/big.js")[:2] == (200, b"x" * 11)
    assert app._cache == {}


def test_the_cache_keeps_at_most_the_limit(static_class, site):
    app = _direct(static_class, site)
    app.CACHE_MAX_ENTRIES = 2
    for name in ("a", "b", "c", "d"):
        (site / "frontend" / f"{name}.js").write_text(name)
        assert _get(app, f"/{name}.js")[:2] == (200, name.encode())
    assert len(app._cache) == 2
    assert sorted(app._cache) == ["c.js", "d.js"]
