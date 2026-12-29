# 0020 — Search ranks the wiki; the filesystem still lists it

**Status:** accepted

## Context

`skills/kb-curator/SKILL.md` has said, since the beginning: "Search first,
always. The most common failure in an agent-maintained knowledge base is not
a wrong fact, it is five near-duplicate documents that disagree slightly."
It has never named a mechanism. Retrieval today is `tools=["Read", "Glob",
"Grep"]` on the `kb-query` subagent (`app/agent.py`) and nothing else — Grep
finds only the words you guessed right, so the duplicate-page failure the
skill warns about has had no tool behind the warning.
`bootstrap/skills/lint/SKILL.md` asks for contradictions, orphan pages,
missing concept pages and missing cross-references — corpus-wide semantic
work Grep structurally cannot do either.

A household wiki is also a particular shape of corpus: thick with proper
nouns a dense embedding tends to blur (people, dish names, brands) and thin
on the kind of jargon dense retrieval is best at. That is the case for a
hybrid of dense and lexical search, not for either alone.

## Decision

**Chunked, hybrid ranking, gated so the lexical half needs no third party at
all.** `kb_chunks` (`app/search.py`) lives in the KB database, one row per
chunk, keyed on `(file_id, chunk_index)` and carrying `body_sha` and
`source_modified_at`. Postgres full-text search (a generated `tsvector`
column, GIN-indexed) is always on. Dense retrieval — Voyage AI embeddings in
a pgvector `vector(1024)` column, HNSW-indexed (`m=16, ef_construction=64`,
`vector_cosine_ops`) — turns on only when `VOYAGE_API_KEY` is set. The two are
fused by Reciprocal Rank Fusion at `k=60` (Cormack, Clarke & Büttcher 2009).
The one agent-facing surface is an in-process SDK MCP tool,
`mcp__wiki__search`, following `app/interact.py`'s `ask_server_for` pattern.

Every chunk's content — the text that is both embedded and fed to
`to_tsvector` — carries the wiki's own hierarchy as a three-line prefix: the
live path and title, the frontmatter (already parsed by TigerFS, so this
costs no YAML parser, same fact ADR 0018 relies on), and the heading trail.
That prefix is the whole reason hybrid earns itself here: the lexical half
gets `ragu`, `italian`, a person's name for free from it, and the dense half
gets the topical frame that makes a bare `## Method` section embeddable at
all.

Unlike the reference this was prompted by (`scalefreegan/hybrid-rag`,
dense-only despite its name), nothing here generates a disclosure hierarchy.
This wiki already has one — the directory tree, `VIEW.md`, `GUIDE.md`, index
pages — and a generated second one would be exactly the drifting derived
artifact the next section exists to avoid.

## Why this is not the derived index the views skill argues against

`bootstrap/skills/views/SKILL.md` is the standing argument against a
persisted derived index: "Re-deriving from them is idempotent, cannot go
stale, and cannot disagree with what is there. Do not keep a separate list of
what is done; there is nothing to keep it honest." `kb_chunks` is a persisted
derived index, and the answer is a **read-time liveness join**: the fusion
query joins every candidate back to
`tigerfs.memory ON m.id = c.file_id AND m.modified_at = c.source_modified_at`.
A chunk whose file has been written, moved or deleted since indexing does not
match, so it is simply not returned — invisible the instant the file
changes, not something a background reindex pass catches up on later.
Under-inclusive in that window, which is the safe direction; never wrong. The
returned path comes from the live recursive CTE (`kb.PATHS_CTE`), never from
`kb_chunks.path` — a moved file returns wherever it lives now, or nothing.
`tigerfs.memory.modified_at` is the thing that keeps the index honest, on
every read, for free; there is no separate progress list to keep in sync.

Measured, not reasoned: against a real (non-container) Postgres seeded
directly with the `tigerfs.memory` shape, rewriting a row and querying before
any reindex pass returned zero results for the old content; reindexing then
found the new content; deleting a row made it disappear from search
immediately, with no reindex run at all. See Note on verification.

## Search ranks; it never lists

Extends ADR 0018's argument against a `filter`: "An index that omits files
that exist makes a liar of the one artifact whose value is 'the wiki says
what is there', and it would be a hiding primitive an agent could write after
ingesting a poisoned page." The same is true of a ranking tool with no
listing counterpart standing next to it. `mcp__wiki__search`'s own
description, the appended system-prompt text, and `render_results`'s output
all say the same sentence on every call: "This RANKS; it does not list."
Glob and Grep are untouched, remain allowlisted, and remain the only way to
answer "what is there" — `kb-query` and `kb-lint` gain the search tool
*alongside* them, not instead of them.

## What a revert does not undo

Savepoints are `git add -A` over `$KB_MOUNT/memory` (ADR 0003) and do not
cover `kb_chunks`, which lives in Postgres outside the versioned tree. But a
revert is itself a write through the mount, so the reverted file's
`modified_at` moves and every one of its chunks goes invisible immediately —
via the same liveness join, before any reindex pass runs. `POST
/api/turns/{id}/revert` (`app/main.py`) triggers a detached reindex pass
right after `kb.undo_to_savepoint` succeeds, which closes the window by
re-indexing the reverted content. The reconciliation mechanism is the same
one invariant 2 already relies on, not a second one.

## Sending the wiki to a third party

Setting `VOYAGE_API_KEY` means page text is sent to Voyage AI to be embedded.
Stated plainly, and not treated as a detail: `app/embed.py`'s `enabled()` is
checked *before* an `httpx.AsyncClient` is ever constructed, so an unset key
means no outbound request happens at all, not merely that one would fail —
pinned by `tests/test_embed.py`. Deliberately **not** routed through
`app/mcp_catalog.py`, which grants the *agent* a tool behind a reviewed
secret. This key is used by the *app* — `app/search.py`'s reindex pass and
query path — and is never reachable from a turn at all. That is a stronger
containment than the catalog's, not a weaker one, and it means the catalog's
`auto_approve`/`deny` machinery (ADR 0015) has nothing to say here: there is
no tool call to approve or deny, only an app-level background job.

## Why lexical is on by default and dense is not

This is the one split in this ADR worth flagging on its own, since a first
reading might expect the whole feature to ship dark by default the way the
MCP catalog does. It does not, on purpose: Postgres full-text search over
data this app already reads is not a data-flow change and not a capability
grant, so gating it behind a flag would be a knob nobody has a reason to
turn. What is gated is exactly the one thing that changes what leaves this
process — the Voyage key — and nothing else.

## Consequences

A search issued in the same second as the write that would satisfy it may
miss it, because reindexing is detached and runs after `run_turn`,
`run_reflection` and revert rather than inside them. Acceptable because Glob
and Grep are still there, are immediately consistent, and see everything —
search is a ranking convenience layered on top of a filesystem that was
already complete.

`kb_chunks` grows without bound today; the reindex pass is a full-table hash
diff every time, fine at a few hundred files and not fine at tens of
thousands — filed as a bead rather than solved here, the same posture
`app/search.py`'s own comments take toward `hnsw.ef_search` tuning and a
`path_prefix` scope argument.

## What was rejected

The reference repo's generated L0–L3 disclosure hierarchy — this wiki has a
human-curated one already, and a generated second one would be the drifting
derived artifact this ADR's second section exists to avoid, at the cost of a
Claude turn per document in an app with exactly one turn slot
(`turns.Registry.begin`). Apache AGE / a knowledge graph — not available on
Neon, and the wiki's own links are already a walkable graph. A local
embedding model — ruled out by the ~1.53 GB image against the hard 2 GB Fly
suspend ceiling (`fly.toml`). A `pgvector` Python binding — vectors go in as
`$N::vector` text and are never read back, so there is nothing to parse on
the way in. A reranker, and BM25 via `pg_search`/ParadeDB — not available on
Neon; `ts_rank_cd` has no IDF term and this is stated rather than glossed as
BM25. A `path_prefix` filter on the search tool — deferred rather than
rejected, but ADR 0018's argument against `filter` belongs in that bead's
body so it is not re-litigated from scratch.

## Note on verification

Separated honestly, because the two halves rest on different evidence, and
because getting the container tier running was itself not straightforward —
worth recording so the next person does not repeat the detour.

**Measured against a real (non-container) Postgres 17**, seeded directly with
the `tigerfs.memory` column shape (no Docker, no FUSE mount — a smaller claim
than the container tier below): schema creation, the reindex diff query,
lexical search finding a real match, reindex idempotence, staleness by
construction, and deletion through the liveness join. This was the first
pass, done while Docker was unreachable in the sandbox this was built in.

**Measured against the real container**, once Docker Desktop was started and
`pytest --container tests/test_container.py` run to completion: all 52
tests pass, including `SEARCH_PROBE`'s full hybrid path — `CREATE EXTENSION
vector` succeeding against `pgvector/pgvector:pg18`, `search.start()`
reaching `state == "hybrid"`, the HNSW index, and the `$1::vector` round
trip, all against Neon's actual base image rather than reasoned about. Every
invariant this ADR claims — staleness by construction, deletion via the
liveness join, RRF keeping a one-sided hit, reindex idempotence, a no-op
rewrite costing no embedding call — is now a passing container-tier test,
not just a locally-reasoned one.

Getting there caught a real bug, in the *test*, not in `app/search.py`: the
first version of `SEARCH_PROBE` wrote its probe content without a trailing
newline and then re-read-and-rewrote it to simulate a no-op edit. TigerFS's
own documented quirk — CLAUDE.md: "the store adds a missing trailing
newline" — turned out not to be idempotent across a `read_text()` round
trip, so a *genuinely* unchanged file looked like a one-byte content change
and the no-op path correctly (and wrongly, given the false premise) treated
it as a real edit. Fixed by writing the exact same literal — with an
explicit trailing newline, per CLAUDE.md's own stated convention — on both
passes instead of reading the file back. A second, milder test bug in the
same pass: the first cut of the probe used "soffritto" as a supposedly-
unique marker word, not knowing the seeded bootstrap wiki already has a real
`wiki/recipes/ragu.md` that genuinely contains it. Both are documented in
`tests/test_container.py`'s comments at the point they were fixed, since
either failure mode is a plausible way to misdiagnose a future regression as
a probe artifact when it might not be one.

**Attempted against a real key, and blocked by an account setting, not a code
defect.** `tests/test_live_search.py::test_dense_search_finds_a_genuine_paraphrase`
writes two pages sharing no vocabulary with a paraphrase query, reindexes,
and checks that the real embedding finds the right one. Getting it to run
surfaced a real bug worth fixing regardless of the outcome below: a fresh
`app_exec` subprocess calling `search.reindex()` without first calling
`search.start()` in that SAME process is a silent no-op (`_state` defaults
to `"unavailable"`, scoped per process), and a second, more serious one -
`embed.py`'s retry had NO backoff between attempts, so a 429 was retried
immediately into the same rate-limit window and failed again essentially
every time. Both are fixed: the test helper calls `start()` first, and
`embed._call` now sleeps before a retry, honouring a `Retry-After` header
when Voyage sends one.

With that fixed, the reindex still could not get this account's key
embedded after six passes and a dozen-plus underlying requests. The raw API
answered why, in its own response header, unprompted:

> "You have not yet added your payment method in the billing page and will
> have reduced rate limits of **3 RPM and 10K TPM**. To unlock our standard
> rate limits, please add a payment method..."

Three requests per minute is not a limit any reasonable client-side retry
should try to absorb - it is Voyage's own account-tier throttle, separate
from the 200M free *tokens* this ADR's "Why lexical is on by default"
section already banks on, which the same header confirms still apply
regardless. This is not a code defect: `embed_documents`/`embed_query`
degrading to `None` and the caller falling back to lexical-only is the
correctly-designed response to exactly this condition, observed for real.
`test_a_real_turn_reaches_for_the_search_tool`, the other live claim in the
same file, passed on every attempt - the system prompt genuinely makes the
agent reach for `mcp__wiki__search`.

**The paraphrase claim is now measured, not reasoned.** A payment method
was added to the Voyage account (the free-token allowance is unaffected -
Voyage's own message says so); Voyage's docs promise the standard rate
limit takes effect "after several minutes," which was confirmed for real by
polling the raw API until its `x-api-warning` header stopped appearing,
rather than assumed. With the throttle actually lifted,
`test_dense_search_finds_a_genuine_paraphrase` passed: a real Voyage
embedding, queried for "kids falling asleep at night" - a phrase sharing no
literal word or stem with the target page's text or path - ranked that page
above an unrelated distractor, via the dense candidate list specifically
(`dense_rank` set), not by lexical coincidence.

Getting a clean pass surfaced one more real bug, caught only because a
production-shaped client (a browser hitting `GET /api/kb/search`, not this
ADR's own SQL-level container probe) was in the loop: the RRF formula's bare
`1.0`/`0.0` literals are Postgres's `numeric` type, which asyncpg decodes as
`Decimal` - and `Hit.score`'s `float` annotation enforces nothing at
runtime. A `Decimal` reaching `app/main.py`'s JSON response did not raise;
it silently stringified, and `target_hit["score"] > 0` broke one HTTP round
trip downstream with `'>' not supported between instances of 'str' and
'int'`. Fixed by casting the score expressions to `::float8` at the SQL
source, plus a defensive `float()` at the one place every row already
passes through (`search.search()`'s `Hit` construction) - and pinned in the
container tier, which does not need a live key to catch a Decimal that
survived past the SQL layer.

## Amendment: the app searches for what a person says, before the agent asks

**The search tool is reached when the agent decides to write, and most of
what a person says is not a request to write.** The prompt's instruction is
"use it before you write anything". Someone describing an idea for the house
gets an answer from an agent that never looked, because nothing in the
message asked it to produce a page. The pages that already exist on the
subject, the guide for the folder a new one would go in, and any idea page
about it are all one search away and none is read.

`app/related.py` runs that search itself, on the words of each message, and
puts the result in front of the message as model-only text: the paths and
headings of a few pages, and the nearest `GUIDE.md` above each. It rides
where the hand-edit note of ADR 0026 rides - in front of the request for the
model, behind it in `turn.prompt` - and every message that produced
candidates appends a `related` event to the conversation when it is handed
to the model.

**This does not change what the tool is.** It is still a ranking and the
note says so in the tool's own words. It carries no passage, only a path and
a heading, so "never answer from a snippet" still holds and the least
trusted text in the wiki is not delivered unasked. Glob and Grep are
untouched. It registers nothing with the reranker of ADR 0022, so that
table's labels still describe only searches the agent made.

**A message is not a query, and the fusion statement is the wrong shape for
one.** `websearch_to_tsquery` ANDs every unquoted word, so a sentence matches
only a chunk containing all of its words. `search.candidates` is a second
statement whose lexical half ORs the message's lexemes and orders by how
many distinct ones a chunk holds; with OR, `ts_rank_cd` alone puts a chunk
that repeats one common word above a chunk that holds two rare ones. The
lexemes are joined into a tsquery by string, so only purely alphanumeric
ones are kept.

**The rule is agreement between the two halves, because nothing else here is
calibrated.** The fused score is `1/(60 + rank)` summed, so the top hit for
any message scores the same as the top hit for any other; it orders and
cannot gate. What is offered is a chunk both halves rank in their own top
ten, which also holds half the message's distinct words, at least two and at
most four. With no embedding key there is one half and the same bar on
words. A message under four words is not searched for at all.

**A page that is near in meaning and shares no word is therefore not
offered, and that is the case this feature most wanted.** Offering the
nearest few on rank alone was the first design, and it was dropped when the
candidates for a real sentence were looked at: "ok thanks, go ahead with
that please" has five lexemes and a nearest three like any other message. The honest gate is a cosine distance,
and there is none to ship: Voyage publishes no threshold, and the only
figures found were one developer's for a different model. So
`RELATED_MAX_DISTANCE` exists and is unset, and the `related` event records
the candidates the rule passed over with their distances. Asking Jev the
relevance question it already answers for the reranker is the other route,
and is not built.

Rejected:

- **A line in the prompt** ("search before you answer"). It costs a model
  round on every turn, and this repository's guards exist because a prompt
  said the right thing and a turn did something else.
- **The SDK's `UserPromptSubmit` hook with `additionalContext`.** It is the
  documented way to inject context. Nothing found says how it behaves with
  streaming input, which every turn here uses, and the note path was already
  carrying three other notes.
- **Passages in the note.** More useful per token and exactly what an
  ingested page would want delivered.
- **Repeating a page when it is relevant again.** The transcript still holds
  the first offer, and without the rule every message in a long conversation
  re-adds the same lines to a context that `resume=` carries forever.

### What it costs

With `VOYAGE_API_KEY` set, the text of every message of four words or more
is sent to Voyage to be embedded. Before this, page text and the agent's own
queries were. `RELATED_MAX_PAGES=0` turns the feature off.

Up to two seconds may be added before a turn's first model call, and the
turn timeout covers it. One row per message is added to the durable log.

### What a review of the first cut changed

The first cut was reviewed on its pull request before it merged, and five
things in it were wrong. Each is recorded because the wrong version read as
correct.

1. **The two-second timeout could lose events from the durable log.** To
   learn what was already offered, the lookup calls `events_of_kinds`, which
   flushes the conversation before it reads. `Conversation.flush` took its
   batch out of the pending list and put it back only on an error; a timeout
   cancels, and a cancelled write left the batch in neither place. `flush`
   now puts the batch back on any exit that did not write it. The write is
   idempotent on `(conversation_id, seq)`, so a batch whose commit did land
   is safe to send again. Stop cancelling a turn inside a flush had the same
   hole before this feature existed.
2. **A rate-limited embedding key meant no note at all.** `embed._call`
   retries a 429 or a 5xx after five seconds, which outlasts the lookup, so
   the lexical statement `candidates` falls back to was never reached: a
   deployment with a key did worse than one without. The embedding call now
   has its own one-second bound inside `candidates`.
3. **A page was spent when it was found, not when it was sent.** The event
   was appended by the lookup, ahead of the ledger setup and the CLI start,
   so a turn stopped or failed there left "offered" in the log and the note
   in no transcript. `find` now writes nothing and `record` appends the
   event where `_input_stream` hands the message to the SDK.
4. **With a key, the rule had no floor on shared words.** The lexical half
   is an OR, so its top ten exists for any message sharing one word with the
   wiki, and the dense top ten always exists: two top tens overlapping is a
   rank test, which is the objection this amendment raises against the fused
   score. The bar on words now applies in both modes.
5. **Ranks were counted over files that can never be offered.** Skill files
   and `AGENT_GUIDE.md` were dropped after ranking, having already taken
   ranks from real pages, and a message in the wiki's own vocabulary is
   nearest exactly those. The pattern for what is never offered is now one
   regular expression, given to the statement and applied before either
   half is ranked.

Still true after it: a turn started without `resume`, because the session
lookup failed, has no memory of earlier notes while the log says they were
offered. And the fourth item narrows a weak test without making it a strong
one - when ten or more chunks hold half of a chatty message's words, the
overlap of two top tens is what decides again. A fitted distance is the fix.

### Note on verification

Measured. Both statements ran against a real Postgres 16 with pgvector,
first on a hand-seeded table and then in the container tier: a sentence
containing a unique marker finds nothing lexically through `search.search`
and finds the page through `candidates`, which is the control; a message of
SQL and tsquery syntax returns the page and leaves the table; a message of
stopwords returns an empty list. In the container tier a message posted to
the real app, with no embedding key, left a `related` event naming the
seeded recipe its words came from and that folder's guide, on a turn that
then failed on the placeholder key.

The review's changes, measured the same way. In the container tier a
pattern naming the marker page removes it from both statements, the pattern
`app/related.py` really sends leaves no skill or root file in the results
for a message in the wiki's own vocabulary, and the control holds: with no
pattern those files do take ranks. The end-to-end message still leaves its
event, now written at the send, on a turn that then fails on the placeholder
key. The cancelled flush and the bounded embedding call are fast-tier tests
against fakes, and each fails with its fix removed.

Not measured. The dense half ran only against the container tier's fake
embedder, which is close to lexical, so nothing here says what real Voyage
distances look like. No real agent turn has been sent one of these notes, so
whether an agent reads the pages it is pointed at is unknown. The numbers in
the rule - four words, top ten, half the words, two to a folder - are
starting points and none is fitted.

### What real embeddings changed

Everything above was written before the dense half had met a real embedding.
It then did: 28 invented household pages and the seeded skill files, cut by
`search.chunk_document` and embedded with `voyage-4-lite` into a throwaway
Postgres 16 with pgvector 0.6, and 26 invented messages run through
`search.candidates` and `related.select`. Eight messages share words with one
page, eight paraphrase one page and share almost none, eight are chit-chat.
Three things changed, and the first corrects the review's fourth item.

1. **Half the message's words was too high a bar when both halves agree.**
   "Can we make the ragu with pork mince instead of beef this weekend" put
   the ragu page first in both halves and shared three of its seven words;
   half is four, and the page was passed over. With a second opinion from
   the dense half, the bar is two shared words (`AGREE_WORDS`). With no
   embedding key there is nothing to agree with and the bar stays at half.
   On the sixteen messages that were about a page: no floor at all offered
   the right page for thirteen and 26 other pages beside them, half the
   message offered seven and none, two words offers nine and one.
2. **One shared word is never enough, in either mode.** `needed` was capped
   at the message's own term count, so a message with one word left after
   stop words - "what do you think about it" keeps `think` - was held to a
   bar of one, which every page that says the word meets. The cap is gone.
   The cost is real: "what about the patio then" keeps only `patio`, and
   with no key it now finds nothing. With a key the ceiling below finds it.
3. **A distance ceiling is set, in `fly.toml`, at 0.6.** The right page for a
   paraphrase sat between 0.40 and 0.58 cosine distance, for a worded
   message between 0.29 and 0.49, and the nearest page to chit-chat was
   never under 0.68. Making the pages three times longer with other subjects
   mixed in moved the paraphrase range to 0.45-0.57 and the chit-chat floor
   to 0.71. At 0.6 all sixteen right pages are offered, chit-chat is offered
   nothing, and four other pages come along, each a neighbour of the subject
   (the patio page for a message about the deck, the packing list for one
   about a trip). At 0.55 one paraphrase in eight is missed in two of the
   three runs. The number is in `fly.toml` and not a default in the code
   because it describes one embedding model; a deployment that changes
   `VOYAGE_MODEL` must refit it or remove it.

A second review, of the commit that fixed the first one's findings, found
that the fifth fix was half a fix. The pattern was applied "before either
half is ranked" as a `WHERE` beside the dense half's `ORDER BY ... LIMIT`,
and a filter on an HNSW scan is applied to the rows the index has already
returned - at most `hnsw.ef_search` of them, 40 by default. Reproduced on
6,000 chunks, a third of them never offered: 21 dense rows came back where
30 could be offered, and none with `ef_search` at 10. The dense half of
`candidates` is now exact: a materialised scan computes the distance for
every chunk that can be offered and sorts that. It cannot use the index and
costs 32 ms on those 6,000 chunks against 9 ms. `search.search` keeps the
index; it has no filter to get wrong. The container tier pins it by running
the statement twice on one connection, once as the planner likes and once
with the index forced and `ef_search` at 1, and requiring the same dense
rows; the earlier statement was run that way by hand, not in that tier.

Measured, in addition to the above: `candidates` took a median 0.45 s and at
most 0.72 s per message with the real embedding call inside it, 58 calls,
none past the one-second bound - from a cloud sandbox, not from Fly. With no
pattern, the ten nearest chunks to "how should a new source be ingested into
the wiki as a page" were nine skill chunks and `AGENT_GUIDE.md`, which is
the fifth item's premise seen with real vectors.

Not measured, and it bounds all of this. The pages and the messages were
invented by the same author, for this test, so 0.6 is a starting value that
happens to separate them; it is not fitted on a household's wiki, whose
pages are longer, older and messier. The real database could not be reached
from where this was run. No real agent turn has been sent a note.

This section first ended by saying that a question about how a folder is
laid out, matching that folder's `GUIDE.md` and no page in it, is offered
nothing. That was wrong, and a review caught it: the tally behind it counted
pages and not guides. A `GUIDE.md` chunk that meets the rule is offered by
itself, with a note worded for that case. The message in question put its
guide first in both halves with two shared words at a distance of 0.48,
which meets the rule; the note it would have produced was not looked at.

`scripts/related_fit.py` is that measurement made repeatable, for wherever a
real database can be reached. It takes messages someone would really send,
each with the page it should find, runs them through `search.candidates` on
one connection opened read-only, and prints what each ceiling would offer.
It never calls `search.start()`, which creates tables. With `--redact` it
prints no path and no message, so the summary can be shared. Run against the
invented wiki it reproduces the figures above; it has not yet been run
against a real one.

### What a lookup records about itself

Asked before merging whether the timings or the distance would show up as a
problem, the answer was that the distance would and the timings would not.
Each event had the distances it saw. Nothing had how long the lookup took, a
lookup that gave up left a warning in the host's logs and no event, and
nothing read the events back, so checking the 0.6 meant SQL against
production.

Three things changed.

1. **Every event says how long its lookup took** (`ms`) and whether a
   deployment with embeddings on got no dense half (`fallback`). `mode`
   already said `lexical`, but that is also what a deployment with no key
   says, so it could only be read against the configuration of the day.
2. **A lookup that times out or raises leaves an event**, with `status`
   `timeout` or `error` and no page. `find` still writes nothing: it returns
   a result with an empty note, and `record` appends the event where it
   appends any other, when the message is handed to the model. It holds no
   page, so it uses none up, and the message is sent exactly as it was
   before. Cancellation is still let through and leaves nothing.
3. **`GET /api/related` reads them back** (`related.summarise`, pure, over
   the latest 2000 events from `store.related_lookups`). Timings are over
   lookups that finished, with the ones that did not counted beside them:
   every timeout took the whole budget, and folding them in would only move
   a median toward a number that is already known. For the ceiling it gives
   the distances of pages offered as `near`, how many of those the turn
   then read, and the distances of candidates passed over while in the
   dense top ten - the only ones a higher ceiling would add. The settings
   are returned beside the figures, since both numbers being judged are
   settings.

"Read" is a `Read` of the offered path later in the same turn, taken from
that turn's `tool_use` events. The comparison goes through
`interact.describe_tool_input`, the function that wrote the event's line,
so the two sides cannot be trimmed differently.

What it does not see. A message with no candidates leaves no event, so the
summary counts lookups that found something or failed, not messages, and a
search that failed inside `search.candidates` is one of the uncounted: that
function returns an empty list on any error. A page read in a later turn of
the same conversation, where the note still is, is not counted as read. An
event keeps the first five candidates it passed over, not all of them.

**The query needed two indexes, and the second was found by timing it.**
The event log is mostly text deltas, so `conversation_events_related_idx`
(partial, on `kind = 'related'`) was added to find the lookups without
scanning it. The first timing still failed: "the tool calls later in the
same turn" had only the primary key to use, which is conversation and
sequence, so each lookup walked from its event to the end of its
conversation. On a local Postgres 16 holding one conversation of 600,000
events and 1,500 lookups, that ran past the session pool's ten-second
statement limit. With `conversation_events_tool_use_idx` (partial, on
conversation, turn and sequence) the same query took 20 ms. A household
that keeps one conversation going for months is that shape. Both indexes
are partial, so an ordinary event's insert pays two predicates. They are
built by the schema statement at the first startup after this deploys,
which has 120 seconds; how long that takes on production's log was not
measured, since the log cannot be reached from where this was written.

The SQL was also broken five ways to see the container tier's script fail
each time: reads before the event, reads in another turn, reads in another
conversation, the oldest events kept in place of the newest, and events of
another kind. No real lookup has written one of these events, so the
endpoint has summarised only what a test wrote.

### A note sent into a running turn is recorded when it is read

A review of the branch merged with chat search and the read marker for
mid-turn messages found two faults where they meet, both in one line: the
`related` event for an injected message was appended when the message was
handed to the SDK.

Handed over is not read. The CLI holds a message sent mid-turn until its
current step ends, which `agent._mark_read` exists to report. A turn stopped
in between had the event in the log, so `offered_before` counted its pages as
offered for the rest of the conversation, and the model had not been given
the note. The same gap let `/api/related` count a `Read` made before the
pickup as the turn going on to read an offered page. And the send happens
whenever the person typed, which can be the middle of a streamed reply:
`chat_search.build_passages` treats any event carrying the turn's id as
something the turn did, so the reply was indexed with a paragraph break
inside a word and chat search could not find it by that word.

So the event for an injected message is held on the turn
(`related.hold`, `Turn.related_unread`) and appended by `_mark_read` straight
after `user_message_read`, which is where the index ends the stretch of reply
before it. A lookup still held when the turn ends is dropped. A message with
no uuid, or one nothing is waiting to see read, is recorded at the send as
before. `build_passages` also skips the kind, so a `related` event cannot
break a reply wherever it lands.

The cost is the opposite error: if the CLI reads a message and the read is
never reported, no event is written and those pages may be offered once
more. That is the cheaper mistake. What was reasoned and not measured is
unchanged from the review: no CLI was run to see that a message it was
holding when stopped is absent from the transcript a later `resume=` reads.
The split reply was reproduced with hand-built events, not a streamed one.

Holding the event opened one gap, found by the next review: a second message
sent into the turn before the first was read was looked up against a log
that did not yet know the first one's pages, and was offered them again. The
lookup now counts the notes still held on the turn as offered.

### A scheduled run gets no note

Schedules (ADR 0030) arrived on main while this was in review. A run is
launched the way a message is, so it would have been given a note. It is not:
nobody typed its prompt, which is the same text every time, and it starts
without `resume`. A path is offered once per conversation because the note
stays in the transcript, and across cold runs it does not, so the first run
would have used the pages up for every later one.

A person's reply in that chat is an ordinary message and gets a note. A run's
session becomes the chat's, though, so a reply after it resumes a transcript
without the notes from before. What was offered is therefore counted from the
chat's last scheduled run, not from its beginning.
