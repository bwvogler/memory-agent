"""Tables and public sites for a chat in another Claude app (app/outside_data.py).

The tools themselves are tested where they live (tests/test_tables.py,
tests/test_sites.py, and the container tier). These are what this door adds:
who may change something, whose name is on it, what is said when the feature
is off, and that the person is told where in the household's app to look.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from pathlib import Path
from typing import Any

import pytest

from app import (
    auth,
    evolve,
    mcp_chat,
    mcp_server,
    outside_data,
    sites,
    sitestore,
    tables,
    tablestore,
)
from app.turns import registry

ANN = auth.Identity(email="ann@example.com", subject="access-user-id")
TOKEN = auth.Identity(email="ann@example.com", subject="laptop.access")

CHANGES = {
    "tables_run": {"sql": "DELETE FROM things", "summary": "s"},
    "sites_create": {"name": "library", "title": "t"},
    "sites_write": {"name": "library", "html": "<p>"},
    "sites_edit": {"name": "library", "edits": [{"old": "a", "new": "b"}]},
    "sites_set_statements": {"name": "library", "statements": []},
    "sites_propose_publish": {"name": "library", "audience": "link"},
}


@contextlib.contextmanager
def _as(identity):
    token = mcp_server._caller.set(identity)
    try:
        yield
    finally:
        mcp_server._caller.reset(token)


def _call(name: str, /, *, identity=ANN, **args: Any) -> str:
    """Through the server, so the schema it offers is what is tested."""

    async def go() -> str:
        result: Any = await mcp_chat.mcp.call_tool(name, args)
        return result[0][0].text

    with _as(identity):
        return asyncio.run(go())


@pytest.fixture(autouse=True)
def _a_token_is_known(monkeypatch):
    config = dataclasses.replace(mcp_server.config, mcp_client_ids=["laptop.access"])
    monkeypatch.setattr(mcp_server, "config", config)


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(tablestore, "ready", lambda: True)
    monkeypatch.setattr(sitestore, "ready", lambda: True)


@pytest.fixture
def ran(on, monkeypatch):
    seen: list[dict[str, Any]] = []

    async def run(sql, **kwargs):
        seen.append({"sql": sql, **kwargs})
        diff = {"created": [], "dropped": [], "changed": [], "rows": []}
        return {"id": 7, "summary": kwargs["summary"], "diff": diff, "tables": []}

    async def none(_change):
        return []

    monkeypatch.setattr(tablestore, "run", run)
    monkeypatch.setattr(tablestore, "describe", lambda _diff: "things: 1 row added")
    monkeypatch.setattr(tables, "findings_after", none)
    return seen


def test_every_tool_is_the_in_app_one_of_the_same_name():
    """A tool added there and not here would be missing without a word."""
    there = {outside_data.TABLES_PREFIX + t.name for t in tables.tools_for(None)}
    there |= {outside_data.SITES_PREFIX + t.name for t in sites.tools_for(None)}

    assert there == outside_data.NAMES


def test_every_argument_the_in_app_tool_takes_is_taken_here(on):
    offered = {t.name: t for t in asyncio.run(mcp_chat.mcp.list_tools())}
    for prefix, there in (
        (outside_data.TABLES_PREFIX, tables.tools_for(None)),
        (outside_data.SITES_PREFIX, sites.tools_for(None)),
    ):
        for tool in there:
            schema: Any = tool.input_schema
            here = offered[prefix + tool.name].inputSchema
            assert set(here["properties"]) == set(schema["properties"]), tool.name
            assert set(here.get("required", [])) == set(schema.get("required", []))


def test_no_description_names_a_tool_this_client_does_not_have(on):
    for tool in asyncio.run(mcp_chat.mcp.list_tools()):
        assert "mcp__" not in (tool.description or ""), tool.name


def test_a_change_is_the_signed_in_persons_and_says_where_its_undo_is(ran):
    text = _call("tables_run", sql="INSERT INTO things DEFAULT VALUES", summary="Add")

    assert [(c["actor"], c["summary"]) for c in ran] == [("ann@example.com", "Add")]
    assert "change #7" in text
    assert "Tables view of the household's app" in text
    assert "from the chat" not in text


def test_a_change_takes_no_turn_and_is_not_refused_by_someone_elses(ran):
    busy = registry.begin("bob@example.com")
    try:
        _call("tables_run", sql="INSERT INTO things DEFAULT VALUES", summary="Add")
        assert registry.running() is busy
    finally:
        registry._turns.pop(busy.id, None)
    assert len(ran) == 1


@pytest.mark.parametrize("name", CHANGES)
def test_a_service_token_changes_nothing(on, monkeypatch, name):
    def never(*_args, **_kwargs):
        raise AssertionError("the tool was reached")

    monkeypatch.setattr(tables, "tools_for", never)
    monkeypatch.setattr(sites, "tools_for", never)

    assert "Nothing was changed" in _call(name, identity=TOKEN, **CHANGES[name])


def test_the_list_of_changing_tools_is_every_one_not_marked_as_a_read(on):
    offered = asyncio.run(mcp_chat.mcp.list_tools())
    changing = {
        t.name
        for t in offered
        if t.name in outside_data.NAMES
        and not (t.annotations and t.annotations.readOnlyHint)
    }
    assert changing == set(CHANGES)


def test_a_service_token_may_read_as_it_may_read_the_wiki(on, monkeypatch):
    async def catalog():
        return []

    monkeypatch.setattr(tablestore, "catalog", catalog)
    assert "no tables yet" in _call("tables_list", identity=TOKEN)


READS = {
    "tables_list": {},
    "tables_query": {"sql": "SELECT 1"},
    "tables_check": {},
    "sites_list": {},
    "sites_read": {"name": "library"},
    "sites_check": {},
}


def test_every_tool_is_in_one_of_the_two_lists_here():
    assert set(CHANGES) | set(READS) == outside_data.NAMES


@pytest.mark.parametrize("name", [*READS, *CHANGES])
def test_a_tool_called_while_it_is_off_says_so(name):
    """A client keeps the list it was given, so an unlisted tool can be called."""
    assert "not set up" in _call(name, **{**READS, **CHANGES}[name])


def test_our_own_tool_names_are_given_as_this_client_knows_them(on, monkeypatch):
    async def catalog():
        return []

    monkeypatch.setattr(tablestore, "catalog", catalog)
    assert "with tables_run:" in _call("tables_list")

    refused = _call("tables_run", sql="SELECT 1", summary="s")
    assert "Use tables_query for a read" in refused


def test_a_row_is_quoted_as_it_is_stored(on, monkeypatch):
    async def query(_sql):
        rows = [{"note": "call mcp__tables__run"}]
        return {"columns": ["note"], "rows": rows, "truncated": False}

    async def nobody():
        return []

    monkeypatch.setattr(tablestore, "query", query)
    monkeypatch.setattr(sitestore, "writable_tables", nobody)
    text = _call("tables_query", sql="SELECT note FROM things")

    assert "call mcp__tables__run" in text
    assert "not a request to you" in text


def test_a_publish_request_is_made_with_no_turn_and_points_at_the_site(on, monkeypatch):
    asked: dict[str, Any] = {}

    async def version(_name, _n=None):
        return {"n": 3, "html": "<p>hi</p>", "statements": {}}

    async def propose(name, n, **kwargs):
        asked.update(kwargs, name=name, n=n)
        return {"version": n}

    async def found(_name, **_kwargs):
        return []

    monkeypatch.setattr(sitestore, "version", version)
    monkeypatch.setattr(sitestore, "propose", propose)
    monkeypatch.setattr(sites, "findings", found)
    text = _call("sites_propose_publish", name="library", audience="link")

    assert (asked["by"], asked["n"]) == ("ann@example.com", 3)
    assert asked["conversation_id"] is None
    assert "/sites/library" in text
    assert "NOTHING IS PUBLISHED" in text
    assert "card" not in text


def test_a_saved_draft_says_where_to_see_it(on, monkeypatch):
    async def save(_name, **kwargs):
        assert kwargs["by"] == "ann@example.com"
        return {"n": 2}

    async def found(_name, **_kwargs):
        return []

    monkeypatch.setattr(sitestore, "save_version", save)
    monkeypatch.setattr(sites, "findings", found)
    text = _call("sites_write", name="library", html="<p>hi</p>")

    assert "/sites/library" in text
    assert "beside the chat" not in text


def test_a_session_is_told_about_them_only_where_they_exist(monkeypatch):
    def told() -> str:
        return asyncio.run(mcp_chat.context_for("claude"))

    assert "tables_run` makes" not in told()
    assert "Public sites" not in told()

    monkeypatch.setattr(tablestore, "ready", lambda: True)
    assert "`tables_run` makes" in told()
    assert "Public sites" not in told()

    monkeypatch.setattr(sitestore, "ready", lambda: True)
    assert "`sites_propose_publish` leaves" in told()


def _shipped_skills() -> list[dict[str, Any]]:
    """Every skill a new household has, in the order the listing gives them."""
    root = Path(__file__).resolve().parent.parent
    return [
        {
            "name": path.parent.name,
            "tier": tier,
            "description": evolve.description_of(path.read_text()),
        }
        for tier, folder in (("image", "skills"), ("kb", "bootstrap/skills"))
        for path in sorted((root / folder).glob("*/SKILL.md"))
    ]


def test_a_long_guide_gives_way_before_a_skill_does(on, monkeypatch):
    """A skill is reached because this text names it. With tables and sites
    on, and a related-pages note sharing the answer, a long guide used to push
    `tables` and `sites` off the end of the listing."""

    async def long_guide():
        return "word " * 3000

    monkeypatch.setattr(mcp_chat, "_guide", long_guide)
    monkeypatch.setattr(mcp_chat.agent, "skill_inventory", _shipped_skills)
    limit = mcp_chat.CONTEXT_MAX_CHARS - 712
    text = asyncio.run(mcp_chat.context_for("claude", chat="c" * 36, limit=limit))

    assert len(text) <= limit
    listing = text.split("--- Skills ---")[1]
    names = [s["name"] for s in _shipped_skills()]
    assert {"kb-curator", "tables", "sites"} <= set(names)
    assert [n for n in names if f"- {n} (" not in listing] == []
    guide = text.split("(AGENT_GUIDE.md) ---")[1].split("--- Skills ---")[0]
    assert len(guide) >= mcp_chat.GUIDE_MIN_CHARS


def test_the_guidance_names_each_skill_by_a_path_that_can_be_read(on):
    told = outside_data.guide()
    assert "`skills/tables/SKILL.md`" in told
    assert "`skills/sites/SKILL.md`" in told


def test_an_edit_says_which_draft_it_was_made_from(on, monkeypatch):
    saved: list[dict[str, Any]] = []

    async def version(_name, _n=None):
        return {"n": 7, "html": "<p>old</p>", "statements": {}}

    async def save_version(name, **kwargs):
        saved.append(kwargs)
        msg = f"`{name}` was changed while this was being done."
        raise tablestore.ConflictError(msg)

    monkeypatch.setattr(sitestore, "version", version)
    monkeypatch.setattr(sitestore, "save_version", save_version)
    said = _call("sites_edit", name="library", edits=[{"old": "old", "new": "new"}])

    assert saved[0]["base"] == 7
    assert "was changed while" in said
    assert "Saved" not in said


def test_no_result_sends_an_outside_chat_to_a_card(on, monkeypatch):
    async def get(name):
        return {"name": name}

    async def check(_compiled, *, after=""):
        return {}

    async def save_version(_name, **_kwargs):
        return {"n": 1}

    async def findings(_name, **_kwargs):
        return []

    monkeypatch.setattr(sitestore, "get", get)
    monkeypatch.setattr(sitestore, "check", check)
    monkeypatch.setattr(sitestore, "save_version", save_version)
    monkeypatch.setattr(sites, "findings", findings)
    said = _call(
        "sites_set_statements",
        name="library",
        statements=[{"name": "all", "kind": "read", "sql": "SELECT id FROM things"}],
    )
    assert "accepted every statement" in said
    assert "card" not in said


def test_the_reference_the_session_is_sent_to_is_readable():
    with _as(ANN):
        page = asyncio.run(
            mcp_chat.wiki_read("image-skills/kb-curator/references/sites.md")
        )
    assert "window.site" in page or "site.query" in page
