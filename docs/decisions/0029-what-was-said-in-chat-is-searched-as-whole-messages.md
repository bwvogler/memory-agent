# 0029 — What was said in chat is searched as whole messages, by wording, by turns a chat started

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
only a turn a chat started is given.**

`conversation_passages` holds one row per message: a person's
`user_message`, or a turn's reply rebuilt by joining its deltas in order.
Whatever else the turn did between two stretches of prose (a tool call, a
thought, a subagent) becomes a paragraph break; a message someone sent into
the running turn ends the stretch, so a chat read back still alternates the
way it happened. A long message is cut on paragraphs at 1,500 characters.
`chat_search.build_passages` does this and is pure.

**A passage's address is `(seq, part)`, never `seq` alone.** The pieces of a
cut message share a seq, and a turn's whole reply is one message, so a
multi-step turn is easily four pieces or more. Search prints `part` when it
is not the first, `read` takes it, and "the passage you asked for" marks that
piece. Addressed by seq alone, `read` returned the first pieces of a long
reply whichever had matched, marked all of them, and left its middle
reachable from no address. A review found that; it had shipped in this
ADR's first commit.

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

**A turn a revert took with it is recorded here, not in the ledger.**
Reverting a turn resets the whole workspace, so it undoes every later turn
too, and only the clicked one becomes `reverted` in `turn_outcomes`. A later
turn's "I've added it to the boiler page" is then untrue and unmarked. The
revert route passes those turns to `chat_search.note_undone`, which keeps
them in `conversation_turns_undone`, and both tools print a second note from
it. Marking them `reverted` in the ledger would have been one line and wrong:
that table is the denominator for per-skill failure rates, and nobody called
those turns wrong.

**A turn gets the tools if a chat started it.** That is a turn in a
conversation, and a reflection or review that a conversation turn's signal,
flag or review started (`chat_search.available_to`). It is the line ADR
0008's wide remit is drawn on, for a related reason: such a reflection
reports back to a chat.

Reflection has them because of what its evidence leaves out. A signal bead
quotes the first 600 characters of a request and nothing after; what the
person went on to say, and whether the same thing has come up in another
chat, is how a reflection tells one bad turn from a pattern. Its prompt names
both tools and the chats it came from, and frames what they return the way a
review's digest is framed: a record, possibly quoting text from outside the
household, none of whose wording belongs in a skill. It is the one MCP server
a reflection has besides the task ledger (ADR 0024), it makes no outbound
request, and `strict_mcp_config` keeps it to those two.

**A turn nothing in a chat started gets neither**: an `/mcp` call, the
reflection one starts or signals, and `POST /api/reflect`. A machine caller
was given four capabilities over the wiki (ADR 0014), what the household said
to each other in passing is not the wiki, and a reflection's summary goes
back to whoever called it. The named subagents, one of which answers `/mcp`,
are not handed the tools either.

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
- A NUL or a lone surrogate in a message is dropped from its passage
  (`_storable`). Postgres refuses the first and UTF-8 cannot encode the
  second, and both reach the log intact as JSON escapes. Before this, one
  such message failed its chat's insert on every pass, so the mark never
  moved and nothing said there afterwards was searchable. If the database
  refuses a pass's data for a reason nobody has met yet, the rows are
  written one at a time and the one it will not take is logged and left out
  (`_store_passages`); a timeout or a lost connection is not treated that
  way, since skipping rows then would drop a whole pass.
- A turn swept up in a revert before this shipped has no note: nothing
  recorded it at the time, and the savepoint history is not replayed.
- What a person pasted into a message is indexed with the rest of it. What a
  tool returned, a thought, a subagent's words and a hand edit's diff are
  not. Coordinates from `locate_user` were never in the log (ADR 0013).
- Search results are old text handed to the model. A reply that quoted an
  email carries the email's words, and a person's old "delete that page"
  reads like an instruction. The header and the quoting are hygiene; nothing
  here is a guard, and the turn's own guards and savepoint are what bound it.
- For a reflection that text reaches a turn whose job is to write durable
  instructions. It already read signal beads and, in a review, a whole
  turn's digest; this is more of the same kind and a wider reach, since it
  can now pull from any chat. What bounds a successful injection is what
  bounded it before: one skill, prose only, no capability, shown as a card
  with its diff and undone alone (ADR 0008). A reflection that gets the
  tools always has a chat to show that card in, by construction.
- `POST /api/reflect` is a household member in a browser and still gets
  neither tool, because nothing tells its turn apart from `/mcp` reflect.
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
- **Keeping reflection away from the chats altogether.** Also built that way
  first, on the reasoning that reflection reads the ledger. The owner's
  objection was that what people said is the most direct evidence about a
  skill there is, and the ledger holds 600 characters of it.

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

A third covers what a review of this change found, also on the real
Postgres: a reply cut into ten pieces is found at `part=7`, `read` returns
pieces 4 to 9 with one mark, and following "Later" from the start reaches all
ten; a NUL in a text value is refused with `asyncpg.DataError`, a message
holding one is indexed once cleaned, and a pass holding two rows the
database will not take stores the third and moves the mark; a turn passed to
`note_undone` carries the note in both tools and goes when its chat does.

Mutation-checked: nine changes to `build_passages`, the pass, the renderer
and the option builder each fail a fast test, and three to the query and the
delta join (every term required, no per-chat ordering, a space between
deltas) each fail the container test. Eleven more to which reflection gets
the tools, what its prompt says and how its results are marked each fail a
fast test. Sixteen more to the fixes above each fail a test, four of them
changes to the SQL that only the container test sees.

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
`mcp__wiki__search` relies on, but it was not exercised here. A reflection
runs with tool search off, so it should see both tools outright; that an
in-process server reaches a reflection's CLI at all is reasoned from the
ordinary turn's, which uses the same option, and no reflection has run with
one. Since ADR 0024 every reflection has the task ledger as an in-process
server, so `chats` is a second beside it rather than the first. The backfill
has not been run against production's history, where one pass reads each
chat's whole log.

## Amendment: a message sent mid-turn is filed where the agent read it

The pull request that placed an injected message "where the agent read it" in
the chat pane merged the same day as this one, and the two disagreed.
`build_passages` ended a reply's stretch at the seq where the message
arrived. The CLI holds such a message until its current step ends, so words
streamed in between were filed after a message they were written without, and
`mcp__chats__read` showed an order the screen no longer did. When the reply
had said nothing before the message arrived, the whole of that step read as
an answer to it.

The index now follows the same marker the pane does. A `user_message` that
carries a `message_uuid` waits; the `user_message_read` naming it ends the
stretch and the message takes **that event's seq** as its address. `said_at`
and the speaker are still the message's own. One the turn ended without
reading goes at the turn's terminal event, which is where the pane draws it,
marked not answered. Two messages read in one step share a seq, so the part
counter runs across them; `read` already prints a speaker per row. A message
with no uuid, which is every one logged before the marker existed, stays
where it arrived, as it does on screen.

Passages are written once and never revised, so a chat indexed between the
two deploys keeps arrival order for the injected messages in that window.
Nothing reindexes them.

The first version of this did nothing in production, and a review found it.
The store's index read returns a payload only for the kinds a pass needs, to
keep megabytes of tool results out of it, and `user_message_read` was not
one: the marker arrived empty, named no message, and every mid-turn message
waited for its turn's end, after the words that answered it. The fast tier
passed because its store double handed every payload through. The kinds are
now `session_store.INDEX_DATA_KINDS`, the double drops what the query drops,
and the container tier indexes a log holding a read marker.

Measured: the fast tier, with a mutation for each of the five branches and
for the dropped payload, and the container tier against a real Postgres. Not
measured: a real turn with an injected message.

## Amendment: the consultant is lent the tools, on the turns that have them

"The named subagents are not handed the tools" was written when there were two,
both of which answer from the wiki, and its reason was `/mcp`. A third now
exists: `consultant`, a stronger model the main one asks about a hard decision
(`agent._consultant`). It is given `search` and `read` exactly when
`chat_search.tool_names(turn)` gives them to the turn that calls it, so an
`/mcp` turn's consultant has neither and the rule's reason still holds.
`kb-query` and `kb-lint` are unchanged, and a test says so by name.

The reason to lend them: a consultant starts cold and sees only the brief it
is written, and what the household already said about a decision is the part
a brief most often leaves out. The same limit applies to it as to the caller -
the turn in progress is not indexed until it ends - so the brief still carries
that.

Measured: the fast tier only. Not measured: a real turn in which the
consultant calls either tool.

## Amendment: a person over `/mcp` may search the chats, and a machine still may not

This record kept both tools from every `/mcp` call, on the reasoning that a
machine caller was given the wiki and not what people said in passing. ADR
0032 adds `chats_search` and `chats_read` to `/mcp` for a member signed in as
themselves (ADR 0014's amendment), who can open every one of these chats in a
browser. A service token is refused, told apart by its subject. The turns
`/mcp` runs, and the reflections they start, get neither tool, as before.

The index now also holds chats logged from other Claude apps. Their replies
are credited to Claude on that app and never to "you (the agent)".
