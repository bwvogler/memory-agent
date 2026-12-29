"""Stage 2: notice when a turn went wrong, and record which skills it used.

This module only observes. It changes nothing about how the agent behaves, and
it is deliberately the whole of Stage 2 - the machinery that would *act* on
these signals is Stage 3, and is gated on bead kb-3sv, which asks whether the
signals that actually arrive justify building it. See
docs/decisions/0006-beads-is-the-work-ledger.md and the Stage 3 beads.

Three things worth understanding before changing anything here:

1. **The Revert button is the good signal.** It is an explicit, human-labelled
   "that was wrong", already bound to an exact turn. Almost no agent system
   has one. Everything else in this file is a cheaper, noisier substitute.

2. **Attribution needs a denominator.** Knowing that kb-curator appears in two
   reverted turns is worthless without knowing how many turns used it at all -
   a skill loaded on every turn appears in every failure by construction. So
   the ledger records *every* turn's skill use and its outcome, not just the
   bad ones. This is the only reason `turn_outcomes` exists rather than the
   signal beads being the whole record.

3. **Signal beads are evidence, not work.** They are created `deferred` so
   they stay out of `bd ready`, where they would otherwise present themselves
   to the agent as a backlog to grind through. They are read in bulk, by a
   human or by kb-3sv.

Nothing in here may break a turn. Every entry point swallows its own
exceptions: a failure to record why something went wrong must not itself
become a second thing going wrong.
"""

from __future__ import annotations

import logging
import time
from pathlib import PurePosixPath
from typing import Any, Protocol

from claude_agent_sdk.types import AssistantMessage, ResultMessage, ToolUseBlock

from . import costing, kb
from .turns import Turn, TurnState

log = logging.getLogger(__name__)

SKILL_FILE = "SKILL.md"
SIGNAL_LABEL = "signal"
# A turn with no skill recorded cannot be fixed by editing a skill - the fix,
# if any, belongs in AGENT_GUIDE.md or the system prompt itself. Tagged at
# capture time so this is queryable data rather than something reflection has
# to re-derive by reading every bead body each time it runs.
NO_SKILL_LABEL = "no-skill-context"

# Signal bead bodies quote the prompt and the reverted diff. Both are unbounded
# in principle and a bead description is read by an agent with a token budget.
MAX_PROMPT_CHARS = 600
MAX_DIFF_CHARS = 1500

# A skill path is <skill-dir>/SKILL.md, so the name is the second-to-last
# part and there have to be at least that many.
_SKILL_PATH_PARTS = 2

# Outcomes recorded per turn. "reverted" is set later, by the revert handler.
OUTCOME_OK = "ok"
OUTCOME_ERROR = "error"
OUTCOME_MAX_TURNS = "max_turns"
OUTCOME_REVERTED = "reverted"
# A person pressed Flag: "that reply was wrong" without rolling anything back,
# usually because there was nothing to roll back - a wrong answer or a broken
# link writes no file. Like a revert it is a human label bound to one turn;
# unlike a revert it starts a reflection, because a person who flags is
# asking for the behaviour to change.
OUTCOME_FLAGGED = "flagged"
FLAG_LABEL = "flagged"
MAX_REPLY_CHARS = 1500
MAX_NOTE_CHARS = 2000
# A person pressing Stop is not a deployment defect - the same reasoning as
# human_denials below, applied to a whole turn rather than one tool call. See
# docs/decisions/0017 and app/agent.py's CancelledError handling.
OUTCOME_STOPPED = "stopped"
# A reflection paused so a waiting message could go first
# (agent.preempt_reflection). Like a stop it files nothing - a pause filing a
# signal would start another reflection - and its work is resumed, not lost.
OUTCOME_PREEMPTED = "preempted"


class TurnOutcomeStore(Protocol):
    """Exactly what this module needs from the durable store, and no more.

    Stated as a Protocol rather than importing PostgresSessionStore: main
    imports agent, which imports this, so a real import would be a cycle - and
    a structural type is what lets a test attach a store that raises on every
    call, proving a broken ledger still cannot break a turn.
    """

    async def record_turn_outcome(
        self,
        turn_id: str,
        user_email: str,
        outcome: str,
        terminal_reason: str | None,
        skills: list[str],
        *,
        kind: str | None = None,
        usage: dict[str, Any] | None = None,
        effort: str | None = None,
    ) -> None: ...

    async def session_baseline(
        self, session_id: str, turn_id: str
    ) -> dict[str, Any] | None: ...

    async def mark_turn_outcome(self, turn_id: str, outcome: str) -> None: ...

    async def skill_signal_summary(self) -> list[dict]: ...

    async def turn_totals(self) -> dict: ...

    async def no_skill_totals(self) -> dict: ...

    async def record_side_call(
        self,
        purpose: str,
        model: str,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> None: ...


_store: TurnOutcomeStore | None = None


def attach_store(store: TurnOutcomeStore | None) -> None:
    """Give this module the durable store, without importing main.

    main imports agent, which imports this; a reverse import would be a cycle.
    The ledger degrades to bead-only if no store is configured.
    """
    global _store  # noqa: PLW0603 - set once at startup; see the docstring
    _store = store


# ---------------------------------------------------------------------------
# Detection - pure functions, no I/O, so they are cheap to test
# ---------------------------------------------------------------------------


def _skill_from_path(value: str) -> str | None:
    """Return the skill name for a path to a SKILL.md, else None."""
    if not value.endswith(SKILL_FILE):
        return None
    parts = PurePosixPath(value).parts
    return parts[-2] if len(parts) >= _SKILL_PATH_PARTS else None


def skills_from_tool_use(name: str, tool_input: dict) -> set[str]:
    """Name every skill a single tool call implies the agent touched.

    Two paths reach a skill, and both count: the SDK's own Skill tool, and an
    ordinary Read of a SKILL.md file (which is how skills under `add_dirs`
    are usually pulled in here). Scanning every string argument rather than
    one known key is deliberate - the argument names in these tool schemas
    are exactly the kind of thing that drifts between SDK releases, and a
    silently empty ledger is the failure this whole stage exists to avoid.
    """
    found: set[str] = set()

    if name == "Skill":
        for key in ("skill", "name", "command"):
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                found.add(value.strip().split("/")[-1])
                break

    for value in tool_input.values():
        if isinstance(value, str) and (skill := _skill_from_path(value)):
            found.add(skill)

    return found


def _denied_tool(denial: object) -> str:
    """Pull a tool name out of a permission denial of unknown shape."""
    if isinstance(denial, dict):
        return str(denial.get("tool_name") or denial.get("tool") or "unknown")
    return str(getattr(denial, "tool_name", None) or "unknown")


def _count(value: object) -> int | None:
    """A token count, or None for anything that is not one."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def usage_of(message: ResultMessage) -> dict[str, Any]:
    """What a turn cost, as the CLI reported it. Missing figures stay None.

    The CLI's own numbers rather than a price table of ours: `total_cost_usd`
    already covers subagents and whichever model actually served the turn,
    and a table here would be wrong the day a price or a default model moved.

    This is ONE result's figures. A turn that had a message injected into it
    produces more than one, and they do not all count the same way - see
    add_usage, which is what a turn's total is built with.
    """
    usage = message.usage if isinstance(message.usage, dict) else {}
    cost = message.total_cost_usd
    session = getattr(message, "session_id", None)
    return {
        "input_tokens": _count(usage.get("input_tokens")),
        "output_tokens": _count(usage.get("output_tokens")),
        "cache_read_tokens": _count(usage.get("cache_read_input_tokens")),
        "cache_write_tokens": _count(usage.get("cache_creation_input_tokens")),
        # How much of that write went to the one-hour cache, which costs 2x
        # an input token where the five-minute one costs 1.25x. Inside
        # `usage`, so per run like the rest of it.
        "cache_write_1h_tokens": _count(
            _cache_creation(usage, "ephemeral_1h_input_tokens")
        ),
        "cost_usd": float(cost) if isinstance(cost, int | float) else None,
        "model_rounds": _count(message.num_turns),
        "models": _models(message.model_usage),
        # Which session those two running totals belong to: see per_turn.
        "session_id": session if isinstance(session, str) and session else None,
    }


def _cache_creation(usage: dict[str, Any], key: str) -> object:
    split = usage.get("cache_creation")
    return split.get(key) if isinstance(split, dict) else None


# model_usage's camelCase keys, and the names this ledger already uses.
_MODEL_FIELDS = {
    "inputTokens": "input_tokens",
    "outputTokens": "output_tokens",
    "cacheReadInputTokens": "cache_read_tokens",
    "cacheCreationInputTokens": "cache_write_tokens",
}


def _models(model_usage: object) -> dict[str, dict[str, Any]] | None:
    """The CLI's per-model split of a turn, or None if it reported none.

    This is what tells the main model's spend from a subagent's, and so what
    would show whether moving one of them to a smaller model did anything.
    Only the counts and the cost are kept; the rest of each entry describes
    the model (context window, provider), not the turn.
    """
    if not isinstance(model_usage, dict) or not model_usage:
        return None
    models: dict[str, dict[str, Any]] = {}
    for name, entry in model_usage.items():
        if not isinstance(entry, dict):
            continue
        cost = entry.get("costUSD")
        models[str(name)] = {
            **{
                ours: _count(entry.get(theirs))
                for theirs, ours in _MODEL_FIELDS.items()
            },
            "cost_usd": float(cost) if isinstance(cost, int | float) else None,
        }
    return models or None


_SUMMED = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "model_rounds",
    "cache_write_1h_tokens",
)


def add_usage(total: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Fold one more result's figures into a turn's running total.

    A turn has one result unless a message was injected into it, and then it
    has one per run. The CLI does not count those the same way, which was
    measured (two messages into one run, CLI 0.2.193) rather than assumed:

    - `usage` and `num_turns` are PER RUN. The second result reported 46
      cache-write tokens where the first had 18,910. These are summed.
    - `total_cost_usd` and `model_usage` are RUNNING TOTALS for the process:
      0.00391 then 0.00414, and a per-model cache-write count of 18,910 then
      18,956. The latest is kept; summing would count the first run twice.

    Keeping the last result of each, as this did at first, was right for the
    cost and an undercount of every token column. A figure neither side
    carries stays None - "not reported" is not zero.
    """
    merged = dict(total)
    for key in _SUMMED:
        counts = [n for n in (total.get(key), result.get(key)) if n is not None]
        merged[key] = sum(counts) if counts else None
    for key in ("cost_usd", "models", "session_id"):
        latest = result.get(key)
        merged[key] = latest if latest is not None else total.get(key)
    return merged


def per_turn(usage: dict[str, Any], baseline: dict[str, Any] | None) -> dict[str, Any]:
    """A finished turn's figures, with the session's running totals turned
    into the turn's own.

    `cost_usd` and `models` arrive as the CLI's totals for the whole session,
    which every later turn of a conversation resumes (see app/costing.py), so
    what this turn cost is those less `baseline`: the totals the session's
    previous turn recorded, or None if it has none. The totals themselves are
    kept beside the result as `session_cost_usd` and `session_models`, since
    the next turn's baseline is read back from them.

    Applied once. A usage that already carries `session_cost_usd` is returned
    as it is, or a second call would subtract the baseline from a difference.
    """
    if "session_cost_usd" in usage:
        return usage
    baseline = baseline or {}
    cost, models = costing.turn_share(
        usage.get("cost_usd"),
        usage.get("models"),
        baseline.get("cost_usd"),
        baseline.get("models"),
    )
    return {
        **usage,
        "cost_usd": cost,
        "models": models,
        "session_cost_usd": usage.get("cost_usd"),
        "session_models": usage.get("models"),
    }


async def _own_usage(turn: Turn) -> dict[str, Any]:
    """`turn.usage` as this turn's own figures. Never raises.

    If the baseline cannot be read the cost is left unknown, not recorded as
    the session's total: a NULL says "not known" and a total would say this
    turn cost what the whole conversation has.
    """
    usage = turn.usage
    if "session_cost_usd" in usage or not _store:
        return usage
    session = usage.get("session_id")
    try:
        baseline = await _store.session_baseline(session, turn.id) if session else None
    except Exception:
        log.exception("could not read the session's earlier cost for %s", turn.id)
        return {
            **usage,
            "cost_usd": None,
            "models": None,
            "session_cost_usd": usage.get("cost_usd"),
            "session_models": usage.get("models"),
        }
    return per_turn(usage, baseline)


async def record_side_call(purpose: str, model: str, usage: object) -> None:
    """Note a model call that is not a turn, e.g. a title. Never raises.

    `usage` is the Messages API's own usage object. Kept apart from
    turn_outcomes on purpose - those rows are the denominator for per-skill
    failure rates - and recorded in tokens, since a direct call reports no
    cost. With no store there is nowhere to write and nothing happens.
    """
    if not _store:
        return
    try:
        await _store.record_side_call(
            purpose,
            model,
            _count(getattr(usage, "input_tokens", None)),
            _count(getattr(usage, "output_tokens", None)),
        )
    except Exception:
        log.exception("could not record a %s call", purpose)


def observe_message(turn: Turn, message: object) -> None:
    """Fold one SDK message into the turn's signal state. Never raises."""
    try:
        if isinstance(message, AssistantMessage):
            # A subagent's own calls are not this turn's work: counted, one
            # consultation that reads seven pages would make a short turn
            # look like a long procedure worth reviewing (worth_reviewing).
            # The skills it read still count - kb-lint reads its skill there.
            delegated = bool(getattr(message, "parent_tool_use_id", None))
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    turn.tool_calls += 0 if delegated else 1
                    turn.skills |= skills_from_tool_use(block.name, block.input or {})

        elif isinstance(message, ResultMessage):
            # Older CLIs report exhaustion only through subtype.
            turn.terminal_reason = message.terminal_reason or (
                OUTCOME_MAX_TURNS if message.subtype == "error_max_turns" else None
            )
            turn.run_failed = (
                turn.run_failed
                or bool(message.is_error)
                or turn.terminal_reason not in (None, "completed")
            )
            turn.permission_denials = [
                _denied_tool(d) for d in (message.permission_denials or [])
            ]
            turn.usage = add_usage(turn.usage, usage_of(message))
    except Exception:  # observation must never break a turn
        log.exception("failed to observe message for turn %s", turn.id)


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


def _outcome(turn: Turn) -> str:
    # Checked first, regardless of `state`: a stopped turn finishes as DONE
    # (it reads as "done", not "failed", in the UI - the person meant to end
    # it), but must not be filed as OUTCOME_OK either, since neither of the
    # blocks below would file anything for it and that silence is correct.
    if turn.terminal_reason in (OUTCOME_STOPPED, OUTCOME_PREEMPTED):
        return turn.terminal_reason
    if turn.state is TurnState.ERROR:
        return OUTCOME_ERROR
    if turn.terminal_reason == OUTCOME_MAX_TURNS:
        return OUTCOME_MAX_TURNS
    return OUTCOME_OK


# A turn this long worked something out. Deliberately high: most turns are a
# read and an answer, and a review costs a whole agent turn. A starting
# point, not a fitted value - `/api/costs` reports what reviews spend and
# the Skills view what they bought.
REVIEW_MIN_TOOL_CALLS = 8
REVIEW_WINDOW_SECONDS = 24 * 3600.0


def worth_reviewing(turn: Turn) -> str | None:
    """Why a turn that went well deserves a second look, or None.

    Reflection used to start only from a signal, and a signal is a failure:
    a turn that found a good way to do something taught the skills nothing.
    This picks the successes most likely to hold a reusable procedure, by
    three signs that need no model to read: the turn was long, it met a
    failed tool call and finished anyway, or a person added a message
    partway through (most often a correction). Pure, and only ever about a
    person's own chat turn - an `/mcp` turn has no conversation to report
    to, and a reflection reviewing a reflection would never stop.

    Never a plan-mode turn (`app/plans.py`). It read a great deal and wrote
    nothing, so it passes the length test easily while holding no procedure
    that has been shown to work - and a review started behind a plan would
    take the instance just as the person goes to approve it.
    """
    if turn.reflection or not turn.conversation_id or turn.human_label:
        return None
    # Nor a scheduled run: it would spend a second turn nobody asked for on
    # the back of every long unattended one.
    if turn.plan_mode or turn.scheduled:
        return None
    if turn.state is not TurnState.DONE or _outcome(turn) != OUTCOME_OK:
        return None
    reasons = []
    if turn.tool_calls >= REVIEW_MIN_TOOL_CALLS:
        reasons.append(f"it took {turn.tool_calls} tool calls")
    if turn.tool_failures:
        tools = ", ".join(sorted(set(turn.tool_failures)))
        reasons.append(f"it recovered from a failed {tools}")
    if turn.injected_by:
        reasons.append("someone added a message partway through")
    return " and ".join(reasons) or None


async def reviews_today() -> int | None:
    """Review turns recorded in the last 24 hours, or None if unknown.

    None, not 0, when the ledger cannot say: the caller treats "cannot count"
    as "do not review", since an uncounted review is an uncapped one.
    """
    # Looked up rather than declared on the Protocol: it is the one method
    # here a store may lack and still be a complete ledger for signals.
    count = getattr(_store, "reviews_since", None)
    if count is None:
        return None
    try:
        return int(await count(REVIEW_WINDOW_SECONDS) or 0)
    except Exception:
        log.exception("could not count recent reviews")
        return None


def _skill_list(turn: Turn) -> str:
    return ", ".join(sorted(turn.skills)) if turn.skills else "none recorded"


def _denial_targets(turn: Turn, tool: str) -> str:
    """Where this tool's denied call(s) were aimed, for a bead body.

    Not present for a denial recorded before this field existed, or for one
    the CLI refused before our callback ever saw it - both read the same:
    there is nothing to name.
    """
    details = turn.denial_details.get(tool) or []
    if not details:
        return "not recorded (refused before the permission callback saw it)"
    return "; ".join(sorted(set(details)))


def _unexpected_denials(turn: Turn) -> set[str]:
    """Tools refused by neither a guard nor a person - see record_turn."""
    return (
        set(turn.permission_denials) - set(turn.guard_denials) - set(turn.human_denials)
    )


def describe(turn: Turn) -> str:
    """What went wrong on a turn, as plain text.

    The same facts `record_turn` writes into signal beads, in one block, for
    a reader that has to judge the turn as a whole (agent._reflection_gate).
    Built from the turn rather than by reading the beads back out of `bd`:
    the turn is in hand, and a subprocess per bead is not free.
    """
    lines = [f"Outcome of the turn: {_outcome(turn)}"]
    if turn.error:
        lines.append(f"Error: {_clip(turn.error, 500)}")
    lines.extend(
        f"A person refused to let the assistant use the tool {tool} "
        f"(aimed at: {_denial_targets(turn, tool)})"
        for tool in sorted(set(turn.human_denials))
    )
    lines.extend(
        f"The assistant was denied the tool {tool} with nobody present to allow it"
        for tool in sorted(_unexpected_denials(turn))
    )
    # The name only. A failed tool's output is whatever the tool was reading -
    # a wiki page, a mail body - and "which tools failed" is all ADR 0022 says
    # leaves the process. The turn's own error, above, is the app's wording.
    lines.extend(
        f"A call to the tool {tool} failed" for tool in sorted(set(turn.tool_failures))
    )
    lines.append(f"Written skills the assistant read first: {_skill_list(turn)}")
    lines.append(
        f"What the assistant was asked:\n{_clip(turn.prompt, MAX_PROMPT_CHARS)}"
    )
    return "\n".join(lines)


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


async def _already_open(user_slug: str, title: str) -> bool:
    """True if an unclosed signal bead already carries this exact title.

    Repeated identical failures - a missing allowlist entry, say - would
    otherwise file one bead per turn forever. Reverts are deliberately NOT
    deduped: each is a distinct human judgement and the count is the data.
    """
    issues = await kb.list_beads(user_slug, label=SIGNAL_LABEL)
    if issues is None:
        # The ledger is unreachable. Filing will fail too, so the answer does not
        # matter much - but claim "already open" so a broken ledger cannot
        # produce a flood once it recovers.
        return True
    return any(i.get("title") == title and i.get("status") != "closed" for i in issues)


async def _file_signal(
    user_slug: str,
    title: str,
    body: str,
    priority: int,
    labels: tuple[str, ...],
    *,
    turn: Turn,
    dedupe: bool = True,
) -> str | None:
    if dedupe and await _already_open(user_slug, title):
        log.info("signal bead already open, not filing again: %s", title)
        return None
    footer = (
        "\n\nThis bead is evidence, not a task. It is deferred so it stays out "
        "of the ready list. Read it in bulk alongside the other `signal` beads "
        "when working kb-3sv."
    )
    return await kb.create_bead(
        user_slug,
        title,
        description=body + footer,
        priority=priority,
        labels=(SIGNAL_LABEL, *labels, *((NO_SKILL_LABEL,) if not turn.skills else ())),
        status="deferred",
    )


async def record_turn(turn: Turn, user_slug: str) -> list[str]:
    """Persist the turn's skill use and file beads for cheap failure signals.

    Called once, after the turn finishes, for every turn - including failed
    ones, which is the point.

    Returns the ids of any beads filed, which is how the caller knows whether
    this turn produced a signal worth reflecting on.
    """
    # _file_signal returns None when it deduped against an already-open
    # bead, so the Nones are expected here and dropped on the way out.
    filed: list[str | None] = []
    try:
        outcome = _outcome(turn)
        # Two independent jobs, and they must fail independently. These used to
        # share this function's `try`, with the ledger write first - so a
        # session store that was down took the signal beads with it, and the
        # only trace was one log line. Losing the denominator is survivable;
        # losing the evidence a turn went wrong is the thing this module
        # exists to prevent. Found by two container tests failing together and
        # looking like two unrelated flakes.
        if _store:
            # Before the write, and kept on the turn: what is settled against
            # the effort decision afterwards reads the same figures.
            turn.usage = await _own_usage(turn)
            try:
                await _store.record_turn_outcome(
                    turn.id,
                    turn.user_email,
                    outcome,
                    turn.terminal_reason,
                    sorted(turn.skills),
                    kind=turn.kind,
                    usage=turn.usage,
                    effort=turn.effort,
                )
            except Exception:  # the beads below still matter
                log.exception(
                    "could not record the turn outcome for %s; filing signals anyway",
                    turn.id,
                )

        if outcome == OUTCOME_ERROR:
            filed.append(
                await _file_signal(
                    user_slug,
                    f"Turn failed: {_error_key(turn)}",
                    f"A turn ended in error rather than completing.\n\n"
                    f"Skills that turn used: {_skill_list(turn)}\n\n"
                    f"Prompt:\n> {_clip(turn.prompt, MAX_PROMPT_CHARS)}\n\n"
                    f"Error:\n```\n{_clip(turn.error or '', 500)}\n```\n\n"
                    "Weak evidence about any skill: most errors are infrastructure "
                    "or model failures, not bad guidance.",
                    priority=3,
                    labels=("error",),
                    turn=turn,
                )
            )

        elif outcome == OUTCOME_MAX_TURNS:
            filed.append(
                await _file_signal(
                    user_slug,
                    "Turn exhausted max_turns without finishing",
                    f"The agent used its entire turn budget and stopped without "
                    f"finishing. That usually means it was going in circles, "
                    f"which can indicate guidance that sends it round a loop.\n\n"
                    f"Skills that turn used: {_skill_list(turn)}\n\n"
                    f"Prompt:\n> {_clip(turn.prompt, MAX_PROMPT_CHARS)}",
                    priority=3,
                    labels=("max-turns",),
                    turn=turn,
                )
            )

        # A human who refused a tool is evidence, not a defect - the same
        # species of signal as a Revert, and it belongs in the ledger the same
        # way. Filed deferred, so it never reaches `bd ready`, and NOT deduped:
        # each refusal is a distinct judgement and the count is the data.
        filed.extend(
            [
                await _file_signal(
                    user_slug,
                    f"The human refused a tool: {tool}",
                    f"The agent asked to use `{tool}` and the person watching "
                    f"said no (or let the request time out).\n\n"
                    f"Target: {_denial_targets(turn, tool)}\n\n"
                    f"Skills that turn used: {_skill_list(turn)}\n\n"
                    f"Prompt:\n> {_clip(turn.prompt, MAX_PROMPT_CHARS)}\n\n"
                    "Worth reading as guidance, not as breakage: a skill that "
                    "keeps steering the agent toward a tool this household does "
                    "not want it using is the thing to change.",
                    priority=3,
                    labels=("permission", "human-denied"),
                    turn=turn,
                    dedupe=False,
                )
                for tool in sorted(set(turn.human_denials))
            ]
        )

        # Denials our own hooks made are the guards working, not a defect.
        # Filing them would put P1 'check allowed_tools' beads into the very
        # ledger reflection reads, every time a guard did its job. Human
        # denials are subtracted for the same reason, one layer up: the SDK
        # reports them through this identical channel, and a person clicking
        # Deny is not a missing allowlist entry.
        unexpected = _unexpected_denials(turn)
        filed.extend(
            [
                await _file_signal(
                    user_slug,
                    f"Agent was denied permission to use: {tool}",
                    f"The agent tried to use `{tool}` and was refused, in a "
                    f"headless context where nobody can grant it. This is almost "
                    f"always a deployment defect rather than anything the model "
                    f"did: check `allowed_tools` in `_options` in app/agent.py.\n\n"
                    f"Target: {_denial_targets(turn, tool)}\n\n"
                    f"This exact failure once made the agent silently unable to "
                    f"file anything at all while looking completely healthy, which is "
                    f"why it is worth a bead rather than a log line.\n\n"
                    f"Skills that turn used: {_skill_list(turn)}",
                    priority=1,
                    labels=("permission",),
                    turn=turn,
                )
                for tool in sorted(unexpected)
            ]
        )

        # A tool call that failed but did not take the whole turn down with
        # it - previously invisible here entirely, since only whole-turn
        # ERROR/max_turns/denials were tracked. Fingerprinted on (tool, first
        # line of error) rather than tool alone, the same trick _error_key
        # uses below: a blanket per-tool dedupe would hide a genuinely new
        # failure mode behind an already-open bead for that tool's earlier,
        # different failure.
        filed.extend(
            [
                await _file_signal(
                    user_slug,
                    f"Tool call failed: {tool}: {_first_line(error, 80)}",
                    f"The agent called `{tool}` and it failed, but the turn "
                    f"finished normally rather than erroring out as a whole - "
                    f"which is why this was previously invisible to the "
                    f"signal ledger.\n\n"
                    f"Error:\n```\n{_clip(error, 500)}\n```\n\n"
                    f"Skills that turn used: {_skill_list(turn)}\n\n"
                    f"Prompt:\n> {_clip(turn.prompt, MAX_PROMPT_CHARS)}\n\n"
                    "Weak evidence about any skill: most tool failures are "
                    "transient infrastructure (an expired token, a flaky "
                    "API) rather than bad guidance.",
                    priority=3,
                    labels=("tool-failure",),
                    turn=turn,
                )
                for tool in sorted(set(turn.tool_failures))
                for error in [(turn.tool_failure_details.get(tool) or [""])[0]]
            ]
        )
    except Exception:  # recording must never break a turn
        log.exception("failed to record signals for turn %s", turn.id)
    return [b for b in filed if b]


_REJECTED_BODY = (
    "Do not make this change again. If the evidence that prompted it still "
    "looks actionable, propose something materially different, or conclude "
    "that no skill change is warranted - which is a correct outcome.\n\n"
    "Without this record the loop oscillates: reflection reads the same "
    "evidence, reaches the same conclusion, is reverted again, forever, "
    "and every cycle looks locally reasonable."
)


async def _file_rejection(
    user_slug: str, summary: str, how: str, where: str, *, read_skills: bool
) -> str | None:
    # Labelled `signal` as well as `evolution-rejected` so it arrives in the
    # same `signal` label that reflection already reads. A rejection
    # nobody looks at is not immune memory, it is just a record.
    labels = (SIGNAL_LABEL, "evolution-rejected")
    footer = (
        "\n\nThis bead is evidence, not a task. It is deferred so it stays out "
        "of the ready list. Read it in bulk alongside the other `signal` beads "
        "when working kb-3sv."
    )
    return await kb.create_bead(
        user_slug,
        f"REJECTED self-edit: {_clip(summary, 60)}",
        description=(
            f"A reflection turn made this change to its own skills and a human "
            f"{how}:\n\n    {summary}\n\n{where}\n\n{_REJECTED_BODY}{footer}"
        ),
        priority=1,
        labels=labels if read_skills else (*labels, NO_SKILL_LABEL),
        status="deferred",
    )


async def note_rejected_proposals(turn: Turn, user_slug: str) -> None:
    """Immune memory: a self-edit the human reverted must not be re-proposed.

    Without this the loop oscillates. Reflection reads the same evidence next
    time, reaches the same conclusion, makes the same edit, and is reverted
    again - forever, and each cycle looks locally reasonable.

    The record goes on the signal beads themselves rather than into a separate
    store, because that is what a reflection turn already reads.
    """
    if not turn.evolved:
        return
    summary = "; ".join(c.summary() for c in turn.evolved)
    await _file_rejection(
        user_slug,
        summary,
        "reverted it",
        f"Reflection turn: {turn.id}\nSavepoint: {turn.savepoint}",
        read_skills=bool(turn.skills),
    )
    log.info(
        "recorded %d rejected self-edit(s) from turn %s", len(turn.evolved), turn.id
    )


async def note_rejected_change(user_slug: str, record: dict) -> str | None:
    """The same immune memory, for one change undone on its own.

    Filed from the change record rather than from a Turn: an Undo can be
    clicked days after the reflection that made the change, by which time
    that turn is long gone from the registry.
    """
    try:
        return await _file_rejection(
            user_slug,
            str(record.get("summary") or record.get("skill") or "a skill change"),
            "undid it",
            f"Reflection turn: {record.get('reflection_id')}\n"
            f"Change: {record.get('id')}\n"
            f"Started by: {record.get('trigger')}",
            # A reflection reads beads, not skills, so this label would only
            # ever say "no skill" about the turn that judged them.
            read_skills=True,
        )
    except Exception:  # a failed recording must not fail the undo
        log.exception("could not record the rejection of %s", record.get("id"))
        return None


async def on_revert(
    turn: Turn, user_slug: str, diff_stat: str, reverted_by: str | None = None
) -> str | None:
    """Record a Revert click. The highest-value signal in the system.

    `diff_stat` must be captured BEFORE the undo runs - afterwards the working
    tree matches the savepoint and there is nothing left to describe.

    `reverted_by` is who clicked the button, which is not necessarily who
    prompted the turn now that a conversation is household-shared - either
    person can revert either turn. See docs/decisions/0017.
    """
    try:
        if _store:
            await _store.mark_turn_outcome(turn.id, OUTCOME_REVERTED)
        turn.human_label = OUTCOME_REVERTED

        by_line = (
            f"Reverted by: {reverted_by}\n"
            if reverted_by and reverted_by != turn.actor_email
            else ""
        )
        body = (
            "The human clicked Revert on this turn - an explicit, precisely "
            "scoped 'that was wrong', bound to an exact turn.\n\n"
            f"Turn: {turn.id}\n"
            f"Savepoint: {turn.savepoint}\n"
            f"{by_line}"
            f"Skills that turn used: {_skill_list(turn)}\n\n"
            f"Prompt:\n> {_clip(turn.prompt, MAX_PROMPT_CHARS)}\n\n"
            "Knowledge-base changes that were rolled back:\n```\n"
            f"{_clip(diff_stat, MAX_DIFF_CHARS) or '(none recorded)'}\n```\n\n"
            "Do not assume a skill is at fault. A revert can equally mean the "
            "human changed their mind, or asked for the wrong thing. Deciding "
            "which is the hard part, and is exactly what kb-3sv is meant to "
            "judge with real examples in hand."
        )
        # One bead per revert, naming every skill involved, rather than one per
        # skill: splitting them up would presume the attribution that the whole
        # exercise is supposed to determine.
        return await _file_signal(
            user_slug,
            f"Revert: {_clip(turn.prompt, 60) or turn.id}",
            body,
            priority=1,
            labels=("revert",),
            turn=turn,
            dedupe=False,
        )
    except Exception:  # a failed recording must not fail the revert
        log.exception("failed to record revert signal for turn %s", turn.id)
        return None


def flag_brief(turn: Turn, note: str, reply: str, flagged_by: str | None = None) -> str:
    """What a Flag says, written once for both of its readers.

    The same text is the bead body and the block the reflection it starts is
    handed directly (evolve.reflection_prompt), so the note the person wrote
    is the first thing that reflection reads rather than one bead among many.
    """
    who = flagged_by or turn.actor_email or "someone"
    note = _clip(note.strip(), MAX_NOTE_CHARS)
    return (
        f"Flagged by {who}: {note or '(no note given)'}\n\n"
        f"Turn: {turn.id}\n"
        f"Skills that turn used: {_skill_list(turn)}\n\n"
        f"Prompt:\n> {_clip(turn.prompt, MAX_PROMPT_CHARS)}\n\n"
        f"Reply:\n> {_clip(reply.strip(), MAX_REPLY_CHARS) or '(no reply text)'}"
    )


async def on_flag(
    turn: Turn,
    user_slug: str,
    note: str,
    reply: str,
    flagged_by: str | None = None,
) -> str | None:
    """Record a Flag click and return the bead id, or None if bd is unreachable.

    Never deduped: each flag is a distinct judgement and the count is the data.
    The outcome is not overwritten for a turn already reverted - a revert is
    the stronger label, and what it rolled back is evidence a flag has not got.
    """
    try:
        # Both inside the check: setting the label regardless erased the
        # record of the revert, and a second flag then overwrote it.
        if turn.human_label != OUTCOME_REVERTED:
            if _store:
                await _store.mark_turn_outcome(turn.id, OUTCOME_FLAGGED)
            turn.human_label = OUTCOME_FLAGGED
        return await _file_signal(
            user_slug,
            f"Flagged: {_clip(note.strip(), 60) or _clip(turn.prompt, 60) or turn.id}",
            flag_brief(turn, note, reply, flagged_by)
            + "\n\nA person said this reply was wrong. Nothing was rolled back. "
            "The note is their own words about what; weigh it above your own "
            "reading of the reply.",
            priority=2,
            labels=(FLAG_LABEL,),
            turn=turn,
            dedupe=False,
        )
    except Exception:  # a failed recording must not fail the request
        log.exception("failed to record flag signal for turn %s", turn.id)
        return None


def _error_key(turn: Turn) -> str:
    """A stable-ish title fragment, so repeats of one error dedupe."""
    return _first_line(turn.error, 80)


def _first_line(text: str | None, limit: int) -> str:
    """The first line of `text`, clipped - a stable-ish dedupe fingerprint."""
    text = (text or "unknown").strip().splitlines()[0]
    return _clip(text, limit)


def _ago(then: float | None, now: float) -> str:
    if not then:
        return "never"
    days = int((now - then) // 86400)
    if days <= 0:
        return "today"
    return f"{days} day(s) ago"


async def skill_last_used() -> dict[str, float] | None:
    """When each skill was last read by a turn, or None if nothing can say.

    None is not "never used". A retirement is refused when the ledger cannot
    show a skill is unused (`evolve._retirement_refusal`), so the two must
    not be confused: an unreachable store would otherwise make every skill
    look abandoned.
    """
    if not _store:
        return None
    try:
        rows = await _store.skill_signal_summary()
    except Exception:
        log.exception("could not read when skills were last used")
        return None
    return {
        str(row.get("skill")): float(row.get("last_used") or 0.0)
        for row in rows
        if row.get("skill")
    }


async def evidence_summary(kb_skills: dict[str, float] | None = None) -> str:
    """Outcome rates, as text a reflection prompt can carry.

    Injected rather than fetched: a reflection turn holds the `tasks` tools
    and nothing else, so it cannot call `GET /api/signals` however clearly it is
    told to. An instruction the agent has no tool to follow does not merely
    fail, it burns turns being retried.

    `kb_skills` is every skill the knowledge base holds, with when its file
    last changed. A skill no turn has read joins no row in the ledger, so
    without the list it is invisible here in exactly the way a turn that read
    no skill once was - and it is the one a reflection should be asking
    whether to fix the description of, or retire.
    """
    if not _store:
        return ""
    try:
        totals = await _store.turn_totals()
        rows = await _store.skill_signal_summary()
        no_skill = await _store.no_skill_totals()
    except Exception:
        log.exception("could not summarise signal evidence")
        return ""

    now = time.time()
    lines = [
        f"Turns recorded: {totals.get('turns', 0)} "
        f"(reverted {totals.get('reverted', 0)}, "
        f"errored {totals.get('errored', 0)}, "
        f"max_turns {totals.get('max_turns', 0)}, "
        f"flagged {totals.get('flagged', 0)})"
    ]
    lines.extend(
        f"  {row.get('skill')}: used on {row.get('turns')} turn(s), "
        f"reverted {row.get('reverted')}, errored {row.get('errored')}, "
        f"flagged {row.get('flagged', 0)}, "
        f"last used {_ago(row.get('last_used'), now)}"
        for row in rows
    )
    # Named separately because it appears in none of the per-skill rows above:
    # a turn that read no skill joins to nothing there, so without this line a
    # failure mode that only ever happens with no skill loaded reads as "no
    # evidence about any skill" rather than as what it is.
    lines.append(
        f"  (no skill read): {no_skill.get('turns', 0)} turn(s), "
        f"reverted {no_skill.get('reverted', 0)}, "
        f"errored {no_skill.get('errored', 0)}, "
        f"max_turns {no_skill.get('max_turns', 0)}, "
        f"flagged {no_skill.get('flagged', 0)}"
    )
    # By an ordinary turn: `last_used` is empty for a skill only a reflection
    # or a review has opened, and that look is not use.
    used = {str(row.get("skill")) for row in rows if row.get("last_used")}
    unread = sorted(name for name in (kb_skills or {}) if name not in used)
    if unread:
        lines.append("Skills in the knowledge base that no recorded turn has read:")
        lines.extend(
            f"  {name}: last changed {_ago((kb_skills or {}).get(name), now)}"
            for name in unread
        )
    return "\n".join(lines)


async def no_skill_failures() -> int:
    """How many recorded failures happened on turns that read no skill at all.

    This is the count that decides whether a reflection turn owes a `guide-gap`
    bead: a failure concentrated here cannot be fixed by editing a skill,
    because no skill was loaded for an edit to intercept. Returns 0 when the
    ledger is unreachable, so a broken store relaxes the guard rather than
    wedging every reflection turn behind a bead it has no evidence to write.
    """
    if not _store:
        return 0
    try:
        row = await _store.no_skill_totals()
    except Exception:
        log.exception("could not count no-skill failures")
        return 0
    return sum(
        int(row.get(key) or 0)
        for key in ("reverted", "errored", "max_turns", "flagged")
    )
