"""Chats logged from other Claude apps, and the direct reads over /mcp/chat.

What matters here is mostly what must NOT happen: a turn drawn as still
working, a revert that claims to undo a chat on claude.ai, a count that reads
as free, one person's words filed under another's name. The rules that are
about rows run against a real Postgres, found the way
tests/test_provision_scripts.py finds one.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app import (
    auth,
    chat_search,
    conversations,
    costview,
    mcp_chat,
    mcp_server,
    outside,
)
from app.auth import Identity
from app.chat_search import Hit
from app.main import app
from app.session_store import PostgresSessionStore

from .test_provision_scripts import _psql, _with_database, server  # noqa: F401

ANA = "ana@example.test"
BEN = "ben@example.test"
WEB = "claude.ai"


# --- ids --------------------------------------------------------------------


def test_the_same_chat_always_has_the_same_id_and_a_different_one_does_not():
    first = outside.chat_id_for(ANA, WEB, "abc")

    assert first == outside.chat_id_for("Ana@Example.test", WEB, "abc")
    others = {
        outside.chat_id_for(BEN, WEB, "abc"),
        outside.chat_id_for(ANA, "claude-code", "abc"),
        outside.chat_id_for(ANA, WEB, "abd"),
    }
    assert first not in others
    assert len(others) == 3


def test_an_outside_chat_is_told_by_its_id_and_a_chat_held_here_never_is():
    assert outside.is_outside(outside.chat_id_for(ANA, WEB, "abc"))
    assert not any(outside.is_outside(uuid.uuid4().hex) for _ in range(200))
    assert not outside.is_outside("")
    assert not outside.is_outside("../../etc/passwd")


# --- what the page and the search are handed --------------------------------


def _row(**over: Any) -> dict[str, Any]:
    return {
        "turn_id": "t" * 32,
        "source": WEB,
        "account": "personal",
        "actor_email": ANA,
        **over,
    }


def test_a_turn_is_logged_as_an_ordinary_one_that_says_where_it_ran():
    events = outside._events(_row(), "hello", "hi")

    assert [kind for kind, _ in events] == ["user_message", "text", "turn_done"]
    said = json.loads(events[0][1])
    assert (said["text"], said["actor"], said["source"]) == ("hello", ANA, WEB)
    done = json.loads(events[-1][1])
    assert (done["outside"], done["no_reply"]) == (True, False)


def test_a_cut_message_says_how_much_was_left_out():
    text = outside._text("x" * (outside.MAX_TEXT_CHARS + 1234))

    assert text.endswith("[1,234 more characters were not logged]")


@pytest.mark.parametrize("value", ["", "   ", "${model}", "${effort.level}"])
def test_what_was_not_reported_is_unknown_and_never_a_placeholder(value):
    assert outside._reported(value) is None


def test_a_reply_from_elsewhere_is_not_read_back_as_the_agents_own():
    hit = Hit("c" * 32, 2, "Boiler", "agent", None, datetime.now(UTC), "bleed it")
    theirs = dataclasses.replace(hit, source=WEB)

    assert "you (the agent) replied" in chat_search.render_results([hit], "boiler")
    text = chat_search.render_results([theirs], "boiler")
    assert "Claude replied, on claude.ai" in text
    assert "you (the agent)" not in text


def test_a_caller_outside_is_told_its_own_tools_and_no_link():
    hit = Hit("c" * 32, 2, "Boiler", "agent", None, datetime.now(UTC), "bleed it")

    text = chat_search.render_results([hit], "boiler", reader=chat_search.OUTSIDE)

    assert "`chats_read`" in text
    assert "mcp__" not in text
    assert "/?c=" not in text
    assert "the memory agent replied" in text


# --- the Costs view ---------------------------------------------------------


def _logged(chat: str = "c1", **over: Any) -> dict[str, Any]:
    return {
        "conversation_id": chat,
        "source": WEB,
        "account": "personal",
        "model": "claude-opus-5-6",
        "effort": "medium",
        "replied": True,
        **over,
    }


def test_turns_from_elsewhere_are_counted_and_have_no_cost_to_misread():
    groups = costview.outside(
        [
            _logged(),
            _logged("c2", model=None),
            _logged("c2", replied=False),
            _logged("c3", source="claude-code", account=None),
        ]
    )

    assert [(g["source"], g["turns"], g["chats"]) for g in groups] == [
        (WEB, 3, 2),
        ("claude-code", 1, 1),
    ]
    assert groups[0]["unanswered"] == 1
    assert groups[0]["models"] == [
        {"value": "claude-opus-5-6", "turns": 2},
        {"value": "not reported", "turns": 1},
    ]
    assert not any("cost" in key or "token" in key for g in groups for key in g)


# --- who may call what ------------------------------------------------------


PERSON = Identity(email=ANA, subject="a-real-sub")
MACHINE = Identity(email=ANA, subject="Laptop.access")


@pytest.fixture
def machine_ids(monkeypatch):
    monkeypatch.setattr(
        mcp_server,
        "config",
        dataclasses.replace(mcp_server.config, mcp_client_ids=["laptop.access"]),
    )


def _as(identity: Identity, call) -> Any:
    async def run():
        token = mcp_server._caller.set(identity)
        try:
            return await call()
        finally:
            mcp_server._caller.reset(token)

    return asyncio.run(run())


def test_a_service_token_reads_no_chat_even_under_a_members_address(
    machine_ids, monkeypatch
):
    """Both identities carry the same email, so only the subject tells them
    apart. ADR 0029 kept chats from a machine and that still holds."""

    async def fail(*_args, **_kwargs):
        pytest.fail("a service token reached the chats")

    monkeypatch.setattr(chat_search, "search", fail)
    monkeypatch.setattr(chat_search, "read", fail)
    monkeypatch.setattr(outside, "log_turn", fail)

    assert "signed in" in _as(MACHINE, lambda: mcp_chat.chats_search("boiler"))
    assert "signed in" in _as(MACHINE, lambda: mcp_chat.chats_read("c" * 32, 1))
    logged = _as(MACHINE, lambda: mcp_chat.log_turn(WEB, "c", "t", "hi"))
    assert logged["ok"] is False


def test_the_author_is_the_signed_in_person_and_cannot_be_named(
    machine_ids, monkeypatch
):
    seen: list[str] = []

    async def record(email, **_kwargs):
        seen.append(email)
        return {"ok": True}

    monkeypatch.setattr(outside, "log_turn", record)

    _as(PERSON, lambda: mcp_chat.log_turn(WEB, "c", "t", "hi", "hello"))

    assert seen == [ANA]
    tools = asyncio.run(mcp_chat.mcp.list_tools())
    log = next(t for t in tools if t.name == "log_turn")
    named = set(log.inputSchema["properties"])
    assert not named & {"email", "actor", "author", "user", "person"}


def test_the_reads_say_they_only_read():
    hints = {
        t.name: t.annotations.readOnlyHint
        for t in asyncio.run(mcp_chat.mcp.list_tools())
        if t.annotations is not None
    }

    for name in (
        "wiki_search",
        "wiki_read",
        "wiki_list",
        "tasks_list",
        "chats_search",
        "chats_read",
    ):
        assert hints[name] is True, name
    assert hints["log_turn"] is False


@pytest.mark.parametrize(
    "spelling",
    ["wiki/a.md", "/wiki/a.md", "memory/wiki/a.md", "/mnt/kb/memory/wiki/a.md"],
)
def test_a_page_is_found_by_any_spelling_of_its_path(spelling, monkeypatch):
    monkeypatch.setattr(mcp_chat.kb, "workspace_root", lambda: "/mnt/kb/memory")

    assert mcp_chat._wiki_path(spelling) == "wiki/a.md"


def test_a_long_page_comes_in_parts_that_add_up(monkeypatch):
    body = "".join(str(i % 10) for i in range(mcp_chat.MAX_PAGE_CHARS * 2 + 5))

    async def page(_path):
        return {"body": body, "fields": {"owner": "Ana"}}

    monkeypatch.setattr(mcp_chat.kb, "sql_read_document", page)
    size = mcp_chat.MAX_PAGE_CHARS

    first = asyncio.run(mcp_chat.wiki_read("wiki/a.md"))
    last = asyncio.run(mcp_chat.wiki_read("wiki/a.md", offset=size * 2))

    assert "owner: Ana" in first
    assert f"offset={size}]" in first
    assert last.endswith(body[size * 2 :])


def test_a_page_is_read_as_the_file_the_write_tools_work_on(monkeypatch, tmp_path):
    """`wiki_edit` matches text copied from `wiki_read`, and `wiki_write`
    replaces the whole file, frontmatter and all. A copy printed from the
    store's columns could do neither: the model was shown fields with no
    fences and sent the page back without them, which drops them."""
    page = (
        '---\nholder: "[\\"ana\\",\\"ben\\"]"\nstatus: open\n---\n\nBack by Friday.\n'
    )
    root = tmp_path / "memory"
    (root / "wiki").mkdir(parents=True)
    (root / "wiki" / "drill.md").write_text(page)

    async def must_not_ask(_path):
        raise AssertionError

    monkeypatch.setattr(mcp_chat.kb, "workspace_root", lambda: root)
    monkeypatch.setattr(mcp_chat.kb, "is_mounted", lambda: True)
    monkeypatch.setattr(mcp_chat.kb, "sql_read_document", must_not_ask)

    assert (
        asyncio.run(mcp_chat.wiki_read("wiki/drill.md")) == f"# wiki/drill.md\n\n{page}"
    )


def test_without_the_mount_a_page_is_still_laid_out_as_a_file(monkeypatch):
    async def stored(_path):
        fields = {"status": "open", "holder": ["ana", "ben"], "urgent": False}
        return {"body": "Back by Friday.", "fields": fields}

    monkeypatch.setattr(mcp_chat.kb, "is_mounted", lambda: False)
    monkeypatch.setattr(mcp_chat.kb, "sql_read_document", stored)

    assert asyncio.run(mcp_chat.wiki_read("wiki/drill.md")) == (
        "# wiki/drill.md\n\n---\nstatus: open\n"
        'holder: ["ana", "ben"]\nurgent: false\n---\n\nBack by Friday.'
    )


def test_a_long_list_says_how_much_of_it_is_not_shown(monkeypatch):
    files = [f"wiki/p{i:04}.md" for i in range(mcp_chat.MAX_LISTED + 7)]

    async def listing():
        return files

    monkeypatch.setattr(mcp_chat.kb, "sql_list_files", listing)

    first = asyncio.run(mcp_chat.wiki_list("wiki"))
    rest = asyncio.run(mcp_chat.wiki_list("wiki", offset=mcp_chat.MAX_LISTED))

    assert first.startswith(f"{len(files)} pages.")
    assert f"[7 more: offset={mcp_chat.MAX_LISTED}]" in first
    assert files[-1] in rest


def test_an_unreadable_wiki_is_never_an_empty_one(monkeypatch):
    async def broken(*_args):
        raise OSError

    monkeypatch.setattr(mcp_chat.kb, "sql_list_files", broken)
    monkeypatch.setattr(mcp_chat.kb, "sql_read_document", broken)

    assert "could not be read" in asyncio.run(mcp_chat.wiki_list())
    assert "could not be read" in asyncio.run(mcp_chat.wiki_read("wiki/a.md"))


def test_nobody_can_answer_in_a_logged_chat_from_the_page(monkeypatch):
    """The agent was not in it. An answer would look like it had read it."""
    monkeypatch.setattr(
        auth, "config", dataclasses.replace(auth.config, dev_bypass_auth=True)
    )

    async def send() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            chat = outside.chat_id_for(ANA, WEB, "abc")
            return await c.post(
                f"/api/conversations/{chat}/messages", json={"message": "hi"}
            )

    answer = asyncio.run(send())

    assert answer.status_code == 409
    assert "start a new chat" in answer.json()["detail"]


# --- against a real Postgres ------------------------------------------------


@pytest.fixture
def ledger(server, monkeypatch):  # noqa: F811 - the fixture, imported above
    """Run a scenario with a fresh database behind the store, the registry of
    live conversations, chat search and the log."""
    name = f"o{uuid.uuid4().hex[:12]}"
    made = _psql(server, f"CREATE DATABASE {name}")
    assert made.returncode == 0, made.stderr

    def run(scenario) -> Any:
        async def main():
            store = PostgresSessionStore(_with_database(server, name))
            await store.start()
            registry = conversations.ConversationRegistry()
            registry.attach_store(store)
            monkeypatch.setattr(outside, "conversations", registry)
            monkeypatch.setattr(outside, "_lock", asyncio.Lock())
            monkeypatch.setattr(chat_search, "_index_lock", asyncio.Lock())
            outside.attach_store(store)
            await chat_search.start(store)
            try:
                return await scenario(store)
            finally:
                # The index pass is detached; let it land before the close.
                async with chat_search._index_lock:
                    pass
                await store.close()

        return asyncio.run(main())

    yield run
    outside.attach_store(None)
    chat_search._store, chat_search._state = None, "unconfigured"
    _psql(server, f"DROP DATABASE {name} WITH (FORCE)")


def _log(turn: str = "p1", *, email: str = ANA, chat: str = "s1", **more: Any):
    more.setdefault("account", "personal")
    return outside.log_turn(email, source=WEB, chat=chat, turn=turn, **more)


async def _kinds(store, chat: str = "s1", email: str = ANA) -> list[str]:
    events = await store.read_conversation_events(outside.chat_id_for(email, WEB, chat))
    return [e["kind"] for e in events]


WHOLE = ["user_message", "text", "turn_done"]


def test_half_a_turn_is_never_in_the_log(ledger):
    """A user_message with nothing after it is a turn every client draws as
    still working, and one startup would close as interrupted."""

    async def scenario(store):
        sent = await _log(message="when was the boiler serviced?")
        before = await _kinds(store), await store.unfinished_conversation_turns()
        done = await _log(reply="In March.", model="claude-opus-5-6", effort="medium")
        return sent, before, done, await _kinds(store)

    sent, before, done, after = ledger(scenario)

    assert sent["status"] == "waiting for the reply"
    assert before == ([], [])
    assert done["status"] == "logged"
    assert after == WHOLE


def test_a_revert_does_not_claim_to_undo_a_chat_held_elsewhere(ledger):
    async def scenario(store):
        await _log(message="hi", reply="hello")
        long_ago = datetime.now(UTC) - timedelta(days=30)
        swept = await store.conversation_turns_without_savepoint(long_ago, "x")
        costs = await store.cost_rows(None, datetime.now(UTC) + timedelta(days=1), 100)
        return swept, costs, await store.turn_totals()

    swept, costs, totals = ledger(scenario)

    assert swept == []
    assert costs == []
    assert totals["turns"] == 0


def test_sending_a_turn_again_logs_it_once(ledger):
    async def scenario(store):
        await _log(message="hi")
        await _log(message="hi")
        await _log(reply="hello")
        again = await _log(message="hi", reply="hello")
        rows = await store.outside_turn_rows(
            None, datetime.now(UTC) + timedelta(days=1), 10
        )
        return again, await _kinds(store), rows

    again, kinds, rows = ledger(scenario)

    assert again["status"] == "already logged"
    assert kinds == WHOLE
    assert len(rows) == 1


def test_two_copies_at_once_log_one_turn(ledger, monkeypatch):
    """The gap is held open between "is it logged?" and the write, which is
    where a client that timed out and sent again would land. In a chat already
    loaded: in a new one, each copy starts numbering from 1 and the log's own
    key drops the extras, which hides the fault."""

    async def scenario(store):
        await _log("p0", message="first", reply="ok")
        look = store.read_turn_events

        async def slowly(*args):
            found = await look(*args)
            await asyncio.sleep(0.05)
            return found

        monkeypatch.setattr(store, "read_turn_events", slowly)
        await asyncio.gather(*(_log(message="hi", reply="hello") for _ in range(5)))
        return await _kinds(store)

    assert ledger(scenario) == [*WHOLE, *WHOLE]


def test_a_write_whose_answer_was_lost_is_not_repeated(ledger):
    """Events landed, and the process died before the row was marked."""

    async def scenario(store):
        await _log(message="hi", reply="hello")
        async with store._conn() as conn:
            await conn.execute("UPDATE outside_turns SET logged_at = NULL")
        again = await _log(message="hi", reply="hello")
        return again, await _kinds(store)

    again, kinds = ledger(scenario)

    assert again["ok"] is True
    assert kinds == WHOLE


def test_a_message_overtaken_by_the_next_turn_is_logged_as_unanswered(ledger):
    async def scenario(store):
        await _log("p1", message="first")
        await _log("p2", message="second")
        await _log("p2", reply="answer to the second")
        with pytest.raises(outside.LogError, match="no reply"):
            await _log("p1", reply="too late")
        return await _kinds(store)

    assert ledger(scenario) == ["user_message", "turn_done", *WHOLE]


def test_a_later_message_is_not_written_off_by_an_earlier_reply(ledger):
    """Sent while Claude was still answering the one before."""

    async def scenario(store):
        await _log("p1", message="first")
        await _log("p2", message="second")
        await _log("p1", reply="answer to the first")
        await _log("p2", reply="answer to the second")
        return await _kinds(store)

    assert ledger(scenario) == [*WHOLE, *WHOLE]


def test_startup_settles_a_message_nothing_ever_answered_and_only_an_old_one(ledger):
    async def scenario(store):
        await _log("p1", message="old", chat="old")
        await _log("p1", message="new", chat="new")
        async with store._conn() as conn:
            await conn.execute(
                "UPDATE outside_turns SET received_at = now() - interval '2 days' "
                "WHERE message = 'old'"
            )
        settled = await outside.settle_stale()
        return settled, await _kinds(store, "old"), await _kinds(store, "new")

    settled, old, new = ledger(scenario)

    assert settled == 1
    assert old == ["user_message", "turn_done"]
    assert new == []


def test_a_reply_with_no_message_is_refused(ledger):
    async def scenario(store):
        with pytest.raises(outside.LogError, match="No message"):
            await _log(reply="hello")
        return await store.list_conversations()

    assert ledger(scenario) == []


def test_two_people_with_the_same_chat_id_have_two_chats(ledger):
    async def scenario(store):
        await _log(message="mine", reply="ok")
        await _log(message="yours", reply="ok", email=BEN)
        listed = await store.list_conversations()
        return {c["created_by"] for c in listed}, await _kinds(store)

    authors, mine = ledger(scenario)

    assert authors == {ANA, BEN}
    assert mine == WHOLE


def test_a_logged_chat_is_labelled_and_never_opened_by_itself(ledger):
    async def scenario(store):
        await _log(message="Plan the garden for spring", reply="Start with the beds.")
        return await store.list_conversations()

    [chat] = ledger(scenario)

    assert (chat["source"], chat["source_account"]) == (WEB, "personal")
    assert chat["title"] == "Plan the garden for spring"
    assert chat["unattended"] is True


def test_logged_chats_do_not_push_the_households_own_off_the_list(ledger):
    async def scenario(store):
        await store.create_conversation("a" * 32, ANA, "held here")
        for i in range(4):
            await _log(message=f"chat {i}", reply="ok", chat=f"s{i}")
        return await store.list_conversations(limit=2)

    listed = ledger(scenario)

    assert [c["source"] for c in listed].count(WEB) == 2
    assert "held here" in {c["title"] for c in listed}


def test_what_was_said_elsewhere_is_found_and_credited_to_where_it_was_said(ledger):
    async def scenario(_store):
        done = await _log(message="our boiler?", reply="Bleed the radiators first.")
        await chat_search.index(done["chat"])
        hits = await chat_search.search("radiators")
        assert hits
        around = await chat_search.read(done["chat"], hits[0].seq)
        return hits, around

    hits, around = ledger(scenario)

    assert [(h.source, h.role) for h in hits] == [(WEB, "agent")]
    assert "Claude replied, on claude.ai" in around


def test_a_character_postgres_refuses_does_not_wedge_the_chat(ledger):
    """The flush keeps what it could not write and tries it again, forever."""

    async def scenario(store):
        await _log(message="a\x00b", reply="c\x00d \ud800 e")
        await _log("p2", message="next", reply="fine")
        return await _kinds(store)

    assert ledger(scenario) == [*WHOLE, *WHOLE]


def test_the_held_copy_of_a_message_goes_once_it_is_logged(ledger):
    async def scenario(store):
        await _log(message="private enough", reply="ok")
        return await store.outside_turn(
            outside.turn_id_for(outside.chat_id_for(ANA, WEB, "s1"), "p1")
        )

    row = ledger(scenario)

    assert row["message"] is None
    assert row["replied"] is True
