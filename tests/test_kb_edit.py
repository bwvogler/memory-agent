"""A person edits a page's body by hand, and the diff lands in the chat.

This write skips the turn system on purpose (see `kb.write_kb_body` and
docs/decisions/0026), so it works while the agent is working. That leaves it
without the three things a turn gives every other write for free, and each
needs its own coverage here: frontmatter that survives (the store's `headers`
column is full-replace), a refusal instead of an overwrite when the page moved
underneath the editor, and an undo that is not a savepoint.
"""

from __future__ import annotations

import asyncio
import json
import types
from typing import TYPE_CHECKING, cast

import pytest
from fastapi import HTTPException

from app import agent, auth, conversations, kb, main, turns

if TYPE_CHECKING:
    from fastapi import Request

PAGE = "---\ntitle: Soup\nholder: [brian, laura]\n---\n# Soup\n\nBoil water.\n"
EDIT_ID = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """Point kb at a temp mount and a temp volume, never /mnt/kb or /work."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(
        kb,
        "config",
        types.SimpleNamespace(
            work_dir=str(work), kb_mount=str(tmp_path / "mnt"), max_edit_bytes=1000
        ),
    )
    root = tmp_path / "mnt" / "memory"
    root.mkdir(parents=True)
    return root


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def sha_of(root, name):
    source = kb.read_kb_source(name)
    assert source is not None
    return source["sha"]


# --- split_frontmatter ---------------------------------------------------


def test_the_frontmatter_block_is_returned_verbatim():
    block, body = kb.split_frontmatter(PAGE)
    assert block == "---\ntitle: Soup\nholder: [brian, laura]\n---\n"
    assert body == "# Soup\n\nBoil water.\n"


def test_a_page_with_no_frontmatter_is_all_body():
    assert kb.split_frontmatter("# Soup\n") == ("", "# Soup\n")


def test_a_rule_further_down_is_not_frontmatter():
    text = "# Soup\n\n---\n\nmore\n"
    assert kb.split_frontmatter(text) == ("", text)


def test_an_empty_block_and_one_ending_the_file_both_split():
    assert kb.split_frontmatter("---\n---\nbody") == ("---\n---\n", "body")
    assert kb.split_frontmatter("---\na: 1\n---") == ("---\na: 1\n---", "")


# --- write_kb_body -------------------------------------------------------


def test_a_save_replaces_the_body_and_keeps_the_frontmatter_bytes(workspace):
    path = write(workspace, "soup.md", PAGE)
    result = kb.write_kb_body(
        "soup.md", "# Soup\n\nSimmer.\n", sha_of(workspace, "soup.md")
    )
    assert result.status == kb.EDIT_SAVED
    assert result.before == "# Soup\n\nBoil water.\n"
    assert path.read_text(encoding="utf-8") == (
        "---\ntitle: Soup\nholder: [brian, laura]\n---\n# Soup\n\nSimmer.\n"
    )


def test_a_page_that_moved_underneath_the_editor_is_a_conflict(workspace):
    path = write(workspace, "soup.md", PAGE)
    stale = sha_of(workspace, "soup.md")
    path.write_text(PAGE + "The agent added this.\n", encoding="utf-8")

    result = kb.write_kb_body("soup.md", "mine\n", stale)

    assert result.status == kb.EDIT_CONFLICT
    assert "The agent added this." in path.read_text(encoding="utf-8")


def test_saving_the_same_text_writes_nothing(workspace):
    path = write(workspace, "soup.md", PAGE)
    before = path.stat().st_mtime_ns
    result = kb.write_kb_body(
        "soup.md", "# Soup\n\nBoil water.\n", sha_of(workspace, "soup.md")
    )
    assert result.status == kb.EDIT_UNCHANGED
    assert path.stat().st_mtime_ns == before


@pytest.mark.parametrize("path", ["../outside.md", "/etc/passwd", "", "nope.md"])
def test_an_unsafe_or_missing_path_is_not_found(workspace, path):
    assert kb.write_kb_body(path, "x", "").status == kb.EDIT_NOT_FOUND
    assert kb.read_kb_source(path) is None


def test_a_view_spec_is_refused(workspace):
    path = "recipes/VIEW.md"
    write(workspace, path, "x\n")
    result = kb.write_kb_body(path, "y\n", sha_of(workspace, path))
    assert result.status == kb.EDIT_REFUSED
    assert result.reason
    assert (workspace / path).read_text(encoding="utf-8") == "x\n"


def test_a_page_named_evolution_md_is_an_ordinary_page_now(workspace):
    """The app wrote `evolution.md` until the Skills view and refused a hand
    edit to it. Nothing writes it any more, so a household's own page of that
    name is edited like any other."""
    path = "evolution.md"
    write(workspace, path, "x\n")
    assert kb.edit_refusal(path) is None
    result = kb.write_kb_body(path, "y\n", sha_of(workspace, path))
    assert result.status == kb.EDIT_SAVED
    assert (workspace / path).read_text(encoding="utf-8") == "y\n"


def test_a_body_cannot_smuggle_in_a_frontmatter_block(workspace):
    """Body-only means body-only: no fields set by typing `---` at the top."""
    path = write(workspace, "plain.md", "hello\n")
    result = kb.write_kb_body(
        "plain.md", "---\ntitle: Mine\n---\nhello\n", sha_of(workspace, "plain.md")
    )
    assert result.status == kb.EDIT_REFUSED
    assert path.read_text(encoding="utf-8") == "hello\n"


def test_a_leading_rule_is_fine_when_the_page_already_has_frontmatter(workspace):
    path = write(workspace, "soup.md", PAGE)
    result = kb.write_kb_body(
        "soup.md", "---\nx\n---\nrest\n", sha_of(workspace, "soup.md")
    )
    assert result.status == kb.EDIT_SAVED
    assert path.read_text(encoding="utf-8").startswith("---\ntitle: Soup\n")


def test_an_oversized_body_is_refused(workspace):
    write(workspace, "soup.md", PAGE)
    result = kb.write_kb_body("soup.md", "x" * 1001, sha_of(workspace, "soup.md"))
    assert result.status == kb.EDIT_REFUSED


# --- body_diff -----------------------------------------------------------


def test_the_diff_counts_lines_and_drops_the_file_header():
    diff = kb.body_diff("a\nb\nc\n", "a\nB\nc\nd\n", "x.md")
    assert (diff["added"], diff["removed"], diff["truncated"]) == (2, 1, False)
    assert diff["diff"].startswith("@@")
    assert "-b" in diff["diff"].splitlines()
    assert "+B" in diff["diff"].splitlines()


def test_a_removed_line_that_looks_like_a_header_is_still_counted():
    """`--- x` is a deleted line here, not a file header: the two real header
    lines are dropped by position, never by what a line starts with."""
    diff = kb.body_diff("-- x\nkeep\n", "keep\n", "x.md")
    assert diff["removed"] == 1


def test_a_huge_diff_is_cut_on_a_line_boundary(monkeypatch):
    monkeypatch.setattr(kb, "MAX_DIFF_CHARS", 50)
    diff = kb.body_diff("", "\n".join(f"line {i}" for i in range(100)), "x.md")
    assert diff["truncated"] is True
    assert len(diff["diff"]) <= 50
    assert diff["added"] == 100


# --- undo ----------------------------------------------------------------


def _saved(workspace):
    write(workspace, "soup.md", PAGE)
    result = kb.write_kb_body("soup.md", "new\n", sha_of(workspace, "soup.md"))
    assert kb.save_edit_undo(EDIT_ID, "soup.md", result.before, result.after)
    return result


def test_undo_puts_the_old_body_back_and_keeps_the_frontmatter(workspace):
    _saved(workspace)
    result, path = kb.undo_kb_edit(EDIT_ID)
    assert (result.status, path) == (kb.EDIT_SAVED, "soup.md")
    assert (workspace / "soup.md").read_text(encoding="utf-8") == PAGE


def test_undo_refuses_once_the_page_has_changed_again(workspace):
    _saved(workspace)
    kb.write_kb_body("soup.md", "newer\n", sha_of(workspace, "soup.md"))
    result, _ = kb.undo_kb_edit(EDIT_ID)
    assert result.status == kb.EDIT_CONFLICT
    assert (workspace / "soup.md").read_text(encoding="utf-8").endswith("newer\n")


@pytest.mark.parametrize("edit_id", ["../../kb.git/config", "nope", "f" * 32])
def test_an_edit_id_from_a_url_cannot_name_another_file(workspace, edit_id):
    assert kb.load_edit_undo(edit_id) is None
    assert kb.undo_kb_edit(edit_id)[0].status == kb.EDIT_NOT_FOUND


def test_edits_since_lists_what_a_revert_would_take(workspace, monkeypatch):
    """Only edits after the turn started, and never one already undone."""
    clock = iter([100.0, 200.0, 300.0, 400.0])
    monkeypatch.setattr(kb.time, "time", lambda: next(clock))
    write(workspace, "a.md", "a\n")
    kb.save_edit_undo("a" * 32, "old.md", "x", "y", "laura@e.com")  # at 100
    kb.save_edit_undo("b" * 32, "a.md", "a\n", "b\n", "brian@e.com")  # at 200
    kb.save_edit_undo("c" * 32, "c.md", "x", "y", "brian@e.com")  # at 300
    (workspace / "a.md").write_text("b\n", encoding="utf-8")

    assert [e["path"] for e in kb.edits_since(150.0)] == ["a.md", "c.md"]
    assert kb.edits_since(150.0)[0]["actor"] == "brian@e.com"

    result, _ = kb.undo_kb_edit("b" * 32)  # marked undone at 400
    assert result.status == kb.EDIT_SAVED
    assert [e["path"] for e in kb.edits_since(150.0)] == ["c.md"]


def test_undo_records_live_on_the_volume_and_are_pruned(workspace, monkeypatch):
    monkeypatch.setattr(kb, "MAX_EDIT_UNDOS", 2)
    for i in range(4):
        kb.save_edit_undo(f"{i:032x}", "soup.md", "a", "b")
    kept = list((kb._edits_dir()).glob("*.json"))
    assert len(kept) == 2
    assert not kb._edits_dir().is_relative_to(kb.workspace_root())


# --- what the agent is told ----------------------------------------------


def _event(kind, **payload):
    return kind, json.dumps(payload)


def test_only_edits_after_the_last_message_are_pending():
    events = [
        _event("kb_edit", edit_id="old", path="a.md"),
        _event("user_message", text="hi"),
        _event("text_delta"),
        _event("kb_edit", edit_id="new", path="b.md"),
    ]
    assert [e["edit_id"] for e in conversations.pending_edits(events)] == ["new"]


def test_an_undone_edit_is_not_reported():
    events = [
        _event("kb_edit", edit_id="one", path="a.md"),
        _event("kb_edit", edit_id="two", path="b.md"),
        _event("kb_edit_undone", edit_id="one"),
    ]
    assert [e["edit_id"] for e in conversations.pending_edits(events)] == ["two"]


def test_an_undo_of_an_edit_already_told_about_is_reported():
    """The agent heard about the edit with the last message, so taking it
    back is news of its own - dropping it would leave the agent relying on
    text the page no longer holds."""
    events = [
        _event("kb_edit", edit_id="one", path="a.md"),
        _event("user_message", text="see my fix"),
        _event("kb_edit_undone", edit_id="one", path="a.md", actor="brian@e.com"),
    ]
    (pending,) = conversations.pending_edits(events)
    assert pending["undone"] is True
    assert pending["path"] == "a.md"
    note = agent.edit_note([pending])
    assert "undid" in note
    assert "a.md" in note
    assert "```diff" not in note


def test_edits_and_undos_keep_their_order():
    events = [
        _event("kb_edit", edit_id="one", path="a.md"),
        _event("user_message", text="hi"),
        _event("kb_edit", edit_id="two", path="b.md"),
        _event("kb_edit_undone", edit_id="one", path="a.md"),
    ]
    pending = conversations.pending_edits(events)
    assert [(e["path"], bool(e.get("undone"))) for e in pending] == [
        ("b.md", False),
        ("a.md", True),
    ]


def test_the_note_leads_for_the_model_and_trails_in_the_record():
    """A revert bead quotes 600 characters and a title 2000 from the front
    of `turn.prompt`; a long diff there would leave no trace of the request."""
    note = "x" * 5000
    model, recorded = agent.with_edit_note("What should I cook tonight?", note)
    assert model.startswith(note)
    assert recorded.startswith("What should I cook tonight?")
    assert agent.with_edit_note("hi", "") == ("hi", "hi")
    assert agent.with_edit_note("", note) == (note, note)


def test_the_note_names_the_page_and_carries_the_diff():
    note = agent.edit_note(
        [{"path": "soup.md", "actor": "brian@e.com", "diff": "@@\n-a\n+b"}]
    )
    assert "soup.md" in note
    assert "+b" in note
    assert "cut short" not in note


def test_a_long_diff_is_clipped_in_the_note_and_says_so(monkeypatch):
    monkeypatch.setattr(agent, "EDIT_NOTE_DIFF_CHARS", 20)
    note = agent.edit_note([{"path": "soup.md", "diff": "+line\n" * 50}])
    assert "cut short" in note
    assert note.count("+line") < 50


def test_no_edits_means_no_note():
    assert agent.edit_note([]) == ""


# --- the routes ----------------------------------------------------------


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body

    async def body(self):
        return json.dumps(self._body).encode()


def _request(body) -> Request:
    return cast("Request", _Req(body))


@pytest.fixture
def app_state(workspace, monkeypatch):
    """A fresh registry and conversation cache, no store, no real reindex."""
    fresh = turns.Registry()
    convs = conversations.ConversationRegistry()
    monkeypatch.setattr(main, "registry", fresh)
    monkeypatch.setattr(main, "conversations", convs)
    # agent._input_stream builds an injected message's edit note itself.
    monkeypatch.setattr(agent, "conversations", convs)
    monkeypatch.setattr(main, "store", None)
    monkeypatch.setattr(main, "spawn", lambda coro, **_kw: coro.close())
    return types.SimpleNamespace(registry=fresh, conversations=convs, root=workspace)


CONV = "c" * 32
BRIAN = auth.Identity(email="brian@e.com", subject="s")


def _save(body_text, sha, conversation_id=CONV):
    body = {
        "path": "soup.md",
        "body": body_text,
        "base_sha": sha,
        "conversation_id": conversation_id,
    }
    return asyncio.run(main.kb_file_save(_request(body), BRIAN))


def test_a_save_succeeds_while_a_turn_is_running(app_state):
    """The point of skipping `Registry.begin`: you work while the agent works."""
    write(app_state.root, "soup.md", PAGE)
    app_state.registry.begin(user_email="someone@e.com", conversation_id=CONV)

    response = _save("# Soup\n\nSimmer.\n", sha_of(app_state.root, "soup.md"))

    assert response["edit_id"]
    assert "Simmer." in (app_state.root / "soup.md").read_text(encoding="utf-8")


def test_a_save_puts_the_diff_in_the_conversation(app_state):
    write(app_state.root, "soup.md", PAGE)
    response = _save("# Soup\n\nSimmer.\n", sha_of(app_state.root, "soup.md"))

    conv = app_state.conversations.get(CONV)
    assert conv is not None
    (event,) = conv.events
    payload = json.loads(event.data)
    assert event.kind == "kb_edit"
    assert event.turn_id is None
    assert payload["edit_id"] == response["edit_id"]
    assert payload["actor"] == "brian@e.com"
    assert payload["undoable"] is True
    assert (payload["added"], payload["removed"]) == (1, 1)
    # One line, or the SSE frame would split it.
    assert "\n" not in event.data


def test_a_conflicting_save_is_a_409_and_logs_nothing(app_state):
    write(app_state.root, "soup.md", PAGE)
    with pytest.raises(HTTPException) as caught:
        _save("mine\n", "not-the-sha")
    assert caught.value.status_code == 409
    assert app_state.conversations.get(CONV) is None


def test_an_unchanged_save_logs_nothing(app_state):
    write(app_state.root, "soup.md", PAGE)
    response = _save("# Soup\n\nBoil water.\n", sha_of(app_state.root, "soup.md"))
    assert response["edit_id"] is None
    assert app_state.conversations.get(CONV) is None


def test_a_save_with_no_conversation_still_saves(app_state):
    write(app_state.root, "soup.md", PAGE)
    response = _save("new\n", sha_of(app_state.root, "soup.md"), conversation_id="")
    assert response["edit_id"]


def test_undo_through_the_route_marks_the_edit_undone(app_state):
    write(app_state.root, "soup.md", PAGE)
    edit_id = _save("new\n", sha_of(app_state.root, "soup.md"))["edit_id"]

    asyncio.run(main.kb_edit_undo(edit_id, _request({"conversation_id": CONV}), BRIAN))

    assert (app_state.root / "soup.md").read_text(encoding="utf-8") == PAGE
    conv = app_state.conversations.get(CONV)
    assert [e.kind for e in conv.events] == ["kb_edit", "kb_edit_undone"]
    assert asyncio.run(app_state.conversations.unseen_edits(CONV)) == []


def test_undo_after_a_later_change_is_a_409(app_state):
    write(app_state.root, "soup.md", PAGE)
    edit_id = _save("new\n", sha_of(app_state.root, "soup.md"))["edit_id"]
    _save("newer\n", sha_of(app_state.root, "soup.md"))
    with pytest.raises(HTTPException) as caught:
        asyncio.run(main.kb_edit_undo(edit_id, _request({}), BRIAN))
    assert caught.value.status_code == 409


def test_the_next_message_tells_the_agent_and_the_log_keeps_what_was_typed(
    app_state, monkeypatch
):
    write(app_state.root, "soup.md", PAGE)
    _save("# Soup\n\nSimmer.\n", sha_of(app_state.root, "soup.md"))
    seen = {}

    async def nothing():
        return None

    def fake_run_turn(turn, **kwargs):
        # Recorded at the call, not inside the coroutine: the spawn stub
        # closes it unrun.
        seen.update(kwargs)
        return nothing()

    monkeypatch.setattr(main.agent, "run_turn", fake_run_turn)
    asyncio.run(main.post_message(CONV, _request({"message": "thanks"}), BRIAN))

    # Passed separately, so run_turn can record the request first.
    assert seen["prompt"] == "thanks"
    assert "edited soup.md by hand" in seen["edit_note"]
    assert "+Simmer." in seen["edit_note"]
    conv = app_state.conversations.get(CONV)
    typed = [json.loads(e.data) for e in conv.events if e.kind == "user_message"]
    assert typed[0]["text"] == "thanks"
    # Told once: the message just sent is now the last one.
    assert asyncio.run(app_state.conversations.unseen_edits(CONV)) == []


def test_an_edit_made_mid_turn_rides_on_the_injected_message(app_state):
    write(app_state.root, "soup.md", PAGE)
    running = app_state.registry.begin(
        user_email="brian@e.com", conversation_id=CONV, actor_email="brian@e.com"
    )
    _save("# Soup\n\nSimmer.\n", sha_of(app_state.root, "soup.md"))

    asyncio.run(main.post_message(CONV, _request({"message": "see that?"}), BRIAN))

    # The note is built where the message is handed to the model, from the
    # seq the inbox item carries - that may need the store, and post_message
    # must not await between its checks and the injection.
    text = asyncio.run(_second_message_text(running))
    assert "edited soup.md by hand" in text
    assert text.endswith("see that?")


async def _second_message_text(turn) -> str:
    """The text `agent._input_stream` hands the model for the injected message."""
    turn.inbox.put_nowait(None)
    stream = agent._input_stream(turn, "first")
    await anext(stream)
    message = await anext(stream)
    await stream.aclose()
    return message["message"]["content"][-1]["text"]


def test_a_result_during_the_edit_lookup_does_not_close_the_input(monkeypatch):
    """The note for an injected message is looked up after the message leaves
    the inbox. A result landing during that lookup must not close the input:
    the message is already counted as sent, so the run has not answered it."""

    class SlowConversations:
        async def unseen_edits(self, conversation_id, *, before_seq=None):
            await asyncio.sleep(0.05)  # the store round trip
            return []

    monkeypatch.setattr(agent, "conversations", SlowConversations())

    async def run():
        turn = turns.Turn(id="t" * 32, user_email="a@e.com", conversation_id=CONV)
        turn.inbox = asyncio.Queue()
        stream = agent._input_stream(turn, "first")
        await anext(stream)
        turn.inbox.put_nowait(("follow-up", None, "a@e.com", None, 7))
        pending = asyncio.ensure_future(anext(stream))
        await asyncio.sleep(0.01)  # the stream is inside the lookup
        turn.results_seen += 1  # the first run's result lands
        agent._after_result(turn)
        closed_during_lookup = turn.inbox_closed
        await pending
        await stream.aclose()
        return closed_during_lookup

    assert asyncio.run(run()) is False


def test_a_message_that_waited_in_the_queue_hears_about_edits_made_meanwhile(
    app_state, monkeypatch
):
    """Queued since #59: the note is computed when the message becomes a turn,
    bounded by its own user_message, not when it was sent."""
    write(app_state.root, "soup.md", PAGE)
    seen = {}

    async def nothing():
        return None

    def fake_run_turn(turn, **kwargs):
        seen.update(kwargs)
        return nothing()

    monkeypatch.setattr(main.agent, "run_turn", fake_run_turn)
    elsewhere = app_state.registry.begin(
        user_email="laura@e.com", conversation_id="b" * 32, actor_email="laura@e.com"
    )
    queued = asyncio.run(main.post_message(CONV, _request({"message": "later"}), BRIAN))
    assert json.loads(bytes(queued.body))["queued"] is True

    _save("# Soup\n\nSimmer.\n", sha_of(app_state.root, "soup.md"))
    elsewhere.finish(turns.TurnState.DONE)
    asyncio.run(main._dispatch_outbox())

    assert seen["prompt"] == "later"
    assert "edited soup.md by hand" in seen["edit_note"]


def test_an_edit_after_a_message_is_not_claimed_by_it(app_state):
    """The bound is the message's own seq: an edit that lands after it is
    the next message's news, even though this one is read later."""
    write(app_state.root, "soup.md", PAGE)
    conv = asyncio.run(app_state.conversations.get_or_load(CONV))
    first = conv.append("user_message", json.dumps({"text": "hi"}))
    _save("# Soup\n\nSimmer.\n", sha_of(app_state.root, "soup.md"))

    before = asyncio.run(
        app_state.conversations.unseen_edits(CONV, before_seq=first.seq)
    )
    assert before == []
    assert [
        e["path"] for e in asyncio.run(app_state.conversations.unseen_edits(CONV))
    ] == ["soup.md"]


def test_the_revert_preview_names_edits_logged_in_any_conversation(app_state):
    """The Revert button's warning cannot come from the chat it is clicked in:
    an edit is logged beside whichever conversation its editor had open, and
    the workspace-wide reset takes it regardless."""
    write(app_state.root, "soup.md", PAGE)
    turn = app_state.registry.begin(user_email="someone@e.com", conversation_id=CONV)
    _save("new\n", sha_of(app_state.root, "soup.md"), conversation_id="d" * 32)

    preview = asyncio.run(main.revert_preview(turn.id, BRIAN))

    assert preview["edits"] == [{"path": "soup.md", "actor": "brian@e.com"}]


def test_the_revert_preview_for_an_unknown_turn_is_a_404(app_state):
    with pytest.raises(HTTPException) as caught:
        asyncio.run(main.revert_preview("f" * 32, BRIAN))
    assert caught.value.status_code == 404
