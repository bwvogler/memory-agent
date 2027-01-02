"""Hooks that enforce two rules prompts alone have failed to enforce.

`pre_tool_use_guard` refuses shell commands that would corrupt a KB file.
`stop_guard` refuses to end a turn that deferred work without filing it.

Both follow the same three rules, learned from the incident documented below:
scope narrowly enough that legitimate work is never blocked, always explain the
safe alternative in the refusal itself, and never raise - a broken guard must
not take down the turn it was written to protect.

--- The KB write guard ---

The knowledge-base mount has no read-modify-write: opening a file yields a
zero-filled buffer, and on close that buffer becomes the whole file. Anything
you did not write in that session is lost - zeroed before your write, truncated
after it. See skills/kb-curator/references/tigerfs.md and bead kb-wk2.

That already destroyed a user's memory/CLAUDE.md. An agent hit a file-tool
error, misdiagnosed it, fell back to a shell append, and turned 233 bytes of
personal notes into 233 zeroes while the write reported success.

**Why a hook rather than an instruction.** The system prompt already forbids
this. Prompts are advice, and the incident happened precisely because a model
under pressure invented a workaround. These callables are passed to the SDK
in-process, so - unlike the `.claude/settings.json` hooks discussed in
docs/decisions/0006 - `setting_sources=[]` does not stop them firing, and the
agent cannot author them: they live in this file, not in its writable cwd.

**Two design rules learned from the incident.**

1. Scope strictly to the mount. Scratch is an ordinary filesystem where every
   one of these commands is fine and useful. Refusing them there would be a
   false positive on legitimate work.
2. Always explain. A refusal without a reason is what pushed the last agent
   into inventing a shell workaround; a refusal that names the safe pattern
   costs one turn and teaches the model in-context.

This is best-effort pattern matching on shell text, not a parser, so it is a
speed bump rather than a wall. The durable net is a post-write check for NUL
bytes, which catches mechanisms nobody has characterised yet.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from . import kb
from .config import config

if TYPE_CHECKING:
    from collections.abc import Mapping

    from claude_agent_sdk.types import SyncHookJSONOutput

log = logging.getLogger(__name__)

# Each entry: (regex over the command, what the agent should do instead).
# `>` is deliberately absent - a truncating redirect writes the whole file from
# offset 0, which is exactly the safe pattern.
_HAZARDS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r">>"), "`>>` appends, which zeroes everything already in the file"),
    (
        re.compile(r"\btee\s+(-a\b|--append\b)"),
        "`tee -a` appends, which zeroes everything already in the file",
    ),
    (
        re.compile(r"\bsed\s+(-[a-zA-Z]*i|--in-place)"),
        "`sed -i` rewrites in place and cannot be trusted on this mount",
    ),
    (
        re.compile(r"\bdd\b.*\b(seek|conv=notrunc)"),
        "`dd` writing at an offset leaves the untouched bytes as NULs",
    ),
    (re.compile(r"\btruncate\b"), "`truncate` resizes without rewriting the content"),
    (
        re.compile(r"\bpatch\b"),
        "`patch` edits in place and cannot be trusted on this mount",
    ),
    (
        re.compile(r"""open\s*\([^)]*['"]a['"]?"""),
        "opening a file in append mode zeroes everything already in it",
    ),
]

GUIDANCE = (
    "The knowledge base does not read a file before writing it: opening one "
    "gives a zero-filled buffer, and on close that buffer becomes the entire "
    "file. Bytes you do not write are lost - zeroed before your write, "
    "truncated after it.\n\n"
    "Do this instead: read the whole file, build the complete new content, and "
    "write it back in full (the Write tool, or a single `>` redirect - a "
    "truncating write from offset 0 is safe). For work that genuinely needs "
    "several passes, build the file in your scratch directory, where every "
    "normal tool works, then copy it over with `cp` as a final step.\n\n"
    "Do not look for another shell command that achieves the same append. "
    "There isn't one, and trying is how a memory file was previously "
    "overwritten with zeroes."
)


def _mentions_kb(command: str) -> bool:
    """True if the command references the knowledge-base mount at all.

    Scratch is unrestricted on purpose, so a command that never names the
    mount is none of this hook's business.
    """
    return config.kb_mount in command


def kb_hazard(command: str) -> str | None:
    """Return why this command would corrupt a file, ignoring where it points.

    Split out of `unsafe_kb_write` so a caller that has its own notion of
    "is this the mount" can still share the hazard list. `scripts/kb_guard_hook.py`
    is that caller: it enforces the same rule for Claude Code sessions on a
    laptop, where the mount is named by a relative `mnt/kb` as often as by an
    absolute path, and `_mentions_kb`'s substring test against
    `config.kb_mount` misses the relative form entirely.

    Sharing one function is the point. A second copy of this list is a second
    thing to remember to update, and the failure mode of forgetting is silent:
    a hazard the deployed agent is refused and a laptop session is allowed.
    """
    if not command:
        return None
    for pattern, reason in _HAZARDS:
        if pattern.search(command):
            return reason
    return None


def unsafe_kb_write(command: str) -> str | None:
    """Return why this command endangers the KB, or None if it is fine.

    Pure and string-only, so the hazard list can be tested without an agent.
    """
    if not _mentions_kb(command):
        return None
    return kb_hazard(command)


def kb_write_guard_for(turn: Any = None) -> Any:
    """Build the hook, optionally recording refusals on the turn.

    The turn matters because the SDK reports a hook denial through the same
    `permission_denials` channel as a missing `allowed_tools` entry. Signals
    files P1 beads for the latter - "check allowed_tools in _options" - so
    without this a guard doing exactly its job reports itself as a deployment
    defect, into the ledger reflection reads.
    """

    async def guard(
        input_data: Mapping[str, Any],
        _tool_use_id: str | None,
        _context: Any,
    ) -> SyncHookJSONOutput:
        return await _pre_tool_use(input_data, turn)

    return guard


async def _pre_tool_use(
    input_data: Mapping[str, Any], turn: Any = None
) -> SyncHookJSONOutput:
    """Deny shell commands that would corrupt knowledge-base files.

    Returns an empty dict to allow, which is the default for everything this
    does not recognise: the hook is a speed bump for one known-destructive
    class, not an allowlist.
    """
    try:
        if input_data.get("tool_name") != "Bash":
            return {}
        command = (input_data.get("tool_input") or {}).get("command", "")
        reason = unsafe_kb_write(command)
        if not reason:
            return {}

        if turn is not None:
            turn.guard_denials.append("Bash")
        log.warning(
            "blocked a knowledge-base write that would have corrupted a file (%s): %s",
            reason,
            command[:200],
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (f"Refused: {reason}.\n\n{GUIDANCE}"),
            }
        }
    except Exception:  # a broken guard must not break the turn
        log.exception("KB write guard failed; allowing the command through")
        return {}


# --- the workspace guard ---------------------------------------------------
#
# The mount is the whole database, not just the wiki. TigerFS shows every
# table the mounting role can see as a directory at the mount root - a row is
# a directory of column files, `<table>/<pk>.json` inserts one, and
# `<table>/.delete/sql` then `.commit` drops the table. Measured on TigerFS
# 0.7.0; see the amendment in docs/decisions/0024. `add_dirs` is the whole
# mount (the control directories live at its root) and `acceptEdits` approves
# file edits, so without this a `Write` aimed at `/mnt/kb/kb_chunks/...`
# edits the search index, outside every savepoint.
#
# A path check, so it is the stopgap and not the fix: the fix is mounting with
# a database role that cannot see those tables (`KB_MOUNT_DATABASE_URL` in
# entrypoint.sh). It covers the file-editing tools only. Bash is not
# pre-approved for anything at all, so a shell write there already reaches a
# person or is denied.

_FILE_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})

_OUTSIDE_WORKSPACE = (
    "Refused: {path} is inside the knowledge-base mount but outside the wiki "
    "workspace. Everything at the mount root other than `{workspace}/` is the "
    "database behind the wiki - its tables and control directories - and a "
    "write there changes or destroys data that no savepoint covers and Revert "
    "cannot restore.\n\n"
    "Wiki pages belong under `{workspace}/`. The control directories "
    "(.history/, .log/, .savepoint/, .undo/) are for reading. If you believe "
    "something outside the workspace needs changing, tell the person what and "
    "why instead of writing it."
)


# Directories inside the workspace that TigerFS turns into DDL when written.
_WORKSPACE_CONTROL_WRITES = frozenset({".delete"})


def outside_workspace(path: str) -> str | None:
    """Return the normalised path if it is in the mount but not the workspace.

    The workspace's own `.delete/` counts as outside: writing it drops the
    wiki's table.

    Pure and string-only: no filesystem call, because a `stat` on a stalled
    mount blocks, and this runs before every file edit. `..` is collapsed
    lexically. A relative path is resolved as if from a scratch directory,
    which is where the agent's cwd always is.
    """
    if not path:
        return None
    candidate = PurePosixPath(path)
    if not candidate.is_absolute():
        candidate = PurePosixPath(config.work_dir) / "_" / candidate
    # normpath keeps exactly two leading slashes (POSIX lets `//x` differ
    # from `/x`), and Linux resolves `//mnt/kb` to the mount, so collapse them.
    norm = "/" + os.path.normpath(candidate).lstrip("/")
    mount = os.path.normpath(config.kb_mount)
    workspace = _workspace()
    if norm != mount and not norm.startswith(mount + os.sep):
        return None
    if norm == workspace:
        return None
    if norm.startswith(workspace + os.sep):
        # The workspace's own `.delete/` drops the wiki's table, the same two
        # writes as for any other table. Only the mount role closes that for
        # certain; this refuses the spelling the agent would use.
        first = norm[len(workspace) + 1 :].split(os.sep, 1)[0]
        return norm if first in _WORKSPACE_CONTROL_WRITES else None
    return norm


def _workspace() -> str:
    """The wiki workspace as a normalised string, with no filesystem call."""
    return str(PurePosixPath(os.path.normpath(config.kb_mount)) / kb.WORKSPACE_NAME)


def workspace_guard_for(turn: Any = None) -> Any:
    """Build the PreToolUse hook that keeps file edits inside the workspace."""

    async def guard(
        input_data: Mapping[str, Any],
        _tool_use_id: str | None,
        _context: Any,
    ) -> SyncHookJSONOutput:
        try:
            tool = input_data.get("tool_name")
            if tool not in _FILE_WRITE_TOOLS:
                return {}
            tool_input = input_data.get("tool_input") or {}
            target = tool_input.get("file_path") or tool_input.get("notebook_path")
            path = outside_workspace(str(target or ""))
            if not path:
                return {}
            if turn is not None:
                turn.guard_denials.append(str(tool))
            log.warning("blocked a %s outside the KB workspace: %s", tool, path)
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": _OUTSIDE_WORKSPACE.format(
                        path=path,
                        workspace=_workspace(),
                    ),
                }
            }
        except Exception:  # a broken guard must not break the turn
            log.exception("workspace guard failed; allowing the edit through")
            return {}

    return guard


# --- the plan-mode guard ----------------------------------------------------
#
# A plan-mode turn (app/plans.py) may read anything and write nothing. The
# message says so and the model mostly complies, which is the kind of rule
# this file exists for: "mostly" is not what someone who asked to see a plan
# first was promised. So every file-editing tool is refused for the whole
# turn - anywhere, scratch included, because "read-only" with exceptions is a
# thing a person has to remember.
#
# What it does not cover, stated rather than implied: `bd` still runs (a bead
# is not a wiki change, and the Stop guard above may demand one), and a tool
# outside `allowed_tools` still reaches a person as a permission card - a
# plan may need a web page read, and the card is where that is decided.
#
# Every other shell command is refused, read-only or not. "It would reach a
# permission card" is not something to rest on for Bash: the CLI approves
# some commands itself, ahead of `can_use_tool`, and where that line falls
# is the CLI's to move. `mv` or `sed -i` on a wiki page would be an edit
# this guard never saw. Read, Glob and Grep cover what a plan needs to look
# at, so the cost is nothing a plan-mode turn should miss.

_PLAN_MODE = (
    "Refused: this turn is in plan mode, so nothing may be written - {tool} "
    "is off until a person has approved a plan. Put the change in the plan "
    "instead: call mcp__ask__propose_plan with the whole plan as markdown, "
    "then end the turn. If you have already proposed one, stop here; their "
    "decision arrives as the next message."
)


_PLAN_MODE_SHELL = (
    "Refused: this turn is in plan mode, and it runs no shell commands. The "
    "task ledger is the mcp__tasks__* tools, which work in plan mode; `bd` "
    "is refused everywhere now, and the rules below are what plan mode once "
    "let through for it. Put the title and description in "
    "quotes; outside quotes only letters, digits, spaces and - _ = . , : / "
    "@ + are allowed, so no pipe, redirect, chaining, # or $. Inside double "
    "quotes, no $, backtick or backslash: use single quotes for text that "
    "has one. The verb must come straight after bd and be one that reads "
    "or writes the ledger only (create, q, update, close, note, dep, label, "
    "show, list, ready, search, ...), with no -C, --db, --repo or --profile. "
    "Use Read, Glob and Grep to look at files. "
    "Anything that would change something belongs in the plan: call "
    "mcp__ask__propose_plan, then end the turn."
)

# Outside quotes a plan-mode `bd` command may hold only these. An allowlist,
# not a list of operators to refuse: the first version was a blocklist, and a
# review walked `#` (a comment hiding `; rm a` from the tokeniser), `$'...'`
# and an apostrophe inside a comment straight through it. Anything a
# description needs - punctuation, a line break - goes inside quotes.
_BARE = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 \t-_=.,:/@+"
)


# The `bd` verbs a plan-mode turn may run: the ones that read the ledger or
# write only to it. Named, not excluded - `bd` has verbs that write a file
# or a directory where they are pointed (`export -o`, `setup`, `worktree`,
# `backup`, `dolt set data-dir`), and a list of those would be a fourth
# blocklist. Checked against `bd <verb> --help` on the pinned 1.2.2: none of
# these takes an output path.
_BD_PLAN_VERBS = frozenset(
    {
        "blocked", "children", "close", "comment", "comments", "count",
        "create", "defer", "dep", "label", "list", "note", "prime", "q",
        "query", "ready", "reopen", "search", "show", "stale", "status",
        "undefer", "update",
    }
)  # fmt: skip
# Flags that move `bd` somewhere else or make it write a file. `--repo` is
# `create`'s: pointed at a path, it makes a `.beads` directory there.
_BD_PLAN_FLAGS = ("--db", "--directory", "--global", "--profile", "--repo")
# `-C <dir>`, alone or behind other short flags (`-qC`). Letters only before
# the C, so a description that opens with a markdown bullet is not a flag.
_BD_SHORT_C = re.compile(r"-[A-Za-z]*C")


def _plain_command(command: str) -> str | None:
    """The command as the shell will read it, if it is one simple command
    with nothing expanded; else None. Outside quotes only `_BARE` characters
    and a backslash-newline continuation, which the shell removes and so
    this does too - the tokens checked must be the arguments `bd` gets.
    Inside double quotes no `$`, backtick or backslash; single quotes hold
    anything. Unbalanced quotes are refused."""
    quote = ""
    out: list[str] = []
    i = 0
    while i < len(command):
        ch = command[i]
        if quote == "'":
            if ch == "'":
                quote = ""
        elif quote == '"':
            # Nothing the shell acts on inside double quotes, the backslash
            # included: `$`, backslash, newline, `(` is `$(` to the shell
            # once it has removed the continuation.
            if ch in "$`\\":
                return None
            if ch == '"':
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif command.startswith("\\\n", i):
            i += 2
            continue
        elif ch not in _BARE:
            return None
        out.append(ch)
        i += 1
    return None if quote else "".join(out)


def plan_mode_shell_ok(command: str) -> bool:
    """Whether a plan-mode turn may run this: one `bd` command, with a verb
    from `_BD_PLAN_VERBS` straight after `bd`, and nothing else. `bd list;
    mv a b` is not a `bd` command, and neither is anything the checks above
    cannot read with certainty."""
    plain = _plain_command(command)
    if plain is None:
        return False
    try:
        lexer = shlex.shlex(plain, posix=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return False
    if len(tokens) < 2 or tokens[0] != "bd" or tokens[1] not in _BD_PLAN_VERBS:  # noqa: PLR2004
        return False
    return not any(
        token.startswith(_BD_PLAN_FLAGS) or _BD_SHORT_C.match(token)
        for token in tokens[2:]
    )


def plan_guard_for(turn: Any = None) -> Any:
    """Build the PreToolUse hook that keeps a plan-mode turn read-only."""

    async def guard(
        input_data: Mapping[str, Any],
        _tool_use_id: str | None,
        _context: Any,
    ) -> SyncHookJSONOutput:
        try:
            if turn is None or not turn.plan_mode:
                return {}
            tool = input_data.get("tool_name")
            if tool == "Bash":
                command = str((input_data.get("tool_input") or {}).get("command", ""))
                if plan_mode_shell_ok(command):
                    return {}
                reason = _PLAN_MODE_SHELL
            elif tool in _FILE_WRITE_TOOLS:
                reason = _PLAN_MODE.format(tool=tool)
            else:
                return {}
            turn.guard_denials.append(str(tool))
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        except Exception:  # a broken guard must not break the turn
            log.exception("plan guard failed; allowing the call through")
            return {}

    return guard


# --- the ledger moved --------------------------------------------------------
#
# `bd` is still in the image for one release, so the import can read the old
# volume ledgers (docs/decisions/0024), and it still works: `bd create` would
# file into a graph nothing reads any more, and say it succeeded. Nothing
# pre-approves Bash now, so on a watched turn that is a permission card - and a
# person clicking Allow on what looks like routine filing would lose the work
# silently. Seeded skills a reflection has edited still say `bd`, and the
# seeder will not replace them, so the agent will keep reaching for it.
#
# So any `bd` invocation is refused here, before the card, with the tool that
# replaced it. A refusal that names the alternative is what keeps the agent
# from inventing a workaround (ADR 0007). Fails open, like every guard here.

_BD_COMMAND = re.compile(
    # Where a command can start: the start of any line, after a separator or
    # a subshell, or as the script a shell is handed (`bash -c "bd ..."`). A
    # quote alone is not a start: `grep 'bd' x` only mentions it. Then any of
    # the prefixes that run the next word as a command.
    r"(?:^|[;&|(\n]|\$\(|`|\b(?:ba|z|da)?sh\s+(?:-\S+\s+)*-[a-z]*c\s+[\"'])\s*"
    r"(?:(?:\w+=\S*|env|xargs|command|exec|time|nohup|sudo)(?:\s+-\S+)*\s+)*"
    r"(?:\S+/)?bd(?:\s|$|[\"';&|)`])"
)

_LEDGER_MOVED = (
    "Refused: the task ledger is no longer `bd`. It is a table, reached with "
    "the mcp__tasks__* tools, and `bd` now writes to an old ledger nothing "
    "reads - whatever it filed would be lost.\n\n"
    "  bd ready / list / show   ->  mcp__tasks__list (ready: true, label, id)\n"
    "  bd create                ->  mcp__tasks__add (status, labels, blocked_by)\n"
    "  bd update / close        ->  mcp__tasks__update (status, priority, reason)\n"
    "  bd note                  ->  mcp__tasks__note\n"
    "  bd dep add A B           ->  mcp__tasks__update id=A blocked_by=[B]\n\n"
    "If a skill file told you to run `bd`, it predates the change: use the "
    "matching tool, and file a task to have that skill's `bd` lines rewritten."
)


def runs_bd(command: str) -> bool:
    """Whether a shell command invokes `bd` anywhere a command can start."""
    return bool(_BD_COMMAND.search(command))


def ledger_moved_guard_for(turn: Any = None) -> Any:
    """Build the PreToolUse hook that refuses `bd` on the deployed agent.

    Not used by the laptop hook (scripts/kb_guard_hook.py): there `bd` is this
    repository's own `img` ledger, which stays on bd.
    """

    async def guard(
        input_data: Mapping[str, Any],
        _tool_use_id: str | None,
        _context: Any,
    ) -> SyncHookJSONOutput:
        try:
            if input_data.get("tool_name") != "Bash":
                return {}
            command = str((input_data.get("tool_input") or {}).get("command", ""))
            if not runs_bd(command):
                return {}
            if turn is not None:
                turn.guard_denials.append("Bash")
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": _LEDGER_MOVED,
                }
            }
        except Exception:  # a broken guard must not break the turn
            log.exception("ledger guard failed; allowing the call through")
            return {}

    return guard


# --- the deferred-work guard ----------------------------------------------
#
# The failure this exists for, observed verbatim: asked to write a page and
# told that a missing GUIDE.md was "follow-up work for a later session", the
# agent wrote the page, replied "noted as a follow-up for a later session", and
# filed nothing. The work was named, acknowledged, and lost - which is the
# precise failure the whole ledger was built to end. See bead kb-3cl.
#
# It is not a permissions problem: asked directly, the same deployment lists
# and files tasks happily. It is an instruction the model agrees
# with and then does not act on, which is the class of problem a prompt cannot
# fix by being stated once more, more loudly.
#
# So: catch it at the moment it happens. A Stop hook returning decision=block
# hands the model its own deferral language back and lets it finish the job
# while the context is still warm and the bead costs one tool call.

_DEFERRAL = re.compile(
    r"""
      follow[-\s]?up
    | later\s+(session|turn|time)
    | (another|a\s+future|a\s+separate|the\s+next)\s+(session|turn)
    | (for|until)\s+later
    | leav(e|ing)\s+(that|this|it)\s+for
    | (did\s?n[o']t|have\s?n[o']t|not)\s+creat(e|ed|ing)
    | worth\s+(doing|fixing|revisiting)\s+later
    | \bTODO\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

# On the deployed agent, filing is a call to one of the `tasks` tools. The
# shell forms stay for the laptop path (scripts/kb_guard_hook.py), which shares
# this code: there `bd` files into this repository's own ledger and
# `python -m app.tasks add` into the household's. Reopening or annotating an
# existing task counts too - the work reached the ledger either way, which is
# the whole requirement. That repository ledger is retired now: a laptop
# session files app work as a GitHub issue, which the hook recognises itself
# (`filed_an_issue`), and `bd` stays in the pattern only so an old habit is
# not blocked twice.
#
# The names are spelled here rather than imported from app/tasks.py because
# this module must import under bare stdlib python3 for the laptop hook, and
# app/tasks.py imports the SDK. tests/test_tasks.py pins the two as equal.
FILING_TOOLS = frozenset({"mcp__tasks__add", "mcp__tasks__update", "mcp__tasks__note"})
_FILED = re.compile(
    # bd was how this repo's own ledger was filed from a laptop; the other
    # two are the deployed ledger, from the app's CLI or through scripts/fly.sh.
    r"\bbd\s+(create|quick|note|update|dep\s+add)\b"
    r"|\bapp\.tasks\s+add\b|\bfly\.sh\b.*\btasks\s+add\b"
)

_FILE_IT = (
    "You described work you are not doing, but did not put it anywhere it will "
    "survive this conversation. Saying it in chat is exactly the failure the "
    "bead ledger exists to end - the next session has no memory of this one and "
    "will never see it.\n\n"
    "File it now, with mcp__tasks__add: a short, specific title, and a "
    "description saying what needs doing, where, and why - written for "
    "someone with no memory of this conversation.\n\n"
    "Then finish your reply as normal. If on reflection there is genuinely no "
    "durable work here - you were describing what you just did, or the user "
    "explicitly said not to track it - say so in one line and stop; you will "
    "not be asked twice."
)


def _transcript_rows(path: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a partially flushed final line is normal
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _this_turn(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows since the last real user message.

    Tool results also arrive as role=user, so "real" means a message carrying
    actual user text. Without this the guard would re-fire on deferral language
    from three turns ago, every turn, forever.
    """
    start = 0
    for i, row in enumerate(rows):
        message = row.get("message") or {}
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str) or (
            isinstance(content, list)
            and any(
                block.get("type") == "text"
                for block in content
                if isinstance(block, dict)
            )
        ):
            start = i
    return rows[start:]


def _reply(rows: list[dict[str, Any]]) -> tuple[str, bool]:
    """What the assistant said this turn, and whether it ran a filing command."""
    said: list[str] = []
    filed = False
    for row in _this_turn(rows):
        message = row.get("message") or {}
        if message.get("role") != "assistant":
            continue
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                said.append(block.get("text") or "")
            elif block.get("type") == "tool_use":
                if block.get("name") in FILING_TOOLS:
                    filed = True
                    continue
                command = (block.get("input") or {}).get("command") or ""
                filed = filed or bool(_FILED.search(str(command)))
    return "\n".join(said), filed


def transcript_rows(path: str) -> list[dict[str, Any]]:
    """A transcript's rows, for a Stop hook kept in another module."""
    return _transcript_rows(path)


def filed_this_turn(rows: list[dict[str, Any]]) -> bool:
    """Whether the turn these rows end with filed anything in a ledger."""
    return _reply(rows)[1]


def unfiled_deferral(rows: list[dict[str, Any]]) -> str | None:
    """Return the deferral phrase that was never filed, or None.

    Pure over parsed transcript rows so the whole decision is unit-testable
    without a live agent.
    """
    said, filed = _reply(rows)
    if filed:
        return None  # it reached the ledger; nothing to enforce
    match = _DEFERRAL.search(said)
    return match.group(0) if match else None


# --- a second opinion on the regex ------------------------------------------
#
# `_DEFERRAL` matches words, and `_FILE_IT` already admits what that costs: it
# fires on "that was the follow-up you asked for" as readily as on "a
# follow-up for a later session", and a false alarm is a whole extra round of
# the main model re-reading its context to say "nothing to file".
#
# So when - and only when - the regex has already fired, the reply is put to
# Jev (app/decide.py) as one yes/no question. The asymmetry is the design: the
# block is CLEARED only on a confident "no" (DEFERRAL_CLEAR_AT), and anything
# else - a middling answer, a timeout, no key - blocks exactly as before.
# Wrongly clearing loses work from the ledger, which is the failure this guard
# exists to end; wrongly blocking costs one round. Those are not the same size
# of mistake and the threshold is set accordingly.

DEFERRAL_CLEAR_AT = 0.2
_DEFERRAL_TIMEOUT_SECONDS = 1.5  # this runs inside a Stop hook
_DEFERRAL_REPLY_CHARS = 4000  # the most of a reply that is ever sent
_DEFERRAL_CONTEXT_CHARS = 500  # either side of each phrase, in a long reply

# Blocks whose effect is not yet known, by CLI session: on the hook's re-entry
# the transcript shows whether the forced round filed anything, which is the
# label that says whether the block was right. The value is a future for the
# decision id, not the id itself: it is stored at the moment of the
# block, so a slow answer cannot land after the re-entry and wait to be
# credited to some later turn's forced round.
_pending_deferrals: dict[str, asyncio.Future[str | None]] = {}
_SETTLE_WAIT_SECONDS = 2.0


def deferral_excerpt(reply: str) -> str | None:
    """The part of a reply to put to Jev, or None if it cannot be shown whole.

    A short reply is sent as it is. A long one is cut down to the text around
    EVERY phrase the regex matched, because the question is about those
    phrases: sending only the end of the reply let a real deferral followed by
    4,000 characters of narration be judged on the narration, and judging only
    the first match would clear a real deferral that came after a false alarm.
    When the matches do not all fit, the answer is None and the caller blocks
    as it always did - a partial view may not clear anything.
    """
    if len(reply) <= _DEFERRAL_REPLY_CHARS:
        return reply
    spans: list[tuple[int, int]] = []
    for match in _DEFERRAL.finditer(reply):
        start = max(0, match.start() - _DEFERRAL_CONTEXT_CHARS)
        end = min(len(reply), match.end() + _DEFERRAL_CONTEXT_CHARS)
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((start, end))
    if not spans or sum(end - start for start, end in spans) > _DEFERRAL_REPLY_CHARS:
        return None
    return "\n[...]\n".join(reply[start:end] for start, end in spans)


async def _left_undone(excerpt: str, *, enforce: bool) -> tuple[bool, str | None]:
    """Ask Jev whether the reply really defers work.

    Returns `(clear, decision id)`: True clears the block. Logs the decision
    either way. Never raises - a guard's second opinion failing must leave the
    guard's first one standing.
    """
    from . import decide  # noqa: PLC0415 - keeps httpx off this module's import path

    try:
        answers = await decide.ask(
            excerpt,
            {
                "left_undone": decide.noul(
                    "The reply says that some piece of work was left undone and "
                    "should be done later, in another session or turn.",
                    true="It names something still to do and puts it off.",
                    false="It only describes work already finished in this "
                    "reply, or uses words like 'follow up' or 'later' about "
                    "something other than unfinished work.",
                )
            },
            purpose="deferral",
            timeout=_DEFERRAL_TIMEOUT_SECONDS,
        )
        probability = answers.noul("left_undone") if answers else None
        if answers is None or probability is None:
            return False, None
        clear = probability <= DEFERRAL_CLEAR_AT
        # The probability and nothing else: the phrase is a piece of the
        # reply, and this table holds references, never text that was sent.
        decision = await decide.record(
            "deferral",
            answers=answers,
            baseline="block",
            verdict="clear" if clear else "block",
            acted=enforce and clear,
            detail={"left_undone": probability},
        )
    except Exception:
        log.exception("deferral second opinion failed; blocking as before")
        return False, None
    return clear, decision


async def _false_alarm(rows: list[dict[str, Any]], session: str) -> bool:
    """Whether to let the turn end despite the regex. False without Jev."""
    from . import decide  # noqa: PLC0415 - as above
    from .turns import spawn  # noqa: PLC0415 - as above

    gate = decide.mode("deferral")
    if gate == "off":
        return False
    reply, _ = _reply(rows)
    excerpt = deferral_excerpt(reply)
    if excerpt is None:
        return False  # too many phrases to show Jev them all; block as before
    enforce = gate == "enforce"

    async def ask() -> str | None:
        return (await _left_undone(excerpt, enforce=False))[1]

    if not enforce:
        # Shadow: nothing will act on the answer, so the turn does not wait
        # for it. The block below goes ahead regardless.
        task = spawn(ask(), name="deferral")
        if session:
            _pending_deferrals[session] = task
        return False
    clear, decision = await _left_undone(excerpt, enforce=True)
    if decision and session and not clear:
        known: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        known.set_result(decision)
        _pending_deferrals[session] = known
    return clear


async def _settle_deferral(input_data: Mapping[str, Any]) -> None:
    """On re-entry, record whether the round the block forced filed anything.

    The label is written on a detached task: this runs inside a Stop hook,
    and a session database that has stalled must not hold the turn open.
    """
    pending = _pending_deferrals.pop(str(input_data.get("session_id") or ""), None)
    path = input_data.get("transcript_path")
    if pending is None or not path:
        return
    from . import decide  # noqa: PLC0415 - as above
    from .turns import spawn  # noqa: PLC0415 - as above

    _, filed = _reply(_transcript_rows(path))

    async def settle() -> None:
        # The forced round took a whole model call, so the answer is almost
        # always in already; the bound is for the day it is not.
        try:
            decision = await asyncio.wait_for(pending, _SETTLE_WAIT_SECONDS)
        except TimeoutError:
            return
        await decide.settle(decision, {"result": "filed" if filed else "nothing_filed"})

    spawn(settle(), name="deferral-outcome")


# Mapping, not dict: the SDK hands hooks a TypedDict, which is not assignable
# to dict[str, Any] because dict permits destructive operations. We only read.
async def stop_guard(
    input_data: Mapping[str, Any],
    _tool_use_id: str | None,
    _context: Any,
) -> SyncHookJSONOutput:
    """Block a turn that named future work and did not file it.

    Blocks at most once per turn: `stop_hook_active` is set on the re-entry,
    and a guard that could fire on its own re-prompt would loop until
    `max_turns`. One nudge, then the model's judgment stands.
    """
    try:
        if input_data.get("stop_hook_active"):
            await _settle_deferral(input_data)
            return {}
        session = str(input_data.get("session_id") or "")
        # A first entry with a block still pending means the turn that was
        # blocked never came back - it was stopped or timed out. Its label is
        # unknowable now, and must not be given to this turn's forced round.
        stale = _pending_deferrals.pop(session, None)
        if stale is not None:
            stale.cancel()
        path = input_data.get("transcript_path")
        if not path:
            return {}
        rows = _transcript_rows(path)
        phrase = unfiled_deferral(rows)
        if not phrase:
            return {}
        if await _false_alarm(rows, session):
            log.info("stop guard: %r matched, but the reply defers nothing", phrase)
            return {}

        log.info("stop guard: deferred work (%r) was never filed as a task", phrase)
        return {
            "decision": "block",
            "reason": (f'You wrote "{phrase}" but filed no task.\n\n{_FILE_IT}'),
        }
    except Exception:  # a broken guard must not break the turn
        log.exception("deferred-work guard failed; letting the turn end")
        return {}


# --- the reflection guard ---------------------------------------------------
#
# A reflection turn has no "defer the work" failure mode, which is why the
# guard above was deliberately not installed on one. It has a different one,
# and it took a human reading a transcript to spot it: reflection reviewed two
# dozen signal beads, found that a recurring pattern happened only on turns
# where no skill was loaded, correctly concluded that no skill edit could fix
# it - and stopped there. The finding was true, useful, and reachable by nobody
# else in the system, and it died with the turn.
#
# "No skill change is warranted" and "no skill CAN be at fault, because none
# was loaded" are different conclusions wearing the same sentence. The second
# one names a gap in the always-on guidance - AGENT_GUIDE.md, or the system
# prompt itself - and neither is reachable from a reflection turn.
#
# So this fires only when the ledger actually holds failures of that shape, and
# it blocks at most once, like the guard above: "nowhere" remains a legitimate
# answer, it just has to be said rather than arrived at silently.

GUIDE_GAP_LABEL = "guide-gap"
_GUIDE_GAP = re.compile(r"\bbd\s+\w+.*guide-gap", re.IGNORECASE | re.DOTALL)

_CLASSIFY_IT = (
    "The ledger holds {count} failed turn(s) that read NO skill at all. A skill "
    "edit cannot reach those: there was no skill loaded for one to intercept. "
    'That is not the same finding as "no skill change is warranted", and it '
    "is the one nobody else in this system can make - you are the only thing "
    "that reads this evidence.\n\n"
    "Say where the fix belongs, and file it with mcp__tasks__add: a short, "
    "specific title, a description giving the pattern and the exact wording "
    "you would add to AGENT_GUIDE.md or to the system prompt in app/agent.py, "
    'labels ["guide-gap"] and status "deferred".\n\n'
    "If the honest answer is that this pattern is nobody's guidance to fix, say "
    "that in one line and stop. You will not be asked twice."
)


def guide_gap_filed(rows: list[dict[str, Any]]) -> bool:
    """True if this turn filed or noted a task naming the guide-gap label.

    Pure over parsed transcript rows, like `unfiled_deferral`, so the decision
    is unit-testable without a live agent.
    """
    for row in _this_turn(rows):
        message = row.get("message") or {}
        if message.get("role") != "assistant":
            continue
        for block in message.get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            if block.get("name") in FILING_TOOLS:
                if GUIDE_GAP_LABEL in json.dumps(block.get("input") or {}):
                    return True
                continue
            command = (block.get("input") or {}).get("command") or ""
            if _GUIDE_GAP.search(str(command)):
                return True
    return False


# --- the TigerFS fchmod-recovery hook ---------------------------------------
#
# A real, reproduced TigerFS regression (ADR 0007's amendment,
# timescale/tigerfs#74): OpsNode.Create returns a file handle whose fchmod
# fails with ENOENT until the file round-trips through a fresh Lookup/Open.
# Write and Edit both call fchmod as part of a normal atomic write, so this
# fires on the *first* touch of a new-looking path - which includes editing
# an existing file, since Edit's own atomic-write pattern creates a fresh
# temp file too.
#
# The fix is not ours to make - it is in TigerFS's FUSE layer - but the
# recovery is: OpsNode.Create hard-codes a new file's mode to 0644 and
# ignores whatever mode the caller asked for, so the fchmod call that just
# failed was never doing anything real on this filesystem. Reconstructing
# the same write without calling fchmod at all (kb.write_kb_file_safely /
# apply_kb_edit_safely) is not a guess at a fix, it is a no-op with respect
# to what fchmod would have done.
#
# Told to the model via `additionalContext` rather than left silent, so it
# neither retries (hitting the same bug again on a new temp file) nor reaches
# for the Bash fallback the system prompt still names for whatever this
# cannot reconstruct - MultiEdit/NotebookEdit, or an Edit whose `old_string`
# no longer matches uniquely.

_FCHMOD_ERROR = re.compile(r"fchmod", re.IGNORECASE)
_RECOVERABLE_TOOLS = frozenset({"Write", "Edit"})


def is_fchmod_enoent(error: str) -> bool:
    """True if this is TigerFS's known Create()-then-fchmod regression.

    Pure and string-only, matching the style of `unsafe_kb_write` above, so
    the detection is unit-testable without a live agent.
    """
    return bool(error) and "ENOENT" in error and bool(_FCHMOD_ERROR.search(error))


def fchmod_recovery_for() -> Any:
    """Build the PostToolUseFailure hook that performs the recovery above.

    No `turn` argument, unlike the other guards in this file: there is
    nothing to record on it. This isn't a denial and isn't a permission
    decision, and the underlying failure is still captured on the turn via
    the ordinary tool_failures/tool_failure_details path in app/interact.py
    (correctly - it's still evidence TigerFS is buggy, even though the write
    itself landed).
    """

    async def hook(
        input_data: Mapping[str, Any],
        _tool_use_id: str | None,
        _context: Any,
    ) -> SyncHookJSONOutput:
        try:
            # In a thread: it reads and rewrites a page on the mount.
            return await asyncio.to_thread(_post_tool_use_failure, input_data)
        except Exception:  # a broken guard must not break the turn
            log.exception("fchmod recovery hook failed; leaving the failure as-is")
            return {}

    return hook


def _post_tool_use_failure(input_data: Mapping[str, Any]) -> SyncHookJSONOutput:
    name = input_data.get("tool_name")
    if name not in _RECOVERABLE_TOOLS:
        return {}
    if not is_fchmod_enoent(str(input_data.get("error") or "")):
        return {}

    tool_input = input_data.get("tool_input") or {}
    path = tool_input.get("file_path")
    if not isinstance(path, str) or not path:
        return {}

    result = None
    if name == "Write":
        content = tool_input.get("content")
        if isinstance(content, str):
            result = kb.write_kb_file_safely(path, content)
    elif name == "Edit":
        old_string = tool_input.get("old_string")
        new_string = tool_input.get("new_string")
        if isinstance(old_string, str) and isinstance(new_string, str):
            result = kb.apply_kb_edit_safely(
                path,
                old_string,
                new_string,
                replace_all=bool(tool_input.get("replace_all")),
            )

    if result is None:
        return {}  # could not reconstruct it; the prompt's Bash fallback stands

    log.info("recovered a TigerFS fchmod-ENOENT failure for %s: %s", name, path)
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUseFailure",
            "additionalContext": (
                f"That {name} error was TigerFS's known fchmod bug "
                "(timescale/tigerfs#74), not a real failure: the content you "
                "provided has already been written to this file, with no "
                "fchmod call involved this time. Do not retry the write and "
                "do not fall back to a shell command - this is done. Re-read "
                "the file only if you want to double-check."
            ),
        }
    }


def reflection_stop_guard(turn: Any, no_skill_failures: int) -> Any:
    """Block a reflection turn that ignored the failures no skill could own.

    `no_skill_failures` is counted once, before the turn starts, from the same
    ledger the prompt is built from - so the guard and the evidence the agent
    was shown can never disagree. Zero disarms it entirely, which is the common
    case and keeps this off every reflection in a healthy deployment.
    """

    async def guard(
        input_data: Mapping[str, Any],
        _tool_use_id: str | None,
        _context: Any,
    ) -> SyncHookJSONOutput:
        try:
            if input_data.get("stop_hook_active") or no_skill_failures <= 0:
                return {}
            # The evolution guard already filed one on this turn's behalf. It
            # did so in a subprocess rather than as a tool call, so the
            # transcript below cannot see it.
            if getattr(turn, "guide_gap_filed", False):
                return {}
            path = input_data.get("transcript_path")
            if not path or guide_gap_filed(_transcript_rows(path)):
                return {}

            log.info(
                "reflection stop guard: %d no-skill failure(s) went unclassified",
                no_skill_failures,
            )
            return {
                "decision": "block",
                "reason": _CLASSIFY_IT.format(count=no_skill_failures),
            }
        except Exception:  # a broken guard must not break the turn
            log.exception("reflection guard failed; letting the turn end")
            return {}

    return guard
