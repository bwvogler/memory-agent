"""Flagging a turn, and telling the conversation what happened after it.

A reply that is wrong but writes nothing filed no signal at all - Revert had
nothing to roll back - and a signal that WAS filed, and the reflection it
started, both happened after `turn_done` had streamed, so the chat never said.
These pin the three halves: the flag files evidence and hands its note to the
reflection, the conversation is told each step, and what the reflection did
survives in a form a later visit can replay.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app import agent, evolve, main, signals
from app.auth import Identity
from app.turns import Event, Registry, Turn, TurnState

# --- the link rule the agent is given ------------------------------------------


def test_the_link_rule_no_longer_contradicts_itself():
    """'The exact path from your tool call' is absolute; 'no leading slash'
    then forced a guess, and `memory/wiki/..` resolved to memory/memory/.."""
    prompt = agent._system_prompt_append()
    root = str(agent.kb.workspace_root())
    assert "exact path you used in your tool call" not in prompt
    assert f"RELATIVE to `{root}`" in prompt
    assert "[soup](wiki/recipes/soup.md)" in prompt


# --- the flag's evidence -------------------------------------------------------


def _turn(**kwargs) -> Turn:
    turn = Turn(id="t1", user_email="brian@e.com")
    turn.actor_email = "brian@e.com"
    turn.prompt = "Is there a file for summer school breaks?"
    turn.state = TurnState.DONE
    for key, value in kwargs.items():
        setattr(turn, key, value)
    return turn


class _Store:
    def __init__(self):
        self.marked: list[tuple[str, str]] = []

    async def mark_turn_outcome(self, turn_id, outcome) -> None:
        self.marked.append((turn_id, outcome))

    async def record_turn_outcome(self, *args, **kwargs) -> None:
        pass

    async def skill_signal_summary(self) -> list[dict]:
        return []

    async def turn_totals(self) -> dict:
        return {}

    async def no_skill_totals(self) -> dict:
        return {}

    async def session_baseline(self, *args, **kwargs) -> dict | None:
        return None

    async def record_side_call(self, *args, **kwargs) -> None:
        pass


@pytest.fixture
def beads(monkeypatch):
    filed: list[dict] = []

    async def fake_create_bead(user_slug, title, **kwargs):
        filed.append({"title": title, **kwargs})
        return f"kb-{len(filed)}"

    async def must_not_dedupe(*_a, **_k):
        msg = "a flag is never deduped"
        raise AssertionError(msg)

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", must_not_dedupe)
    store = _Store()
    signals.attach_store(store)
    yield filed, store
    signals.attach_store(None)


def test_a_flag_files_deferred_evidence_carrying_the_note_and_the_reply(beads):
    filed, store = beads
    turn = _turn()
    bead = asyncio.run(
        signals.on_flag(
            turn, "brian", "should have been a link", "It's at wiki/x.md", "Brian"
        )
    )
    assert bead == "kb-1"
    (only,) = filed
    assert only["status"] == "deferred"
    assert signals.FLAG_LABEL in only["labels"]
    assert signals.SIGNAL_LABEL in only["labels"]
    assert "Flagged by Brian: should have been a link" in only["description"]
    assert "It's at wiki/x.md" in only["description"]
    assert turn.prompt in only["description"]
    assert store.marked == [("t1", signals.OUTCOME_FLAGGED)]


def test_two_flags_are_two_beads(beads):
    filed, _ = beads
    turn = _turn()
    asyncio.run(signals.on_flag(turn, "brian", "one", "", "Brian"))
    asyncio.run(signals.on_flag(turn, "brian", "two", "", "Brian"))
    assert len(filed) == 2


def test_a_flag_does_not_overwrite_a_revert(beads):
    """A revert is the stronger label: it carries what was rolled back."""
    _, store = beads
    turn = _turn(human_label=signals.OUTCOME_REVERTED)
    asyncio.run(signals.on_flag(turn, "brian", "also wrong", "", "Brian"))
    assert store.marked == []


# --- the note reaches the reflection -------------------------------------------


def test_the_reflection_prompt_leads_with_what_started_it():
    detail = "Flagged by Brian: the link {did not} work"
    prompt = evolve.reflection_prompt("Turns recorded: 3", detail)
    assert "--- This reflection was started by ---" in prompt
    # Appended, never .format()ted - a note with braces must survive intact.
    assert detail in prompt
    assert prompt.index("Turns recorded: 3") < prompt.index(detail)


def test_without_a_trigger_the_prompt_is_unchanged():
    assert evolve.reflection_prompt("x") == evolve.reflection_prompt("x", "")
    assert "started by" not in evolve.reflection_prompt("x")


# --- the conversation is told -------------------------------------------------


@pytest.fixture
def announced(monkeypatch):
    said: list[tuple[str, str, dict]] = []

    async def fake_announce(conversation_id, kind, **payload):
        said.append((conversation_id, kind, payload))

    monkeypatch.setattr(agent, "announce", fake_announce)
    return said


def test_a_busy_instance_says_the_reflection_was_skipped(monkeypatch, announced):
    reg = Registry()
    reg.begin(user_email="someone@e.com")  # holds the instance
    monkeypatch.setattr(agent, "registry", reg)
    started = asyncio.run(
        agent.maybe_reflect("brian", trigger="signal kb-1", origin=("c1", "t1"))
    )
    assert started is None
    ((conv, kind, payload),) = announced
    assert (conv, kind, payload["state"], payload["turn_id"]) == (
        "c1",
        "reflection",
        "skipped",
        "t1",
    )


def test_a_started_reflection_is_announced_and_never_joins_the_conversation(
    monkeypatch, announced
):
    """conversation_id would make post_message inject the next message into
    the reflection, as the conversation's running turn."""
    reg = Registry()
    monkeypatch.setattr(agent, "registry", reg)
    ran: list[tuple] = []

    async def fake_run(turn, user_slug, trigger, trigger_detail="", **_kw):
        ran.append((turn, trigger_detail))

    monkeypatch.setattr(agent, "run_reflection", fake_run)

    async def go():
        rid = await agent.maybe_reflect(
            "brian",
            trigger="signal kb-1",
            origin=("c1", "t1"),
            trigger_detail="Flagged by Brian: x",
        )
        await asyncio.sleep(0)
        return rid

    rid = asyncio.run(go())
    reflection = reg.get(rid) if rid else None
    assert reflection is not None
    assert reflection.conversation_id is None
    assert reflection.origin == ("c1", "t1")
    assert ran == [(reflection, "Flagged by Brian: x")]
    ((_, kind, payload),) = announced
    assert (kind, payload["state"], payload["reflection_id"]) == (
        "reflection",
        "started",
        rid,
    )


def test_a_manual_reflection_announces_nothing(monkeypatch, announced):
    reg = Registry()
    reg.begin(user_email="someone@e.com")
    monkeypatch.setattr(agent, "registry", reg)
    asyncio.run(agent.maybe_reflect("brian", trigger="manual"))
    assert announced == []


def test_a_finished_reflection_reports_its_result_to_the_turn(monkeypatch, announced):
    async def no_signals(_turn, _slug):
        return []

    async def boom(*_a, **_k):
        msg = "no git"
        raise FileNotFoundError(msg)

    monkeypatch.setattr(agent.signals, "record_turn", no_signals)
    monkeypatch.setattr(agent.kb, "create_savepoint", boom)
    reg = Registry()
    turn = reg.begin(user_email="reflection@a", interactive=False)
    turn.origin = ("c1", "t1")
    asyncio.run(asyncio.wait_for(agent.run_reflection(turn, "a", "test"), timeout=5))
    ((conv, kind, payload),) = announced
    assert (conv, kind, payload["turn_id"], payload["state"]) == (
        "c1",
        "reflection",
        "t1",
        "failed",
    )
    assert "no git" in payload["error"]
    assert set(payload["trace"]) == {"steps", "text", "truncated"}


# --- the trace that outlives the reflection -------------------------------------


def _events(*pairs) -> list[Event]:
    return [Event(seq=i + 1, kind=k, data=d) for i, (k, d) in enumerate(pairs)]


def _tool(kind, **payload):
    return (kind, json.dumps(payload))


def test_the_trace_pairs_each_call_with_its_result():
    turn = Turn(id="r1", user_email="reflection@a")
    turn.events = _events(
        ("text_delta", "Reading the "),
        ("text_delta", "evidence."),
        _tool("tool_use", id="a", name="Bash", detail=""),
        _tool("tool_use", id="a", name="Bash", detail="bd list --label signal"),
        _tool("tool_result", id="a", name="Bash", ok=True, detail="[...]"),
        _tool("tool_use", id="b", name="Write", detail="skills/ingest/SKILL.md"),
        _tool("tool_result", id="b", name="Write", ok=False, detail="refused"),
        ("text", "Reading the evidence."),  # the fallback repeating the deltas
    )
    trace = agent.reflection_trace(turn)
    assert trace["text"] == "Reading the evidence."
    assert trace["steps"] == [
        {"name": "Bash", "detail": "bd list --label signal", "ok": True},
        {
            "name": "Write",
            "detail": "skills/ingest/SKILL.md",
            "ok": False,
            "error": "refused",
        },
    ]
    assert trace["truncated"] is False


def test_an_overlong_trace_drops_the_oldest_steps_and_says_so():
    turn = Turn(id="r1", user_email="reflection@a")
    turn.events = _events(
        *(
            _tool("tool_use", id=f"t{i}", name="Read", detail=f"{i}-" + "x" * 200)
            for i in range(100)
        )
    )
    trace = agent.reflection_trace(turn)
    assert trace["truncated"] is True
    assert len(json.dumps(trace)) < agent.TRACE_MAX_CHARS + 500
    assert trace["steps"][-1]["detail"].startswith("99-")


# --- the route -----------------------------------------------------------------


class _Request:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


ME = Identity(email="brian@e.com", subject="s")


@pytest.fixture
def route(monkeypatch, beads, announced):
    reg = Registry()
    monkeypatch.setattr(main, "registry", reg)
    reflected: list[tuple] = []

    async def fake_reflect_on_flag(turn, user_slug, bead_id, trigger_detail):
        reflected.append((turn.id, [bead_id], trigger_detail))

    monkeypatch.setattr(main.agent, "reflect_on_flag", fake_reflect_on_flag)
    return reg, reflected


def _flag(turn_id, body):
    async def go():
        result = await main.flag_turn(turn_id, _Request(body), ME)  # ty: ignore[invalid-argument-type]
        await asyncio.sleep(0)  # let the detached reflection start
        return result

    return asyncio.run(go())


def test_flagging_an_unknown_turn_is_404(route):
    with pytest.raises(main.HTTPException) as err:
        _flag("nope", {"note": "x"})
    assert err.value.status_code == 404


def test_flagging_a_running_turn_is_409(route):
    reg, _ = route
    turn = reg.begin(user_email="brian@e.com")
    with pytest.raises(main.HTTPException) as err:
        _flag(turn.id, {})
    assert err.value.status_code == 409


def test_a_flag_files_a_bead_and_hands_its_note_to_a_reflection(route, announced):
    reg, reflected = route
    turn = reg.begin(user_email="brian@e.com")
    turn.prompt = "where is it?"
    turn.finish(TurnState.DONE)
    turn.events = _events(("text_delta", "It's at "), ("text_delta", "wiki/x.md"))

    result = _flag(turn.id, {"note": "that link opened nothing"})

    assert result == {"signal_bead": "kb-1"}
    ((tid, filed, detail),) = reflected
    assert (tid, filed) == (turn.id, ["kb-1"])
    assert "that link opened nothing" in detail
    assert "It's at wiki/x.md" in detail
    # Not a conversation turn, so there is nobody to tell.
    assert announced == []


def test_a_flag_on_a_conversation_turn_is_shown_to_the_household(route, announced):
    reg, _ = route
    turn = reg.begin(user_email="brian@e.com", conversation_id="c1")
    turn.finish(TurnState.DONE)

    _flag(turn.id, {"note": "wrong card"})

    ((conv, kind, payload),) = announced
    assert (conv, kind) == ("c1", "flag")
    assert payload == {
        "turn_id": turn.id,
        "by": main.display_name_for("brian@e.com"),
        "note": "wrong card",
        "bead": "kb-1",
    }


def test_an_overlong_note_is_refused_before_anything_is_filed(route, beads):
    reg, reflected = route
    filed, _ = beads
    turn = reg.begin(user_email="brian@e.com")
    turn.finish(TurnState.DONE)
    with pytest.raises(main.HTTPException) as err:
        _flag(turn.id, {"note": "x" * (signals.MAX_NOTE_CHARS + 1)})
    assert err.value.status_code == 413
    assert filed == []
    assert reflected == []


def test_a_second_flag_on_a_reverted_turn_leaves_the_revert_standing(beads):
    """Setting the label regardless of the check erased the revert, and the
    next flag then overwrote it in the ledger."""
    _, store = beads
    turn = _turn(human_label=signals.OUTCOME_REVERTED)
    asyncio.run(signals.on_flag(turn, "brian", "one", "", "Brian"))
    asyncio.run(signals.on_flag(turn, "laura", "two", "", "Laura"))
    assert store.marked == []
    assert turn.human_label == signals.OUTCOME_REVERTED


# --- after a restart: the turn is rebuilt from what is durable -------------------


def _facts(**overrides):
    facts = {
        "turn_id": "old",
        "conversation_id": "c1",
        "actor_email": "laura@e.com",
        "savepoint": "turn-old",
        "state": "done",
        "started_at": None,
        "title": "Summer",
        "outcome": "ok",
        "skills": ["kb-curator"],
    }
    facts.update(overrides)
    return facts


_OLD_EVENTS = [
    {
        "seq": 4,
        "kind": "user_message",
        "data": json.dumps({"text": "Is there a file?"}),
    },
    {"seq": 5, "kind": "text_delta", "data": "It's at "},
    {"seq": 6, "kind": "text_delta", "data": "wiki/x.md"},
]


@pytest.fixture
def durable(monkeypatch):
    """The store as a restart leaves it: the registry knows nothing."""
    facts: dict[str, dict] = {"old": _facts()}

    async def turn_facts(turn_id):
        return facts.get(turn_id)

    async def turn_events(conversation_id, turn_id):
        return _OLD_EVENTS if (conversation_id, turn_id) == ("c1", "old") else []

    monkeypatch.setattr(main.conversations, "turn_facts", turn_facts)
    monkeypatch.setattr(main.conversations, "turn_events", turn_events)
    return facts


def test_a_turn_from_before_a_restart_can_still_be_flagged(route, durable, beads):
    _, reflected = route
    filed, store = beads

    assert _flag("old", {"note": "wrong file"}) == {"signal_bead": "kb-1"}

    (bead,) = filed
    assert "Is there a file?" in bead["description"]
    assert "It's at wiki/x.md" in bead["description"]
    assert "kb-curator" in bead["description"]  # skills came back too
    assert store.marked == [("old", signals.OUTCOME_FLAGGED)]
    ((tid, _, detail),) = reflected
    assert tid == "old"
    assert "wrong file" in detail


def test_a_restored_revert_label_still_wins(route, durable, beads):
    durable["old"] = _facts(outcome=signals.OUTCOME_REVERTED)
    _, store = beads
    _flag("old", {"note": "also wrong"})
    assert store.marked == []


def test_a_turn_with_no_durable_record_is_still_404(route, durable):
    with pytest.raises(main.HTTPException) as err:
        _flag("never-existed", {})
    assert err.value.status_code == 404


# --- reverting asks before reaching past later turns --------------------------


@pytest.fixture
def git(monkeypatch, durable):
    state = {"later": [], "undone": [], "reverted_signal": [], "unsaved": []}

    async def savepoints_after(name):
        return state["later"]

    async def diff(name):
        return " wiki/x.md | 2 +-"

    async def undo(name):
        state["undone"].append(name)
        return True

    async def on_revert(turn, slug, diff_stat, reverted_by=None):
        state["reverted_signal"].append(turn.id)
        return "kb-r"

    async def nothing(*_a, **_k):
        return None

    async def turns_by_id(ids):
        return [
            {
                "turn_id": i,
                "actor_email": "brian@e.com",
                "started_at": None,
                "title": "Recipes",
                "first_message": json.dumps({"text": f"msg {i}"}),
            }
            for i in ids
        ]

    monkeypatch.setattr(main.kb, "savepoints_after", savepoints_after)
    monkeypatch.setattr(main.kb, "diff_since_savepoint", diff)
    monkeypatch.setattr(main.kb, "undo_to_savepoint", undo)
    monkeypatch.setattr(main.signals, "on_revert", on_revert)
    monkeypatch.setattr(main.signals, "note_rejected_proposals", nothing)
    monkeypatch.setattr(main.search, "reindex", nothing)

    async def turns_without_savepoint(since, exclude):
        state["asked_since"] = since
        return state["unsaved"]

    monkeypatch.setattr(main.conversations, "turns_by_id", turns_by_id)
    monkeypatch.setattr(
        main.conversations, "turns_without_savepoint", turns_without_savepoint
    )
    monkeypatch.setattr(main.kb, "_failed", [])
    return state


def _revert(turn_id, body):
    async def go():
        return await main.revert_turn(turn_id, _Request(body), ME)  # ty: ignore[invalid-argument-type]

    return asyncio.run(go())


def test_the_latest_turn_reverts_without_asking(route, git):
    assert _revert("old", {}) == {"reverted_to": "turn-old", "signal_bead": "kb-r"}
    assert git["undone"] == ["turn-old"]
    assert git["reverted_signal"] == ["old"]  # rebuilt after a restart


def test_reverting_past_later_turns_names_them_and_changes_nothing(route, git):
    git["later"] = ["turn-new", "reflect-r1", "laptop-s1"]
    answer = _revert("old", {})
    assert isinstance(answer, main.JSONResponse)
    assert answer.status_code == 409
    later = json.loads(bytes(answer.body))["later"]
    assert [t["kind"] for t in later] == ["turn", "reflection", "laptop"]
    assert later[0]["text"] == "msg new"
    assert later[0]["conversation"] == "Recipes"
    assert git["undone"] == []


def test_a_confirmed_revert_goes_ahead(route, git):
    git["later"] = ["turn-new", "reflect-r1"]
    _revert("old", {"confirm": ["reflect-r1", "turn-new"]})
    assert git["undone"] == ["turn-old"]


def test_a_confirmed_revert_tells_chat_search_what_went_with_it(
    monkeypatch, route, git
):
    """The clicked turn is `reverted` in the ledger. The later ones are not,
    and a reply of theirs saying "I've added it" is no longer true either."""
    noted: list[list] = []

    async def note_undone(turns):
        noted.append(list(turns))

    known = main.conversations.turn_facts

    async def turn_facts(turn_id):
        if turn_id == "new":
            return {"conversation_id": "c2", "turn_id": "new"}
        return await known(turn_id)

    async def nothing(*_a, **_k):
        return None

    monkeypatch.setattr(main.chat_search, "note_undone", note_undone)
    monkeypatch.setattr(main.conversations, "turn_facts", turn_facts)
    monkeypatch.setattr(main.questions, "reopen_after_revert", nothing)
    git["later"] = ["turn-new", "reflect-r1"]

    _revert("old", {"confirm": ["reflect-r1", "turn-new"]})

    assert noted == [[("c2", "new")]]


def test_a_revert_marks_the_skill_changes_it_rolled_back(route, git, skill_log):
    """The skill log is a table, outside every savepoint. A reset takes the
    edits back and leaves the rows, so the rows are marked: the Skills view
    must not go on offering to undo a change that is no longer there."""

    async def fill():
        for savepoint in ("turn-old", "reflect-r1", "reflect-kept"):
            await main.kb.log_skill_entry(
                "change", skill="lint", savepoint=savepoint, change_id=savepoint
            )
        await main.kb.log_skill_entry("undo", skill="lint", change_id="reflect-r1")

    asyncio.run(fill())
    git["later"] = ["turn-new", "reflect-r1"]

    _revert("old", {"confirm": ["reflect-r1", "turn-new"]})

    marked = {r["savepoint"] for r in skill_log.rows if r["rolled_back_at"]}
    assert marked == {"turn-old", "reflect-r1"}


def test_a_revert_that_only_asked_marks_nothing(route, git, skill_log):
    asyncio.run(main.kb.log_skill_entry("change", skill="lint", savepoint="reflect-r1"))
    git["later"] = ["reflect-r1"]
    answer = _revert("old", {})
    assert isinstance(answer, main.JSONResponse)
    assert answer.status_code == 409
    assert [r["rolled_back_at"] for r in skill_log.rows] == [None]


def test_a_revert_removes_the_old_log_it_brought_back(
    monkeypatch, tmp_path, route, git, skill_log
):
    """A savepoint from before the Skills view holds `evolution.md`, so the
    reset restores it. It is removed again, and since its entries were
    imported at startup they are not inserted a second time."""
    header = "# Evolution log\n\nEvery change the agent has made to its own skills.\n"
    page = tmp_path / "evolution.md"
    monkeypatch.setattr(main.kb, "workspace_root", lambda: tmp_path)
    page.write_text(header + "\n## reflect-aaa\n\nTriggered by: manual\n")
    assert asyncio.run(main.evolve.import_evolution_log()) == "imported"
    assert not page.exists()

    async def undo(name):
        git["undone"].append(name)
        page.write_text(header + "\n## reflect-aaa\n\nTriggered by: manual\n")
        return True

    monkeypatch.setattr(main.kb, "undo_to_savepoint", undo)
    _revert("old", {})

    assert git["undone"] == ["turn-old"]
    assert not page.exists()
    assert [r["summary"] for r in skill_log.rows] == ["reflect-aaa"]


def test_a_turn_that_started_after_the_question_is_asked_about(route, git):
    """Confirming yesterday's list must not sweep in a turn nobody was shown."""
    git["later"] = ["turn-newer", "turn-new"]
    answer = _revert("old", {"confirm": ["turn-new"]})
    assert isinstance(answer, main.JSONResponse)
    assert answer.status_code == 409
    assert git["undone"] == []


def test_a_savepoint_already_reverted_past_is_refused(route, git):
    git["later"] = None
    with pytest.raises(main.HTTPException) as err:
        _revert("old", {})
    assert err.value.status_code == 409
    assert git["undone"] == []


def test_nothing_is_reverted_under_a_running_turn(route, git):
    reg, _ = route
    reg.begin(user_email="laura@e.com")
    with pytest.raises(main.HTTPException) as err:
        _revert("old", {})
    assert err.value.status_code == 409
    assert git["undone"] == []


def test_a_revert_holds_the_instance_until_the_reset_finishes(monkeypatch, route, git):
    """A check before the reset is not enough: the reset is the slow part, and
    a turn admitted during it savepoints a half-reset tree."""
    reg, _ = route
    seen: dict = {}

    async def slow_undo(name):
        seen["running"] = reg.running()
        with pytest.raises(main.TurnInProgressError):
            reg.begin(user_email="laura@e.com")
        git["undone"].append(name)
        return True

    monkeypatch.setattr(main.kb, "undo_to_savepoint", slow_undo)
    _revert("old", {})
    assert git["undone"] == ["turn-old"]
    assert seen["running"] is not None
    assert reg.running() is None  # released once it is done


def test_a_revert_that_asks_or_fails_releases_the_instance(monkeypatch, route, git):
    reg, _ = route
    git["later"] = ["turn-new"]
    _revert("old", {})  # 409 asking for confirmation
    assert reg.running() is None

    async def broken_undo(name):
        return False

    monkeypatch.setattr(main.kb, "undo_to_savepoint", broken_undo)
    git["later"] = []
    with pytest.raises(main.HTTPException) as err:
        _revert("old", {})
    assert err.value.status_code == 500
    assert reg.running() is None


# A turn whose own savepoint failed is in the span a reset takes, and kb.git
# has no record of it: production went four months like that, and reverting a
# turn from before would have undone all of it with an empty `later`.


def _unsaved_row(turn_id, text):
    return {
        "turn_id": turn_id,
        "actor_email": "laura@e.com",
        "started_at": None,
        "title": "Holidays",
        "first_message": json.dumps({"text": text}),
    }


def test_turns_without_a_savepoint_are_named_and_marked(route, git):
    git["unsaved"] = [_unsaved_row("gap1", "add the trip")]
    answer = _revert("old", {})
    assert isinstance(answer, main.JSONResponse)
    assert answer.status_code == 409
    body = json.loads(bytes(answer.body))
    (only,) = body["later"]
    assert only["savepoint"] == "turn-gap1"
    assert only["no_savepoint"] is True
    assert only["text"] == "add the trip"
    assert body["unlisted"] == main.UNLISTED_NOTE  # says what it cannot list
    assert git["undone"] == []


def test_confirm_must_name_the_turns_without_a_savepoint_too(route, git):
    git["later"] = ["turn-new"]
    git["unsaved"] = [_unsaved_row("gap1", "add the trip")]
    answer = _revert("old", {"confirm": ["turn-new"]})
    assert isinstance(answer, main.JSONResponse)
    assert answer.status_code == 409
    assert git["undone"] == []

    _revert("old", {"confirm": ["turn-new", "turn-gap1"]})
    assert git["undone"] == ["turn-old"]


def test_a_reflection_whose_savepoint_failed_in_this_process_is_named(route, git):
    """No durable row, but this process saw it fail, so it can be listed."""
    main.kb._failed.append(("reflect-r9", 4e9))
    main.kb._failed.append(("turn-m1", 4e9))  # no conversation row: /mcp
    answer = _revert("old", {})
    assert isinstance(answer, main.JSONResponse)
    later = json.loads(bytes(answer.body))["later"]
    assert [(t["savepoint"], t["kind"], t["no_savepoint"]) for t in later] == [
        ("turn-m1", "mcp", True),
        ("reflect-r9", "reflection", True),
    ]


def test_a_failure_before_the_turn_started_is_not_its_business(route, git):
    main.kb._failed.append(("turn-before", 1.0))
    assert _revert("old", {}) == {"reverted_to": "turn-old", "signal_bead": "kb-r"}


def test_a_revert_that_cannot_check_for_them_changes_nothing(route, git):
    git["unsaved"] = None
    with pytest.raises(main.HTTPException) as err:
        _revert("old", {})
    assert err.value.status_code == 409
    assert git["undone"] == []


def test_a_turn_with_a_savepoint_is_not_listed_twice(route, git):
    """Its row may lack the savepoint if recording it failed; kb.git has it."""
    git["later"] = ["turn-new"]
    git["unsaved"] = [_unsaved_row("new", "msg new")]
    answer = _revert("old", {})
    assert isinstance(answer, main.JSONResponse)
    later = json.loads(bytes(answer.body))["later"]
    assert [t["savepoint"] for t in later] == ["turn-new"]
    assert "no_savepoint" not in later[0]


def test_savepoints_after_reads_heads_history(monkeypatch):
    log = (
        "savepoint:turn-c\n"
        "savepoint:reflect-b\n"
        "something else\n"
        "savepoint:turn-a\n"
        "savepoint:turn-0"
    )

    async def fake_run(*_args, **_kwargs):
        return 0, log, ""

    monkeypatch.setattr(agent.kb, "_run", fake_run)
    assert asyncio.run(agent.kb.savepoints_after("turn-a")) == ["turn-c", "reflect-b"]
    assert asyncio.run(agent.kb.savepoints_after("turn-c")) == []
    assert asyncio.run(agent.kb.savepoints_after("turn-gone")) is None


# --- a flag's reflection waits for a busy instance, and skips no gate ---------


def test_a_flag_on_a_busy_instance_is_deferred_then_started(monkeypatch, announced):
    """It used to poll and could give up; now it is folded into the pending
    reflection, which the outbox dispatcher starts once the instance frees -
    note, trigger and origin intact."""
    reg = Registry()
    monkeypatch.setattr(agent, "registry", reg)
    busy = reg.begin(user_email="laura@e.com")
    started: list[dict] = []

    async def fake_maybe_reflect(user_slug, trigger, decision=None, **kw):
        started.append({"trigger": trigger, **kw})
        return "r1"

    async def gate_must_not_be_asked(*_a, **_k):
        msg = "a person's flag is not second-guessed by the gate"
        raise AssertionError(msg)

    monkeypatch.setattr(agent, "maybe_reflect", fake_maybe_reflect)
    monkeypatch.setattr(agent, "_reflection_gate", gate_must_not_be_asked)

    asyncio.run(
        agent.reflect_on_flag(
            _turn(conversation_id="c1"), "brian", "kb-1", "Flagged by Brian: x"
        )
    )
    assert started == []
    assert [p["state"] for _, _, p in announced] == ["waiting"]
    assert agent.load_pending_reflection() is not None

    busy.finish(TurnState.DONE)
    assert asyncio.run(agent.start_pending_reflection()) == "r1"
    (only,) = started
    assert only["trigger"] == "flag kb-1"
    assert only["trigger_detail"] == "Flagged by Brian: x"
    assert only["origin"] == ("c1", "t1")
    assert agent.load_pending_reflection() is None


def test_a_flag_on_a_free_instance_reflects_at_once(monkeypatch, announced):
    reg = Registry()
    monkeypatch.setattr(agent, "registry", reg)
    started: list[str] = []

    async def fake_maybe_reflect(user_slug, trigger, decision=None, **_kw):
        started.append(trigger)
        return "r1"

    monkeypatch.setattr(agent, "maybe_reflect", fake_maybe_reflect)
    asyncio.run(
        agent.reflect_on_flag(_turn(conversation_id="c1"), "brian", "kb-1", "x")
    )
    assert started == ["flag kb-1"]
    assert agent.load_pending_reflection() is None
    assert announced == []


def test_the_per_skill_evidence_line_counts_flags():
    class Store:
        async def turn_totals(self):
            return {"turns": 3, "flagged": 1}

        async def skill_signal_summary(self):
            return [
                {
                    "skill": "ingest",
                    "turns": 3,
                    "reverted": 0,
                    "errored": 0,
                    "flagged": 2,
                }
            ]

        async def no_skill_totals(self):
            return {}

    signals.attach_store(Store())  # ty: ignore[invalid-argument-type]
    try:
        text = asyncio.run(signals.evidence_summary())
    finally:
        signals.attach_store(None)
    assert "ingest: used on 3 turn(s), reverted 0, errored 0, flagged 2" in text
