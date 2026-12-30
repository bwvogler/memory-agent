# 0032 — Household tables are real tables, and a public site's whole access is SQL a person approved

**Status:** proposed

Stage 1 (tables, private) is built and described under **Note on
verification**. Stages 2 to 4 (sites) are decided here and not built.

## Context

Two things were asked for, one built on the other.

The household wants ad hoc tables in the wiki: Christmas presents, days
without childcare, bits of work. And it wants to restructure them later - add
a column, remove one, split one in two - with the agent carrying the existing
data across. A folder of pages with frontmatter already does a weak version
of this (ADR 0018), and falls down exactly where a table is wanted: it cannot
be summed, a hand edit to one field is a file rewrite, and a list field does
not survive a Revert as a list.

Then it wants to give a table an outside face: a small site the agent designs
by conversation, at a shared public address, where neighbours sign in with
Google and read or write within limits a person approved. A lending library,
an RSVP page, a wish list. A non-coder should be able to say "make the title
bigger" and watch it change.

The second is the hard one, and not because of the front end. Until now every
writer to this database was a household member or the household's agent.
A site means people outside the household write rows, and the agent that
later reads those rows can also read the household's email.

## Options considered

In the order they were put to the owner:

1. **Build no public face.** The agent drives a Google Sheet and Form.
   Nearly free, and the data leaves the wiki.
2. **Snapshot and inbox.** The public side holds its own copy and collects
   submissions; the app pushes and pulls. Nothing public holds a key to the
   database. Two copies that can disagree, and a second datastore.
3. **Fixed kinds of page** (RSVP, sign-up, list) with the agent filling in a
   template. Safe, and "change this little thing" is mostly "no".
4. **Agent-designed pages over a restricted database role.** One copy of the
   data, changes show at once, and the exposure is whatever that role can do.
5. **No page at all**: a scoped agent neighbours talk to, or the table as an
   MCP server. Every visitor message is model spend, or needs a client few
   neighbours have.

The owner chose 4, with scripts allowed in the agent's pages from the first
version, and asked that the boundary for data leaving a table be a SQL query.

For storage, three shapes: JSON rows in one shared table, the same with
generated views, or real tables. The first makes every restructure a
bespoke tool and has no SQL boundary to offer. The second gives reads SQL and
leaves writes and reshapes awkward. Real tables make a restructure one
transaction and the public boundary plain SQL over real columns; their cost
is that the agent writes SQL, so safety has to come from somewhere other than
a fixed tool.

## Decision

**One rule holds it together: only a person's click changes what the public
can see or do.** The agent drafts and proposes. It never publishes.

### Tables

- **A household table is a real Postgres table in schema `household`**, and
  the agent creates and restructures it by writing SQL.
- **That SQL runs as a role that can reach nothing else.** `household_agent`
  owns `household` and `household_undo` and has no other grant
  (`scripts/household-roles.sql`). The app uses it over a second connection,
  `KB_TABLES_DATABASE_URL`. The role is the control. `app/tablesql.py`
  refuses a good deal before a statement is sent, and that is tidiness: it
  keeps the schema to a shape that can be copied and put back.
- **`KB_TABLES_DATABASE_URL` never falls back to `KB_DATABASE_URL`**, for the
  reason `PROD_READONLY_DATABASE_URL` does not. And the app checks rather
  than trusts: at startup, a tables connection that is a superuser or can
  read `public.table_changes` is the owner's, and tables stay off.
- **The owning role never reads or writes `household.*`.** Everything there
  was written by the agent. The post-change check refuses views, functions
  and triggers, but the owner touching that schema is the one way such a
  thing would run with the owner's rights, so it does not.
- **Three tools, all allowlisted** (`app/tables.py`): `mcp__tables__list`,
  `query` (one read, in a read-only transaction) and `run` (statements in one
  transaction: create, restructure, fill). No permission card, on the ground
  ADR 0008's amendment gave for skills: each change is shown and undone
  alone.
- **Undo is a copy, not a savepoint.** Before each `run`, every table is
  copied into `household_undo` inside the same transaction, with its links
  to other tables and its identity counters recorded. The change record is
  `public.table_changes`, written by the owner's connection, so the role
  whose SQL is being recorded cannot edit the record. Changes are undone
  newest first; an undo can itself be undone. The newest 50 copies are kept.
  Whole-schema copy is sized for a household and is the least proven part.
- **A Revert does not touch tables, and says so.** A savepoint is the wiki's
  files. `revert-preview` returns `table_changes`, and the Revert dialog
  names the changes it will leave standing.
- **A person edits a table in the Tables view**, outside the turn system like
  a hand edit to a page (ADR 0026): one cell, carrying the row version it
  started from, so a row that moved is a 409 and not an overwrite. That needs
  a single-column primary key; a table without one is read-only and says why.
- **A row has an address**, `/tables/<name>/<key>`, which a page or a reply
  links to like anything else. A link whose row is gone opens "This row no
  longer exists". A cell becomes a link only when its whole text is a known
  wiki path, the rule chat already uses.
- **What a row says is data.** A query's result goes to the model quoted line
  by line under a header saying so, and rows are never indexed by wiki search
  or offered as related pages. That is a prompt, not a guard, and it matters
  more once strangers can write rows.

### Checks are code, reached three ways

ADR 0007's lesson is that a rule a prompt states gets ignored, and a skill
here cannot ship a script. So each check is a pure function with a code and a
test (`app/tablecheck.py`): no key, a wiki link to a row that is gone, an
empty column, text that is really numbers or dates, a pointer at rows that
are not there, duplicate rows, an unused empty table, a table too large to
copy cheaply.

- **At the moment:** `run` returns, with its result, the wiki links its
  change just broke. A `Stop` hook sends a turn back once if it leaves them
  broken and files nothing.
- **Periodically:** `mcp__tables__check` runs all of them. The lint skill,
  the `kb-lint` subagent and the `/mcp` `lint` capability name it. Each
  finding has a stable title to file a task under, so a weekly pass does not
  file it twice. What each code means is in the image,
  `skills/kb-curator/references/checks.md`, and a test holds every code to
  being documented there.
- **In the view:** a table's page lists every check, and one that found
  nothing says "none" (ADR 0031's rule).

### Sites (not built)

- **A separate small app in this repository** (`publicsite/`), with no agent,
  no volume and no Gmail token, deployed as its own Fly app. It imports
  nothing from `app/`.
- **A site's whole access is a short list of named SQL statements**, stored
  with the design as one version. Publishing version *n* approves exactly
  both. A read is any single `SELECT`, joins included. A write is a single
  `INSERT`, `UPDATE` or `DELETE`. `:visitor` is filled by the server, never
  by the page.
- **Two more roles.** `household_site` (no login) owns the one function that
  runs an approved statement, so that statement has row access to `household`
  and no more. `site_public` (login) is what the public app connects as, and
  it may execute the functions in `site_api` and nothing else. A statement
  that names the wiki fails when the agent saves it, before any card.
- **The agent's page may contain scripts, and the browser confines them.** It
  is served with a `sandbox` policy, so it belongs to no origin: it cannot
  read the visitor's cookie, call a server, or load anything. Our wrapper
  page frames it, and its only door is `window.site`, which messages the
  wrapper. This flips ADR 0016's "raw HTML is not wanted" for one surface, on
  another origin, and for nothing rendered on the wiki's own.
- **Publishing is a card and a route.** `propose_publish` shows each
  statement's SQL beside the tables the database says it reads or writes, and
  the route that handles the click does the publish itself, never a later
  model turn.
- **The address is `/<household handle>/<slug>`.** The public app's
  configuration maps a handle to a connection, so there is no central
  registry and two households cannot collide. A slug is random or chosen.
  Slugs are never committed: this repository is public.
- **A restructure cannot silently break a published site.** Before a `run`
  commits, each published statement is prepared against the new shape; a
  failure rolls the change back and names the site.
  `tablestore.commit_checks` is the hook left for that.

## Consequences

**Good.** The household gets tables it can sort, sum and reshape, with an
Undo per change. The public boundary, when it comes, is something a database
enforces and a person can read.

**Costs and risks, stated and not solved.**

- **The agent writes SQL.** A bad statement can damage any household table,
  never the wiki. The answer is the per-change Undo, not prevention.
- **One more thing a Revert does not undo**, beside hand edits and skill
  undos. It is named in the dialog.
- **On a mount that uses the owning role, every household table is a
  writable directory on the mount**, outside savepoints (the amendments in
  ADR 0024). `guards.workspace_guard_for` stands in front of it lexically.
  The fix is the restricted mount role, which production does not use yet.
  That is a prerequisite for turning tables on there.
- **The approval card will show SQL.** The table list beside it comes from
  the database, but someone who cannot read SQL is trusting the statement.
- **A neighbour's text will reach the agent.** Quoted, and kept out of
  search. A prompt.
- **ADR 0023 loses something.** One public process will hold every
  household's narrow credential. It is narrow: execute on a few functions.
- **Script from one visitor's row can run in another visitor's frame** if the
  agent's page uses `innerHTML`. The sandbox bounds it to that visitor's
  approved statements; a check will flag the pattern.

## Note on verification

Stage 1, in a cloud session with no Docker:

- **The fast tier passes** (2,172 tests), with ruff and ty clean. It covers
  the SQL rules, each check, the view's arithmetic and undo rules, the hooks
  and the agent wiring.
- **The role and the store were run against a real Postgres 16** started in
  that session: the probe in `tests/test_household_roles.py`, as shipped,
  with `scripts/household-roles.sql` as shipped. As `household_agent` every
  reach outside `household` was refused by the database (the wiki through
  both its table and its view, a ledger, the change record, the search
  index, `CREATE` in `public`, `SET ROLE`); a restructure that added,
  dropped and retyped columns and dropped a linked table was undone to an
  identical state, redone, and undone again; and the owner's URL given as
  the tables connection was refused. **That test has not run in its own
  tier**: `pytest --container` needs Docker, and the stack's Postgres is 18.
- **The Tables view was driven in a headless browser** against the app
  running locally on that database, with no wiki mount: list, sort, search
  with its hidden count, cell edit, a refused value, add row, delete row,
  undo from the history, a row's own page, a link to a missing row, and a
  phone profile. A cell holding `<img onerror=...>` was drawn as text.
- **No agent turn has called any of these tools.** The prompt paragraph, the
  tool descriptions and the Stop hook have been run by tests and by hand,
  never by a model.
- **Nothing exists in production**: no role, no variable. The restricted
  mount role is not live there either.

Not verified, and to be checked as each stage opens: that a `sandbox` frame
cannot navigate itself elsewhere under the wrapper's policy; how much column
detail a statement's plan gives reliably; whether a Fly deploy token for a
second app needs anything new; Google's consent-screen requirements for a
public sign-in.
