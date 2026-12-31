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

**Add write tools to `/mcp`, for a person signed in as themselves, and make
the app take a turn of its own around them.**

**The tools.** `wiki_write` (a whole file), `wiki_edit` (a replacement in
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

**No row in `turn_outcomes`, and no reflection.** As in 0032: nobody here saw
how the turn went, and a reflection is a deployed turn on the key. A person's
Revert files its bead as any revert does.

**The instructions come with the session.** A `session_context` tool, called
by a `SessionStart` hook where one runs and by the model otherwise, returns
what a deployed turn is told: the guide, the skill listing, where folder
guides are, the ledger rule. Hook context is capped at 10,000 characters, so
it points at `wiki_read` for anything longer. `wiki_read` also reads an image
skill's files, which are not in the wiki.

## Consequences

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

## Amendments

_None yet._
