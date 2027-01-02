# 0034 — An outside chat may write the wiki, and each stretch of writing is a turn of ours

**Status:** accepted

## Context

ADR 0033 lets a chat held on claude.ai or in Claude Code read the wiki, the
tasks and past chats, and logs its turns here as a record. It writes nothing:
the reads run no turn, and a logged chat had no Revert "since it wrote nothing
here".

The wish behind it was wider: do the household's wiki work from a
subscription chat, because every deployed turn is billed to
`ANTHROPIC_API_KEY`. Reading and logging cover asking. They do not cover "add
this to the recipes" or "file that", which still needed a deployed turn
(`ingest`), on the key.

Three things found on the way shaped the answer.

- **A chat model that can see a tool will sometimes call it.** 0033 put its
  reads beside `ingest`, `query`, `lint` and `reflect`, each of which starts
  a paid agent turn.
- **Whether a plugin's hooks run depends on the Claude account.** A canary
  plugin's hooks ran on an organisation's account, in the desktop app and on
  a phone, and not at all on a personal one, which loaded the same plugin's
  skill both times. The owner's decision: build on hooks, and accept a
  fallback without them that does less.
- **A plugin cannot ask for its server's address in a chat.** The plugin
  format has `userConfig` for that and only Claude Code prompts for it.

## Decision

**A second MCP endpoint, `/mcp/chat`, carries everything a chat elsewhere
needs and none of the four tools that start a paid turn. It adds write tools
for a person signed in as themselves, and the app takes a turn of its own
around each stretch of writing. A plugin, built per household from source in
this repository, points at it and logs the chat with hooks.**

**The endpoint.** `app/mcp_chat.py` is a second `FastMCP`, mounted ahead of
`/mcp` because mounts match by prefix. 0033's reads and `log_turn` moved to
it, so `/mcp` is back to `ingest`, `query`, `lint` and `reflect`. A plugin
cannot hide a tool on a server it connects to and a server cannot tell a
plugin from any other client, so the split is a path. The gate is unchanged:
the same header, `MCP_OAUTH_EMAILS` and `MCP_CLIENT_IDS`.

**The tools mirror the deployed agent's**, so a skill written for it reads
nearly the same from outside: `wiki_read`, `wiki_list`, `wiki_grep` for
`Read`, `Glob`, `Grep`; `wiki_write` and `wiki_edit` for `Write` and `Edit`;
`wiki_search`, the `tasks_*` and `chats_*` tools for the in-process ones.
`wiki_read` also reads an image skill's files under `image-skills/<name>/`,
which are not in the wiki.

**The write tools.** `wiki_write` (a whole page; an existing one needs
`replace`), `wiki_edit` (an exact replacement, as `Edit`), and `tasks_add`,
`tasks_update`, `tasks_note`. Markdown pages only, no path component starting
with a dot, and the path resolved and checked for containment
(`kb.resolve_kb_path`). No delete and no move. A service token gets none of
them, told apart by the token's subject as 0033 does for chats. The task
tools open no turn: the ledger is outside every savepoint, so there is
nothing for a turn to make undoable.

**A write opens a turn here, and that turn is what Revert undoes**
(`app/outside_writes.py`). The first wiki write in a chat calls
`Registry.begin`, takes a savepoint and writes a `conversation_turns` row of
kind `outside`; later writes from the same person join it. Six rules:

1. *No savepoint, no write.* A deployed turn answers anyway when its
   savepoint fails. Here nothing else bounds the model, which this app did
   not choose or prompt, so the write is refused.
2. *Someone else's turn is not written into.* A busy instance is a refusal
   naming who holds it. Savepoints are the whole workspace, so a write
   during another turn would be undone with it.
3. *The turn is the logged one.* Where hooks run, `UserPromptSubmit` has
   already logged this turn's message, which `outside_turns` holds until the
   reply. The write turn takes **that turn's id**, so the savepoint, the row
   a revert reads and the logged events are one turn, and the reply's
   `turn_done` carries `wrote` with the write's tool lines before it.
4. *A write that would be refused opens nothing.* The path, the existing
   page and the text to replace are checked before the instance is taken.
5. *It ends at the reply, or by the wall clock.* `log_turn` with the reply
   ends it. Otherwise `OUTSIDE_WRITE_IDLE_SECONDS` (120) after the last
   write, compared against `time.time()` and not slept, because a suspended
   machine ticks no timer and a chat left open must not hold the wiki.
   More writing after that is a second turn with its own savepoint.
6. *What was written is shown even when nothing was said.* A turn with no
   logged message is written whole, when it ends, to a chat per person
   titled "Written from Claude (chat not logged)", with its tool lines and a
   Revert.

This is the exception 0033 has to grow. It kept logged turns out of
`conversation_turns` so a revert would not claim to undo what was said on
claude.ai. A turn that wrote is exactly what a revert must name, so the row
exists for those turns and only those. Still no row in `turn_outcomes`, no
signal and no reflection: nobody here saw how the turn went, and a
reflection is a paid turn. So Flag is refused on such a turn and a Revert of
one files no signal bead.

**Hooks are the mechanism, and the fallback is inferior on purpose.**

| | with the plugin's hooks | without |
|---|---|---|
| the session's instructions | sent with the first message | the model is told to call `session_context` |
| the chat | logged, every turn | not logged |
| a write | shown on the message that asked for it | shown alone, in the "not logged" chat |
| Revert | yes | yes |

On an account where hooks do not run, the plugin still installs the server
and a skill whose description sends the model to `session_context`; a plain
connector pointed at `/mcp/chat` gets the same from the server's
`instructions`. Nothing asks a hookless model to log its own turns: it would
log some and not others, and a record with holes reads as a record.

**The instructions ride on the first message, not on `SessionStart`.**
`session_context` returns what a deployed turn is told: how to read and
write here, the household's guide, and the skill listing with the path
`wiki_read` takes for each. It is kept under 9,000 characters, because hook
context over 10,000 reaches the model as a file path. The obvious hook for
it does not work: at launch `SessionStart` fires before a session's MCP
servers are connected, and an `mcp_tool` hook there is an error on every
start (measured, below). So `log_turn`, called by the `UserPromptSubmit`
hook, answers a chat's **first** message with the context as
`additionalContext`, and says nothing on later ones. The plugin keeps a
`SessionStart` hook matched to `compact|clear` only, for when the first
message's copy has just been dropped.

A hook reads a tool's answer as hook output only when it is one JSON object.
So a call that says which hook it is (`hook`) is answered in that shape,
errors as a `systemMessage`, and a call from the model in plain words.

**The plugin is source here, built per household.** `plugin/` holds the
manifest, `.mcp.json` with a placeholder address, three `mcp_tool` hooks and
one skill. `scripts/build_plugin.py --url <address> --out <dir>` writes a
household's copy as a marketplace at the root naming the plugin in a folder
beside it, which is the layout claude.ai accepted for the canary. The
address is the only thing about a household in it, and a test holds that:
the repository it is pushed to is public, and the address opens nothing
without a sign-in on that household's allowlist.

The plugin says `source: "claude"`: one plugin is installed into every
Claude app a person uses and a hook is not told which it is running in.

**Versions, three rules.**

- *The server only adds.* A tool or an argument at `/mcp/chat` is never
  renamed, removed or made required; a change of meaning is a new tool. An
  old plugin keeps working against a new server, which is the direction
  that happens by itself.
- *The plugin says which contract it was built for.* Each hook sends
  `contract`, an integer (`mcp_chat.PLUGIN_CONTRACT`). Below
  `MIN_PLUGIN_CONTRACT` the session is told to update the plugin and the
  tools still answer. It is not the manifest's `version`, which is the
  app's commit so an installed copy sees a new build as an update.
- *A test holds the two together.* `tests/test_plugin.py` reads
  `plugin/hooks/hooks.json` and fails if a hook names a tool `/mcp/chat`
  does not serve, sends an argument the tool does not take, or names the
  server any way but `plugin:<plugin>:<server>`.

## Consequences

A model this app did not choose writes to the household's wiki. Hand-written
guards do less for it than for a deployed turn: there is no shell, so ADR
0007's append hazard cannot arise, but the deferred-work check has no `Stop`
to hang on, and the model may ignore a `GUIDE.md`. What bounds a bad write
is the savepoint and the Revert, which is why rule 1 refuses without one and
why this change also had to fix Revert (the amendment in ADR 0003).

An outside write holds the instance for up to the idle bound after its last
write. A message sent in the household's app during that time is queued
behind it, as behind any turn, and is told who is writing from another
Claude app.

A busy instance refuses the write and the model has to say so and try again.
A reflection is not paused for it, as it is for a message typed in the app.

The related-pages note is not put in front of an outside message, and hand
edits since the last message are not reported to it.

A write is attributed to whoever signed in and lands in a wiki everyone
reads. 0033's point about which account to install on applies with more
weight once the chat can write.

The plan card, the question card, `ask_user`, `locate_user`, schedules and
the household's Google account stay with deployed turns.

## Not built

Each is an issue on this repository:

- a plugin repository per household, created with the household and pushed
  by the deploy after its health check, so an update is a push and the
  plugin never runs ahead of its server. Until then a built plugin is
  pushed by hand or uploaded as a zip (#144);
- the app saying how to install it (the repository's address, a copy button
  and the three steps), since no link that installs a plugin is documented
  (#145);
- delete and move tools (#146);
- pausing a reflection for an outside write, and the related-pages and
  hand-edit notes on an outside message (#147).

## Rejected

**A subscription token in the deployed Agent SDK.** One environment variable
and no code. Anthropic's published position is that products on the Agent
SDK use API keys, and this app serves a household.

**Holding the instance from the prompt to the reply.** Simpler, and it
wedges everyone behind a chat someone left open.

**One public plugin that asks for the address.** `userConfig` prompts only
in Claude Code; chat ignores a server whose address uses it.

**A private plugin repository.** To add one on claude.ai the person adding
it connects their own GitHub account and gives the Claude GitHub App access
to the repository, so every member of a household would need a GitHub
account with access to it.

**Asking a hookless model to log its own turns.** See above.

## Note on verification

**Run here, with Claude Code 2.1.358, the plugin built by
`scripts/build_plugin.py`, a stand-in Messages API and the real image with
its real Postgres and mount.** One prompt: the `UserPromptSubmit` hook
logged the message and its answer reached the model as context (the guide,
the skills and the chat's id were in the model's first request); the model
called `wiki_write` with that id; the `Stop` hook logged the reply. In a
headless browser the logged chat showed the message, one write step, the
reply, "Logged from Claude" and a Revert button; clicking it removed the
page. With no plugin and only the server connected, the server's
`instructions` were in the model's request, the write held the instance,
and eight seconds after it (the bound set short for the run) the turn ended
and appeared in the "not logged" chat with a Revert.

**Measured in that run and not assumed:** a plugin's server is named
`plugin:household-wiki:wiki` in a hook and its tools
`mcp__plugin_household-wiki_wiki__*`; `${session_id}`, `${prompt_id}`,
`${prompt}` and `${last_assistant_message}` are filled in; a JSON object
returned as a tool's text is taken as hook output; and a `SessionStart`
`mcp_tool` hook at startup fails with "mcp_tool hooks are not available for
the 'SessionStart' hook event (no MCP client context)". Whether it runs
after a compaction or a `/clear`, as the hooks reference says, was not
tried.

**The first such run is how the Revert defect was found**: the page the
reverted turn had created was still there.

**Fast tier:** `tests/test_outside_writes.py` (real Postgres, a directory
for the wiki) holds the six rules, and `tests/test_plugin.py` the plugin to
the server.

**Tried by the owner on 2026-12-31** with a canary plugin: hooks follow the
account, as above, and a marketplace at a repository's root naming a plugin
in a folder beside it is accepted by claude.ai.

**Not tried, and each needs the owner's accounts after a deploy (#148):** an
`mcp_tool` hook calling this server from claude.ai, which is the whole of
logging there; Managed OAuth discovery at the `/mcp/chat` path; whether
claude.ai fills `${prompt_id}` (`log_turn` works without it, by matching a
reply to the message still waiting); whether a push reaches an installed
plugin; and whether a real model follows the server's `instructions`. The
container tier was not run here, since this sandbox cannot build the image
unmodified; CI runs it.

Read from the documentation only, on 2026-12-31: that `userConfig` prompts
only in Claude Code, how a private repository is added on claude.ai, and
the 10,000-character cap on hook output.

## Amendment: the prompt hook's answer carries the related-pages note

Consequences said the related-pages note is not put in front of an outside
message, and #147 listed it as not built. It is built, before the first
deploy, because it is the omission most likely to change what such a chat
writes: a model that is not shown the page the wiki already has writes a
second one, and "search before you write" is the instruction `app/related.py`
exists because a model skips.

**The plugin's `UserPromptSubmit` hook already carries every message here to
be logged, and its answer already carries text to the model, so the note
rides on that answer.** `related.find_outside` runs the rule a turn of ours
gets (`related.select`, unchanged), and `log_turn` puts the note in
`additionalContext`, behind the session's instructions on a chat's first
message. The two share the cap on a hook's output, and it is the
instructions that give way (`context_for(limit=...)`), since the note is a
few lines and the guide says where the rest of it is.

What differs from a turn of ours, each for a reason:

- **Paths are the ones `wiki_read` takes**, and the closing line names this
  server's tools. That model has no mount, so an absolute path under the
  workspace root is one nothing it holds can open.
- **The event is kept with the held message** (`outside_turns.related`) and
  logged with the turn, straight after its `user_message`, because an
  outside turn is written whole. "Once per chat" is therefore read from the
  log and from the chat's messages still waiting for a reply.
- **It is written when the hook is answered.** For a turn of ours the event
  waits until the message is handed to the model. Nothing tells this app
  whether a hook's answer reached that model, so a hook that timed out on
  its side uses the pages up without showing them.
- **A message sent twice is searched for once.** The second lookup would
  find its own pages used up and offer nothing in their place.
- **Only a hook sending a message without its reply is answered with one.**
  A model logging for itself did not ask for a note in a tool result, and a
  turn sent whole is over.
- **`GET /api/related` counts these lookups and not their reading.** Nothing
  reports what that model read, so their pages are `unwatched`; counted as
  offered and unread they would drag down the one figure that says the note
  is used.

What it costs. It exists only where hooks run, so the account that has
none still depends on the model searching. With `VOYAGE_API_KEY` set, the
text of a message typed in another Claude app is sent to Voyage to be
embedded, as a message typed here already is: a third place that text goes,
after that app and the household's log. And a note is in that app's
transcript, not ours: after it compacts, the pages may be gone from the
model's context and are still not offered again, as in a chat held here.

Still not built, and still #147: the hand-edit note, and pausing a
reflection for an outside write.

**Measured** with Claude Code 2.1.358, the built plugin, a stand-in model
and the real image with no embedding key: one session wrote a page; a second
session's message sharing four words with it reached the model with the note
naming that page and its folder's guide, the turn was logged with a
`related` event marked `outside`, the chat drew in the web app as before,
and `/api/related` counted the lookups as `unwatched`. **Not tried:** with
embeddings on, from claude.ai, and whether a real model goes on to read the
pages it is pointed at.

## Amendment: what the first review found (#151)

The pull request was reviewed before it merged, by a reader that had not
written it. Six findings, none of which let a write skip its savepoint, and
five changes.

**A write whose reply never comes is shown within the hour, not after a day
and a restart.** Rule 5 ended a stretch on the clock and kept its tool lines
in memory for the reply to log. If the reply never came (the answer was
interrupted, the app closed, the `Stop` hook failed) the page was in the
wiki, its turn had a savepoint, and no chat showed it and no button
reverted it, until that chat was answered again or a startup found the
message a day old. ADR 0033 accepted that day for what was said. It was
never accepted for what was written, and this record said such a write is
shown. Now `outside_writes.settle_written` logs such a turn as unanswered,
with its lines, once its message is older than the match window
(`REPLY_WINDOW_SECONDS`, the hour after which no write can join the turn
anyway). It is looked for every half minute while there is one to look for,
and asked of the store, so a turn an earlier process left is found too.
What that costs: a reply that arrives more than an hour after its message
is refused as already logged without one, where before it had a day. Within
the hour the write is still unshown, and undone only by reverting an
earlier turn. A shorter wait was the alternative, and it would have cut the
reply off a long agentic turn, which is the common case; the missing reply
is the rare one.

**Not changed, and said:** a write from a session that logs nothing, made
with no `chat` within an hour of an unanswered message the same person sent
from a session that does log, still takes that message's turn. Nothing in
the call tells the two sessions apart. It is now shown in that chat within
the hour, where before it was hidden with it.

**Later writing in a turn says what it is, and the reply ends it.** A turn
that wrote, went quiet past the idle bound and wrote again got its second
stretch logged under the stand-in for a chat that is not logged, inside the
chat that is. It has its own words now. And the reply did not end that
second stretch, so the instance stayed held until the clock ran out again;
it does now, and the stretch is logged behind the turn it follows so the
chat reads in order. Only a reply does this: a turn written off as
unanswered ends nothing that is still writing. When the clock ends the
later stretch before the reply comes, it is logged at once, which puts it
ahead of a turn still waiting for its reply: the second page is shown above
the first. Its words therefore name no position. Holding it back until its
turn is logged would keep it in memory, where a restart loses it, and a
write nobody is shown is the worse of the two.

**A refused write is not listed by Revert.** Rule 1 refuses a write with no
savepoint, but the failure stayed in the list a revert reads to name turns
that ran without one, so each refusal became a turn to confirm undoing that
had changed no page. `kb.forget_failed_savepoint` takes it back out;
`/healthz` still counts the failure.

**`wiki_read` gives the file, not the store's columns.** It printed
frontmatter as bare lines with no fences, and lists and booleans as Python
spelled them. `wiki_edit` matches against the file on the mount and
`wiki_write` replaces the whole file, so text copied from that could not be
matched, and a page sent back from it lost its frontmatter (`headers` is
full-replace). It now reads the mount, as the household agent's Read does,
and lays the store's copy out as a file only when the mount is away. The
mount still flattens nested frontmatter, for this model as for ours.

The sixth was the pull request's own description, which said the schema
alters nothing existing; `conversations` gains two nullable columns. An
image from before them cannot tell a logged chat from one held here, so
after a rollback such a chat is listed as an ordinary one.

Each change has a test that fails without it, and so do the two places
that start the look for an overdue reply and the filter that keeps it off a
turn still writing: the second review found the suite passed with all three
removed. Nothing here was run against a real mount or a real session.

## Amendment: any household member may sign in at `/mcp/chat`

This record kept `/mcp`'s gate for the new path: a person had to be on
`MCP_OAUTH_EMAILS` as well as in the household. Nobody decided that for this
surface; it came with the code. The owner met it on the first deploy, looking
for the setting in the deployment repository, where nothing sets it, and
asked why membership was not enough.

It is enough. ADR 0014 made that list because every tool on `/mcp` starts a
turn that is paid for and that nobody is watching, which is a larger grant
than opening the web app. No tool here starts a paid one, a person is in the
chat, and a write has a savepoint and a Revert button. A member can already
read, edit and chat in the web app, so the second list protected nothing and
failed after the sign-in, where a Claude app says only that it could not
connect.

**So `/mcp/chat` asks what the web app asks**, `auth.verify()`'s allowlist,
and nothing more; the household module already fills that from a household's
members. `/mcp` is unchanged. The cookie is still refused on both.

**What this rests on: no tool here starts a paid agent turn.** One that did
would need the list back. The turn a wiki write takes is not one: it holds
the instance and a savepoint, and runs no model. A service token is treated as before, which is to say it may
read the wiki and is refused the chats and every write.

Considered and left: setting `MCP_OAUTH_EMAILS` from a household's members in
Terraform. It would have given everyone the paid tools in order to give them
the free ones.

Tested with a stubbed `auth.verify`, through both paths as `app/main.py`
mounts them: the review found the first tests passed with the two gates
swapped there. A real sign-in at this path is still to be seen (#148).

## Amendment: `/mcp/chat` serves household tables and public sites

The first version left them out and did not say so. The owner asked for the
same reach into the database as the household's own agent has, found out from
a chat that answered "I don't have the table or site tools", and had been
told nothing about it here either: "Not built" above does not list them.

**They are the same tools, called, not copied.** `tables.tools_for` and
`sites.tools_for` hand out the tools the deployed agent gets;
`app/outside_data.py` calls the one of the same name as the person signed in.
`mcp__tables__run` there is `tables_run` here. A test holds the two sets, and
their arguments, equal, so a tool added there and forgotten here fails
instead of going missing again.

**They take no turn of ours, unlike a wiki write.** That turn exists because
a savepoint is a wiki write's only undo. A table change is copied before it
runs and undone alone (ADR 0032), a savepoint would not cover it, and a site
draft replaces nothing. So neither holds the instance or is refused because
someone else's turn is running, which is how a person's own edit in the
Tables view already behaves.

**What bounds a model that is not ours is what bounds ours**: the database
role the SQL runs as, and that only a person's click publishes. A request to
publish made from here waits on the site's page in the household's app, where
the review was already drawn for a request made without a chat. No tool here
approves, publishes or unpublishes. Changes need a person signed in as
themselves; a service token may read, as it may read the wiki.

**Two edits of one site can now overlap, which a turn used to prevent.** So
an edit says which draft it was made from, and a request to publish which one
it is for, and both are refused if a newer one has been saved since
(`sitestore._lock_newest`). Before that, two chats editing at once were both
told "saved" and the first one's change was missing from the newest draft.

**A tool is listed only where the household has the feature**, asked at the
time a client lists them. That is a tool appearing later, which the rule
against renaming or removing allows. One called while it is off says so,
since a client may hold an older list.

**The household's guide gives way before the skill listing does.** The text
about tables and sites shares a capped answer with both, and with it a long
guide pushed the `tables` and `sites` skills off the end of the listing that
makes them reachable. The guide is cut first now, down to `GUIDE_MIN_CHARS`,
since the same text names the path it can be read at.

Left out: a change made from a logged chat is not drawn in that chat, where
the deployed agent's is a card with an Undo. It is in the Tables view's
history under the person's name, with its Undo (#153).

Run against a real Postgres through this server's own tools, with the roles
as shipped: a table made, a site drafted on it, a request waiting, the site
unreachable until approved and served after. Not run: any of it from a real
Claude app, and production has sites off.
