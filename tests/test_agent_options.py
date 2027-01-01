"""Session options that are load-bearing and easy to delete by accident.

`permission_mode="acceptEdits"` auto-accepts file writes and nothing else.
Without an explicit allowlist the agent writes to the wiki perfectly and is
silently blocked from ever filing a task - it asks for an approval nobody is
present to give, and files nothing. That failure looks exactly like a working
system, so it is pinned here.

This is a proxy: it catches the line being removed, not the SDK changing what
`acceptEdits` covers. Only the live tier catches the latter.
"""

from __future__ import annotations

import types
from typing import cast

import pytest

from app import agent, interact, tasks
from app.turns import Turn


def _appended(opts) -> str:
    """The text _options appends to the preset system prompt.

    ClaudeAgentOptions.system_prompt is a four-way union (str, preset dict,
    file dict, None) and only one arm carries "append". _options always builds
    the preset arm, so assert that rather than indexing into the union blind -
    if the shape ever drifts, this fails saying so instead of TypeErroring.
    """
    prompt = opts.system_prompt
    assert isinstance(prompt, dict), f"expected a preset dict, got {type(prompt)}"
    assert prompt.get("type") == "preset", prompt
    return cast("str", prompt["append"])


def _servers(opts) -> set[str]:
    """`mcp_servers` is a union with str and Path; assert the dict arm."""
    servers = opts.mcp_servers
    assert isinstance(servers, dict), f"expected inline servers, got {type(servers)}"
    return set(servers)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Point config at a temp dir so _options does not touch /work or /mnt/kb."""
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
    (tmp_path / "alice").mkdir(exist_ok=True)
    return fake


def test_the_ledger_is_allowed_without_a_permission_prompt(isolated):
    """Filing must never prompt: on a headless turn nobody could answer it."""
    opts = agent._options("alice", None)

    for name in tasks.TOOLS:
        assert name in opts.allowed_tools, f"{name} must be allowlisted"


def test_no_shell_is_pre_approved_at_all(isolated):
    """`Bash(bd:*)` was the only Bash entry, and it left with `bd` (ADR 0024)."""
    opts = agent._options("alice", None)

    assert not [rule for rule in opts.allowed_tools if rule.startswith("Bash")]
    reflection = agent._reflection_options("alice", _turn(interactive=False))
    assert not [rule for rule in reflection.allowed_tools if rule.startswith("Bash")]


def test_filesystem_settings_are_never_loaded(isolated):
    """Multi-tenant isolation: one user's settings must not reach another."""
    opts = agent._options("alice", None)

    assert opts.setting_sources == []


def test_auto_memory_stays_disabled(isolated):
    """Auto memory loads regardless of setting_sources, leaking between users."""
    opts = agent._options("alice", None)

    assert opts.env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"


def test_each_user_gets_their_own_config_dir(isolated):
    a = agent._options("alice", None)
    b = agent._options("bob", None)

    assert a.env["CLAUDE_CONFIG_DIR"] != b.env["CLAUDE_CONFIG_DIR"]


def test_the_prompt_names_every_ledger_tool_and_keeps_both_old_overrides(isolated):
    """The tools are deferred behind tool search, so the prompt must name them.

    And the two rules `_BEADS_OVERRIDES` existed to state survive the move:
    memory stays in the wiki, and the agent never runs git.
    """
    appended = _appended(agent._options("alice", None))

    for name in tasks.TOOLS:
        assert name in appended
    assert "in AGENT_GUIDE.md" in appended
    assert "never run git" in appended
    assert "bd prime" not in appended


def test_reflection_is_told_about_the_ledger_too(isolated):
    appended = _appended(agent._reflection_options("alice", _turn(interactive=False)))

    assert "mcp__tasks__add" in appended


# --- the interaction surface, which is turn-scoped ---------------------------
#
# `_options(...)` with no turn is the shape most of this file asserts on. The
# interaction options only exist when there IS a turn, so they are pinned
# separately - and the reflection surface is pinned as the ABSENCE of them,
# because that is a safety property rather than an oversight.


def _turn(*, interactive: bool = True) -> Turn:
    return Turn(id="t1", user_email="dev@localhost", interactive=interactive)


def test_asking_a_question_never_itself_raises_a_prompt(isolated):
    """A whole-tool allowlist entry auto-approves before can_use_tool is asked."""
    opts = agent._options("alice", None, turn=_turn())

    assert "mcp__ask__ask_user" in opts.allowed_tools
    # Consent is the Share button plus the browser's own prompt.
    assert "mcp__ask__locate_user" in opts.allowed_tools
    # The name the tool-result hook blanks by must be this same one.
    assert interact.LOCATE_TOOL == "mcp__ask__locate_user"
    assert "TodoWrite" in opts.allowed_tools
    assert "Task" in opts.allowed_tools


def test_the_broken_builtin_question_tool_is_blocked(isolated):
    """With no TTY it resolves with EMPTY answers; see anthropics/claude-code#50728."""
    opts = agent._options("alice", None, turn=_turn())

    assert "AskUserQuestion" in opts.disallowed_tools


def test_an_interactive_turn_can_reach_its_human(isolated):
    opts = agent._options("alice", None, turn=_turn())

    assert opts.can_use_tool is not None
    # mcp_servers is a union: inline servers, or a path to a config file. Assert
    # the arm _options actually builds rather than indexing into it blind.
    servers = opts.mcp_servers
    assert isinstance(servers, dict), f"expected inline servers, got {type(servers)}"
    assert "ask" in servers


def test_a_machine_caller_gets_no_permission_prompt(isolated):
    """Nobody is watching an /mcp turn, so a prompt could only spend its timeout."""
    opts = agent._options("alice", None, turn=_turn(interactive=False))

    assert opts.can_use_tool is None


def test_the_agent_cannot_grant_itself_mcp_servers(isolated):
    """cwd is the agent's own writable scratch, so a .mcp.json there is reachable."""
    opts = agent._options("alice", None, turn=_turn())

    assert opts.strict_mcp_config is True


def test_the_named_subagents_are_declared_and_read_only_where_it_matters(isolated):
    opts = agent._options("alice", None, turn=_turn())

    assert set(opts.agents or {}) == {"kb-query", "kb-lint", "consultant"}
    query = (opts.agents or {})["kb-query"]
    assert query.tools is not None
    assert "Write" not in query.tools and "Bash" not in query.tools, (
        "kb-query must not be able to change anything"
    )


def test_the_consultant_is_a_stronger_model_that_can_only_read(isolated):
    """Advice cannot corrupt the wiki; a second writer on another model could."""
    isolated.consultant_model = "claude-opus-5-5"
    consultant = agent._named_agents()["consultant"]

    assert consultant.model == "claude-opus-5-5"
    assert set(consultant.tools or []) == {
        "Read",
        "Glob",
        "Grep",
        "mcp__wiki__search",
        "ToolSearch",
    }
    assert not consultant.disallowedTools or "Read" not in consultant.disallowedTools
    assert consultant.maxTurns == agent.CONSULTANT_MAX_TURNS


def test_the_consultant_searches_the_chats_only_where_the_turn_may(isolated):
    """Never wider than its caller: an /mcp turn has no chat tools to lend."""
    in_chat = _turn()
    in_chat.conversation_id = "c1"
    lent = agent._options("alice", None, in_chat).agents or {}
    alone = agent._options("alice", None, _turn(interactive=False)).agents or {}

    names = {agent.chat_search.SEARCH_TOOL, agent.chat_search.READ_TOOL}
    assert names <= set(lent["consultant"].tools or [])
    assert agent.chat_search.SEARCH_TOOL in lent["consultant"].prompt
    assert not names & set(alone["consultant"].tools or [])
    assert agent.chat_search.SEARCH_TOOL not in alone["consultant"].prompt
    assert not names & set(lent["kb-query"].tools or []), (
        "kb-query answers from the wiki, not from what was said in passing"
    )


def test_the_prompt_names_the_consultant_or_it_is_never_asked(isolated):
    """Same rule as skills and search: declared but unnamed is unreachable."""
    isolated.consultant_model = "claude-opus-5-5"
    opts = agent._options("alice", None, _turn())

    assert "`consultant`" in _appended(opts)


def test_an_empty_consultant_model_declares_none_and_says_nothing(isolated):
    """Off has to mean off in both places, or the prompt names a ghost."""
    isolated.consultant_model = ""
    opts = agent._options("alice", None, _turn())

    assert "consultant" not in (opts.agents or {})
    assert "`consultant`" not in _appended(opts)


def test_the_prompt_promises_chat_search_only_where_the_consultant_has_it(isolated):
    """An /mcp turn's consultant has no chat tools, so the prompt must not say so."""
    in_chat = _turn()
    in_chat.conversation_id = "c1"

    assert "earlier chats\nitself" in _appended(agent._options("alice", None, in_chat))
    alone = _appended(agent._options("alice", None, _turn(interactive=False)))
    assert "`consultant`" in alone
    assert "search the wiki\nitself" in alone


def test_reflection_gets_no_interaction_surface_at_all(isolated):
    """Reflection is signal-triggered: there is nobody to answer it."""
    opts = agent._reflection_options("alice", _turn(interactive=False))

    assert opts.can_use_tool is None
    # The ledger is its one server: no `ask`, since nobody is there to answer.
    assert _servers(opts) == {"tasks"}
    assert opts.strict_mcp_config is True
    assert not opts.agents


def test_reflection_still_reports_what_it_did(isolated):
    """The observer hooks ask nothing, so reflection keeps them."""
    opts = agent._reflection_options("alice", _turn(interactive=False))

    assert "PostToolUse" in (opts.hooks or {})
    assert "SubagentStop" in (opts.hooks or {})


# --- search (app/search.py), see docs/decisions/0020 -------------------------


def test_search_is_allowlisted_without_a_permission_prompt(isolated):
    """A ranking must never itself raise a prompt, on any turn shape."""
    opts = agent._options("alice", None)

    assert "mcp__wiki__search" in opts.allowed_tools


def test_the_wiki_server_is_always_registered(isolated):
    """Unlike `ask`, search closes over nothing turn-specific."""
    opts = agent._options("alice", None)

    servers = opts.mcp_servers
    assert isinstance(servers, dict), f"expected inline servers, got {type(servers)}"
    assert "wiki" in servers


def test_kb_query_and_kb_lint_can_both_reach_search(isolated):
    opts = agent._options("alice", None)

    for name in ("kb-query", "kb-lint"):
        tools = (opts.agents or {})[name].tools or []
        assert "mcp__wiki__search" in tools


def test_a_capability_is_reached_only_because_the_prompt_names_it(isolated):
    """The direct analogue of _read_skills' measured "zero uses" finding.

    A tool the system prompt does not mention is a tool the agent does not
    reach for - so the appended prompt must literally name the tool string,
    not just describe search in the abstract.
    """
    opts = agent._options("alice", None)

    assert "mcp__wiki__search" in _appended(opts)


def test_reflection_gets_no_search_server_either(isolated):
    """Pinned deliberately: the ledger is reflection's only server (ADR 0008).

    It held `Bash(bd:*)` for the same job before ADR 0024.
    """
    opts = agent._reflection_options("alice", _turn(interactive=False))

    assert _servers(opts) == {"tasks"}


def test_tool_search_is_set_explicitly_from_config(isolated):
    """The prompt tells the agent its service tools load on demand.

    That is true because the CLI defaults to it (measured on 2.1.228), and a
    default can change under a bump. Setting it here means the claim is ours.
    """
    isolated.tool_search = "true"
    opts = agent._options("alice", None)
    assert opts.env["ENABLE_TOOL_SEARCH"] == "true"


def test_reflection_loads_every_tool_upfront(isolated):
    opts = agent._reflection_options("alice", _turn(interactive=False))
    assert opts.env["ENABLE_TOOL_SEARCH"] == "false"


def test_tool_search_is_never_disallowed(isolated):
    """Disallowing it turns the feature off silently, per the CLI docs."""
    opts = agent._options("alice", None)
    assert "ToolSearch" not in (opts.disallowed_tools or [])


def test_search_reading_subagents_can_reach_tool_search(isolated):
    for name, definition in agent._named_agents().items():
        assert "mcp__wiki__search" in (definition.tools or []), name
        assert "ToolSearch" in (definition.tools or []), name


def test_the_effort_observer_sits_beside_the_stop_guard_not_over_it(isolated):
    """Both option builders spread _observer_hooks after "Stop", so an
    observer keyed there would replace the guard. It is listed with it."""
    hooks = agent._options("alice", None, _turn()).hooks
    assert hooks is not None
    stop = hooks["Stop"]

    assert stop[0].hooks == [agent.guards.stop_guard]
    assert len(stop) == 2


def test_every_turn_is_given_its_effort_explicitly(isolated):
    """Not left to the CLI, whose default was measured to differ by model."""
    assert agent._options("alice", None, _turn()).effort == "medium"
    assert agent._options("alice", None, _turn(), effort="high").effort == "high"
    assert agent._reflection_options("alice", _turn()).effort == "medium"


# --- household tables (docs/decisions/0032) ---------------------------------------


def _stop_hooks(opts) -> list:
    assert opts.hooks is not None
    return [hook for matcher in opts.hooks["Stop"] for hook in matcher.hooks]


def test_without_a_tables_connection_no_turn_has_a_table_tool(isolated):
    """Off is the shipped state: no tool, no server, no hook, no prompt."""
    opts = agent._options("alice", None, _turn())

    assert agent.tables.SERVER not in _servers(opts)
    assert not [t for t in opts.allowed_tools if t.startswith("mcp__tables__")]
    assert "mcp__tables__" not in _appended(opts)
    assert len(_stop_hooks(opts)) == 2


def test_with_one_every_table_tool_is_allowed_and_named(isolated, monkeypatch):
    """Allowlisted because a change is shown and undone alone, and named in
    the prompt because tool search defers the schemas."""
    monkeypatch.setattr(agent.tables, "enabled", lambda: True)
    opts = agent._options("alice", None, _turn())

    assert agent.tables.SERVER in _servers(opts)
    for name in agent.tables.TOOLS:
        assert name in opts.allowed_tools
        assert name in _appended(opts)
    assert "/tables/" in _appended(opts)
    # Beside the deferred-work guard, never in place of it.
    assert _stop_hooks(opts)[0] is agent.guards.stop_guard
    assert len(_stop_hooks(opts)) == 3


def test_a_reflection_never_gets_the_table_tools(isolated, monkeypatch):
    """A reflection changes skills. The household's data is not its remit,
    and strict_mcp_config keeps the server out, not a refusal inside it."""
    monkeypatch.setattr(agent.tables, "enabled", lambda: True)
    opts = agent._reflection_options("alice", _turn(interactive=False))

    assert agent.tables.SERVER not in _servers(opts)
    assert not [t for t in opts.allowed_tools if t.startswith("mcp__tables__")]


def test_the_reading_subagents_get_the_reading_tools_only(isolated, monkeypatch):
    monkeypatch.setattr(agent.tables, "enabled", lambda: True)
    agents = agent._options("alice", None, _turn()).agents
    assert agents is not None

    for name in ("kb-query", "kb-lint"):
        tools = agents[name].tools or []
        assert "mcp__tables__query" in tools, name
        assert agent.tables.RUN_TOOL not in tools, name
    assert "mcp__tables__check" in (agents["kb-lint"].tools or [])


# --- public sites (docs/decisions/0032) -------------------------------------------


def test_without_sites_no_turn_has_a_site_tool(isolated):
    """Off is the shipped state: no tool, no server, no hook, no prompt."""
    opts = agent._options("alice", None, _turn())

    assert agent.sites.SERVER not in _servers(opts)
    assert not [t for t in opts.allowed_tools if t.startswith("mcp__sites__")]
    assert "mcp__sites__" not in _appended(opts)


def test_with_sites_every_tool_is_allowed_because_none_can_publish(
    isolated, monkeypatch
):
    """Allowlisted, and that is only safe while nothing in the list publishes:
    a draft is seen by the household alone and a proposal is a question."""
    monkeypatch.setattr(agent.sites, "enabled", lambda: True)
    opts = agent._options("alice", None, _turn())

    assert agent.sites.SERVER in _servers(opts)
    for name in agent.sites.TOOLS:
        assert name in opts.allowed_tools
    said = _appended(opts)
    for short in ("set_statements", "propose_publish", "textContent", ":visitor"):
        assert short in said, short
    published = [t for t in opts.allowed_tools if "publish" in t]
    assert published == [agent.sites.PROPOSE_TOOL]


def test_a_reflection_never_gets_the_site_tools(isolated, monkeypatch):
    monkeypatch.setattr(agent.sites, "enabled", lambda: True)
    opts = agent._reflection_options("alice", _turn(interactive=False))

    assert agent.sites.SERVER not in _servers(opts)
    assert not [t for t in opts.allowed_tools if t.startswith("mcp__sites__")]


def test_the_lint_subagent_can_check_sites_and_cannot_draft_them(isolated, monkeypatch):
    monkeypatch.setattr(agent.sites, "enabled", lambda: True)
    agents = agent._options("alice", None, _turn()).agents
    assert agents is not None

    tools = agents["kb-lint"].tools or []
    assert "mcp__sites__check" in tools
    assert not set(tools) & {*agent.sites.DRAFT_TOOLS, agent.sites.PROPOSE_TOOL}
    assert "mcp__sites__check" in agents["kb-lint"].prompt
