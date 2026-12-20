# 0024 — The work ledger is a table, and the agent gives up its shell

**Status:** proposed

## Context

ADR 0006 adopted beads because work discovered in a turn had nowhere to go.
That argument still holds. What has changed is the list of things this
deployment has paid for the choice of *tool*, none of which are about the idea
of a ledger:

- **The ledger is per user and the wiki is not.** `bd` finds its graph by
  walking up from cwd, so each login has a private one while
  `kb.export_backlog` writes one shared `memory/backlog.md`. ADR 0012 calls
  this a live defect and is still `proposed`.
- **It is the only reason the agent has a shell.** `Bash(bd:*)` is the single
  Bash entry in `allowed_tools`, in `agent._options` and again for reflection.
  ADR 0015 leans on that narrowness as a security boundary; the boundary
  exists to admit one binary.
- **It is an external binary with its own schema.** A retracted release
  migrated every ledger forward and the pinned one refused to open them
  (`img-4r2`). `bd create --status` stopped existing and signal capture went
  quiet, in the app and then again in `skills/kb-curator/SKILL.md`. A command
  that lives in skill prose is covered by no test tier.
- **It fails silently by design.** `kb.py` logs-and-continues when `bd` is
  unreachable, so a broken ledger and a working one look the same at runtime,
  and a stalled `bd` subprocess was one of the ways a turn wedged the
  instance.
- **It lives on the volume.** Reading it from a laptop needs `scripts/fly.sh`
  to wake the machine and smuggle a quoted command past `flyctl ssh -C`. The
  volume is unreplicated, and ADR 0006 already had to regenerate
  `backlog.md` partly to get a copy into Postgres.
- **Every volume ledger uses the prefix `kb`**, which ADR 0023 found would
  collide across households because ids are a join key.

What the agent actually uses is small: file a thing, list what is ready,
change status or priority, add a note, mark one thing as blocking another. A
dependency-aware issue tracker with a version-controlled database underneath
is a large tool for that, and the features that distinguish it are the ones
this deployment forbids — `_BEADS_OVERRIDES` exists to switch off bd's memory
and its git protocol.

## Decision

**The deployed app keeps its work ledger in Postgres tables and the agent
reaches it through an in-process MCP server, `tasks`. `bd` leaves the image,
and `Bash(bd:*)` leaves `allowed_tools`.**

**The tables go in the KB database, not the session database.** Three reasons,
the first decisive: `KB_DATABASE_URL` is required and `SESSION_DATABASE_URL`
is not, and `signals.py` already keeps bead filing in a separate `try` from
the ledger write because "losing the denominator is survivable, losing the
evidence that a turn went wrong is not." Evidence must not depend on the
optional store. Second, `kb_chunks` is the precedent for an app-owned table
beside the wiki (ADR 0020). Third, the KB database is the unit ADR 0023
replicates per household, so the ledger is per household with no prefix
scheme. Neither database is covered by a savepoint, so the ledger still does
not revert with the wiki, exactly as ADR 0006 accepted.

**Shape.** `tasks` (text id, title, body, status, priority, labels, filed_by,
created/updated/closed timestamps), `task_blocks` (blocker, blocked) and
`task_notes` (append-only). Status is `open`, `deferred` or `closed`. "Ready"
is one query: open, with no open blocker. There is one graph for the
household; who filed a task is a column, which is where ADR 0012 wanted it.

**Tools.** `mcp__tasks__add`, `list`, `update` and `note`, built the way
`mcp__wiki__search` and `mcp__ask__ask_user` are and allowlisted by name. They
are deferred behind tool search like those two, so the prompt names them (ADR
0021). Application code — signals, `evolve.request_consolidation`, the
`guide-gap` filing, the shipped-work reconcile — calls the same Python
functions directly rather than a subprocess.

**Ids are preserved.** Existing beads are imported with their `kb-` ids, so
every citation in this repository, `docs/shipped-beads.jsonl` and the copies
already pulled into the repo's ledger keep pointing at something.

**What does not change.** This repository's own `.beads/` ledger (prefix
`img`) stays on `bd`: there it is a developer tool, in git, used by Claude
Code, and none of the list above applies. Image-labelled tasks are still
created `deferred` and still travel to it (ADR 0010); only the transport
changes, from ssh into the volume to an authenticated read of the table.
Whether the agent should instead file image ideas straight to GitHub is a
separate decision and is not made here.

### Rejected

**Tasks as markdown files in the wiki.** They would be visible and editable
for free, and they would be inside the savepoint: reverting a turn would erase
the signal recording that the turn went wrong. A full-replace store is also
the wrong home for something several writers append to.

**Fix ADR 0012 and keep `bd`.** Moving the graph to `$WORK_DIR` repairs the
sharing defect and leaves every other item in Context where it is.

**A hosted tracker (GitHub Issues, Linear) for everything.** It makes the
ledger depend on a third party and a credential, and it turns every lint
finding about a household's wiki into an outbound write.

## Consequences

**The agent has no pre-approved shell at all.** With `Bash(bd:*)` gone, any
Bash command falls through to `can_use_tool`: a prompt on an interactive turn,
a denial on reflection and `/mcp`. `guards.kb_hazard` stays, since a person
can still click Allow. This is the largest security effect of the change and
it is a narrowing.

**The deferred-work guard gets a better test.** `guards._FILED` is a regex
over shell text looking for `bd create`; it becomes "did a `tasks` tool run in
this turn", read from the tool calls. The laptop path (ADR 0019) shares that
code and offers the prod volume ledger as one of its two destinations, so it
needs a route to file into the table instead of `scripts/fly.sh --write`.

**Seeded skills in every wiki will keep saying `bd`, and seeding will not fix
most of them.** `bootstrap/skills/{ingest,lint,reflect,views}` and
`skills/kb-curator` all carry `bd` commands in prose. The seeder replaces only
files still matching the hash it shipped, and reflection's one permitted edit
is a skill's `description` — so a skill reflection has ever touched counts as
human-edited and is left alone with a warning. Those skills would then tell
the agent to run a binary that is gone, through a tool that now prompts. The
migration has to rewrite the `bd` lines in edited skills deliberately, or the
change lands as the agent asking permission to run `bd` on every lint.

**`bd prime` goes, and with it `_BEADS_OVERRIDES`.** The instructions become a
short block this repository owns. ADR 0006 chose `bd prime` so the text would
track the binary; with no binary there is nothing to drift from, and no third
rule a release could add unannounced.

**Migration order matters, for the reason ADR 0012 gave.** The image that
first boots with the table must import every `$WORK_DIR/*/.beads` before any
turn can file into an empty ledger, which means `bd` stays in the image for
exactly one release, used only for `bd export`. Per-user graphs merge into
one; an id present in two of them has to stop the import rather than pick a
winner. The image that follows drops the binary and roughly the 100 MB ADR
0006 attributed to it.

**`memory/backlog.md` survives, with one of its two reasons gone.** It no
longer exists to get a copy off an unreplicated volume. It still renders in
`/kb` with no UI work, and it stops flipping between users because there is
one graph to project.

**What is lost.** Dolt's history of every field change, which nothing here
reads; `bd dep tree` and the rest of bd's reporting; and `bd import`'s
stale-skip, which currently protects a locally edited bead from an older prod
copy during a pull. The pull keeps that protection only if it still imports
through `bd` on the repo side with `updated_at` carried across.

**ADR 0009 loses one of its three reasons and keeps the decisive one.** The
ledger no longer pins the deployment to one machine. `kb.git` and scratch
still do, and the savepoint argument is untouched.

**The silence stops being structural, but only if the code chooses that.** A
table sits behind `kb._pool`'s timeouts and can be reported at `/healthz`
beside `transcripts`. Writes are not retried on that pool, so a filing that
times out must be reported to the turn rather than logged and dropped, or
this reproduces the failure it is meant to end.

## Note on verification

Nothing here is built and nothing was measured against a prototype. The
Context list is taken from this repository's own records (ADRs 0006, 0009,
0012, 0015, 0023 and `CLAUDE.md`) rather than re-observed. Two things were
checked by reading: `Bash(bd:*)` is the only Bash entry in `allowed_tools`
(`app/agent.py`, two places), and the session database is optional
(`app/main.py` reports `transcripts: unconfigured`). A grep found `bd`
commands in six app modules, five skill files, eight test files and three
scripts; that is a count of files, not an estimate of the work.

Unverified and worth settling before this is accepted: how TigerFS presents
an app-owned table in the KB database on the mount, and whether the agent's
file tools can reach `tasks` rows that way. `kb_chunks` has the same exposure
today and nobody has looked.
