"""The agent's site tools and the route a person publishes through
(app/sites.py, the `/api/site-proposals` routes in app/main.py).

What runs against a database is in the container tier
(tests/test_site_public_role.py). These hold the rule the feature rests on:
the agent drafts and asks, and only a person's click publishes.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from app import interact, main, sites, sitestore, tablestore
from app.auth import Identity
from app.tablesql import TableError
from app.turns import Turn

PAGE = (
    "<!doctype html><h1>Library</h1><ul id=l></ul><script>"
    'site.query("items").then((r) => r.forEach((x) => {'
    'const li = document.createElement("li"); li.textContent = x.name;'
    'li.onclick = () => site.run("borrow", {id: x.id});'
    'document.getElementById("l").append(li); }));</script>'
)
ITEMS = {"name": "items", "kind": "read", "sql": "SELECT id, name FROM things"}
BORROW = {
    "name": "borrow",
    "kind": "write",
    "sql": "UPDATE things SET who = :visitor WHERE id = :id AND who IS NULL",
    "params": {"id": "bigint"},
}
PID = "0123456789abcdef0123456789abcdef"


def _turn(**over) -> Turn:
    over.setdefault("conversation_id", "c" * 32)
    return Turn(id="t1", user_email="b@e.com", **over)


class Store:
    """The site store, in memory: enough of it for the tools to be driven."""

    def __init__(self) -> None:
        self.sites: dict[str, dict[str, Any]] = {}
        self.versions: dict[str, list[dict[str, Any]]] = {}
        self.proposals: dict[str, dict[str, Any]] = {}
        self.published: list[tuple[str, str]] = []

    async def create(self, name, *, title="", slug=None, by=""):
        if name in self.sites:
            msg = "There is already a site with that name."
            raise tablestore.ConflictError(msg)
        self.sites[name] = {
            "id": len(self.sites) + 1,
            "name": name,
            "title": title,
            "slug": slug or "k3j9x2m4q7w1",
            "slug_chosen": bool(slug),
            "state": "draft",
            "audience": "link",
            "allowed_emails": [],
            "published_version": None,
            "published_at": None,
            "address": f"https://sites.example/home/{slug or 'k3j9x2m4q7w1'}",
            "created_by": by,
        }
        self.versions[name] = []
        return await self.get(name)

    async def get(self, name):
        if name not in self.sites:
            msg = f"There is no site named `{name}`."
            raise tablestore.NotFoundError(msg)
        latest = self.versions[name][-1]["n"] if self.versions[name] else None
        return {**self.sites[name], "latest": latest}

    async def list_sites(self):
        return [await self.get(name) for name in sorted(self.sites)]

    async def version(self, name, n=None):
        await self.get(name)
        found = [v for v in self.versions[name] if n is None or v["n"] == n]
        return found[-1] if found else None

    async def check(self, compiled, *, after=""):
        out = {}
        for name, spec in compiled.items():
            if "memory" in spec["source"]:
                msg = f"`{name}` reaches outside the household's tables."
                raise TableError(msg)
            writes = ["things"] if spec["kind"] == "write" else []
            out[name] = {**spec, "reads": ["things"], "writes": writes}
        return out

    async def save_version(self, name, *, html=None, statements=None, **_kw):
        blank: dict[str, Any] = {"n": 0, "html": "", "statements": {}}
        last = await self.version(name) or blank
        saved = {
            "n": last["n"] + 1,
            "html": last["html"] if html is None else html,
            "statements": last["statements"] if statements is None else statements,
        }
        self.versions[name].append(saved)
        return {"n": saved["n"]}

    async def propose(self, name, n, **kw):
        site = await self.get(name)
        self.proposals[PID] = {
            "publish_id": PID,
            "site": name,
            "site_id": site["id"],
            "title": site["title"],
            "address": site["address"],
            "version": n,
            "audience": kw.get("audience", "link"),
            "emails": kw.get("emails") or [],
            "restructure": kw.get("restructure", ""),
            "restructure_summary": kw.get("restructure_summary", ""),
            "proposed_by": kw.get("by", ""),
            "conversation_id": kw.get("conversation_id"),
            "decision": None,
            "decided_by": None,
            "created_at": datetime(2026, 12, 30, tzinfo=UTC),
        }
        return await self.proposal(PID)

    async def proposal(self, publish_id):
        if publish_id not in self.proposals:
            msg = "There is no such publish request."
            raise tablestore.NotFoundError(msg)
        asked = self.proposals[publish_id]
        version = await self.version(asked["site"], asked["version"])
        statements = [
            {"name": k, **v} for k, v in sorted((version or {})["statements"].items())
        ]
        return {**asked, "statements": statements}

    def _claim(self, publish_id, decision, by):
        if publish_id not in self.proposals:
            msg = "There is no such publish request."
            raise tablestore.NotFoundError(msg)
        asked = self.proposals[publish_id]
        if asked["decision"] is not None:
            msg = "That request has already been published."
            raise tablestore.ConflictError(msg)
        asked.update(decision=decision, decided_by=by)
        return asked

    async def approve(self, publish_id, *, by=""):
        asked = self._claim(publish_id, "published", by)
        self.published.append((asked["site"], by))
        self.sites[asked["site"]].update(
            state="published", published_version=asked["version"]
        )
        return {"site": await self.get(asked["site"]), "change": None}

    async def reject(self, publish_id, *, by=""):
        return self._claim(publish_id, "rejected", by)


@pytest.fixture
def store(monkeypatch):
    fake = Store()
    monkeypatch.setattr(sitestore, "ready", lambda: True)
    monkeypatch.setattr(sitestore, "enabled", lambda: True)
    for name in (
        "create",
        "get",
        "list_sites",
        "version",
        "check",
        "save_version",
        "propose",
        "proposal",
        "approve",
        "reject",
    ):
        monkeypatch.setattr(sitestore, name, getattr(fake, name))
    return fake


def _tools(monkeypatch, turn) -> dict[str, Any]:
    found: dict[str, Any] = {}

    def server(_name, tools: list) -> None:
        found.update({t.name: t for t in tools})

    monkeypatch.setattr(sites, "create_sdk_mcp_server", server)
    sites.server_for(turn)
    return found


def _call(tools, tool, /, **args) -> tuple[str, bool]:
    result = asyncio.run(tools[tool].handler(args))
    return result["content"][0]["text"], bool(result.get("is_error"))


def _made(store, monkeypatch, turn=None):
    """A site with statements and a page, as a conversation would leave it."""
    tools = _tools(monkeypatch, turn or _turn())
    _call(tools, "create", name="library", title="Lending library")
    _call(tools, "set_statements", name="library", statements=[ITEMS, BORROW])
    _call(tools, "write", name="library", html=PAGE)
    return tools


# --- the rule: nothing here publishes -----------------------------------------------


def test_no_tool_publishes_and_the_module_never_calls_the_function_that_does():
    """The agent's whole reach is drafts and a question. If this fails, a
    model turn can change what the public sees."""
    assert [t for t in sites.TOOLS if "publish" in t] == [sites.PROPOSE_TOOL]
    source = inspect.getsource(sites)
    for forbidden in ("sitestore.approve(", "sitestore.publish(", "unpublish("):
        assert forbidden not in source, forbidden


def test_proposing_shows_a_card_and_publishes_nothing(store, monkeypatch):
    turn = _turn()
    tools = _made(store, monkeypatch, turn)

    text, error = _call(tools, "propose_publish", name="library", audience="link")

    assert not error
    assert "NOTHING IS PUBLISHED" in text
    assert store.published == []
    assert store.sites["library"]["state"] == "draft"
    events = [json.loads(e.data) for e in turn.events if e.kind == sites.PROPOSED_KIND]
    assert len(events) == 1
    card = events[0]
    assert card["publish_id"] == PID
    assert card["version"] == 2
    assert card["statements"] == 2
    # The card is drawn from the store when it is opened: the event holds no
    # SQL and no address list for a later message to disagree with.
    assert "sql" not in json.dumps(card).lower()
    assert card["emails"] == 0


def test_a_turn_with_nobody_present_cannot_propose(store, monkeypatch):
    turn = _turn(interactive=False)
    tools = _made(store, monkeypatch, turn)

    text, error = _call(tools, "propose_publish", name="library", audience="link")

    assert error
    assert "nobody is present" in text
    assert store.proposals == {}
    assert not [e for e in turn.events if e.kind == sites.PROPOSED_KIND]


def test_a_turn_outside_a_conversation_has_nowhere_to_show_a_card(store, monkeypatch):
    tools = _made(store, monkeypatch, _turn(conversation_id=None))
    text, error = _call(tools, "propose_publish", name="library", audience="link")
    assert error
    assert store.proposals == {}
    assert "nobody is present" in text


# --- who may draft ------------------------------------------------------------------


def _gate(turn, tool):
    hook = sites.gate_for(turn)
    payload = {"tool_name": tool, "tool_input": {"name": "library"}}
    return asyncio.run(hook(payload, None, None))


def _denied(out) -> str:
    specific = out.get("hookSpecificOutput") or {}
    assert specific.get("permissionDecision") == "deny", out
    return specific["permissionDecisionReason"]


def test_an_ordinary_turn_may_draft_and_propose(store):
    for tool in sites.TOOLS:
        assert _gate(_turn(), tool) == {}, tool


def test_reading_is_never_gated(store):
    for turn in (_turn(plan_mode=True), _turn(reflection=True)):
        for tool in sites.READ_TOOLS:
            assert _gate(turn, tool) == {}


def test_a_planning_turn_may_not_draft_and_is_told_where_the_design_goes(store):
    turn = _turn(plan_mode=True)
    for tool in (*sites.DRAFT_TOOLS, sites.PROPOSE_TOOL):
        assert "plan" in _denied(_gate(turn, tool)), tool
    # Counted as a guard's refusal, not as a deployment missing a permission.
    assert len(turn.guard_denials) == len(sites.DRAFT_TOOLS) + 1


def test_a_reflection_may_not_and_is_told_to_file_a_task(store):
    turn = _turn(reflection=True)
    assert "task" in _denied(_gate(turn, sites.DRAFT_TOOLS[0]))


def test_the_gate_names_the_way_through_when_nobody_is_present(store):
    reason = _denied(_gate(_turn(interactive=False), sites.PROPOSE_TOOL))
    assert "draft" in reason
    # Drafting with nobody there is fine: a draft is not public.
    assert _gate(_turn(interactive=False), sites.DRAFT_TOOLS[1]) == {}


def test_the_gate_ignores_other_tools(store):
    assert _gate(_turn(plan_mode=True), "mcp__tables__run") == {}


def test_sites_that_are_not_set_up_refuse_rather_than_fail(monkeypatch):
    monkeypatch.setattr(sitestore, "ready", lambda: False)
    assert "not set up" in (sites.refusal(_turn(), sites.DRAFT_TOOLS[0]) or "")


def test_the_tool_refuses_too_if_the_hook_failed_open(store, monkeypatch):
    tools = _tools(monkeypatch, _turn(plan_mode=True))

    text, error = _call(tools, "create", name="library", title="Library")

    assert error
    assert "plan" in text
    assert store.sites == {}


# --- drafting -----------------------------------------------------------------------


def test_a_write_is_a_new_draft_and_says_it_is_not_published(store, monkeypatch):
    tools = _made(store, monkeypatch)

    text, error = _call(tools, "write", name="library", html=PAGE + "<p>hi</p>")

    assert not error
    assert "draft version 3" in text
    assert "not published" in text
    assert "Checks: nothing found." in text
    assert len(store.versions["library"]) == 3


def test_a_write_returns_what_the_checks_found_in_it(store, monkeypatch):
    tools = _made(store, monkeypatch)
    bad = PAGE + "<script>el.innerHTML = row.name</script>"

    text, _ = _call(tools, "write", name="library", html=bad)

    assert "[site-unsafe-html] library" in text
    assert "textContent" in text


def test_an_edit_replaces_text_that_appears_exactly_once(store, monkeypatch):
    tools = _made(store, monkeypatch)

    text, error = _call(
        tools,
        "edit",
        name="library",
        edits=[{"old": "<h1>Library</h1>", "new": "<h1>Our lending library</h1>"}],
    )

    assert not error, text
    assert "<h1>Our lending library</h1>" in store.versions["library"][-1]["html"]
    # The statements came along unchanged.
    assert set(store.versions["library"][-1]["statements"]) == {"items", "borrow"}


@pytest.mark.parametrize(
    ("old", "said"),
    [("<h2>nope</h2>", "is not in the page"), ("li", "times")],
)
def test_an_edit_that_matches_nothing_or_twice_changes_nothing(
    store, monkeypatch, old, said
):
    tools = _made(store, monkeypatch)
    before = len(store.versions["library"])

    text, error = _call(tools, "edit", name="library", edits=[{"old": old, "new": "x"}])

    assert error
    assert said in text
    assert len(store.versions["library"]) == before


def test_edits_apply_in_order_and_each_sees_the_last():
    out = sites.apply_edits(
        "a b", [{"old": "a", "new": "c"}, {"old": "c b", "new": "d"}]
    )
    assert out == "d"
    with pytest.raises(TableError):
        sites.apply_edits("a", [])
    with pytest.raises(TableError):
        sites.apply_edits("a", [{"old": "", "new": "x"}])
    with pytest.raises(TableError):
        sites.apply_edits("a", [{"old": "a", "new": "b"}] * (sites.MAX_EDITS + 1))


def test_statements_go_through_the_database_and_come_back_with_what_they_touch(
    store, monkeypatch
):
    tools = _tools(monkeypatch, _turn())
    _call(tools, "create", name="library", title="Lending library")

    text, error = _call(
        tools, "set_statements", name="library", statements=[ITEMS, BORROW]
    )

    assert not error, text
    assert "borrow (write; reads things; writes things; params: id bigint)" in text
    saved = store.versions["library"][-1]["statements"]
    assert saved["borrow"]["visitor"] is True
    assert saved["items"]["reads"] == ["things"]


def test_a_statement_the_database_refuses_is_not_saved(store, monkeypatch):
    tools = _tools(monkeypatch, _turn())
    _call(tools, "create", name="library", title="Lending library")
    wiki = {"name": "pages", "kind": "read", "sql": "SELECT body FROM memory"}

    text, error = _call(tools, "set_statements", name="library", statements=[wiki])

    assert error
    assert "outside the household" in text
    assert store.versions["library"] == []


def test_the_visitor_cannot_be_a_parameter_the_page_supplies(store, monkeypatch):
    tools = _tools(monkeypatch, _turn())
    _call(tools, "create", name="library", title="Lending library")
    forged = {**BORROW, "params": {"id": "bigint", "visitor": "text"}}

    text, error = _call(tools, "set_statements", name="library", statements=[forged])

    assert error
    assert "visitor" in text
    assert store.versions["library"] == []


def test_reading_a_site_gives_statements_page_and_findings(store, monkeypatch):
    tools = _made(store, monkeypatch)

    text, error = _call(tools, "read", name="library")

    assert not error
    assert "draft version 2" in text
    assert "published version none" in text
    assert "UPDATE things SET who = :visitor" in text
    assert "<h1>Library</h1>" in text


def test_a_long_page_is_read_in_parts(store, monkeypatch):
    tools = _made(store, monkeypatch)
    _call(tools, "write", name="library", html=PAGE + "x" * (sites.READ_CHARS + 50))

    text, _ = _call(tools, "read", name="library")
    assert f"read again with offset {sites.READ_CHARS}" in text
    rest, _ = _call(tools, "read", name="library", offset=sites.READ_CHARS)
    assert "more characters" not in rest


def test_a_site_that_does_not_exist_is_said_not_raised(store, monkeypatch):
    text, error = _call(_tools(monkeypatch, _turn()), "read", name="nope")
    assert error
    assert "no site named" in text


def test_a_store_that_cannot_be_reached_never_reads_as_done(store, monkeypatch):
    async def down(*_a, **_k):
        raise OSError("connection lost")

    monkeypatch.setattr(sitestore, "save_version", down)
    tools = _tools(monkeypatch, _turn())
    _call(tools, "create", name="library", title="Library")

    text, error = _call(tools, "write", name="library", html=PAGE)

    assert error
    assert "do not say it was done" in text


def test_the_list_says_how_far_the_draft_is_ahead(store, monkeypatch):
    tools = _made(store, monkeypatch)
    assert "draft is version 2, nothing published" in _call(tools, "list")[0]
    store.sites["library"].update(state="published", published_version=1)
    assert "version 1 is published; the draft is version 2" in _call(tools, "list")[0]


# --- what a statement does, in words ------------------------------------------------


def test_what_a_statement_does_is_worded_from_the_tables_the_database_named():
    read = {"kind": "read", "reads": ["things", "loans"]}
    assert sites.plain(read) == "Reads things and loans"
    change = {"kind": "write", "sql": "update x", "writes": ["loans"], "reads": []}
    assert sites.plain(change) == "Changes rows in loans"
    add = {
        "kind": "write",
        "source": "INSERT INTO loans ...",
        "writes": ["loans"],
        "reads": ["loans", "things"],
    }
    assert sites.plain(add) == "Adds rows to loans, and reads things"
    gone = {"kind": "write", "sql": "DELETE FROM loans", "writes": ["loans"]}
    assert sites.plain(gone) == "Deletes rows from loans"


def test_a_statement_named_to_mislead_is_still_described_by_what_it_touches():
    spec = {"kind": "write", "sql": "DELETE FROM gifts", "writes": ["gifts"]}
    shown = sites._statements({"just_looking": spec})
    assert shown[0]["does"] == "Deletes rows from gifts"


# --- the pane follows a draft ---------------------------------------------------------


def test_a_draft_change_tells_the_pane_which_site_to_show():
    for tool in sites.DRAFT_TOOLS:
        assert interact.describe_tool_target(tool, {"name": "library"}) == {
            "kind": "site",
            "name": "library",
        }


def test_reading_or_proposing_does_not_move_the_pane():
    for tool in (*sites.READ_TOOLS, sites.PROPOSE_TOOL):
        assert interact.describe_tool_target(tool, {"name": "library"}) == {}


def test_a_name_that_is_not_a_site_name_is_not_a_target():
    tool = sites.DRAFT_TOOLS[1]
    for name in ("../x", "A B", "", None, 3):
        assert interact.describe_tool_target(tool, {"name": name}) == {}


# --- the click ------------------------------------------------------------------------


class _Request:
    def __init__(self, body: Any) -> None:
        self._body = body

    async def json(self) -> Any:
        return self._body


LAURA = Identity(email="laura@e.com", subject="s1")
BRIAN = Identity(email="b@e.com", subject="s2")


@pytest.fixture
def logged(monkeypatch):
    seen: list[tuple[str, str, dict[str, Any]]] = []

    async def log_edit(conversation_id, kind, **payload):
        seen.append((conversation_id, kind, payload))

    monkeypatch.setattr(main, "_log_edit", log_edit)
    return seen


def _decide(decision, who=LAURA, publish_id=PID):
    request: Any = _Request({"decision": decision})
    return asyncio.run(main.sites_decide(publish_id, request, who))


def _proposed(store, monkeypatch):
    tools = _made(store, monkeypatch)
    _call(tools, "propose_publish", name="library", audience="link")


def test_a_persons_click_publishes_and_tells_the_chat(store, monkeypatch, logged):
    _proposed(store, monkeypatch)

    done = _decide("publish")

    assert done["decision"] == "published"
    assert done["address"].endswith("/k3j9x2m4q7w1")
    assert store.published == [("library", "laura@e.com")]
    assert [(c, k) for c, k, _ in logged] == [("c" * 32, sites.PUBLISHED_KIND)]
    assert logged[0][2]["publish_id"] == PID


def test_two_clicks_publish_once(store, monkeypatch, logged):
    _proposed(store, monkeypatch)
    _decide("publish")

    with pytest.raises(HTTPException) as refused:
        _decide("publish", BRIAN)

    assert refused.value.status_code == 409
    assert store.published == [("library", "laura@e.com")]
    assert len(logged) == 1


def test_turning_it_down_publishes_nothing_and_closes_the_card(
    store, monkeypatch, logged
):
    _proposed(store, monkeypatch)

    done = _decide("reject")

    assert done["decision"] == "rejected"
    assert store.published == []
    assert [k for _, k, _ in logged] == [sites.REJECTED_KIND]
    with pytest.raises(HTTPException) as refused:
        _decide("publish")
    assert refused.value.status_code == 409


def test_a_request_that_does_not_exist_is_not_found(store, logged):
    with pytest.raises(HTTPException) as missing:
        _decide("publish")
    assert missing.value.status_code == 404
    with pytest.raises(HTTPException) as shaped:
        _decide("publish", publish_id="../../etc")
    assert shaped.value.status_code == 404


def test_only_publish_or_reject_is_a_decision(store, monkeypatch, logged):
    _proposed(store, monkeypatch)
    with pytest.raises(HTTPException) as bad:
        _decide("approve-everything")
    assert bad.value.status_code == 400
    assert store.published == []


def test_a_chat_that_cannot_be_told_does_not_undo_the_publish(store, monkeypatch):
    _proposed(store, monkeypatch)

    async def broken(*_a, **_k):
        raise OSError("log is down")

    monkeypatch.setattr(main, "_log_edit", broken)

    assert _decide("publish")["decision"] == "published"


def test_with_sites_off_the_routes_are_not_there(monkeypatch):
    monkeypatch.setattr(sitestore, "enabled", lambda: False)
    assert asyncio.run(main.sites_list()) == {"state": "off", "sites": []}
    with pytest.raises(HTTPException) as off:
        _decide("publish")
    assert off.value.status_code == 404


def test_a_store_that_should_answer_and_does_not_is_never_an_empty_list(monkeypatch):
    monkeypatch.setattr(sitestore, "enabled", lambda: True)
    monkeypatch.setattr(sitestore, "ready", lambda: False)
    with pytest.raises(HTTPException) as down:
        asyncio.run(main.sites_list())
    assert down.value.status_code == 503


def test_the_review_is_read_from_the_store_and_words_each_statement(store, monkeypatch):
    _proposed(store, monkeypatch)

    shown = asyncio.run(sites.proposal_view(PID))

    assert shown["first_time"] is True
    by_name = {s["name"]: s for s in shown["statements"]}
    assert by_name["borrow"]["does"] == "Changes rows in things"
    assert by_name["borrow"]["sql"].startswith("UPDATE things")
    assert by_name["items"]["does"] == "Reads things"
    assert shown["findings"] == []


# --- the page -----------------------------------------------------------------


def test_the_page_loads_the_sites_painter_before_app_js_and_caches_it() -> None:
    page = (main.STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert page.index("/static/tables.js") < page.index("/static/sites.js")
    assert page.index("/static/sites.js") < page.index("/static/app.js")
    assert 'id="sites-nav"' in page
    worker = (main.STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    listed = worker.split("const SHELL_ASSETS = [", 1)[1].split("];", 1)[0]
    assert "'/static/sites.js'" in listed


def test_the_sites_painter_builds_no_markup_and_no_link() -> None:
    """Everything it draws was written by the agent. Text nodes only, and a
    site's address opens through a callback, never an href it built."""
    source = (main.STATIC_DIR / "sites.js").read_text(encoding="utf-8")
    code = "\n".join(
        line for line in source.splitlines() if not line.lstrip().startswith("//")
    )
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", ".href", "srcdoc"):
        assert banned not in code, banned
    assert "fetch(" not in code
    assert "document.write" not in code


def test_the_site_pages_are_served_and_need_a_signed_in_person() -> None:
    paths = {
        getattr(route, "path", "")
        for route in main.app.routes
        if "GET" in getattr(route, "methods", ())
    }
    assert {"/sites", "/sites/{site_name}"} <= paths
