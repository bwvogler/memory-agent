"""The question card: several short questions, answered at a person's pace.

The same two halves as a plan (tests/test_plans.py), minus the guard. The
tool (`questions.propose`) puts a card in the conversation and waits for
nobody. The answers (`main.answer_questions`) are a message: they start an
ordinary turn carrying which wiki page each question came from, and do not
depend on the turn that showed the card still existing.
"""

from __future__ import annotations

import asyncio
import json
import types
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import pytest
from claude_agent_sdk import ResultMessage
from fastapi import HTTPException

from app import agent, auth, main, questions, signals
from app.conversations import conversations
from app.turns import Registry, Turn, TurnState

if TYPE_CHECKING:
    from fastapi import Request


class _Req:
    def __init__(self, body: Any) -> None:
        self.body = body

    async def json(self) -> Any:
        return self.body


BRIAN = auth.Identity(email="brian@e.com", subject="s")
LAURA = auth.Identity(email="laura@e.com", subject="l")

TWO = [
    {
        "question": "Who is Maya?",
        "context": "Came up on Thursday, about pickup.",
        "options": ["A school friend", "A neighbour"],
        "page": "wiki/questions/who-is-maya.md",
    },
    {"question": "Which swim club?", "page": "wiki/questions/swim-club.md"},
]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(conversations, "_conversations", {})
    monkeypatch.setattr(conversations, "_store", None)
    main.outbox.clear()
    yield
    main.outbox.clear()


@pytest.fixture
def reg(monkeypatch):
    fresh = Registry()
    monkeypatch.setattr(main, "registry", fresh)
    monkeypatch.setattr(agent, "registry", fresh)
    monkeypatch.setattr(main, "store", None)
    return fresh


@pytest.fixture
def launched(monkeypatch):
    started: list[dict[str, Any]] = []

    async def fake_run_turn(turn, **kwargs):
        started.append({"turn": turn, **kwargs})

    monkeypatch.setattr(main.agent, "run_turn", fake_run_turn)
    return started


def _data(conversation_id: str, kind: str) -> list[dict]:
    conv = conversations.get(conversation_id)
    assert conv is not None
    return [json.loads(e.data) for e in conv.events if e.kind == kind]


async def _conversation_turn(reg: Registry, conversation_id: str = "c1") -> Turn:
    await conversations.get_or_load(conversation_id)
    return reg.begin(
        user_email=BRIAN.email,
        conversation_id=conversation_id,
        actor_email=BRIAN.email,
    )


async def _shown(reg: Registry) -> str:
    """A finished turn that showed a card; returns the card's id."""
    turn = await _conversation_turn(reg)
    questions.propose(turn, {"title": "This week", "questions": TWO})
    turn.finish(TurnState.DONE)
    return _data("c1", "questions")[-1]["card_id"]


def _answer(card_id: str, answers: list[dict], identity=BRIAN):
    return main.answer_questions(
        "c1", card_id, cast("Request", _Req({"answers": answers})), identity
    )


MAYA = {"id": "q1", "status": "answer", "text": "Liam's friend from school."}


# --- showing ------------------------------------------------------------------


def test_showing_a_card_waits_for_nobody_and_freezes_nothing(reg):
    async def go():
        turn = await _conversation_turn(reg)
        said = questions.propose(turn, {"title": " This   week ", "questions": TWO})
        return turn, said

    turn, said = asyncio.run(go())
    (card,) = _data("c1", "questions")
    assert questions.CARD_ID.match(card["card_id"])
    assert card["title"] == "This week"
    assert card["turn_id"] == turn.id
    assert [q["id"] for q in card["questions"]] == ["q1", "q2"]
    assert card["questions"][0]["options"] == ["A school friend", "A neighbour"]
    assert card["questions"][1]["page"] == "wiki/questions/swim-club.md"
    assert turn.pending == {}, "nothing waits on a person: the answers are a message"
    assert not turn.plan_mode, "a card of questions is not a plan"
    assert "2 questions" in said


def test_a_turn_nobody_watches_is_told_so(reg):
    turn = reg.begin(user_email=BRIAN.email, interactive=False)
    said = questions.propose(turn, {"questions": TWO})
    assert "no human" in said
    assert turn.events == []


def test_too_many_questions_are_refused_not_trimmed(reg):
    async def go():
        turn = await _conversation_turn(reg)
        many = [{"question": f"Question {n}?"} for n in range(11)]
        return questions.propose(turn, {"questions": many})

    said = asyncio.run(go())
    assert "limit is 10" in said
    assert _data("c1", "questions") == []


@pytest.mark.parametrize("raw", [None, [], [{"question": "  "}], "who?", [7]])
def test_a_card_with_nothing_to_ask_shows_nothing(reg, raw):
    async def go():
        turn = await _conversation_turn(reg)
        return questions.propose(turn, {"questions": raw})

    assert "no questions" in asyncio.run(go())
    assert _data("c1", "questions") == []


# --- answering ----------------------------------------------------------------


def test_answers_start_an_ordinary_turn_that_says_where_each_belongs(reg, launched):
    async def go():
        card_id = await _shown(reg)
        result = await _answer(card_id, [MAYA, {"id": "q2", "status": "skip"}])
        await asyncio.sleep(0)
        return card_id, result

    card_id, result = asyncio.run(go())
    (only,) = launched
    assert not only["turn"].plan_mode
    assert only["turn"].decides, "the pages are in the note, not the message"
    assert only["prompt"] == (
        "My answers:\n\n**Who is Maya?**\nLiam's friend from school.\n\n"
        "**Which swim club?**\n(skip for now)"
    )
    note = only["edit_note"]
    assert "wiki/questions/who-is-maya.md" in note
    assert "[skipped" in note
    assert "wiki/questions/swim-club.md" in note
    assert result["turn_id"] == only["turn"].id
    assert _data("c1", "questions_resolved") == [
        {"card_id": card_id, "actor": BRIAN.email, "answered": 1, "passed": 1}
    ]
    message = _data("c1", "user_message")[-1]
    assert message["card_ref"] == card_id
    assert "plan_ref" not in message, (
        "plan_ref is what the review digest follows back to a plan"
    )
    assert _data("c1", "plan_resolved") == []


def test_a_question_left_blank_stays_open(reg, launched):
    async def go():
        card_id = await _shown(reg)
        await _answer(card_id, [MAYA, {"id": "q2", "status": "answer", "text": " "}])
        await asyncio.sleep(0)

    asyncio.run(go())
    (only,) = launched
    assert "Which swim club?" not in only["prompt"]
    assert "Left blank" in only["edit_note"]
    assert "- Which swim club? page: wiki/questions/swim-club.md" in only["edit_note"]


def test_declining_a_question_is_passed_on_as_never(reg, launched):
    async def go():
        card_id = await _shown(reg)
        await _answer(card_id, [{"id": "q1", "status": "never"}])
        await asyncio.sleep(0)

    asyncio.run(go())
    (only,) = launched
    assert "(please do not ask about this)" in only["prompt"]
    assert "status to never" in only["edit_note"]


def test_a_card_is_answered_once(reg, launched):
    async def go():
        card_id = await _shown(reg)
        await _answer(card_id, [MAYA])
        with pytest.raises(HTTPException) as refused:
            await _answer(card_id, [MAYA], identity=LAURA)
        return refused.value.status_code

    assert asyncio.run(go()) == 409
    assert len(launched) == 1, "two sends must not start two turns"


def test_a_card_can_be_answered_after_a_restart(reg, launched, monkeypatch):
    """The turn, the registry and every in-memory cache are gone; the log is not."""

    class _Store:
        def __init__(self, rows: list[dict]) -> None:
            self.rows = rows

        async def max_conversation_seq(self, _conversation_id: str) -> int:
            return max(r["seq"] for r in self.rows)

        async def read_events_of_kinds(
            self, _conversation_id: str, kinds: list[str], *, mentioning: str
        ) -> list[dict]:
            return [
                r for r in self.rows if r["kind"] in kinds and mentioning in r["data"]
            ]

        async def append_conversation_events(self, *_args, **_kwargs) -> None:
            return None

    async def go():
        card_id = await _shown(reg)
        conv = conversations.get("c1")
        assert conv is not None
        rows = [{"seq": e.seq, "kind": e.kind, "data": e.data} for e in conv.events]
        monkeypatch.setattr(conversations, "_conversations", {})
        monkeypatch.setattr(conversations, "_store", _Store(rows))
        await _answer(card_id, [MAYA])
        await asyncio.sleep(0)

    asyncio.run(go())
    (only,) = launched
    assert "wiki/questions/who-is-maya.md" in only["edit_note"]


def test_answers_sent_while_the_instance_is_busy_wait_and_are_not_yet_recorded(
    reg, launched
):
    async def go():
        card_id = await _shown(reg)
        other = reg.begin(
            user_email=LAURA.email, conversation_id="other", actor_email="l"
        )
        result = await _answer(card_id, [MAYA])
        before = _data("c1", "questions_resolved")
        other.finish(TurnState.DONE)
        await main._dispatch_outbox()
        await asyncio.sleep(0)
        return result, before

    result, before = asyncio.run(go())
    assert result["queued"] is True
    assert before == [], "queued is not yet answered"
    assert len(launched) == 1
    (resolved,) = _data("c1", "questions_resolved")
    assert resolved["answered"] == 1


def test_cancelling_queued_answers_hands_the_card_back(reg, launched):
    async def go():
        card_id = await _shown(reg)
        reg.begin(user_email=LAURA.email, conversation_id="other", actor_email="l")
        first = await _answer(card_id, [MAYA])
        await main.cancel_queued("c1", first["queue_id"], BRIAN)
        return await _answer(card_id, [MAYA], LAURA)

    again = asyncio.run(go())
    assert again["queued"] is True
    assert _data("c1", "questions_resolved") == []
    (queued,) = list(main.outbox)
    assert queued.actor_email == LAURA.email


@pytest.mark.parametrize(
    ("card_id", "answers", "status"),
    [
        ("not-an-id", [MAYA], 404),
        ("0" * 32, [MAYA], 404),
        (None, [], 400),
        (None, [{"id": "q1", "status": "answer", "text": ""}], 400),
        (None, [{"id": "q9", "status": "answer", "text": "x"}], 400),
        (None, [{"id": "q1", "status": "maybe", "text": "x"}], 400),
        (None, [{"id": "q1", "status": "answer", "text": "x" * 2001}], 400),
        (None, "q1", 400),
    ],
)
def test_bad_answers_are_refused_and_leave_the_card_open(
    reg, launched, card_id, answers, status
):
    async def go():
        real = await _shown(reg)
        with pytest.raises(HTTPException) as refused:
            await _answer(card_id or real, answers)
        await _answer(real, [MAYA])
        await asyncio.sleep(0)
        return refused.value.status_code

    assert asyncio.run(go()) == status
    assert len(launched) == 1, "the card was still open for a good answer"


def test_find_reads_the_card_and_whether_it_was_answered():
    card = json.dumps({"card_id": "a", "questions": []})
    done = json.dumps({"card_id": "a", "answered": 1})
    other = json.dumps({"card_id": "b", "questions": []})
    events = [("questions", other), ("questions", card), ("text_delta", "not json")]
    assert questions.find(events, "a") == ({"card_id": "a", "questions": []}, None)
    found, resolution = questions.find([*events, ("questions_resolved", done)], "a")
    assert found is not None
    assert resolution == {"card_id": "a", "answered": 1}
    assert questions.find(events, "missing") == (None, None)


def test_the_tool_is_offered_without_a_permission_prompt(tmp_path, monkeypatch):
    fake = types.SimpleNamespace(
        work_dir=str(tmp_path / "work"),
        kb_mount=str(tmp_path / "kb"),
        agent_model="claude-sonnet-4-6",
        max_turns=30,
        tool_search="true",
        consultant_model="claude-opus-5-5",
        agent_effort="medium",
    )
    monkeypatch.setattr(agent, "config", fake)
    monkeypatch.setattr(agent.kb, "scratch_dir_for", lambda slug: tmp_path / slug)
    (tmp_path / "someone").mkdir()
    turn = Turn(id="t", user_email=BRIAN.email)
    opts = agent._options("someone", None, turn=turn)
    assert "mcp__ask__question_card" in opts.allowed_tools
    assert "mcp__ask__close_question" in opts.allowed_tools


# --- closing an answered question ---------------------------------------------


@pytest.fixture
def wiki(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    folder = root / "wiki" / "questions"
    folder.mkdir(parents=True)
    for name in ("GUIDE.md", "VIEW.md", "who-is-maya.md"):
        (folder / name).write_text("x")
    (root / "wiki" / "recipes.md").write_text("x")
    (tmp_path / "outside.md").write_text("x")
    monkeypatch.setattr(questions.kb, "workspace_root", lambda: root)
    return root


def _turn(**kwargs: Any) -> Turn:
    turn = Turn(id="t", user_email=BRIAN.email, **kwargs)
    turn.savepoint = "turn-t"
    return turn


def test_closing_removes_the_one_question_page(wiki):
    said, removed = questions.close(_turn(), {"page": "wiki/questions/who-is-maya.md"})
    assert said == "Removed wiki/questions/who-is-maya.md."
    assert removed == "wiki/questions/who-is-maya.md"
    assert not (wiki / "wiki/questions/who-is-maya.md").exists()
    again, removed = questions.close(_turn(), {"page": "wiki/questions/who-is-maya.md"})
    assert "already gone" in again
    assert removed == ""


def test_closing_takes_the_absolute_path_the_file_tools_use(wiki):
    page = wiki / "wiki/questions/who-is-maya.md"
    assert questions.close(_turn(), {"page": str(page)})[0].startswith("Removed")
    assert not page.exists()


@pytest.mark.parametrize(
    "page",
    [
        "",
        "wiki/questions/GUIDE.md",
        "wiki/questions/VIEW.md",
        "wiki/recipes.md",
        "wiki/questions/../recipes.md",
        "wiki/questions/../../../outside.md",
        "../outside.md",
        "wiki/questions",
        "wiki/questions/who-is-maya.md/..",
    ],
)
def test_closing_removes_nothing_but_a_question_page(wiki, tmp_path, page):
    before = sorted(p.name for p in tmp_path.rglob("*.md"))
    said, removed = questions.close(_turn(), {"page": page})
    assert said.startswith("Not removed")
    assert removed == ""
    assert sorted(p.name for p in tmp_path.rglob("*.md")) == before


def test_an_absolute_path_outside_the_folder_is_refused(wiki, tmp_path):
    said, _ = questions.close(_turn(), {"page": str(tmp_path / "outside.md")})
    assert said.startswith("Not removed")
    assert (tmp_path / "outside.md").exists()


@pytest.mark.parametrize("kind", ["plan_mode", "reflection"])
def test_a_turn_that_may_not_write_cannot_close_a_question(wiki, kind):
    said, _ = questions.close(
        _turn(**{kind: True}), {"page": "wiki/questions/who-is-maya.md"}
    )
    assert said.startswith("Not removed")
    assert (wiki / "wiki/questions/who-is-maya.md").exists()


def _days_ago(days: int) -> str:
    return (datetime.now(UTC).date() - timedelta(days=days)).isoformat()


@pytest.mark.parametrize(
    "frontmatter",
    [
        "status: never",
        'status: "never"',
        f"skipped: {_days_ago(400)}\nstatus: never",
        "status: skipped",
        f"skipped: {_days_ago(6)}\nstatus: skipped",
        "skipped: soon\nstatus: skipped",
        "skipped: 2026-13-45\nstatus: skipped",
    ],
)
def test_a_skipped_or_declined_question_is_a_record_and_is_not_removed(
    wiki, frontmatter
):
    page = wiki / "wiki/questions/who-is-maya.md"
    page.write_text(f"---\nsince: 2026-03-08\n{frontmatter}\n---\n# Who?\n")
    said, removed = questions.close(_turn(), {"page": "wiki/questions/who-is-maya.md"})
    assert said.startswith("Not removed")
    assert removed == ""
    assert page.exists()


def test_a_skipped_question_asked_again_after_a_month_can_be_removed(wiki):
    page = wiki / "wiki/questions/who-is-maya.md"
    page.write_text(f"---\nskipped: {_days_ago(40)}\nstatus: skipped\n---\n# Who?\n")
    assert questions.close(_turn(), {"page": "wiki/questions/who-is-maya.md"})[1]
    assert not page.exists()


def test_a_status_word_in_the_body_does_not_protect_an_open_page(wiki):
    page = wiki / "wiki/questions/who-is-maya.md"
    page.write_text("---\nstatus: open\n---\n# Who?\n\nstatus: never\n")
    assert questions.close(_turn(), {"page": "wiki/questions/who-is-maya.md"})[1]


# --- a card whose answers were never dealt with -------------------------------


def test_declining_a_question_with_no_page_asks_for_one_to_be_written(reg, launched):
    async def go():
        turn = await _conversation_turn(reg)
        questions.propose(turn, {"questions": [{"question": "Who is Dr. Patel?"}]})
        turn.finish(TurnState.DONE)
        card_id = _data("c1", "questions")[-1]["card_id"]
        await _answer(card_id, [{"id": "q1", "status": "never"}])
        await asyncio.sleep(0)

    asyncio.run(go())
    (only,) = launched
    assert "write one in wiki/questions/" in only["edit_note"]


@pytest.mark.parametrize(
    ("state", "reason", "reopened"),
    [
        (TurnState.ERROR, None, True),
        (TurnState.DONE, "stopped", True),
        (TurnState.DONE, "max_turns", True),
        (TurnState.DONE, "timeout", True),
        (TurnState.DONE, "completed", False),
        (TurnState.DONE, None, False),
        (TurnState.DONE, "aborted_tools", True),
        (TurnState.DONE, "something the CLI adds next year", True),
    ],
)
def test_a_card_is_handed_back_unless_its_turn_finished(
    reg, launched, state, reason, reopened
):
    async def go():
        card_id = await _shown(reg)
        await _answer(card_id, [MAYA])
        await asyncio.sleep(0)
        turn = launched[0]["turn"]
        assert turn.card_ref == card_id
        turn.terminal_reason = reason
        turn.finish(state)
        questions.reopen(turn)
        questions.reopen(turn)  # every exit calls it; twice must be once
        again = None
        if reopened:
            again = await _answer(card_id, [MAYA], LAURA)
        else:
            with pytest.raises(HTTPException):
                await _answer(card_id, [MAYA], LAURA)
        return card_id, again

    card_id, again = asyncio.run(go())
    events = _data("c1", "questions_reopened")
    assert [e["card_id"] for e in events] == ([card_id] if reopened else [])
    assert (again is not None) is reopened


def test_find_reads_a_reopened_card_as_unanswered():
    card = json.dumps({"card_id": "a", "questions": []})
    done = json.dumps({"card_id": "a", "answered": 1})
    back = json.dumps({"card_id": "a"})
    events = [("questions", card), ("questions_resolved", done)]
    assert questions.find([*events, ("questions_reopened", back)], "a")[1] is None
    again = [*events, ("questions_reopened", back), ("questions_resolved", done)]
    assert questions.find(again, "a")[1] == {"card_id": "a", "answered": 1}


def test_a_turn_that_ended_on_an_error_result_hands_its_card_back(reg, launched):
    async def go():
        card_id = await _shown(reg)
        await _answer(card_id, [MAYA])
        await asyncio.sleep(0)
        turn = launched[0]["turn"]
        turn.terminal_reason = "completed"
        turn.run_failed = True
        turn.finish(TurnState.DONE)
        questions.reopen(turn)
        return card_id

    card_id = asyncio.run(go())
    assert [e["card_id"] for e in _data("c1", "questions_reopened")] == [card_id]


def test_reverting_the_turn_that_filed_a_cards_answers_hands_it_back(reg, launched):
    async def go():
        card_id = await _shown(reg)
        await _answer(card_id, [MAYA])
        await asyncio.sleep(0)
        turn = launched[0]["turn"]
        turn.finish(TurnState.DONE)
        questions.reopen(turn)  # finished, so still answered
        assert (await questions.state("c1", card_id))[1] is not None
        other = await questions.reopen_after_revert("c1", "some-other-turn")
        first = await questions.reopen_after_revert("c1", turn.id)
        second = await questions.reopen_after_revert("c1", turn.id)
        resolution = (await questions.state("c1", card_id))[1]
        await _answer(card_id, [MAYA], LAURA)  # and it takes answers again
        return card_id, other, first, second, resolution

    card_id, other, first, second, resolution = asyncio.run(go())
    assert other == ""
    assert first == card_id
    assert second == ""  # already open: one event, not two
    assert resolution is None
    (event,) = _data("c1", "questions_reopened")
    assert event["reverted"] is True


def test_a_revert_leaves_a_card_a_later_turn_answered_again(reg, launched):
    async def go():
        card_id = await _shown(reg)
        await _answer(card_id, [MAYA])
        await asyncio.sleep(0)
        first = launched[0]["turn"]
        first.finish(TurnState.ERROR)
        questions.reopen(first)
        await _answer(card_id, [MAYA], LAURA)
        await asyncio.sleep(0)
        launched[1]["turn"].finish(TurnState.DONE)
        return await questions.reopen_after_revert("c1", first.id)

    assert asyncio.run(go()) == ""
    assert len(_data("c1", "questions_reopened")) == 1


def test_a_turn_with_no_savepoint_removes_nothing(wiki):
    turn = _turn()
    turn.savepoint = None
    said, removed = questions.close(turn, {"page": "wiki/questions/who-is-maya.md"})
    assert said.startswith("Not removed")
    assert removed == ""
    assert (wiki / "wiki/questions/who-is-maya.md").exists()


def test_a_skipped_question_answered_early_is_removed_once_set_back_to_open(wiki):
    page = wiki / "wiki/questions/who-is-maya.md"
    page.write_text(f"---\nskipped: {_days_ago(2)}\nstatus: skipped\n---\n# Who?\n")
    said, _ = questions.close(_turn(), {"page": "wiki/questions/who-is-maya.md"})
    assert "status: open" in said
    page.write_text(f"---\nskipped: {_days_ago(2)}\nstatus: open\n---\n# Who?\n")
    assert questions.close(_turn(), {"page": "wiki/questions/who-is-maya.md"})[1]


def test_one_failed_run_marks_the_turn_even_if_a_later_run_is_clean():
    def result(reason: str, *, is_error: bool = False) -> ResultMessage:
        return ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=is_error,
            num_turns=1,
            session_id="s",
            terminal_reason=reason,
        )

    clean = _turn()
    signals.observe_message(clean, result("completed"))
    assert clean.run_failed is False

    for first in (result("max_turns"), result("completed", is_error=True)):
        turn = _turn()
        signals.observe_message(turn, first)
        signals.observe_message(turn, result("completed"))
        assert turn.terminal_reason == "completed"
        assert turn.run_failed is True


def test_queued_answers_are_marked_so_a_cancel_does_not_refill_the_composer(
    reg, launched
):
    async def go():
        card_id = await _shown(reg)
        reg.begin(user_email=LAURA.email, conversation_id="other", actor_email="l")
        await _answer(card_id, [MAYA])

    asyncio.run(go())
    (queued,) = _data("c1", "queued")
    assert queued["decision"] is True
