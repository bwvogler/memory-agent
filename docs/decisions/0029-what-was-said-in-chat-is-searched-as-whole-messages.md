# 0029 — What was said in chat is searched as whole messages, by wording, from inside a chat

**Status:** accepted

## Context

The wiki is the memory the household keeps on purpose, and
`mcp__wiki__search` ranks it (ADR 0020). The conversations are the other
memory: everything said to the agent, durable in `conversation_events` since
ADR 0017, and searchable by nothing. "What did we decide about the boiler"
had one answer if someone had filed it and none if they had not, and a person
could only scroll.

ADR 0017 listed full-text search over `conversation_events` as backlog, and
`img-ucm` proposed it as a Postgres FTS index over the rows where `kind` is
`text`, `text_delta` or `user_message`. The prompt for building it now was
Hermes Agent, whose `session_search` tool runs full-text search over stored
messages and hands the agent the surrounding exchange.

**The index `img-ucm` describes would not find most of what was said.** A
reply is stored one `text_delta` per token, because that is what makes a
reload replay the stream. So no row holds a sentence, and a word the model
streamed as `boi` then `ler` is in no row at all. A message has to be put
back together before anything can rank it.

## Decision

**A derived table of whole messages, ranked by wording, and two tools that
only a turn inside a chat is given.**

`conversation_passages` holds one row per message: a person's
`user_message`, or a turn's reply rebuilt by joining its deltas in order.
Whatever else the turn did between two stretches of prose (a tool call, a
thought, a subagent) becomes a paragraph break; a message someone sent into
the running turn ends the stretch, so a chat read back still alternates the
way it happened. A long message is cut on paragraphs at 1,500 characters.
`chat_search.build_passages` does this and is pure.

**Only a turn that has ended is indexed.** `conversation_index_state` keeps a
mark per chat, and a pass never moves it into a turn that may still be
running. Only the turn that spoke last can be: a conversation has one turn at
a time, and a message sent meanwhile joins it. So a passage is written once
and never revised, and there is no half of a reply in the index to correct.
A turn that never got its terminal event is indexed once another has started
after it. The pass runs detached after every conversation turn and once at
startup, which is also the first deploy's backfill.

**Every search term is optional, and a passage holding all of them comes
first.** A question asked in passing names words the passage never used, and
AND-ing them (what `websearch_to_tsquery` does, and what the wiki's lexical
half does with a dense half beside it) finds nothing. The first three matches
from each chat are ranked ahead of any chat's fourth, so one long
conversation does not push the others off the page, but the rest still
follow: a household that keeps a single chat has nowhere else for its matches
to be. For the same reason the chat being searched from is not left out, only
marked.

**`mcp__chats__search` ranks and `mcp__chats__read` shows the passages either
side of one.** Both are allowlisted, since they read what any household
member can already open. Every result says it is a record of what was said
then and not a request now, quotes each line, and says when the turn it came
from was later reverted or flagged, read from `turn_outcomes` at query time.
A chat link the agent writes as `/?c=<id>` switches chat in place.

**Reflection and `/mcp` turns get neither tool.** A machine caller was given
four capabilities over the wiki (ADR 0014). What the household said to each
other in passing is not the wiki, and the named subagents, one of which
answers `/mcp`, are not handed the tools either.

## Why the session database, wording only, and its own schema

The passages sit beside the events they are built from, so a deleted chat
takes its passages with it by foreign key and nothing has to notice.

There is no embedding. ADR 0020 sends wiki text to Voyage when a key is set;
doing the same with chat would be a new place household conversation goes,
decided by a key someone set for a different reason. Full-text search over
rows this app already holds is not a data-flow change. The cost is that a
query has to share a word with the passage, and the empty result says so.

The tables are not in `session_store.SCHEMA`. That is one statement, and a
search table failing inside it would take conversations and transcripts down
with a feature they do not need, which is the reason ADR 0020 gave for
keeping `kb_chunks` out. `chat_search.start` creates them separately and a
failure turns search off: `/healthz` reports `chat_search.state` as `ready`,
`unconfigured` (no session database) or `unavailable`, not folded into `ok`.

## Consequences

- A passage is not revised, so nothing here removes one. A turn that was
  reverted stays findable, with a note. Deleting a chat is the only removal.
- What a person pasted into a message is indexed with the rest of it. What a
  tool returned, a thought, a subagent's words and a hand edit's diff are
  not. Coordinates from `locate_user` were never in the log (ADR 0013).
- Search results are old text handed to the model. A reply that quoted an
  email carries the email's words, and a person's old "delete that page"
  reads like an instruction. The header and the quoting are hygiene; nothing
  here is a guard, and the turn's own guards and savepoint are what bound it.
- A plan's text, a question card's questions and a queued message that was
  cancelled are not indexed. A card's answers and a plan decision are, since
  they arrive as messages.
- The index is English-stemmed, as the wiki's is.
- A turn closed outside `run_turn` (a failure between `begin()` and the
  spawn, or an orphan closed at startup) is indexed by the next pass that
  reads its chat, not at once.
- There is no search box for a person. The tool is the agent's; the route
  from a result to the chat is the link it writes.
- `tsvector` has a one-megabyte ceiling, which the 1,500-character cut keeps
  a pasted wall of text far from.

## What was rejected

- **An index on `conversation_events` itself.** Above: the rows are tokens.
- **Aggregating the deltas at query time**, with no table. It works at this
  size and gets slower with every turn, and there is no index to build over
  an aggregate.
- **Summarising the hits with a model**, as some descriptions of Hermes have
  it. A second model call per search, and a summary is one more thing that
  can be wrong about what was said. The agent reads the passages.
- **Leaving the current chat out.** It was built that way first. A household
  with one long chat would then search nothing, and most of that chat is
  long out of the model's context.

## Note on verification

Measured, in the container tier against the stack's real Postgres: the
schema is accepted and safe to create twice; a word appended as two
`text_delta` rows is found in the reply and highlighted; a query with a term
no passage holds still returns the passages holding the others, and the one
holding every term is first; a chat's fourth and fifth matches rank behind
another chat's only, weaker one; date bounds; a query of nothing but
stopwords and an empty query return nothing without an error; a running
turn is not indexed and is indexed whole once it ends; the mark does not
move backwards; deleting a chat removes its passages. A second test posts a
message to the running app and finds it through a fresh connection, which is
the only check that the app itself indexes at the end of a turn.

Mutation-checked: nine changes to `build_passages`, the pass, the renderer
and the option builder each fail a fast test, and three to the query and the
delta join (every term required, no per-chat ordering, a space between
deltas) each fail the container test.

By hand, on the same stack: two chats written straight to the log were not
found, the app was restarted, and both were found with nothing else having
indexed them, which is the startup pass. In a headless browser, on desktop
and with a phone profile, a reply's `/?c=<id>` link switched chat in place
and kept what was typed in the composer, and a wiki link beside it was left
alone.

Not measured: no model has called either tool. Whether the agent reaches for
them at the right moments, and whether the "record, not a request" framing
holds against a message that looks like an instruction, is unknown. Both
tools are deferred behind tool search like every in-process server's
(ADR 0021), and the prompt naming them is the same mechanism
`mcp__wiki__search` relies on, but it was not exercised here. The backfill
has not been run against production's history, where one pass reads each
chat's whole log.
