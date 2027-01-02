"""The plugin a household adds to Claude, held to the server it calls.

The plugin is installed into someone's app and updated on its own schedule,
so the two halves are a deploy apart by design. Its hooks name this server's
tools and arguments in a JSON file nothing imports: a renamed argument would
pass every other test here and fail in a chat, silently, as a turn that was
never logged. These read the plugin's files and the server's own tool list
and hold one to the other. See docs/decisions/0034.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from app import mcp_chat, outside

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "plugin"

_spec = importlib.util.spec_from_file_location(
    "build_plugin", REPO / "scripts" / "build_plugin.py"
)
assert _spec is not None
assert _spec.loader is not None
build_plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_plugin)

# The events whose `mcp_tool` hooks are run. `SessionStart` is here for a
# compaction or a /clear; at launch it fires before a session's servers are
# connected and the hook is skipped, which is why the first message's hook is
# what carries the session's instructions.
EVENTS = {"SessionStart", "UserPromptSubmit", "Stop"}


def _json(relative: str) -> Any:
    return json.loads((PLUGIN / relative).read_text())


def _hooks() -> list[tuple[str, dict[str, Any]]]:
    out = []
    for event, groups in _json("hooks/hooks.json")["hooks"].items():
        for group in groups:
            out += [(event, hook) for hook in group["hooks"]]
    return out


def _tools() -> dict[str, set[str]]:
    return {
        tool.name: set(tool.inputSchema["properties"])
        for tool in asyncio.run(mcp_chat.mcp.list_tools())
    }


def test_every_hook_calls_a_tool_the_server_has_with_arguments_it_takes():
    tools = _tools()
    hooks = _hooks()

    assert {event for event, _ in hooks} == EVENTS
    for event, hook in hooks:
        assert hook["type"] == "mcp_tool", event
        assert hook["tool"] in tools, f"{event} calls {hook['tool']}, which is gone"
        unknown = set(hook["input"]) - tools[hook["tool"]]
        assert not unknown, f"{event} sends {unknown} to {hook['tool']}"


def test_a_hook_names_the_plugins_own_server_the_way_a_plugin_must():
    """A plugin's server is registered as `plugin:<plugin>:<server>`, and a
    hook naming the bare key never fires."""
    name = _json(".claude-plugin/plugin.json")["name"]
    servers = _json(".mcp.json")["mcpServers"]

    assert list(servers) == ["wiki"]
    for event, hook in _hooks():
        assert hook["server"] == f"plugin:{name}:wiki", event


def test_a_hook_says_which_hook_it_is_so_it_is_answered_as_one():
    """The server answers a hook with a hook output object and a model with
    plain words, and `hook` is how it tells them apart."""
    for event, hook in _hooks():
        assert hook["input"]["hook"] == event


def test_the_plugin_sends_the_contract_the_server_is_built_for():
    for event, hook in _hooks():
        assert hook["input"]["contract"] == mcp_chat.PLUGIN_CONTRACT, event
    assert mcp_chat.PLUGIN_CONTRACT >= mcp_chat.MIN_PLUGIN_CONTRACT


def test_the_plugin_says_where_it_runs_in_a_word_the_log_knows():
    for event, hook in _hooks():
        assert hook["input"]["source"] in outside.SOURCES, event


def test_the_first_message_and_the_reply_are_both_logged_under_one_turn():
    by_event = dict(_hooks())
    sent, done = by_event["UserPromptSubmit"]["input"], by_event["Stop"]["input"]

    assert (sent["chat"], sent["turn"]) == (done["chat"], done["turn"])
    assert sent["message"] == "${prompt}"
    assert done["reply"] == "${last_assistant_message}"
    assert "message" not in done
    assert "reply" not in sent


def test_the_skill_sends_a_session_with_no_hooks_to_the_same_first_step():
    """Hooks do not run on every account. The skill's description is loaded
    there all the same, and it is what names `session_context`."""
    skill = (PLUGIN / "skills" / "household-wiki" / "SKILL.md").read_text()

    assert "session_context" in skill
    assert "Working with\nthis household's wiki" in skill
    assert mcp_chat._HOW.startswith("Working with this household's wiki")
    assert "session_context" in mcp_chat.INSTRUCTIONS


# --- building one household's copy ------------------------------------------


def _files(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): p.read_text()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_a_built_plugin_differs_from_the_source_by_its_address_and_version(tmp_path):
    """Nothing else about a household may be in it: the repository it is
    pushed to is public."""
    built = build_plugin.build(
        "https://wiki.example.org/", tmp_path / "out", version="abc1234"
    )

    source, made = _files(PLUGIN), _files(built)
    assert set(source) == set(made)
    changed = {name for name in source if source[name] != made[name]}
    assert changed == {".mcp.json", ".claude-plugin/plugin.json"}
    server = json.loads(made[".mcp.json"])["mcpServers"]["wiki"]
    assert server == {"type": "http", "url": "https://wiki.example.org/mcp/chat"}
    assert json.loads(made[".claude-plugin/plugin.json"])["version"] == "abc1234"
    assert not any(build_plugin.PLACEHOLDER in text for text in made.values())


def test_a_built_repository_is_a_marketplace_naming_the_plugin_beside_it(tmp_path):
    """The layout a person can add to Claude by the repository's name."""
    out = tmp_path / "out"
    built = build_plugin.build(
        "https://wiki.example.org", out, version="1", marketplace="smith-wiki"
    )

    listing = json.loads((out / ".claude-plugin" / "marketplace.json").read_text())
    assert listing["name"] == "smith-wiki"
    (entry,) = listing["plugins"]
    assert entry["name"] == _json(".claude-plugin/plugin.json")["name"]
    assert (out / entry["source"]).resolve() == built.resolve()


@pytest.mark.parametrize(
    "url",
    [
        "http://wiki.example.org",
        "https://wiki.example.org/mcp",
        "https://wiki.example.org/?x=1",
        "https://user:pw@wiki.example.org",
        "wiki.example.org",
        "",
    ],
)
def test_an_address_that_is_not_one_origin_is_refused(tmp_path, url):
    with pytest.raises(build_plugin.BuildError):
        build_plugin.build(url, tmp_path / "out", version="1")
    assert not (tmp_path / "out").exists()


def test_nothing_is_deleted_to_make_room_for_a_build(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("someone's file")

    with pytest.raises(build_plugin.BuildError):
        build_plugin.build("https://wiki.example.org", out, version="1")

    assert (out / "keep.txt").read_text() == "someone's file"


def test_a_local_address_may_be_plain_http_for_trying_it(tmp_path):
    built = build_plugin.build(
        "http://localhost:8000", tmp_path / "out", version="1", plugin_only=True
    )

    assert built == tmp_path / "out"
    assert "http://localhost:8000/mcp/chat" in (built / ".mcp.json").read_text()
