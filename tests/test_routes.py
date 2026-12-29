"""Route wiring that only matters once static/index.html serves the wiki too.

`/` was safe to leave unauthenticated while it was an empty shell whose every
fetch was authenticated anyway - that stopped being true once it became the
merged tree/renderer/chat page, since an open shell that 403s its own tree
fetch on load is a worse experience than the Access login redirect it gets
instead. This cannot be asserted in the container tier: that stack runs
DEV_BYPASS_AUTH=1, so a 401 there would prove nothing about production.
"""

from __future__ import annotations

import re

from fastapi.routing import APIRoute

from app import main
from app.auth import current_identity
from app.main import app


def _dependency_callables(path: str, method: str) -> list:
    for route in app.routes:
        if (
            isinstance(route, APIRoute)
            and route.path == path
            and method in (route.methods or ())
        ):
            return [d.call for d in route.dependant.dependencies]
    raise AssertionError(f"no route registered for {method} {path}")


def test_the_merged_page_requires_auth():
    assert current_identity in _dependency_callables("/", "GET")


def test_kb_deep_links_still_require_auth():
    assert current_identity in _dependency_callables("/kb", "GET")
    assert current_identity in _dependency_callables("/kb/{path:path}", "GET")


def test_the_weekly_one_on_one_link_requires_auth():
    """`/1on1` is the address a calendar reminder holds, so it is the one
    most likely to be opened cold, signed out, from a phone notification."""
    assert current_identity in _dependency_callables("/1on1", "GET")


def test_the_checkbox_write_requires_auth():
    assert current_identity in _dependency_callables("/api/kb/checkbox", "PATCH")


def test_sw_is_reachable_without_auth():
    """Registration must work before, or without, a Cloudflare Access session."""
    assert current_identity not in _dependency_callables("/sw.js", "GET")


def test_sharing_a_location_requires_auth():
    """It names the actor from the identity, so it must have one."""
    assert current_identity in _dependency_callables(
        "/api/turns/{turn_id}/location", "POST"
    )


def test_hand_edit_routes_require_auth():
    """The save and the undo name their actor from the identity."""
    assert current_identity in _dependency_callables("/api/kb/source", "GET")
    assert current_identity in _dependency_callables("/api/kb/file", "PUT")
    assert current_identity in _dependency_callables(
        "/api/kb/edits/{edit_id}/undo", "POST"
    )
    assert current_identity in _dependency_callables(
        "/api/turns/{turn_id}/revert-preview", "GET"
    )


def test_the_related_pages_summary_requires_auth():
    """It reports page paths' distances and how the household's lookups went."""
    assert current_identity in _dependency_callables("/api/related", "GET")


def test_the_page_names_each_script_and_stylesheet_by_its_contents(
    tmp_path, monkeypatch
):
    """A proxy that keeps `/static/app.js` past a deploy must not be able to
    pair the new page with it: a changed file gets a URL nothing has seen."""
    page = main._stamped_index()
    for name in ("app.css", "app.js", "view.js", "vendor/marked.min.js"):
        assert re.search(rf'"/static/{re.escape(name)}\?v=[0-9a-f]{{12}}"', page), name
    # The font is fetched by app.css under its plain URL; a stamped preload
    # would be a second download of it.
    assert '"/static/vendor/roboto-flex-latin.woff2"' in page

    (tmp_path / "index.html").write_text('<script src="/static/a.js"></script>')
    (tmp_path / "a.js").write_text("one")
    monkeypatch.setattr(main, "STATIC_DIR", tmp_path)
    first = main._stamped_index()
    (tmp_path / "a.js").write_text("two, and longer")
    second = main._stamped_index()
    assert first != second
    assert first.startswith('<script src="/static/a.js?v=')
