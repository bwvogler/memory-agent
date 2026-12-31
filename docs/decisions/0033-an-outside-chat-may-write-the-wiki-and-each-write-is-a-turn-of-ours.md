# 0033 — An outside chat may write the wiki, and each stretch of writing is a turn of ours

**Status:** proposed

## Context

ADR 0032 (on `brian/outside-chats-over-mcp`, not yet merged) lets a chat held
on claude.ai or in Claude Code read the wiki, the tasks and past chats over
`/mcp`, and logs its turns here as a record. It writes nothing: the reads run
no turn, and a logged chat has no Revert "since it wrote nothing here".

The wish behind it was wider: do the household's wiki work from a
subscription chat, because every deployed turn is billed to
`ANTHROPIC_API_KEY`. Reading and logging cover asking. They do not cover
"add this to the recipes" or "file that", which still need a deployed turn
(`ingest`), on the key.

This was first drafted as its own surface before that branch was seen: a
second MCP server, service tokens per person, and its own record of turns.
0032 settles each of those better and with measurements: one `/mcp`, the
person's own sign-in through Managed OAuth, a derived chat id, `mcp_tool`
hooks run end to end in Claude Code, and `outside_turns`. What is left to
decide is writing.

## Decision

**Add write tools for a person signed in as themselves, make the app take a
turn of its own around them, and serve them with 0032's tools from an
endpoint of their own, which a plugin built per household points at.**

**A second endpoint, `/mcp/chat`.** `/mcp` keeps `ingest`, `query`, `lint`
and `reflect`, each of which starts a deployed turn on the key. A chat model
that can see those will sometimes call them, and a plugin cannot hide tools
on a server it connects to, so the split is made here: `/mcp/chat` carries
0032's reads and `log_turn`, the tools below, and none of the four. That
moves 0032's tools off `/mcp`, which is cheaper before its branch merges
than after. The gate is unchanged: `MCP_OAUTH_EMAILS` and the person's own
sign-in. A server cannot tell a plugin from any other client, so "only in
the plugin" means "only at this path".

**The tools mirror the deployed agent's.** Same job, and the same argument
names where one exists, so a skill's instructions read the same from either
side: `wiki_read`, `wiki_list` and `wiki_grep` for `Read`, `Glob` and
`Grep`; `wiki_search` for `mcp__wiki__search`; the `tasks_*` and `chats_*`
tools for theirs.

**The write tools.** `wiki_write` (a whole file), `wiki_edit` (a replacement in
one, done here as read, modify, write), and `tasks_add`, `tasks_update` and
`tasks_note`. Paths go through `kb.resolve_kb_path`. No delete and no move:
the deployed agent has neither without a permission card. A service token
gets none of them, told apart by the token's subject as 0032 does for chats.

**A write opens a turn here, and that turn is what Revert undoes.** The
first write in an outside chat calls `Registry.begin`, takes a savepoint and
writes a `conversation_turns` row of kind `outside`. Later writes from the
same chat join it. It ends when `log_turn` reports that chat's reply, or
after `OUTSIDE_WRITE_IDLE_SECONDS` with no write, whichever is first, and
then reindexes. A busy instance is a refusal naming who holds it, as `/mcp`
answers today. Reads never wait.

This is the exception 0032 has to grow. It kept logged turns out of
`conversation_turns` so a revert would not claim to undo what was said on
claude.ai. A turn that wrote is exactly what a revert must name, so the row
exists for those turns and only those, carrying the savepoint. The logged
chat shows the write lines and a Revert on that turn; it is still not
answerable from here.

**The hold is short on purpose.** An outside chat can sit for an hour between
a write and its reply. Holding from the first write to the reply would wedge
the household behind a tab someone left open, so the idle bound is minutes,
and a write after it opens a second turn with its own savepoint.

The host suspends the machine when no request has come for a while, and a
call to `/mcp/chat` wakes it as any request does. A suspended machine ticks
no timer, so the idle bound is read off the wall clock and checked when the
next request arrives, as the pools' idle expiry is, and not left to a sleep
that froze with the machine.

**No row in `turn_outcomes`, and no reflection.** As in 0032: nobody here saw
how the turn went, and a reflection is a deployed turn on the key. A person's
Revert files its bead as any revert does.

**The instructions come with the session.** A `session_context` tool, called
by a `SessionStart` hook where one runs and by the model otherwise, returns
what a deployed turn is told: the guide, the skill listing, where folder
guides are, the ledger rule. Hook context is capped at 10,000 characters, so
it points at `wiki_read` for anything longer. `wiki_read` also reads an image
skill's files, which are not in the wiki.

**The plugin is source here, and each household gets a repository of its
own that the deploy keeps current.** `plugin/` in this repository holds the
manifest, `hooks/hooks.json` and `.mcp.json` with a placeholder where the
server's address goes. `scripts/build_plugin.py` takes a household's URL and
writes the plugin with the address and the version filled in. It cannot be
one public plugin that asks for the address: the format has `userConfig`
for that, and it is a Claude Code feature. Chat ignores an MCP server whose
URL holds `${user_config.*}`, and Cowork does not prompt.

So the built plugin is pushed to a repository per household, which is a
marketplace holding that one plugin, and a person adds that repository once.
After that an update is a push: a marketplace added from claude.ai follows
its source. `deploy/bin/deploy_household.sh` builds and pushes after the
app's own deploy has passed its health check, and only when the output
differs from what the repository holds, so the plugin never runs ahead of
the server it calls. The household module creates the repository, as it
creates everything else a household has, and removing a household removes
it. One repository per household and not one per operator listing several:
a household's members are then given access to their own and no other, and
the layout is the plain one, a marketplace at the root naming a plugin
beside it. An uploaded zip stays possible and is nobody's routine.

Public by default. A private one was the first choice and does not work as
well: to add a private repository on claude.ai, the person adding it
connects their own GitHub account and gives the Claude GitHub App access to
the repository, so every member of a household would need a GitHub account
with access to it. What a public one publishes is the hostname, which is
useless without a sign-in on `MCP_OAUTH_EMAILS`, and nothing else: the
build puts no name, email or wiki text in it, and a test holds that.
Private stays the operator's choice per household, for one whose members
all have GitHub.

**The app says how to install it.** The deploy passes the repository's
address as `PLUGIN_REPO`, as it passes `APP_COMMIT`, and the page offers
"Use from Claude": the address with a copy button and the three steps
(Customize, Plugins, Add marketplace). Not a link that installs: no such
link is documented. Unset, the entry is not drawn.

**The plugin holds as little as possible, so most changes need no new
plugin.** The address, three hooks (`SessionStart`, `UserPromptSubmit`,
`Stop`) and nothing else. Instructions, the skill listing and every tool
description come from the server, so they ship with a deploy.

**Hooks are an addition, and the server's own instructions are the
mechanism.** Whether a plugin's hooks run turned out to depend on the Claude
account (see the note on verification), and the account they did not run on
is the kind a household would use. So nothing may depend on a hook. The MCP
server's `instructions`, which a client hands the model when it connects,
say to call `session_context` before the first wiki tool and `log_turn`
with the reply at the end of a turn that used one; `session_context`
repeats the second. Where hooks run they do both without being asked, and
`log_turn` takes the same turn twice without logging it twice. Where they
do not, a turn the model forgets to log is missing from the record, and a
write turn it forgets to close ends on the idle bound, which is what that
bound is for. On such an account the plugin adds nothing a connector
pointed at `/mcp/chat` would not, and that is a supported way to use it.

**Versions, three rules.**

- *The server only adds.* A tool or an argument at `/mcp/chat` is never
  renamed or removed in place; a change of meaning is a new tool. An old
  plugin keeps working against a new server, which is the direction that
  happens by itself, since a merge deploys and nobody re-uploads a zip.
- *The plugin says which contract it was built for.* The build writes an
  integer, `PLUGIN_CONTRACT`, as a literal into each hook's input, and
  `session_context` and `log_turn` take it. It is not the manifest's
  `version`: a marketplace added from claude.ai uses the version claude.ai
  records and does not read the manifest. Below the server's minimum,
  `session_context` says to update the plugin, in the context the model
  reads, and the tools still answer. A call with no number at all is a model
  calling the tool itself, and is served.
- *A test holds the two together.* The fast tier reads `plugin/hooks/
  hooks.json` and fails if a hook names a tool `/mcp/chat` does not serve or
  an input the tool does not take, as `REQUIRED_CHECKS` is held to `ci.yml`.
  The manifest's `version` is the app's commit, written by the build, so
  Claude Code sees a new build as an update.

## Consequences

The operator's repository gains a credential that can push to each
household's plugin repository, and the deploy a step that can fail after
the app is already up. That step failing fails the run and leaves the old
plugin in place, which the server still serves, by the first version rule.

Adding the plugin does not connect it. On claude.ai a plugin's remote server
works once it is connected under Connectors, and on a work account an owner
decides whether members may add plugins at all.

Hand-written guards do less here than for a deployed turn. There is no shell,
so ADR 0007's append hazard cannot arise, and the deferred-work check has no
`Stop` to hang on. The model outside is not one this app chose or prompted
beyond `session_context`, and it may ignore a `GUIDE.md`. What bounds a bad
write is the savepoint and the Revert.

What a chat's reply said between its tool calls is still not logged: `Stop`
reports the last message only.

The plan card, the question card, `ask_user`, `locate_user`, schedules and
the household's Google account stay with deployed turns.

A write is attributed to whoever signed in, and lands in a wiki everyone
reads. 0032's point about which account to install on applies with more
weight once the chat can write.

## Rejected

**A subscription token in the deployed Agent SDK.** One environment variable
and no code. Anthropic's published position is that products on the Agent SDK
use API keys, and this app serves a household.

**Holding the instance from the prompt.** Simpler, and it wedges everyone
behind an idle chat.

## Note on verification

Nothing here is built or run. Taken from 0032's own measurements, not
repeated: `mcp_tool` hooks on `UserPromptSubmit` and `Stop` in Claude Code
2.1.358 reaching `/mcp`. Reported by the owner from a claude.ai chat: plugin
`command` hooks fire there, all five kinds tried. Still unknown, as 0032
says: whether a claude.ai hook may call a connector, which decides whether
`session_context` and `log_turn` run by themselves there or the model has to
be asked to call them. Read from the documentation only: that `SessionStart`
accepts an `mcp_tool` hook, and the 10,000-character cap.

Also read from the documentation only, on 2026-12-31, and none of it tried:
that chat and Cowork install a plugin from an uploaded zip or a git
repository added as a marketplace; that a marketplace may list a plugin by a
relative path or a `git-subdir` source, stated for Claude Code and for an
organisation's sync and not for a marketplace a person adds on claude.ai;
which is why the plugin repository's layout is the simplest one, and it is
still to be tried there;
that `userConfig` prompts only in Claude Code; and how versions are compared.
That adding a private repository needs the adder's own GitHub account is
the overview page's wording; that a member without one therefore cannot is
inferred from it. No price is stated for the Claude GitHub App. Whether
Terraform can add a repository to an App installation on a personal account
was not confirmed, and a public repository does not need it.
The same page says chat ignores plugin hooks "except in the unified Claude
experience", which the owner's test contradicts or falls under. Whether
people on a personal plan may upload a plugin is inferred from the page
naming no restriction.

Tried by the owner on 2026-12-31 with a canary plugin whose hooks only
report that they fired. On an organisation's account its hooks ran in the
desktop app and on a phone. On a personal account they did not run at all,
in a new chat, for the plugin installed from a repository or from an
uploaded zip, and the same account's chats loaded the plugin's skill both
times. So a marketplace at a repository's root naming a plugin in a folder
beside it is accepted, and hooks follow the account, not the app or the
way the plugin was installed. Not tried: a repository-installed plugin's
hooks on the account where hooks run, a push reaching an installed plugin,
and anything through `instructions`.

## Amendments

_None yet._
