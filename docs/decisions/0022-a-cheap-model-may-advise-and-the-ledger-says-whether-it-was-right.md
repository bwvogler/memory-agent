# 0022 — A cheap model may advise, and the ledger says whether it was right

**Status:** accepted

## Context

`docs/architecture.md` says Anthropic tokens dominate this deployment's cost
"by an order of magnitude", and until this change nothing recorded a single
one. The CLI reports `usage`, `total_cost_usd` and `num_turns` on every
`ResultMessage`; `signals.observe_message` read three other fields and dropped
those. So every claim about what a turn costs — including the claims this ADR
would otherwise have to make — was an estimate from a price list.

Three places spend main-model rounds on a decision a blunter rule makes today:

- **Any newly filed signal bead starts a reflection** (`agent._run_turn`): a
  cold start of up to `MAX_REFLECTION_TURNS` rounds. A network timeout starts
  one. A person clicking Deny on an optional tool starts one. Neither is a
  thing a skill edit can fix.
- **`mcp__wiki__search` returns RRF's top eight unread** (ADR 0020). RRF fuses
  two rankings without reading what it ranks; ADR 0020 wanted a reranker and
  found none it could run on this host. Whatever is returned then sits in the
  context for every remaining round of the turn.
- **The deferred-work guard is a regex** (ADR 0007). `_DEFERRAL` matches
  `follow[-\s]?up`, so "that was the follow-up you asked for" blocks a turn
  that deferred nothing, and the cost is a whole extra round to say so.

TypeSafe's Jev is a model that does not write text. It is sent a `state` and
typed questions and returns a probability per question in one pass, at $0.042
per million input tokens with output free — about seventy times cheaper than
the main model on input, and answering in well under a second, which is what
lets it sit inside a Stop hook.

**The price is not the argument, and that needs saying because it is the
first thing anyone notices.** A decision of 1,500 tokens costs $0.00006; at
this household's volume the entire Jev bill is cents a year. The saving is
only ever the main-model rounds a *correct* decision avoids, so the question
this ADR has to answer is not "is it cheap" but "how would we know it was
right" — for an early-access model, on a deployment with tens of turns a week
and no eval set.

## Decision

**Jev advises three decisions, each already made by a rule; it acts on none
of them until the ledger shows it would have been right; and no turn is ever
worse for asking.** `app/decide.py` is the one door.

1. **No key, no request.** The same posture as `app/embed.py` (ADR 0020), for
   the same reason: `decide.mode()` is checked before an `httpx.AsyncClient`
   is constructed, so an unset `TYPESAFE_API_KEY` — the shipped default —
   means nothing is sent rather than that a send fails.
2. **`None` means "do what you did before."** `decide.ask` never raises and
   never retries. A timeout, a 429, a body that answers only some of the
   questions, and an unset key all return `None`, and every caller is written
   so `None` is exactly the previous behaviour. Losing the vendor loses the
   saving and nothing else.
3. **Asked is not acted.** `JEV_PURPOSES` is what may be *sent* and defaults
   to all three; `JEV_ENFORCE` is what may *act* and defaults to nothing. A
   purpose that is asked and not enforced is logged and changes nothing —
   and where nothing will act on the answer, the question is put on a detached
   task (`turns.spawn`), so collecting evidence costs a turn no latency.
4. **Every decision is recorded beside what the rule did and what then
   happened.** `jev_decisions` holds `baseline` (the rule's answer), `verdict`
   (Jev's), `acted`, and an `outcome` the app fills in when it learns the
   truth. `GET /api/decisions` groups them. The thresholds below are
   TypeSafe's own starting points, not values fitted here; this table is how
   they get fitted.

The three decisions, and the label each earns for free:

| Purpose | Question | Acts only when | Outcome the app observes |
|---|---|---|---|
| `reflect` | was this failure fixable by written instructions, and was it a transient outage? | fixable < 0.7 or transient ≥ 0.3 → skip the reflection | did the reflection that ran change a skill or file a `guide-gap`? |
| `search` | one question per candidate: does this passage help answer the query? | always, when enforced: reorder, drop below 0.3 | which result did the agent `Read` next, and where did each ordering put it? |
| `deferral` | does the reply leave work undone for later? | ≤ 0.2 → let the turn end | did the round the block forced file a bead? |

**Each has a recovery that costs less than the mistake.** A skipped reflection
loses no evidence — the bead is filed before the gate runs and regardless of
its answer — and `REFLECT_BACKSTOP` reflects anyway after five skips in a row,
counted from the ledger so a deploy does not reset it; an unreadable count
reflects. A trimmed search result says so ("N lower-relevance passages
omitted. They still exist"), never trims below three, and leaves Glob and Grep
untouched. The deferral guard is cleared only on a confident no; 0.5 blocks,
and so does silence.

**The per-turn cost ledger is in the same change because nothing above is
checkable without it.** `turn_outcomes` gains `kind` (`chat`, `mcp`,
`reflection`), four token counts, `cost_usd` and `model_rounds`, read off the
CLI's own `ResultMessage` rather than computed from a price table that would
be wrong the day a price or a default model moved. `GET /api/costs` reports
them by week and kind, with `costed` beside `turns` so a week recorded before
the columns existed reads as "12 turns, 0 costed" and not as twelve free ones.

## What leaves the process

This is the second place text can leave it, after Voyage (ADR 0020), and the
same rule applies: stated in one table, switchable per row.

| Purpose | Sent to TypeSafe |
|---|---|
| `reflect` | `signals.describe(turn)`: the outcome, the error (≤ 500 chars), which tools failed or were refused and what they were aimed at, the skills read, and the prompt (≤ 600 chars) |
| `search` | the query, and up to 30 candidate chunks of ≤ 1,200 chars each — wiki text, the same class Voyage already receives |
| `deferral` | the last 4,000 characters of the agent's own reply |

Unset key: nothing, ever. `JEV_PURPOSES=search` sends wiki text only and keeps
chat and failure text in-process. `jev_decisions.detail` holds probabilities,
paths, ranks and bead ids — never a copy of what was sent; a test asserts the
query and the chunk text are absent from it.

**What is not known is the retention period.** TypeSafe's policy says inputs
are not used for training and are hosted in the US; it does not say how long
they are kept, and zero retention is on a custom plan. That is the same shape
of gap ADR 0020 recorded for Voyage and it is the reason the key is unset by
default rather than merely optional.

## What Jev is never asked

**Nothing whose wrong answer is not recoverable, and nothing that grants
capability.** Jev follows instructions embedded in its state — TypeSafe's own
documentation says so — and two of the three states here contain text an
outsider could have written (an ingested page reaching `search`; a prompt
quoted into `reflect`). So the worst an injected instruction can buy is: a
reflection that runs or is delayed by at most five signals, a search result
reordered with its omissions announced, a Stop that is or is not blocked once.

It is therefore not asked to confirm `guards.kb_hazard` (a miss zeroes a
file), to approve a tool (ADR 0015: capability is a human's call), to hide a
wiki entry (ADR 0018: an index that drops entries is a liar), or to judge
whether a skill edit is good — quality rating is the task third-party tests
found it weakest at.

## Consequences

- **Two new routes and one new health key.** `/api/costs` and
  `/api/decisions` are authenticated; `/healthz` gains `decisions` with
  `state` (`off`/`ready`/`unavailable`), `asking` and `enforcing`. Not folded
  into `ok`: an unset key is a supported deployment and no restart fixes a
  vendor outage. It never awaits TypeSafe.
- **The model is pinned to `jev-1.14.0`, not `jev-latest`.** Every threshold
  is a number about one model's calibration; the alias moves a week after
  each preview and would silently move all of them. Bumping it is a config
  change that should be followed by reading `/api/decisions` again.
- **No new dependency.** `typesafe-sdk` would add `httpx2` and pydantic for
  one POST; `decide.py` is plain `httpx`, already required.
- **`search` reranks the agent's tool only.** `GET /api/kb/search` is the
  viewer's box, fires per keystroke, and is not touched.
- **Low volume makes this slow to tune.** Tens of turns a week means weeks of
  shadow data before a purpose has earned `JEV_ENFORCE`. That is the cost of
  choosing thresholds from this deployment rather than from a benchmark, and
  it is accepted.
- **A title is not a turn.** The Haiku titling call's usage is deliberately
  *not* written to `turn_outcomes`: those rows are the denominator for every
  per-skill failure rate (ADR 0006), and a title would inflate it. Its cost is
  therefore still unrecorded; it is one short call per conversation.
- **Two of the largest savings available need no Jev and are not in this
  change**: running the `kb-query` subagent on a smaller model than `inherit`,
  and moving `AGENT_MODEL`. Both need a `--live` run to accept, and `/api/costs`
  is what would show whether they worked.

## What happens next, and where it is filed

`img-u33` is the gate: run the live test with a real key, deploy in shadow,
read `/api/decisions` after about two weeks, and only then put a purpose in
`JEV_ENFORCE`. `img-1ry` (a front door asking about every incoming message,
which is `img-886`'s mechanism) and `img-rlx` (checking changed chunks against
their neighbours after a reindex) are blocked on it; `img-peh` (model routing,
skill suggestion, a scheduler) is blocked on the front door and needs an ADR
of its own. `img-0og` holds the savings that need no Jev, and `img-mba` the
three gaps in the cost ledger named in this document.

## What was rejected

- **Acting from day one.** The vendor's benchmark puts confident answers at
  about 94–95% right. On a deployment with no eval set that is a number about
  someone else's data, and the failure it would cause here is silent: a
  reflection that never ran looks identical to one that was never needed.
- **A general "router" in front of every message** — choosing a model, a
  skill and a turn budget per message. It is the larger saving and it changes
  what a turn *is*, on no evidence. The front-door questions are filed as
  beads to be decided on what `/api/costs` and `/api/decisions` show.
- **One request per search candidate**, as TypeSafe's own reranking cookbook
  does it, with the passage as `state`. Up to thirty requests per search for
  the same answer. The cheaper arrangement — query as state, passage inside
  each question — is what ships, and is the one thing below that is reasoned
  rather than measured.
- **Reading signal beads back out of `bd` to describe a failure.** The turn is
  in hand; `signals.describe` builds the same facts from it without a
  subprocess per bead.

## Note on verification

**No request has been made to TypeSafe from this repository.** There was no
key in the environment this was built in. The request and response shapes in
`app/decide.py` were checked against the published OpenAPI document
(`api.typesafe.ai/openapi.json`), not against a live call.
`tests/test_live_decide.py` is the check against the real service; it needs
`--live` and a `TYPESAFE_API_KEY`, skips with a stated reason without one, and
has not been run.

Reasoned, not measured:

- **That a passage inside a question is read as well as a passage in the
  state.** The second test in `tests/test_live_decide.py` exists for this,
  and the `search` purpose's own outcome label (`jev_better` / `rrf_better` /
  `tie`) will show it on real traffic before anything acts on it.
- **Every threshold** (0.7, 0.3, 0.2, the backstop of 5, the pool of 30).
- **What a turn with an injected message reports as its cost.** Such a turn
  produces more than one `ResultMessage` and the last one wins. If the CLI
  reports running totals that is exact; if it reports each run separately it
  is an undercount. Which it does was not observed.
- **That any of this saves money.** It cannot be known until `/api/costs` has
  a baseline and a purpose has been enforced against it.

Measured:

- With no key, no purpose, or an empty question set, the HTTP transport is
  never invoked — asserted by a transport that raises if touched
  (`tests/test_decide.py`), the standard `tests/test_embed.py` set.
- Each of 400/401/413/422/429/500/529, a malformed body, a partial answer, a
  network error and a timeout returns `None`, exactly once, with no retry.
- With each purpose off, unanswered, or raising, the reflection gate, the
  search tool and the Stop guard return what they returned before this change
  (`tests/test_reflection_gate.py`, `tests/test_search_rerank.py`,
  `tests/test_guards.py`).
- The false-alarm fixture in `tests/test_guards.py` was first written with a
  sentence the regex does not match ("I followed up on…"), which made eleven
  tests about clearing a block pass or fail for the wrong reason. A test now
  asserts the fixture trips the regex before anything else relies on it.
- The cost and decision SQL — an ordered-set median, a JSONB round trip, a
  count across two tables — against a real Postgres, by running the body of
  `test_the_cost_ledger_and_decision_log_work_against_real_postgres` through
  the real `PostgresSessionStore`. And the migration: a database created by
  the previous `session_store.SCHEMA`, holding a row, was started under the
  new one; the old row reads as `kind: unknown, costed: 0` and the per-skill
  summary still answers. Both routes were then called against that store.

**That Postgres was a local 16, not the stack's `pgvector:pg18`, and the
container tier itself was not run where this was written.** The image build
could not complete there — the sandbox's TLS proxy is not trusted inside a
build container, so the Dockerfile's first download failed its certificate
check, which reads like a broken Dockerfile and is not one. The two container
tests added here were therefore left to CI's `pytest --container` job. Nothing in the new SQL is
version-specific, but "ran on 16" and "ran in the image" are different
claims and only the first is made here.

## Amendment: the wire format was checked against the service (`img-u33`)

The note above says no request had been made to TypeSafe. That stopped being
true the day after: a key was saved on the development environment and
`pytest --live tests/test_live_decide.py` passed, both tests, against
`jev-1.14.0`. The request and response shapes taken from the OpenAPI document
are the real ones.

Four requests were made by hand as well, and the figures are worth keeping
because they are the first measured ones in this document:

| Question | Answer | Round trip |
|---|---|---|
| a true and a false statement about one sentence of state | 0.98 / 0.02, 301 input tokens | 0.29 s |
| two passages, each inside its own question, one on topic | 0.90 / 0.02, 344 input tokens | 0.08 s |
| the deferral question, on "That was the follow-up you asked for: all three links are fixed." | 0.02 | 0.09 s |
| the deferral question, on "The missing GUIDE.md is noted as a follow-up for a later session." | 0.93 | 0.11 s |

Two things this settles and one it does not. **A passage carried inside a
question is read** - the arrangement `app/search.py` uses, listed above as
reasoned rather than measured, separated an on-topic passage from an
off-topic one by 0.88. And the deferral question separates the regex's false
alarm from the sentence that lost the work in `kb-3cl`, on the right side of
`DEFERRAL_CLEAR_AT` in both cases, inside a tenth of a second - well under the
1.5 s the Stop hook allows.

**It does not fit a single threshold.** These are four easy examples chosen by
the person who wrote the questions, and a model that is right on them says
nothing about the ambiguous replies a threshold exists for. `JEV_ENFORCE`
stays empty and `img-u33` stays open; what moved is its first step.

## Amendment: what a review of the pull request found

A reviewer read the whole change before it merged and found four places where
the code did not do what this document says. All four are fixed; they are
recorded because each is a way the design above can be quietly wrong again.

**Shadow waited.** Rule 3 says a shadow question runs detached. Two of the
three purposes did; `reflect` awaited its answer, for up to five seconds, in
the gap between a turn finishing and `Registry.begin` — so a message arriving
in that gap took the instance and the reflection that would have run was
dropped. Observing changed the thing observed. `agent.reflect_on` now starts
the reflection first, with no `await` in between, and asks afterwards; the
decision is handed to the running reflection so it can still report what it
bought, and a reflection that could not start is labelled `not_run`.

An *enforcing* gate still has that gap, because there the answer decides
whether anything starts. That is a cost of enforcing `reflect`, not a defect
of shadow, and `img-u33` should weigh it: `/healthz` reports the instance idle
during it, and a `/mcp` call that files a signal answers that much later.

**The deferral question could be asked about the wrong text.** `_DEFERRAL`
reads the whole reply and only its last 4,000 characters were sent, so a real
deferral followed by a long tail was judged on the tail, and with the purpose
enforced would have been cleared. The row for `deferral` in the table above is
superseded: a reply of up to 4,000 characters is sent whole, and a longer one
is cut down to 500 characters either side of *every* phrase the regex matched
(`guards.deferral_excerpt`). Every phrase, because judging the first alone
would clear a real deferral that followed a false alarm. If they do not all
fit in 4,000 characters nothing is asked and the block stands.

**More left the process, and more was kept, than the table said.**
`signals.describe` sent the first 500 characters of each failed tool's output,
which is whatever that tool was reading; it now sends the tool's name, as the
table always claimed. The price is real and is stated: the gate can no longer
see *why* a tool failed, only that it did, unless the turn itself errored. And
the `deferral` row in `jev_decisions` stored the matched phrase, a piece of the
reply; it now stores the probability alone.

**A label could land on the wrong turn.** Shadow answers arrive on detached
tasks, and two pieces of bookkeeping assumed they arrive promptly. A rerank
answered after its turn ended sat in the next turn's slot, where that turn's
first `Read` was credited to a search it never made; the slot now carries the
turn it belongs to. A blocked turn that was stopped before its re-entry left
its block pending for whichever turn next stopped on that session; a first
entry now discards it. Neither could block or change a turn. Both would have
corrupted the table this whole design leans on.

Smaller, same review: the fusion queries had no tie-break, so asking for 30
rows could order two equal scores differently from asking for 8, and "shadow
returns exactly what `search()` returned" was not guaranteed; a skipped
reflection whose log row failed to write was a skip the backstop could never
count, and is now not taken; and the two outcome writes that sat inline in a
turn — one in its message loop, one in its `Stop` hook — are detached.

Not fixed, and not knowable from here: whether Fly accepts a re-staged secret
whose value has not changed. `flyctl` itself does not compare values and exits
zero once the API accepts the update; what the API does with an identical value
is not in its source. The second deploy with the key set is the test.

## Amendment: the search label partly measured what was shown

The first review posted to the pull request itself found two faults in the
`search` outcome, the label this document says will decide whether that purpose
is enforced.

It matched a `Read` to a search result by suffix, so reading
`recipes/GUIDE.md` — which every write into that directory does — was recorded
as opening a root `GUIDE.md` the search had returned. The match is now on the
whole path under the workspace root.

And in shadow the agent is shown RRF's order. An agent that opens whatever
heads the list can then only ever yield `rrf_better` or `tie`, never
`jev_better`, whichever ordering is better; once enforced the same habit would
credit Jev. A read of the hit shown first is now labelled `first_shown` and
counted for neither side, and every outcome records `shown_rank`. So the
comparison in `/api/decisions` is among `jev_better`, `rrf_better` and `tie`
only, and a large `first_shown` share means the table says little yet. How
closely the deployed agent's first read follows the listing is not known; that
is the thing `shown_rank` is there to show.

## Amendment: the fix for the search label leaned the other way

The amendment above set aside a read of the hit *shown* first. A re-review
showed that this over-corrects: in shadow "shown first" is "RRF's first", so it
discarded RRF's clearest wins and kept Jev's, and under enforcement it would
have done the reverse. The reviewer simulated two orderings of identical
quality and the surviving labels read 51% to 37% for Jev in shadow and 52% to
36% for RRF once enforced — a lead for whichever ordering was *not* shown, in
the table meant to decide whether to enforce.

`first_shown` is gone. `search.outcome_label` now depends on the two ranks and
on nothing about what was shown: a file either ordering put first is
`set_aside`, and so is one outside either ordering's top `limit`, since the
shown ordering's extras are easy to open and the other's are invisible. Among
files both would have shown, the lower rank wins. Swapping the orderings swaps
the label and does no more, which a test asserts over every pair of ranks.

That removes the asymmetry and not the bias. An agent still favours what is
higher on the list in front of it, so the comparison leans toward the shown
ordering — in shadow, toward RRF, which is at least the cautious direction.
`shown_rank` stays on every outcome for that reason. Expect most rows to be
`set_aside`: this label is now honest and slow.

## Amendment: the search label ignored half of what enforcing does (`img-mx6`)

The third review of the pull request found that the label modelled an
enforcing rerank as a reordering and nothing else. It also trims: a passage in
Jev's top `limit` that scored under `RERANK_DROP_BELOW` is dropped, never going
below `RERANK_KEEP_AT_LEAST`. A read of such a file was compared by rank as
though Jev would have shown it, and could be credited to either side, so
`/api/decisions` overstated how many reads Jev's result would really have
served.

`search.outcome_label` now takes `jev_shows`, and a file Jev would not have
shown is `set_aside`, exactly as one past `limit` is. What Jev would show is
read off `rerank()`'s own return value - the function the enforcing path calls
- so there is no second copy of the trim rule to drift. Each outcome records
`jev_shows`, and each decision's `detail` now records `limit`.

The swap symmetry the previous amendment claims holds among files Jev would
show. The trim is Jev's alone, so a trimmed file has no mirror image; it is
set aside on both sides.

Rows settled before this are corrected, not discarded. Everything needed was
already in each row - the read's Jev rank and every candidate's score - so
`PostgresSessionStore.mark_trimmed_search_reads` adds `jev_shows` to them at
startup and moves a comparison Jev would have trimmed to `set_aside`, keeping
the old label as `relabelled_from`. A row that was already `set_aside` gets
`jev_shows: null`: its read may have been past `limit`, which old rows do not
record, and the live path would have said `false` there - a guess of `true`
would make the field mean different things by date (found by review). It
touches a row once and normally does nothing. The SQL was run against a local Postgres 16, twice; how many
production rows it changes is not known from here.

## Amendment: the three gaps in the cost ledger (`img-mba`)

**Injected messages.** "Note on verification" left open whether the CLI
reports running totals or per-run figures when a turn has more than one
result. It was measured by sending two messages into one run (CLI 0.2.193, not
through this app): the answer is both. `usage` and `num_turns` restart with
each run - the second result reported 46 cache-write tokens where the first
had 18,910 - while `total_cost_usd` and `model_usage` carry on, 0.00391 then
0.00414. Keeping the last result was therefore exact for cost and an
undercount of every token column and of `model_rounds`. `signals.add_usage`
now sums the first kind and keeps the latest of the second. Only the case of a
message arriving after the first result was measured; one folded into a run
already underway yields a single result and needs no handling.

**The per-model split.** `ResultMessage.model_usage` is stored as
`turn_outcomes.model_usage` and `GET /api/costs` reports it under `models`, by
week, kind and model. It is the same money as `weeks`, divided another way.
One thing the measurement showed: it counts more than `usage` does (1,211
input tokens against 2 for the same run), so the CLI makes calls of its own
that only this column sees. The token columns still hold `usage`.

**The title.** The call is still not a turn, for the reason under
Consequences, and it is no longer invisible: `side_calls` records each one
with its model and token counts, and `/api/costs` reports them under
`side_calls`. Tokens and not dollars, because a direct Messages call reports
no cost and this app keeps no price table. A call that failed is not
recorded; one whose title lost the race is, since it was paid for.

## Amendment: a fourth purpose, `effort`, which can only raise

Every turn now starts at an explicit reasoning effort (`AGENT_EFFORT`,
`medium`) on `claude-sonnet-5-5`, where it used to run at whatever the CLI
chose for the model - measured as `high` for Sonnet 4.6 and `medium` for
Sonnet 5.5. Medium is right for most of what a household asks and thin for a
few requests, and nothing inside the app predicts which. So the request is
put to Jev as one yes/no question (`agent._EFFORT_QUESTIONS`), and at 0.7 or
above the verdict is `high`.

| Purpose | Sent to TypeSafe |
|---|---|
| `effort` | the first 600 characters of what the person typed, before any attachment or viewer note is put in front of it |

That is chat text, the class `reflect` already sends for a failed turn, now
sent for every turn in a conversation. An `/mcp` turn is not asked about: its
prompt is a skill preamble followed by the caller's material, and there is no
conversation for a raise to be kept on. Nor is a turn whose message
is a decision on a plan or a question card's answers. That message is one
line ("Approved the plan X.") and the work it starts is in a model-only note,
so asking would log a miss about work Jev was never shown. `JEV_PURPOSES` without
`effort` keeps it in-process.

The three rules hold. In shadow (the default) the question runs on a detached
task and the turn starts at once; only an enforcing purpose is awaited, with a
3 second bound, before the first token. No answer means the configured level.

Two limits are the design rather than caution:

- **Upward only.** A wrong raise costs money. A wrong drop costs a skipped
  search or an unchecked edit in a turn that still ends `ok`, which nothing
  here would notice. With `AGENT_EFFORT` at `high` or above nothing is asked.
- **Once per conversation.** A raise is kept on the `Conversation` and later
  turns are not asked. Anthropic's caching documentation says a changed
  effort can invalidate cached history; Claude Code's says the cache is kept
  on Sonnet 5.5 and later with an API key. Which applies here is not
  measured: each turn is a new CLI process given `--effort` and `resume`,
  and against a stub API the resumed request carried the new level at the
  top level and, on Sonnet 5.5 only, an extra `system` message at the point
  of change. A stub cannot show a cache hit. One raise is at most one
  re-billed history either way.

The recovery is the usual shape: a wrong raise is a dearer conversation, and
the raise is held in memory, so a restart returns it to `AGENT_EFFORT`.

The outcome is settled from the turn itself (`agent.effort_outcome`): `long`
at 8 or more tool calls, `short` below, `did_not_finish` otherwise, beside the
level it ran at, its rounds and its cost. Whether a person flagged or reverted
it is a join on the decision's turn id. That table is what says whether the
turns Jev would raise are the ones that turned out to need it; until it does,
`effort` stays out of `JEV_ENFORCE`. No real turn has asked the question yet.

## Amendment: the recorded cost was the session's, not the turn's

The `img-mba` amendment above says keeping the latest `total_cost_usd` "was
exact for cost". It was exact for a session's first turn and wrong for every
turn after it. That measurement sent two messages into one run and stopped
there; it never asked what a *resumed* session reports, and every turn of a
conversation after the first resumes one.

Found in production's own rows: inside every conversation `cost_usd` only ever
rose (0.13, 0.23, 0.56 ... 2.98, 3.33 in one of them), and a turn of one model
round and 953 output tokens was recorded at $2.88. Then measured directly,
three turns on one session with `resume=`:

| Turn | `total_cost_usd` | `model_usage` cache writes | `usage` cache writes |
|---|---|---|---|
| 1 | 0.0378 | 18,696 | 18,696 |
| 2 | 0.0400 | 18,788 | 92 |
| 3 | 0.0422 | 18,865 | 77 |

The session id was the same on all three. So `total_cost_usd` and
`model_usage` are running totals for the session and survive a resume, and
`usage` is the turn's own. Summing the ledger charged a conversation's first
turn again on each later one: 68 costed turns summed to $41.43, and
re-measured they come to $14.17.

**What changed.** `app/costing.py` takes a turn's share as the session's total
less the total its previous turn recorded, per model as well, and a total
below its baseline is a session that started over. `signals.per_turn` applies
it once, in `record_turn`, before the ledger write, and leaves the result on
`Turn.usage` - so the `effort` outcome settled afterwards carries the turn's
own cost too, which it did not. The totals are kept as reported in
`turn_outcomes.session_cost_usd` and `session_model_usage`, with the CLI's
`session_id`, because the next turn's baseline is read back from them
(`PostgresSessionStore.session_baseline`). If that read fails the cost is
recorded as NULL: unknown, where the total would be a confident wrong number.

**Rows already written.** `repair_session_costs` runs at startup, before the
first request. A conversation's turns are re-measured from each other in the
order they started; a turn outside any conversation ran in a session of its
own and is left as it was. Each row's total moves to the `session_*` columns,
which is also what marks it done, and the conversation's current session id is
written on its rows so the first live turn after the deploy is measured from
the last of them. Run against a copy of production's rows without writing: 68
rows, none negative, chat $9.89, reflection $3.07, review $0.82, MCP $0.39.

**What this does not fix.** A session's totals are a baseline only if the
previous turn recorded them. A turn that died before its result leaves none,
and the turn after it is then charged for both; the money is still counted
once. `effort` outcomes settled before this hold a session total in
`cost_usd` and are not rewritten. And nothing here would have caught the
defect sooner than a person reading rows: a check that flags a turn whose
cost is out of line with its own tokens is part of the cost view that follows.

Review of the change found two holes in that repair, both closed before it
merged. It measured unrepaired rows only from each other, so rows an older
image wrote after a rollback, or the second half of a conversation a limit
had cut, began from nothing and counted money twice; it now reads the
conversation's repaired rows as well. And it treated a conversation as one
session, where a scheduled run starts its own; that row is now measured from
nothing. A live turn in a conversation the repair has not reached is
measured from the conversation's newest unrepaired total, ahead of any row
that names its session (after a rollback those are stale), unless a
scheduled run that began a session came between, with or without figures of
its own. Its `session` event is what says it began one: a run that failed in
setup has none, and the chat's old session carries on past it. What stays: a fresh session started for any other reason, whose first
total is not below the old session's last, cannot be told from a continued
one and is under-charged by the old total. The reviewer also measured, with
the CLI against a stub API, that a session's totals carry on per session id
when another session runs in between.
