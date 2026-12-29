"""A folder's icon is a name in a fixed set, and setting one touches one key.

`view.icon` is the first thing a `VIEW.md` can say that the page turns into a
drawing, so the rule that keeps ADR 0018 declarative has to hold for it: the
value is a KEY into a set the image ships and nothing else. These tests pin
the Python half of that - what counts as a name, what the listing tells the
page, where `PUT /api/kb/icon` may write and how the icon file is served. What
the write does to the store is measured in the container tier
(`tests/test_folder_icon_store.py`); what the page draws was checked in a
browser.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import re
import types
from typing import cast

import asyncpg
import pytest
from fastapi import HTTPException, Request

from app import icons, kb, kbview, main

# Values a wiki page could put in `view.icon`. None may reach the page as an
# icon; all must leave the folder drawn plain.
NOT_ICONS = [
    "definitely_not_an_icon",
    "__proto__",
    "constructor",
    "toString",
    "Folder",
    "folder ",
    " folder",
    "folder\n",
    "folder-open",
    "folder/open",
    "../folder",
    "<svg onload=alert(1)>",
    "M0 0h960v960H0z",
    "javascript:alert(1)",
    "https://example.com/x.svg",
    "",
    "a" * 65,
    "folder" * 2000,
    "f\u043elder",
    "\u202efolder",
    True,
    False,
    None,
    1.5,
    -1,
    10**80,
    ["folder"],
    {"name": "folder"},
]


def test_the_set_is_the_vendored_file_and_every_name_has_the_safe_shape():
    data = json.loads(icons.ICON_SET_PATH.read_text(encoding="utf-8"))
    assert icons.names() == frozenset(data["icons"])
    assert len(icons.names()) > 3000
    for name, path in data["icons"].items():
        assert icons.NAME.fullmatch(name), name
        # Path data and nothing else: what `d=` is given comes from here.
        assert re.fullmatch(r"[MmZzLlHhVvCcSsQqTtAa0-9 .,\-]+", path), name
    assert {"folder", "home", "restaurant", "123", "360"} <= icons.names()


def test_the_icon_file_says_where_it_came_from_and_ships_its_licence():
    data = json.loads(icons.ICON_SET_PATH.read_text(encoding="utf-8"))
    assert data["package"] == "@material-symbols/svg-400"
    assert re.fullmatch(r"\d+\.\d+\.\d+", data["version"])
    assert data["licence"] == "Apache-2.0"
    licence = icons.ICON_SET_PATH.with_name("material-symbols-LICENSE.txt").read_text()
    assert "Apache License" in licence
    assert "Version 2.0, January 2004" in licence
    assert data["version"] in licence


def test_the_page_draws_its_own_icons_in_the_style_the_set_uses():
    """One family on the page: the folder the tree falls back to is the
    `folder` a person would pick."""
    data = json.loads(icons.ICON_SET_PATH.read_text(encoding="utf-8"))
    script = (main.STATIC_DIR / "app.js").read_text(encoding="utf-8")
    for name in ("folder", "search", "close", "refresh"):
        assert f"'{data['icons'][name]}'" in script, name


@pytest.mark.parametrize("value", NOT_ICONS, ids=repr)
def test_what_is_not_an_icon_name_is_not_an_icon(value):
    assert icons.clean(value) is None
    view, _page, warnings = kbview.normalise({"view": {"icon": value}})
    assert view.icon is None
    # Said, unless there was nothing written at all.
    assert bool(warnings) == (value is not None)
    assert kbview.dir_icons([("recipes/VIEW.md", {"view": {"icon": value}})]) == {}


def test_an_icon_name_is_kept_and_a_number_is_read_as_its_digits():
    assert icons.clean("restaurant") == "restaurant"
    # The mount renders `icon: "123"` back as `icon: 123`.
    assert icons.clean(123) == "123"
    assert icons.clean("123") == "123"
    view, _page, warnings = kbview.normalise({"view": {"icon": 360, "layout": "list"}})
    assert (view.icon, view.layout, warnings) == ("360", "list", [])
    assert kbview.normalise({})[0].icon is None


def test_an_unreadable_icon_set_means_no_icon_is_valid(monkeypatch, tmp_path):
    icons.names.cache_clear()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(icons, "ICON_SET_PATH", tmp_path / "gone.json")
            assert icons.names() == frozenset()
            assert icons.clean("folder") is None
    finally:
        icons.names.cache_clear()
    assert icons.clean("folder") == "folder"


def test_a_bad_icon_does_not_cost_the_folder_its_view():
    view, page, warnings = kbview.normalise(
        {
            "view": {"layout": "cards", "fields": ["time"], "icon": "<img src=x>"},
            "page": {"header": ["time"]},
        }
    )
    assert (view.layout, view.fields, view.icon) == ("cards", ("time",), None)
    assert page.header == ("time",)
    assert len(warnings) == 1
    assert "view.icon" in warnings[0]


def test_the_listing_names_each_folders_icon_and_only_real_ones():
    specs = [
        ("wiki/recipes/VIEW.md", {"view": {"icon": "restaurant", "layout": "cards"}}),
        ("wiki/VIEW.md", {"view": {"icon": "home"}}),
        ("VIEW.md", {"view": {"icon": "home"}}),
        ("notes/VIEW.md", {"view": {"icon": 123}}),
        ("wiki/ideas/VIEW.md", {"view": {"layout": "list"}}),
        ("wiki/bad/VIEW.md", {"view": {"icon": "nope_not_one"}}),
        ("wiki/odd/VIEW.md", {"view": "text"}),
        ("wiki/none/VIEW.md", None),
        ("wiki/list/VIEW.md", ["icon", "home"]),
        ("__proto__/VIEW.md", {"view": {"icon": "star"}}),
        # Folders the Skills view owns are not in the tree.
        ("skills/views/VIEW.md", {"view": {"icon": "home"}}),
        ("retired-skills/old/VIEW.md", {"view": {"icon": "home"}}),
        # Only a VIEW.md is a spec.
        ("wiki/recipes/GUIDE.md", {"view": {"icon": "home"}}),
        ("wiki/recipes/soup.md", {"view": {"icon": "home"}}),
        ("wiki/VIEW.md.bak/VIEW.mdx", {"view": {"icon": "home"}}),
    ]
    assert kbview.dir_icons(specs) == {
        "wiki/recipes": "restaurant",
        "wiki": "home",
        "notes": "123",
        "__proto__": "star",
    }


def test_a_spec_the_store_flattened_reads_as_it_was_written():
    """Read through the mount and written back - which a revert does - a
    nested value is JSON text and a boolean is `t` or `f`."""
    written = {
        "view": {
            "layout": "table",
            "fields": ["serves", "time"],
            "labels": {"time": "Cook time"},
            "sort": ["-time"],
            "group_order": ["a", "b"],
            "empty_labels": {"serves": "not said"},
            "value_labels": {"cuisine": {"thai": "Thai food"}},
            "counts": False,
            "excerpt": True,
            "icon": "restaurant",
        },
        "page": {"header": ["serves"]},
    }
    flattened = {
        "view": {
            "layout": "table",
            "fields": '["serves","time"]',
            "labels": '{"time":"Cook time"}',
            "sort": '["-time"]',
            "group_order": '["a","b"]',
            "empty_labels": '{"serves":"not said"}',
            "value_labels": '{"cuisine":{"thai":"Thai food"}}',
            "counts": "f",
            "excerpt": "t",
            "icon": "restaurant",
        },
        "page": {"header": '["serves"]'},
    }
    assert kbview.normalise(flattened) == kbview.normalise(written)
    assert kbview.normalise(written)[2] == []
    # Half-flattened too: a mapping whose inner mapping is the text.
    half = json.loads(json.dumps(written))
    half["view"]["value_labels"] = {"cuisine": '{"thai":"Thai food"}'}
    assert kbview.normalise(half) == kbview.normalise(written)


def test_text_that_only_looks_like_json_is_left_as_text():
    # A bare string was always read as a one-item list; that is unchanged.
    view, _page, _warnings = kbview.normalise(
        {"view": {"fields": "[not json", "sort": "{oops", "group_order": "[1, 2"}}
    )
    assert view.fields == ("[not json",)
    assert view.sort == ("{oops",)
    assert view.group_order == ("[1, 2",)
    assert kbview._unstringified("[1, 2]") == [1, 2]
    assert kbview._unstringified("12") == "12"
    assert kbview._unstringified("true") == "true"
    assert kbview._unstringified(["a"]) == ["a"]


# --- GET /api/kb/files ------------------------------------------------------


def test_the_listing_carries_the_icons(monkeypatch):
    async def files():
        return ["wiki/recipes/VIEW.md", "wiki/recipes/soup.md"]

    async def specs():
        return [
            ("wiki/recipes/VIEW.md", {"view": {"icon": "restaurant"}}),
            ("wiki/x/VIEW.md", {"view": {"icon": "<script>"}}),
        ]

    monkeypatch.setattr(kb, "sql_list_files", files)
    monkeypatch.setattr(kb, "sql_list_view_specs", specs)
    got = asyncio.run(main.kb_files())
    assert got["icons"] == {"wiki/recipes": "restaurant"}
    assert got["tree"]["wiki"] == ["wiki/recipes/VIEW.md", "wiki/recipes/soup.md"]


def test_a_listing_survives_its_icons_failing_and_says_they_are_unknown(monkeypatch):
    async def files():
        return ["wiki/a.md"]

    async def specs():
        raise asyncpg.PostgresError("down")

    monkeypatch.setattr(kb, "sql_list_files", files)
    monkeypatch.setattr(kb, "sql_list_view_specs", specs)
    got = asyncio.run(main.kb_files())
    assert got["files"] == ["wiki/a.md"]
    # None, not {}: "could not read" is not "no folder has one".
    assert got["icons"] is None


# --- PUT /api/kb/icon -------------------------------------------------------


class _Req:
    def __init__(self, body, headers=None):
        self._body = body
        self.headers = headers or {}

    async def json(self):
        return self._body


def _request(body, headers=None) -> Request:
    return cast("Request", _Req(body, headers))


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(
        kb, "config", types.SimpleNamespace(work_dir="/work", kb_mount=str(tmp_path))
    )
    root = tmp_path / "memory"
    (root / "wiki" / "recipes").mkdir(parents=True)
    return root


class _Conn:
    """Answers the icon statements from a script and records each call."""

    def __init__(self, answers):
        self.answers = answers
        self.calls: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql, *args, timeout=None):  # noqa: ASYNC109
        assert timeout == kb.ICON_WRITE_TIMEOUT_SECONDS
        names = {
            kb._ICON_SET_SQL: "set",
            kb._ICON_CLEAR_SQL: "clear",
            kb._ICON_CREATE_SQL: "create",
            kb._HEADERS_SQL: "headers",
            kb._DIR_EXISTS_SQL: "dir",
        }
        name = names[sql]
        self.calls.append((name, args))
        answer = self.answers.get(name)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def conn(monkeypatch):
    fake = _Conn({})

    @contextlib.asynccontextmanager
    async def ledger_conn():
        yield fake

    monkeypatch.setattr(kb, "_ledger_conn", ledger_conn)
    return fake


def _put(body, status=None):
    if status is None:
        return asyncio.run(main.kb_icon(_request(body)))
    with pytest.raises(HTTPException) as err:
        asyncio.run(main.kb_icon(_request(body)))
    assert err.value.status_code == status, err.value.detail
    return err.value.detail


OUTSIDE = [
    "",
    ".",
    "/",
    "/etc",
    "/mnt/kb/memory/wiki",
    "..",
    "../",
    "../kb_chunks",
    "../../etc",
    "wiki/../..",
    "wiki/../../kb_chunks",
    "wiki/recipes/../../../tasks",
    "wiki/..",
    "skills",
    "skills/views",
    "skills/views/references",
    "retired-skills",
    "retired-skills/old",
    "wiki/../skills/views",
    "./skills",
]


@pytest.mark.parametrize("path", OUTSIDE)
def test_an_icon_is_never_written_outside_the_wikis_folders(workspace, conn, path):
    _put({"path": path, "icon": "home"}, 400)
    _put({"path": path, "icon": None}, 400)
    assert conn.calls == []


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        "wiki",
        {},
        {"icon": "home"},
        {"path": None, "icon": "home"},
        {"path": 5, "icon": "home"},
        {"path": ["wiki"], "icon": "home"},
    ],
    ids=repr,
)
def test_a_malformed_request_is_refused_before_anything_is_written(
    workspace, conn, body
):
    _put(body, 400)
    assert conn.calls == []


@pytest.mark.parametrize("value", [v for v in NOT_ICONS if v is not None], ids=repr)
def test_only_a_name_in_the_set_is_ever_written(workspace, conn, value):
    assert "icon" in _put({"path": "wiki/recipes", "icon": value}, 400)
    assert conn.calls == []


def test_a_number_is_not_a_name_in_a_request(workspace, conn):
    """`123` is read as an icon in a spec the store rewrote; a request has no
    such excuse, and what is written is always the string."""
    _put({"path": "wiki/recipes", "icon": 123}, 400)
    assert conn.calls == []
    conn.answers = {"set": {"id": 1}}
    assert _put({"path": "wiki/recipes", "icon": "123"})["icon"] == "123"
    assert conn.calls == [("set", ("wiki/recipes/VIEW.md", "123"))]


def test_setting_an_icon_updates_the_folders_view_by_its_resolved_path(workspace, conn):
    conn.answers = {"set": {"id": 1}}
    got = _put({"path": "wiki/ideas/../recipes/", "icon": "restaurant"})
    assert got == {"path": "wiki/recipes", "icon": "restaurant"}
    assert conn.calls == [("set", ("wiki/recipes/VIEW.md", "restaurant"))]


def test_a_folder_without_a_view_gets_one(workspace, conn):
    conn.answers = {"set": None, "headers": None, "create": {"id": 2}}
    assert _put({"path": "wiki/recipes", "icon": "home"})["icon"] == "home"
    assert conn.calls == [
        ("set", ("wiki/recipes/VIEW.md", "home")),
        ("headers", ("wiki/recipes/VIEW.md",)),
        ("create", ("wiki/recipes", "home")),
    ]


def test_a_view_that_cannot_hold_a_key_is_left_alone(workspace, conn):
    """The update matched nothing and the file exists: its `view` is not a
    mapping. Nothing is created over it and it is not replaced."""
    conn.answers = {"set": None, "headers": {"headers": {"view": "text"}}}
    detail = _put({"path": "wiki/recipes", "icon": "home"}, 409)
    assert "VIEW.md" in detail
    assert [name for name, _ in conn.calls] == ["set", "headers"]


def test_a_folder_that_is_not_there_is_a_404(workspace, conn):
    conn.answers = {"set": None, "headers": None, "create": None, "dir": None}
    _put({"path": "wiki/nowhere", "icon": "home"}, 404)
    _put({"path": "wiki/nowhere", "icon": None}, 404)


def test_clearing_runs_one_statement_that_removes_one_key(workspace, conn):
    conn.answers = {"clear": {"id": 1}, "dir": {"id": 9}}
    assert _put({"path": "wiki/recipes", "icon": None}) == {
        "path": "wiki/recipes",
        "icon": None,
    }
    assert conn.calls[0] == ("clear", ("wiki/recipes/VIEW.md",))
    assert "set" not in [name for name, _ in conn.calls]
    assert "create" not in [name for name, _ in conn.calls]
    # Clearing what was never set is fine, and creates nothing.
    conn.calls.clear()
    conn.answers = {"clear": None, "dir": {"id": 9}}
    assert _put({"path": "wiki/recipes", "icon": None})["icon"] is None
    assert "create" not in [name for name, _ in conn.calls]


def test_a_view_created_underneath_the_write_is_a_conflict_not_a_second_file(
    workspace, conn
):
    conn.answers = {
        "set": None,
        "headers": None,
        "create": asyncpg.UniqueViolationError("dup"),
    }
    assert "try again" in _put({"path": "wiki/recipes", "icon": "home"}, 409)


def test_an_unreachable_store_is_a_503_and_never_a_success(workspace, conn):
    conn.answers = {"set": asyncpg.PostgresError("down")}
    _put({"path": "wiki/recipes", "icon": "home"}, 503)
    conn.answers = {"set": TimeoutError()}
    _put({"path": "wiki/recipes", "icon": "home"}, 503)
    conn.answers = {"clear": OSError("gone")}
    _put({"path": "wiki/recipes", "icon": None}, 503)


def test_the_statements_touch_one_key_and_never_replace_the_column():
    """The shape the container tier measures, pinned so a rewrite that sent
    the whole `headers` back would have to change this test."""
    assert "jsonb_set" in kb._ICON_SET_SQL
    # An empty `view:` is stored as a null key and takes an icon like a
    # missing one; text or a list there is still refused.
    assert "IN ('object', 'null')" in kb._ICON_SET_SQL
    assert "m.headers ? 'view' THEN" not in kb._ICON_SET_SQL
    assert "'{view,icon}'" in kb._ICON_SET_SQL
    assert "$3" not in kb._ICON_SET_SQL
    assert "#- '{view,icon}'" in kb._ICON_CLEAR_SQL
    assert "$2" not in kb._ICON_CLEAR_SQL
    for sql in (kb._ICON_SET_SQL, kb._ICON_CLEAR_SQL):
        assert "body" not in sql.split("RETURNING")[0].split("SET", 1)[1]
    assert kbview.SPEC_FILE in kb._ICON_CREATE_SQL
    assert "INSERT" in kb._ICON_CREATE_SQL
    assert "ON CONFLICT" not in kb._ICON_CREATE_SQL


# --- serving the icon file --------------------------------------------------


def _icon_set(v="", **headers):
    return asyncio.run(main.icon_set(_request(None, headers), v=v))


def test_the_page_asks_for_the_icon_set_by_its_contents():
    page = main._stamped_index()
    stamp = main._asset_stamp(icons.ICON_SET_URL)
    assert re.fullmatch(r"[0-9a-f]{12}", stamp)
    assert f'data-icon-set="{icons.ICON_SET_URL}?v={stamp}"' in page
    assert re.search(r'"/static/iconpicker\.js\?v=[0-9a-f]{12}"', page)


def test_the_stamped_icon_set_may_be_kept_and_any_other_url_may_not():
    stamp = main._asset_stamp(icons.ICON_SET_URL)
    kept = _icon_set(v=stamp)
    assert kept.status_code == 200
    assert kept.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert kept.headers["content-type"].startswith("application/json")
    assert bytes(kept.body) == icons.ICON_SET_PATH.read_bytes()
    # No stamp, or yesterday's: the same bytes, but not to be kept as that URL.
    for v in ("", "000000000000", stamp + "0"):
        assert _icon_set(v=v).headers["cache-control"] == "no-cache", v


def test_the_icon_set_is_compressed_for_a_browser_that_asks():
    stamp = main._asset_stamp(icons.ICON_SET_URL)
    raw = icons.ICON_SET_PATH.read_bytes()
    plain = _icon_set(v=stamp)
    assert "content-encoding" not in plain.headers
    small = _icon_set(v=stamp, **{"accept-encoding": "gzip, deflate, br"})
    assert small.headers["content-encoding"] == "gzip"
    assert small.headers["vary"] == "Accept-Encoding"
    assert gzip.decompress(bytes(small.body)) == raw
    assert len(bytes(small.body)) < len(raw) / 3


def test_the_icon_set_answers_a_conditional_request_without_the_body():
    stamp = main._asset_stamp(icons.ICON_SET_URL)
    etag = _icon_set(v=stamp).headers["etag"]
    again = _icon_set(v=stamp, **{"if-none-match": etag})
    assert again.status_code == 304
    assert bytes(again.body) == b""
    assert _icon_set(v=stamp, **{"if-none-match": '"other"'}).status_code == 200


def test_the_icon_set_route_answers_before_the_static_mount():
    paths = [getattr(r, "path", None) for r in main.app.routes]
    assert paths.index(icons.ICON_SET_URL) < paths.index("/static")


def test_the_service_worker_does_not_cache_the_icon_set():
    worker = (main.STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    listed = worker.split("const SHELL_ASSETS = [", 1)[1].split("];", 1)[0]
    assert "material-symbols" not in listed
    assert "'/static/iconpicker.js'" in listed
