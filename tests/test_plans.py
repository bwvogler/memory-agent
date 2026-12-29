"""Plan mode: a turn that may look but not touch, and a plan a person decides.

Three halves. The tool (`plans.propose`) puts a plan in the conversation and
makes the rest of its turn read-only. The guard (`guards.plan_guard_for`) is
what "read-only" means. And the decision (`main.decide_plan`) is a message:
an approval starts an ordinary turn carrying the plan, comments start another
plan-mode turn, and neither depends on the turn that proposed it still
existing.
"""

from __future__ import annotations

import asyncio
import json
import types
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi import HTTPException

from app import agent, auth, guards, main, plans
from app.conversations import conversations
from app.outbox import Pending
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


async def _proposed(reg: Registry, plan: str = "1. Write `wiki/a.md`") -> str:
    """A finished turn that proposed a plan; returns the plan's id."""
    turn = await _conversation_turn(reg)
    plans.propose(turn, {"plan": plan, "title": "Tidy recipes"})
    turn.finish(TurnState.DONE)
    return _data("c1", "plan")[-1]["plan_id"]


def _decide(plan_id: str, body: dict, identity=BRIAN, conversation_id: str = "c1"):
    return main.decide_plan(
        conversation_id, plan_id, cast("Request", _Req(body)), identity
    )


# --- proposing ----------------------------------------------------------------


def test_proposing_shows_the_plan_and_makes_the_turn_read_only(reg):
    async def go():
        turn = await _conversation_turn(reg)
        assert not turn.plan_mode
        said = plans.propose(turn, {"plan": "- step one", "title": "  A   plan "})
        return turn, said

    turn, said = asyncio.run(go())
    (shown,) = _data("c1", "plan")
    assert shown["plan"] == "- step one"
    assert shown["title"] == "A plan"
    assert shown["turn_id"] == turn.id
    assert plans.PLAN_ID.match(shown["plan_id"])
    assert turn.plan_mode, "a plan volunteered mid-turn must not then be carried out"
    assert "read-only" in said
    assert turn.pending == {}, "nothing waits on a person: the decision is a message"


def test_a_second_plan_replaces_the_first_rather_than_sitting_beside_it(reg):
    async def go():
        turn = await _conversation_turn(reg)
        plans.propose(turn, {"plan": "first"})
        plans.propose(turn, {"plan": "second"})

    asyncio.run(go())
    first, second = _data("c1", "plan")
    (resolved,) = _data("c1", "plan_resolved")
    assert resolved == {"plan_id": first["plan_id"], "decision": "superseded"}
    conv = conversations.get("c1")
    assert conv is not None
    assert conv.open_plans == [second["plan_id"]]


def test_a_turn_nobody_watches_is_told_so_and_is_not_frozen(reg):
    turn = reg.begin(user_email="machine@e.com", interactive=False)
    said = plans.propose(turn, {"plan": "- step"})
    assert "no human" in said
    assert not turn.plan_mode, "an /mcp turn must still be able to do its work"


def test_an_overlong_plan_is_refused_not_clipped(reg):
    async def go():
        turn = await _conversation_turn(reg)
        return turn, plans.propose(turn, {"plan": "x" * (plans.MAX_PLAN_CHARS + 1)})

    turn, said = asyncio.run(go())
    assert "not shown" in said
    assert _data("c1", "plan") == []
    assert not turn.plan_mode


def test_an_empty_plan_shows_nothing(reg):
    async def go():
        turn = await _conversation_turn(reg)
        return plans.propose(turn, {"plan": "   "})

    assert "no plan" in asyncio.run(go())
    assert _data("c1", "plan") == []


# --- the guard ----------------------------------------------------------------


def _call(turn: Turn | None, tool: str) -> dict:
    hook = guards.plan_guard_for(turn)
    payload = {"tool_name": tool, "tool_input": {"file_path": "/work/x/notes.md"}}
    return asyncio.run(hook(payload, None, None))


def _refused(result: dict) -> bool:
    return result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit", "NotebookEdit"])
def test_a_plan_mode_turn_cannot_write_anywhere(tool):
    turn = Turn(id="t", user_email="b@e.com", plan_mode=True)
    result = _call(turn, tool)
    assert _refused(result)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "mcp__ask__propose_plan" in reason, "a refusal names the way forward"
    assert turn.guard_denials == [tool], "our own refusal is not a deployment defect"


@pytest.mark.parametrize("tool", ["Read", "Grep", "Glob", "mcp__wiki__search"])
def test_a_plan_mode_turn_can_still_look(tool):
    turn = Turn(id="t", user_email="b@e.com", plan_mode=True)
    assert _call(turn, tool) == {}


def _shell(turn: Turn | None, command: str) -> dict:
    hook = guards.plan_guard_for(turn)
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    return asyncio.run(hook(payload, None, None))


@pytest.mark.parametrize(
    "command",
    [
        "mv /mnt/kb/memory/wiki/a.md /mnt/kb/memory/wiki/b.md",
        "sed -i s/a/b/ /mnt/kb/memory/wiki/a.md",
        "cp notes.md /mnt/kb/memory/wiki/a.md",
        "ls /mnt/kb/memory",
        "bd list; mv a b",
        "bd list && rm a",
        "bd show kb-1 | tee /mnt/kb/memory/x.md",
        "bd list > /mnt/kb/memory/x.md",
        'bd create "$(cat /mnt/kb/memory/x.md)"',
        "bd create `rm a`",
        "bd list\nrm a",
        'bd create "x"\nrm a',
        'bd create "see `rm a`"',
        "bd list \\\\\nrm a",
        'bd "unterminated',
        # Each of these got through a blocklist: a comment the tokeniser
        # dropped, an apostrophe in a comment, and bash's $'...' quoting.
        "bd show kb-1#note; rm a",
        "bd show kb-1#x >page.md",
        "bd list # it's done\nrm a",
        "bd list # a'b\nrm a #'",
        "bd create $'\\'' ; rm a #'",
        "bd create $'\\''\nrm a #'",
        "bd=1 rm a",
        # Inside double quotes the shell removes a backslash-newline, so
        # `$`, backslash, newline, `(` is a substitution.
        'bd show "$\\\n(touch pwned)"',
        'bd show "${x:=\\$(touch pwned)}" "${x@P}"',
        'bd show "$HOME"',
        'bd create "a\\"; rm a"',
        # bd's own file output.
        "bd export -o /mnt/kb/memory/wiki/page.md",
        "bd export --output=/mnt/kb/memory/wiki/page.md",
        # A continuation the shell removes must not hide a verb or a flag.
        "bd ex\\\nport -\\\no p.md",
        "bd list \\\n-C/mnt/kb/memory",
        # Verbs that write a file or a directory where they are pointed.
        "bd -C /mnt/kb/memory setup cursor",
        "bd setup -qo wiki-page.md",
        "bd --profile list",
        "bd worktree create /mnt/kb/memory/x",
        "bd dolt set data-dir /mnt/kb/memory/d",
        "bd list --db /mnt/kb/memory/x.db",
        "bd list -qC /mnt/kb/memory",
        "bd list -vqC/mnt/kb/memory",
        "bd create 'Scratch' --repo /mnt/kb/memory/wiki",
        "bd create 'Scratch' --repo=/mnt/kb/memory/wiki",
        "bd init",
        "bd",
        "bd list & rm a",
        "bd show $HOME",
        "bd show ~/x",
        "bd show a\\;b",
        "bdx",
        "",
    ],
)
def test_a_plan_mode_turn_runs_no_shell_but_bd(command):
    # The CLI approves some shell commands itself, ahead of any permission
    # card, so "it would have prompted" is not a rule a plan can rest on.
    turn = Turn(id="t", user_email="b@e.com", plan_mode=True)
    result = _shell(turn, command)
    assert _refused(result)
    assert "bd" in result["hookSpecificOutput"]["permissionDecisionReason"]
    assert turn.guard_denials == ["Bash"]


@pytest.mark.parametrize(
    "command",
    [
        "bd ready",
        "  bd prime",
        'bd create "move a -> b; then (c) | d" -p 2',
        'bd create "Title" \\\n  --description="line one\nline two" \\\n  -p 2',
        "bd create 'Move `wiki/a.md` and $(x)' -p 2",
        "bd create --title='costs $5 \\ more' -p 2",
        "bd update kb-1 --status deferred",
        "bd search import",
        "bd create 'Call the plumber' -d '- Call on Monday\n- Check the invoice'",
        "bd close kb-1 -r '- Cancelled'",
        "bd label add kb-1 backup",
        "bd dep add kb-1 kb-2",
        "bd show kb-1 --json",
        'bd close kb-1 --reason "done; see #4"',
    ],
)
def test_a_plan_mode_turn_may_still_file_a_bead(command):
    turn = Turn(id="t", user_email="b@e.com", plan_mode=True)
    assert _shell(turn, command) == {}


def test_plan_mode_allows_the_tool_the_deferral_guard_dictates():
    # The Stop guard asks for `mcp__tasks__add`; refusing it in plan mode would
    # lose the work it exists to save.
    assert "mcp__tasks__add" in guards._FILE_IT
    turn = Turn(id="t", user_email="b@e.com", plan_mode=True)
    for tool in sorted(guards.FILING_TOOLS):
        assert _call(turn, tool) == {}


def test_an_ordinary_turn_keeps_its_shell():
    assert _shell(Turn(id="t", user_email="b@e.com"), "ls /mnt/kb/memory") == {}


def test_an_ordinary_turn_is_untouched_by_the_plan_guard():
    assert _call(Turn(id="t", user_email="b@e.com"), "Write") == {}
    assert _call(None, "Write") == {}


def test_the_plan_guard_is_installed_and_the_tool_is_preapproved(tmp_path, monkeypatch):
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
    turn = Turn(id="t", user_email="b@e.com", plan_mode=True)
    opts = agent._options("someone", None, turn=turn)
    assert "mcp__ask__propose_plan" in opts.allowed_tools
    assert {"EnterPlanMode", "ExitPlanMode"} <= set(opts.disallowed_tools)

    async def refused_by_some_hook() -> bool:
        payload = {"tool_name": "Write", "tool_input": {"file_path": "/work/x.md"}}
        hooks = cast("Any", opts.hooks)
        for matcher in hooks["PreToolUse"]:
            for hook in matcher.hooks:
                if _refused(await hook(payload, None, None)):
                    return True
        return False

    assert asyncio.run(refused_by_some_hook())


# --- sending a message in plan mode -------------------------------------------


def _post(conversation_id: str, body: dict, identity=BRIAN):
    return main.post_message(conversation_id, cast("Request", _Req(body)), identity)


def test_a_plan_mode_message_starts_a_read_only_turn(reg, launched):
    async def go():
        await _post("c1", {"message": "reorganise the recipes", "plan": True})
        await asyncio.sleep(0)

    asyncio.run(go())
    (only,) = launched
    assert only["turn"].plan_mode
    assert only["prompt"] == "reorganise the recipes", "the record is what was asked"
    assert only["edit_note"].startswith("[Plan mode]")
    (message,) = _data("c1", "user_message")
    assert message["plan"] is True


def test_an_ordinary_message_is_not_plan_mode(reg, launched):
    async def go():
        await _post("c1", {"message": "add a recipe"})
        await asyncio.sleep(0)

    asyncio.run(go())
    (only,) = launched
    assert not only["turn"].plan_mode
    assert not only["turn"].decides, "a typed request is what Jev is asked about"
    assert only["edit_note"] == ""
    assert "plan" not in _data("c1", "user_message")[0]


def test_a_plan_mode_message_never_joins_a_turn_that_may_write(reg, launched):
    async def go():
        running = await _conversation_turn(reg)
        answer = await _post("c1", {"message": "plan this instead", "plan": True})
        return running, json.loads(bytes(answer.body))

    running, answer = asyncio.run(go())
    assert answer.get("queued"), "plan mode is a property of a whole turn"
    assert running.inbox is not None
    assert running.inbox.empty()


def test_a_further_plan_mode_message_joins_a_turn_already_planning(reg, launched):
    async def go():
        running = await _conversation_turn(reg)
        running.plan_mode = True
        answer = await _post("c1", {"message": "also the index", "plan": True})
        return json.loads(bytes(answer.body))

    assert asyncio.run(go())["injected"] is True


def test_an_ordinary_message_never_joins_a_turn_that_may_not_write(reg, launched):
    # The other direction: joined, it would be read-only without saying so.
    async def go():
        running = await _conversation_turn(reg)
        running.plan_mode = True
        answer = await _post("c1", {"message": "add oat milk to the list"})
        return running, json.loads(bytes(answer.body))

    running, answer = asyncio.run(go())
    assert answer.get("queued")
    assert running.inbox is not None
    assert running.inbox.empty()


def test_a_queued_plain_message_does_not_follow_a_plan_mode_turn_in(reg, launched):
    async def go():
        reg.begin(user_email=LAURA.email, conversation_id="other", actor_email="l")
        await _post("c1", {"message": "plan the move", "plan": True})
        await _post("c1", {"message": "add oat milk to the list"})
        running = reg.running()
        assert running is not None
        running.finish(TurnState.DONE)
        await main._dispatch_outbox()
        await asyncio.sleep(0)

    asyncio.run(go())
    (started,) = launched
    assert started["turn"].plan_mode is True
    assert [q.prompt for q in main.outbox] == ["add oat milk to the list"]


def test_only_a_plain_message_is_injectable():
    def pending(**extra: Any) -> Pending:
        return Pending(
            conversation_id="c",
            actor_email="b@e.com",
            user_slug="b",
            prompt="hi",
            **extra,
        )

    assert pending().injectable
    assert not pending(plan=True).injectable
    assert not pending(note="the plan").injectable


# --- deciding -----------------------------------------------------------------


def test_approving_starts_an_ordinary_turn_that_carries_the_plan(reg, launched):
    async def go():
        plan_id = await _proposed(reg, plan="1. Write `wiki/a.md`")
        result = await _decide(plan_id, {"decision": "approve"})
        await asyncio.sleep(0)
        return plan_id, result

    plan_id, result = asyncio.run(go())
    (only,) = launched
    assert not only["turn"].plan_mode, "approval is what ends plan mode"
    assert only["turn"].decides, "one line, so the effort question skips it"
    assert only["prompt"] == "Approved the plan “Tidy recipes”."
    assert "1. Write `wiki/a.md`" in only["edit_note"], (
        "the plan rides along, so approval does not depend on a resumed session"
    )
    assert result["decision"] == "approve"
    assert result["turn_id"] == only["turn"].id
    assert _data("c1", "plan_resolved")[-1] == {
        "plan_id": plan_id,
        "decision": "approve",
        "actor": BRIAN.email,
        "comments": 0,
    }
    assert _data("c1", "user_message")[-1]["plan_ref"] == plan_id


def test_comments_start_another_plan_mode_turn_quoting_what_they_are_about(
    reg, launched
):
    body = {
        "decision": "revise",
        "comments": [{"quote": "Write wiki/a.md", "text": "call it b.md"}],
        "note": "keep it short",
    }

    async def go():
        plan_id = await _proposed(reg)
        await _decide(plan_id, body, identity=LAURA)
        await asyncio.sleep(0)

    asyncio.run(go())
    (only,) = launched
    assert only["turn"].plan_mode
    assert "> Write wiki/a.md\n\ncall it b.md" in only["prompt"]
    assert only["prompt"].endswith("keep it short")
    assert "[Plan review]" in only["edit_note"]
    assert "[Plan mode]" in only["edit_note"]
    resolved = _data("c1", "plan_resolved")[-1]
    assert resolved["decision"] == "revise"
    assert resolved["actor"] == LAURA.email, "either person may decide a plan"
    assert resolved["comments"] == 2


def test_discarding_starts_nothing(reg, launched):
    async def go():
        plan_id = await _proposed(reg)
        return await _decide(plan_id, {"decision": "reject"})

    assert asyncio.run(go())["decision"] == "reject"
    assert launched == []
    assert _data("c1", "plan_resolved")[-1]["decision"] == "reject"
    assert len(_data("c1", "user_message")) == 0


def test_a_plan_is_decided_once(reg, launched):
    async def go():
        plan_id = await _proposed(reg)
        await _decide(plan_id, {"decision": "approve"})
        with pytest.raises(HTTPException) as refused:
            await _decide(plan_id, {"decision": "approve"}, identity=LAURA)
        return refused.value.status_code

    assert asyncio.run(go()) == 409
    assert len(launched) == 1, "two approvals must not start the work twice"


def test_a_plan_can_be_approved_after_a_restart(reg, launched, monkeypatch):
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
        plan_id = await _proposed(reg)
        conv = conversations.get("c1")
        assert conv is not None
        rows = [{"seq": e.seq, "kind": e.kind, "data": e.data} for e in conv.events]
        monkeypatch.setattr(conversations, "_conversations", {})
        monkeypatch.setattr(conversations, "_store", _Store(rows))
        await _decide(plan_id, {"decision": "approve"})
        await asyncio.sleep(0)

    asyncio.run(go())
    (only,) = launched
    assert "1. Write `wiki/a.md`" in only["edit_note"]


def test_an_approval_while_the_instance_is_busy_waits_its_turn(reg, launched):
    async def go():
        plan_id = await _proposed(reg)
        reg.begin(user_email=LAURA.email, conversation_id="other", actor_email="l")
        return await _decide(plan_id, {"decision": "approve"})

    result = asyncio.run(go())
    assert result["queued"] is True
    assert launched == []
    assert _data("c1", "plan_resolved") == [], "queued is not yet decided"
    (queued,) = list(main.outbox)
    assert queued.plan_ref
    assert "1. Write" in queued.note


def test_a_queued_approval_is_recorded_when_it_starts(reg, launched):
    async def go():
        plan_id = await _proposed(reg)
        other = reg.begin(
            user_email=LAURA.email, conversation_id="other", actor_email="l"
        )
        await _decide(plan_id, {"decision": "approve"})
        with pytest.raises(HTTPException) as twice:
            await _decide(plan_id, {"decision": "approve"}, LAURA)
        other.finish(TurnState.DONE)
        await main._dispatch_outbox()
        await asyncio.sleep(0)
        return twice.value

    twice = asyncio.run(go())
    assert twice.status_code == 409
    assert "queued" in twice.detail
    assert len(launched) == 1, "one approval, one turn"
    (resolved,) = _data("c1", "plan_resolved")
    assert resolved["decision"] == "approve"
    assert resolved["actor"] == BRIAN.email


def test_cancelling_a_queued_approval_hands_the_plan_back(reg, launched):
    # It used to read "approved", do nothing, and refuse a second approval.
    async def go():
        plan_id = await _proposed(reg)
        reg.begin(user_email=LAURA.email, conversation_id="other", actor_email="l")
        first = await _decide(plan_id, {"decision": "approve"})
        await main.cancel_queued("c1", first["queue_id"], BRIAN)
        resolved_after_cancel = _data("c1", "plan_resolved")
        again = await _decide(plan_id, {"decision": "approve"}, LAURA)
        return resolved_after_cancel, again

    resolved_after_cancel, again = asyncio.run(go())
    assert resolved_after_cancel == []
    assert again["queued"] is True
    (queued,) = list(main.outbox)
    assert queued.actor_email == LAURA.email


def test_a_queued_approval_that_cannot_start_hands_the_plan_back(
    reg, launched, monkeypatch
):
    async def go():
        plan_id = await _proposed(reg)
        other = reg.begin(
            user_email=LAURA.email, conversation_id="other", actor_email="l"
        )
        await _decide(plan_id, {"decision": "approve"})

        async def boom(turn, conv, item):
            turn.finish(TurnState.ERROR, error="no")
            raise HTTPException(500, "no")

        monkeypatch.setattr(main, "_launch", boom)
        other.finish(TurnState.DONE)
        await main._dispatch_outbox()
        conv = conversations.get("c1")
        assert conv is not None
        return plan_id, conv

    plan_id, conv = asyncio.run(go())
    assert _data("c1", "queue_dropped")
    assert plan_id not in conv.decided_plans
    assert _data("c1", "plan_resolved") == []


def test_a_decision_that_could_not_be_sent_leaves_the_plan_open(reg, launched):
    async def go():
        plan_id = await _proposed(reg)
        reg.begin(user_email=LAURA.email, conversation_id="other", actor_email="l")
        for n in range(main.outbox._max):
            main.outbox.add(
                Pending(
                    conversation_id="other",
                    actor_email="l",
                    user_slug="l",
                    prompt=str(n),
                )
            )
        with pytest.raises(HTTPException) as full:
            await _decide(plan_id, {"decision": "approve"})
        return plan_id, full.value.status_code

    plan_id, status = asyncio.run(go())
    assert status == 429
    assert _data("c1", "plan_resolved") == []
    conv = conversations.get("c1")
    assert conv is not None
    assert plan_id not in conv.decided_plans, "it must be approvable once there is room"


@pytest.mark.parametrize(
    ("plan_id", "body", "status"),
    [
        ("0" * 32, {"decision": "approve"}, 404),
        ("not-an-id", {"decision": "approve"}, 404),
        (None, {"decision": "maybe"}, 400),
        (None, {"decision": "revise"}, 400),
        (None, {"decision": "revise", "comments": "nope"}, 400),
        (None, {"decision": "approve", "note": "x" * 5000}, 400),
        (None, ["approve"], 400),
    ],
)
def test_a_bad_decision_is_refused(reg, launched, plan_id, body, status):
    async def go():
        real = await _proposed(reg)
        with pytest.raises(HTTPException) as refused:
            await _decide(plan_id or real, body)
        return refused.value.status_code

    assert asyncio.run(go()) == status
    assert launched == []


# --- the pure parts -----------------------------------------------------------


def test_a_decision_is_bounded_and_blank_comments_are_dropped():
    parsed = plans.parse_decision(
        {
            "decision": "revise",
            "comments": [
                {"quote": "a  b\n c", "text": " tighten "},
                {"quote": "ignored", "text": "   "},
                "not a comment",
                {"quote": "q" * 1000, "text": "long quote"},
            ],
        }
    )
    assert parsed["comments"][0] == {"quote": "a b c", "text": "tighten"}
    assert len(parsed["comments"]) == 2
    assert len(parsed["comments"][1]["quote"]) == plans.MAX_QUOTE_CHARS


def test_find_reads_the_last_word_on_a_plan():
    events = [
        ("plan", json.dumps({"plan_id": "a", "plan": "one"})),
        ("plan", json.dumps({"plan_id": "b", "plan": "two"})),
        ("plan_resolved", json.dumps({"plan_id": "a", "decision": "reject"})),
        ("plan", "not json"),
        ("text_delta", json.dumps({"plan_id": "b"})),
    ]
    plan, resolution = plans.find(events, "a")
    assert plan == {"plan_id": "a", "plan": "one"}
    assert resolution == {"plan_id": "a", "decision": "reject"}
    assert plans.find(events, "b") == ({"plan_id": "b", "plan": "two"}, None)
    assert plans.find(events, "c") == (None, None)


def test_an_approval_with_notes_says_the_notes_win():
    shown, note = plans.decision_message(
        {"plan": "the plan", "title": ""},
        {"decision": "approve", "comments": [], "note": "skip step 2"},
    )
    assert shown == "Approved the plan. Notes for carrying it out:\n\nskip step 2"
    assert "the note wins" in note
    assert "the plan" in note
