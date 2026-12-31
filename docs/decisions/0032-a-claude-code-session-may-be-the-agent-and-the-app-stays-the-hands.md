# 0032 — A Claude Code session may be the agent, and the app stays the hands

**Status:** proposed

## Context

Every turn the household takes is billed to `ANTHROPIC_API_KEY`. A Claude
subscription already paid for is not: a Claude Code session, in the cloud at
claude.ai/code or on a laptop, runs a model at no marginal cost. The wish is
to chat there and have it count as a chat here: the same wiki, the same task
ledger, the same conversation list, the same Revert.

Two existing paths come close and neither is it.

- `/mcp` (ADR 0014) is reachable from such a session, and every call runs a
  **deployed turn on the API key**. It moves the request, not the cost.
- The laptop mount (ADR 0019) does put the subscription model on the wiki,
  and leaves the conversation log, signals, the system prompt and the Revert
  button behind. It also cannot exist in a cloud session: port 5432 is
  refused there (measured for `scripts/prod_query.py`), so nothing mounts.

A third was looked at and set aside: handing the deployed Agent SDK a
subscription token (`CLAUDE_CODE_OAUTH_TOKEN`) instead of an API key. It is
one environment variable. Anthropic's published position is that products
built on the Agent SDK use API keys, and this app serves a household, not one
person at a terminal. Reported from secondary sources and not confirmed
against the current English policy page: SDK use on a subscription draws on a
capped monthly credit since June 2026. Not built on.

What was measured before writing this, from a cloud session:

1. **Hooks fire there.** `SessionStart`, `UserPromptSubmit`, `PreToolUse` and
   `PostToolUse` hooks all ran in the session that wrote this. The docs add
   that a repository's `.claude/settings.json` hooks and `.mcp.json` servers
   load in a cloud session started on that one repository, and that
   user-level settings do not.
2. **The session reaches production over HTTPS.** `GET /healthz` on the
   `.fly.dev` name answered 200 through the session's proxy.
3. **A hook can be an MCP tool call.** Claude Code has five hook handler
   types; `mcp_tool` calls a tool on a configured server with fields of the
   hook's input substituted in (`${session_id}`, `${prompt}`,
   `${tool_input...}`), and the tool's text result is read as the hook's
   output. `SessionStart` accepts only `command` and `mcp_tool`. From the
   docs, not run.
4. **`Stop` carries `last_assistant_message`**, and hook context is capped at
   10,000 characters per string. From the docs.

## Decision

**The model moves; nothing else does.** A Claude Code session thinks and
talks. The app still does every read and write, takes the savepoint, keeps
the conversation log and holds the one-turn-at-a-time rule. It gains one new
surface, the bridge, and it is off until a caller is configured for it.

**One MCP server carries both the tools and the hooks.** `/bridge/mcp` is a
second streamable-HTTP server beside `/mcp`, authenticated the same way
(header only, never the cookie). Because a hook can be an `mcp_tool` call,
the client needs no script and no second credential. It is packaged as a
**plugin**: a `hooks.json` wiring four hooks to tools on the server, and the
server's own entry. A plugin synced to an account reaches plain claude.ai
chat, where its hooks fire as well (below), so no repository or workspace is
needed and a phone works. The same two files in a repository's `.claude/`
are the fallback for a session that loads no account plugins.

| Hook | Tool | What the app does |
| --- | --- | --- |
| `SessionStart` | `session_start` | Finds or makes the conversation for this session id; returns the instructions the deployed agent gets: the guide, the skill listing, the ledger rules, rewritten for these tool names |
| `UserPromptSubmit` | `prompt` | Appends `user_message`, opens a turn, returns the related-pages and hand-edit notes as context |
| `PostToolUse` | `tool_used` | Appends a tool line for a tool that is not the bridge's own |
| `Stop` | `turn_end` | Appends the reply, `turn_done`, releases the instance, reindexes, records the turn |

**The tools are the app's own, run server-side.** `read`, `list`, `grep`,
`search`, `write`, `edit`, `read_skill`, the task ledger's five, and chat
search's two. A write goes through the mount as a whole-file write, inside
`kb.resolve_kb_path`'s containment, and appends the same `tool_use` and
`tool_result` events a deployed turn does, so the centre pane follows it.
None of ADR 0007's shell guards are needed: there is no shell on this side.
The session's own `Read`, `Write` and `Bash` act on its sandbox and never
reach the wiki; the instructions say so.

**A bridge turn holds the instance from its first write, not from its
prompt.** A person's Claude Code session can sit on a permission prompt for
an hour, and a deployed turn's hold would wedge the household for that hour.
So a turn that only reads holds nothing. The first write calls
`Registry.begin`, takes the savepoint, and holds until `turn_end`. A held
turn with no tool call for `BRIDGE_IDLE_SECONDS` is closed as timed out and
says so in the chat; a later write from that session opens a new turn with a
new savepoint. A busy instance is a refusal that names who holds it, as
`/mcp` answers.

**The conversation id is derived from the session id**, so a resumed session
or a restarted app finds the same chat without either side storing a
mapping. Tool calls are tied to a session by the caller's most recent hook
call, since an MCP request carries no session id.

**Who is calling is a credential per person.** `BRIDGE_CLIENTS` maps a
Cloudflare Access service token's `common_name` to a household member's
email. Unset, the surface refuses everyone. It is its own list for the
reason `MCP_CLIENT_IDS` is: driving unattended writes is a larger grant than
opening the page.

**It records, and it does not reflect.** A bridge turn is a `turn_outcomes`
row of kind `bridge` with no cost, so the denominator and the skills it read
stay honest. It starts no reflection and no review: those are deployed turns
on the API key, which is the bill this exists to avoid. A person's Flag
still does.

## Consequences

The household's chat text goes somewhere new. A deployed turn sends it to
the API under this deployment's key. A bridge chat is a session in one
person's Claude account, kept in that account's history and subject to that
account's organisation: its admins, its retention, its exports. On a work
account that is an employer. That is a choice about which account to use,
and it is the first thing to settle.

What a bridge chat does not have, said in its instructions so it is not
assumed: the plan card, the question card, `ask_user`, `locate_user`,
schedules, the household's Google account (a session may have the person's
own connectors instead), attachments staged on the volume, and the text the
model wrote between tool calls, since only `Stop` reports prose. The web
page shows a bridge turn as a message, its tool lines and its final reply.

A chat continued from the web page after a bridge session starts a deployed
turn with no transcript to resume. It has chat search and nothing else of
what was said.

The system prompt is delivered as session-start context, capped at 10,000
characters. The guide and the skill listing must fit or be cut with a
pointer to `read`; a long `AGENT_GUIDE.md` is read by tool instead. Replacing
the session's system prompt outright (the `agent` setting) was left out: it
would also drop Claude Code's own instructions for its tools.

Two bridge sessions under one credential can have a tool call attributed to
the wrong chat. Nothing is written that the caller could not write; the
record is what is wrong.

A second MCP server is a second thing for the 2.x port (#99, #109) to carry.

## Rejected

**A hook script that posts the transcript.** It would recover the prose
between tool calls and the token counts. It also needs a credential inside
the sandbox, a file every workspace must carry and keep current, and a
parser for a transcript format that is not a contract. Worth revisiting if
the missing prose matters in use.

**Syncing the wiki into the session as files.** The session's own tools are
faster than a round trip per read. Every write would then be a push that can
conflict, outside any savepoint until it lands.

## Note on verification

Measured: hooks firing in a cloud session, and production's `/healthz`
answering through that session's proxy. Read from the documentation and not
run: `mcp_tool` hooks, their substitution syntax, which events accept them,
`last_assistant_message`, the 10,000-character cap, and that a repository's
`.mcp.json` loads in a cloud session. Not established at all: whether an
`.mcp.json` server can authenticate from a cloud session with a Cloudflare
service token, which needs either two headers from environment variables or
Access's single-header setting; and whether a `PreToolUse` hook may rewrite
an MCP tool's input, which would tie a call to its session exactly. The
first of those decides whether the cloud path works and should be tried
before anything is built.

## Amendments

### Plugin hooks fire in plain chat, so the client is a plugin

Reported by the owner after this was written, from a test in a claude.ai
chat with a plugin whose five `command` hooks only record that they ran
(`SessionStart`, `UserPromptSubmit`, `Stop`, and `PreToolUse` and
`PostToolUse` on `Bash`). Not observed from this repository, and which of
the five fired there was not said.

It moves the client from a repository's settings to a plugin, as the
Decision now reads, and makes chat the main surface instead of a cloud
coding session. What it does not settle, for chat: whether an `mcp_tool`
hook runs, whether a plugin's bundled MCP server connects or a claude.ai
connector must be named instead, and whether a `command` hook there can
reach this app over HTTPS, which is the fallback if the first two fail. A
plugin's server registers as `plugin:<plugin>:<server>` and its tools as
`mcp__plugin_<plugin>_<server>__<tool>`, so the hooks and the instructions
name those. If a connector is what works in chat, Managed OAuth
(`MCP_OAUTH_EMAILS`, ADR 0014) already gives each person their own identity
there and `BRIDGE_CLIENTS` is only for sessions that cannot use it.
