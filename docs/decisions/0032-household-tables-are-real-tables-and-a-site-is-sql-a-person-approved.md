# 0032 — Household tables are real tables, and a public site's whole access is SQL a person approved

**Status:** accepted

All four stages are built: tables, the public surface in the database, the
public app, and the agent's tools with the Sites view. None of it is live.
**Note on verification** says what was run and what was not, and one
decision here rests on an answer that never arrived: the owner asked whether
a generic row store could be shown as real tables, was answered, and the
reply to the question that followed did not reach the session. Real tables
is the recommendation the approved plan carried, with that said at its top.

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

### Sites

- **A separate small app in this repository** (`publicsite/`), with no agent,
  no volume and no Gmail token, deployed as its own Fly app by its own job.
  It imports nothing from `app/`.
- **A site's whole access is a short list of named SQL statements**, stored
  with the design as one version (`public.site_versions`). Publishing
  version *n* approves exactly both. A read is any single `SELECT`, joins
  included. A write is a single `INSERT`, `UPDATE` or `DELETE` on one table.
  Parameters are named and compiled to typed lookups in one JSON argument,
  so nothing a page sends is concatenated into SQL. `:visitor`,
  `:visitor_name` and `:visitor_email` are filled by the server, never by
  the page.
- **Two more roles.** `household_site` (no login) owns the one function that
  runs an approved statement, so that statement has row access to `household`
  and no more. `site_public` (login) is what the public app connects as, and
  it may execute the functions in `site_api` and nothing else. A statement
  that names the wiki fails when the agent saves it, before any card: it is
  dry-run with `EXPLAIN` on the tables connection, and the plan is also
  where the list of tables it reads and writes comes from.
- **The agent's page may contain scripts, and the browser confines them.** It
  is served with a `sandbox` policy, so it belongs to no origin: it cannot
  read the visitor's cookie, call a server, or load anything. Our wrapper
  page frames it, and its only door is `window.site`, which messages the
  wrapper. This flips ADR 0016's "raw HTML is not wanted" for one surface, on
  another origin, and for nothing rendered on the wiki's own.
- **The agent cannot publish.** Its eight tools (`app/sites.py`) are all
  pre-approved because none of them changes what the public sees.
  `propose_publish` writes a row in `public.site_proposals` and a card in
  the chat; the card carries no SQL and decides nothing, and its button
  opens the site's page. There the review is drawn from what the server
  holds for that request: who can use the site, every statement with what
  the database says it touches, the SQL, and what the checks found.
  `POST /api/site-proposals/{id}` does the publish itself, never a later
  model turn, and a request is claimed once, so two clicks are one
  publication. A person can ask from the site's page too, and gets the same
  review.
- **A newer draft lapses a pending request.** What approving publishes is
  the version the request names, so without this the preview beside the
  button would show something else. The agent asks again.
- **A publish can carry a table change.** A restructure that would break a
  published statement is rolled back naming the site, so the way through is
  one click that does both: the agent saves statements dry-run as if the
  change had been made (`after_sql`), proposes with the change attached, and
  approving runs the change, then publishes, and undoes the change if the
  publish fails.
- **The preview is the public app's.** The wiki mints a token and frames
  `<public>/preview/<handle>/<token>`; a preview runs the draft's reads on
  real rows and never writes. A successful draft tool call carries a `site`
  target, and the client follows it into the pane, so a change asked for in
  chat is seen as it lands.
- **The address is `/<household handle>/<slug>`.** The public app's
  configuration maps a handle to a connection, so there is no central
  registry and two households cannot collide. A slug is random or chosen.
  Slugs are never committed: this repository is public.
- **Nine site checks** (`app/sitecheck.py`), to the rules the table checks
  follow: returned by the draft tools, shown on the review, listed on the
  site's page with "none", and run by `mcp__sites__check` for lint.

Two things differ from the plan this was built from. The click's route is
`/api/site-proposals/{id}` and not `/api/sites/publish/{id}`, which a site
named `publish` would have made ambiguous. And a proposal is a table row,
not only a conversation event, because a person can ask from the site's page
with no conversation at all.

## Consequences

**Good.** The household gets tables it can sort, sum and reshape, with an
Undo per change. The public boundary is something a database enforces and a
person can read.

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
- **The review shows SQL.** The line above each statement comes from the
  database, but someone who cannot read SQL is trusting the statement. A
  bad one can reach any household table, never the wiki.
- **A neighbour's text reaches the agent.** Quoted, and kept out of
  search. A prompt.
- **ADR 0023 loses something.** One public process holds every
  household's narrow credential. It is narrow: execute on a few functions.
- **Script from one visitor's row can run in another visitor's frame** if the
  agent's page uses `innerHTML`. The sandbox bounds it to that visitor's
  approved statements, and `site-unsafe-html` flags the pattern.
- **`RTCPeerConnection` still works inside the frame.** Measured: the
  policy's `webrtc 'block'` is not enforced by Chromium, so a script could
  signal out through a STUN address. What it can carry is what the page's
  approved reads return to that visitor.
- **The wiki page frames another origin**, which it never did. The frame is
  the public app's wrapper, sandboxed again by the wiki, and the public app
  allows it only from the origins in `PREVIEW_ANCESTORS`.
- **A running turn that changes a draft takes the centre pane**, as a new
  plan does, including on a page loaded at another address while that turn
  runs.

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
  the tables connection was refused. The session had no Docker, so the
  test's own tier ran in CI instead: see the end of this note.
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

Stages 2 to 4, in the same kind of session:

- **The fast tier passes** (2,382 tests), with ruff and ty clean over `app`,
  `publicsite` and `tests`.
- **The acceptance probe in `tests/test_site_public_role.py` passes against
  that Postgres 16**, with both grants files as shipped. Controls first; then
  as `site_public` no table is readable and no role assumable, an
  unpublished site and an unlisted statement are refused, the visitor is
  always the signed-in one, and a statement naming the wiki cannot be
  saved. For publishing: a request publishes nothing until approved, a
  newer draft lapses it, two approvals at once give one publication and one
  refusal, a rejected request cannot be approved, and a carried table
  change that would break the site leaves both the tables and the request
  as they were.
- **The public app was driven in headless Chromium** against a real
  Postgres with a stubbed sign-in. From inside the agent's frame: origin
  `null`; cookies and storage throw; `fetch`, XHR, WebSocket, beacon, image,
  script, stylesheet and prefetch are blocked to this server and to another;
  a popup, top navigation, a form post, `eval` and `alert` do nothing; and
  navigating the frame elsewhere ends on the browser's error page with no
  request reaching the other site. WebRTC is the exception, above.
- **The whole flow was driven in a headless browser** with both apps running
  locally: the Sites list and a draft's page with its preview framed from
  the public app; a write in the preview refused; an edit made through the
  real `mcp__sites__edit` handler showing in the preview; a request made
  from the page and its review; a click on a lapsed request refused and the
  page correcting itself; a request made through the real `propose_publish`
  handler inside an unfinished turn, whose card appeared and whose site
  took the pane; Publish clicked in two tabs at once, giving one row in
  `site_publications`; a visitor in a separate browser borrowing a row,
  which then showed in the household's table and under "Who has opened it";
  Unpublish, after which the address answered 404; a replay of the finished
  turn, which left the pane alone; and a phone profile. Hostile text in
  every field the painter reads produced no element but text.
- **The agent's part was a stand-in.** The tools' handlers were called by a
  script. No model has called a site tool, read the skill, or designed a
  page.
- **CI ran the container tier on each stage's commit, and it passed**: the
  real image and stack, Postgres 18. That is `tests/test_household_roles.py`,
  `tests/test_site_public_role.py` and `tests/test_mount_role.py` in their
  own tier, and `tests/test_publicsite_image.py`, which builds the public
  app's image and takes a visitor's click through to a row.
- **Not run at all:** a real Google sign-in; a deploy of `publicsite`; any
  role or variable in production.

Still unknown: whether a Fly deploy token for a second app needs anything
new, and Google's consent-screen requirements for a public sign-in.

## Amendment: provisioning does the steps that were a person's, all but one

Turning this on took six steps only the owner could do: switch the mount to
its restricted role, create three database roles and run two grants files,
set three variables on the wiki app, create the public Fly app with its
token, set its secrets, and make the Google client and a hostname. The
owner asked whether the Terraform that makes a household (ADR 0023) could
do them. It now does all but the Google client.

- **The roles are made by a script Terraform runs**, as the mount role is,
  and for its reason: a role made through Neon's API joins
  `neon_superuser`. `deploy/bin/table_roles.sh` creates `household_agent`,
  `household_site` and `site_public` by SQL, runs
  `scripts/household-roles.sql` and `scripts/site-public-role.sql`, and
  stops unless each role is a member of nothing, `household_site` cannot
  log in, `household_agent` cannot read the change record, and the owner
  can `SET ROLE household_site` (without which the app cannot create
  `site_api.run`). It stages `KB_TABLES_DATABASE_URL` on the household's app
  and the household's credential on the public app. It shares
  `deploy/bin/roles_lib.sh` with `mount_role.sh` and keeps that script's
  rule per secret: each password is made fresh for the run and kept
  nowhere, so one an app already holds is never changed.
- **`infra.tables` in the registry asks for it**, and the module refuses it
  without `mount_role`. That is the prerequisite in **Consequences**, held
  by a validation and no longer by a sentence.
- **The public app is its own module, one per operator**
  (`deploy/terraform/modules/public_site`, asked for by a `public_site`
  object in `operator.json`): a DNS record with no Access application, the
  Fly app with no volume, its certificate and deploy token, `PUBLIC_URL`,
  `PREVIEW_ANCESTORS` worked out from the households' hostnames, and a
  `SESSION_SECRET` staged only if the app holds none, since a new one signs
  every visitor out.
- **The public app reads one secret per household**,
  `SITE_DATABASE_<HANDLE>`, beside the single JSON `SITE_DATABASES`. One
  JSON secret could not be provisioned: nothing can rebuild it without every
  household's password, and none is kept. A handle cannot hold an
  underscore, so a secret's name maps back to exactly one handle. Given
  both ways with different values, the app reports itself not configured.
- **It is deployed by the operator's workflow**, planned from the commit it
  reports at `/healthz` and against `publicsite/` alone
  (`scripts/deploy_plan.py`, `deploy/bin/deploy_public_site.sh`). The
  `site deploy` job, `deploy/public-site.json` and the planner's second
  target that this record's stage 3 added to this repository are gone,
  with this repository's other deploy jobs. Nothing an operator chooses is
  in `publicsite/fly.toml` any more.

**What stays a person's.** The Google sign-in client and its consent
screen: Google's guidance for a custom client is its console, and the one
API that created OAuth clients, for its Identity-Aware Proxy only, was
deprecated in January 2025. Its id and secret are set on Fly by
hand once, as the model key is. The operator's README has the steps.

**One thing was measured on the way.** asyncpg sends a connection
parameter it does not know to the server as a setting, and the server
refuses the connection: `channel_binding=require`, which only libpq acts
on, fails with "unrecognized configuration parameter". So a connection
string staged for the Python apps leaves `channel_binding` and
`sslrootcert` out and keeps `sslmode`. The mount's string is still passed
whole, since TigerFS opens that one.

**Not done.** Taking a household down leaves its credential on the public
app (#129). The role probes in `tests/test_household_roles.py` and
`tests/test_site_public_role.py` still make their own roles; the new tests
assert the same refusals against roles the script made, in the fast tier.

**Verification.** The scripts ran against a real Postgres 16 with password
authentication and stand-ins for `flyctl`: the three roles made and
confined, a second run changing nothing, a failed hand-over finished by
the next run without touching the other app's role, each refusal, and each
guard removed in turn to see a test fail. `terraform validate` passes for
the template with and without a public site, and a plan with invented
credentials listed the ten resources of one household with tables plus the
public app. **Nothing has run against Fly, Neon, Cloudflare or Google.**
Not known in particular: whether the owning role Neon makes may grant
itself `SET` on a role it created (the script says so if not), what
Neon's connection strings carry beyond `sslmode`, and whether a Fly
certificate is issued for the public app's hostname as it is for a
household's.

## Amendment: what the first review of the pull request changed

Three reviewers took one area each and a fourth pass tried to break each
finding (#131). Twenty stood. Two changed something this record says.

- **A preview no longer runs a draft's reads unasked.** The risk above
  bounds the `RTCPeerConnection` gap by "what the page's approved reads
  return". For a preview that was wrong: it ran the newest draft's
  statements, which the agent saves without asking, and the page opened the
  preview by itself. One steered turn could have read any household table
  into a page running in a member's browser. Now a preview address is made
  unasked only for statements that are the published ones or that a person
  has already let a preview run (`sites.preview_reads`); otherwise the pane
  names the reads and shows a button. The address is good for those
  statements only (`site_previews.reads`, checked in
  `site_api.statement_for`), so a draft saved afterwards is not run through
  a page already open. Changing only the page's HTML needs no press, which
  keeps "change this little thing and watch it" as it was.
- **Each statement of the agent's is sent over the extended protocol**
  (`tablestore._one`). `conn.execute` with no arguments runs every command
  in its text, and a string continued across a newline made
  `tablesql.split` count three statements as one, so a `COMMIT` ended the
  change's transaction ahead of every check in it: the error said nothing
  was changed, the change stood, and it had no record and no Undo.

The rest, briefly. The owner-URL check ran before the table it reads
existed, so it passed on a first start: the table is made first, and an
owner is also known by reading the wiki or being able to create a schema.
`scripts/household-roles.sql` could not be run by an owner that is not a
superuser, which is every managed database: it now grants the owner `SET`
on `household_agent` without `INHERIT` and does the schema's grants as
that role. A `text[]` column stopped every table check. A query result
with two columns of one name is refused. Sign out did not delete a
`__Host-` cookie. `query_to_xml` and its kin are refused in a site
statement, since a plan shows no table for them. A key cell is not edited
by hand. Two presses on one Undo are one undo. `site_events` older than
180 days are removed at startup. A visitor with no name is "Guest", never
their address.

Left open, as issues: undo does not put back index names, constraint
names or a table's comment (#132), and a change cancelled while it commits
can stand unrecorded (#133).

Verification: the two container probes were run against a local Postgres
16 with the new checks, and the hidden-`COMMIT` check fails with the fix
taken out. The role script ran as an owner that is not a superuser, twice.
Not run: the first-start check as such an owner after the fix, and the new
"Show preview" button in a browser.

## Amendment: the second review

The fixes above were reviewed again and four findings stood, none high.

- **A site statement may call only the functions in `sitesql._FUNCTIONS`.**
  Refusing `_to_xml` by name was a list, and `ts_stat` runs its text as a
  query too. Names cannot be the rule, so it is turned round: a call to
  anything not on the list is refused by name, as is a function called by a
  quoted name or anything spelled with `U&`. The cost is a correct statement
  refused for using a function nobody has checked; adding one is a reviewed
  change to that list.
- **The page keeps no preview address.** It kept one for twenty minutes,
  which the tie between an address and its statements made wrong: after the
  agent changed a draft's statements the pane showed the old address, every
  read failed, and the button was never drawn. The server is asked on every
  mount.
- **A press names the draft it was shown** (`draft` in the `needs_click`
  answer, sent back as `allow`), so a draft the agent saved in between is
  asked about again, not allowed unseen.
- **The tables pool caches no plans** (`statement_cache_size=0`), since a
  kept `RETURNING *` failed once its table changed shape.

Verification: both probes run against a local Postgres 16 with a check for
each. Still not looked at in a browser.

## Amendment: the third review

The function list was read off a copy of the statement in which comments
and strings had been replaced, and Postgres reads the original. Three
spellings hid `ts_stat` from it: a comment between the name and its
bracket, a backslash in an `E''` string continued on the next line, and a
`$` in a name. A scanner disagreeing with the database's own reader is
what each of the three reviews found, so the places they can disagree are
removed: **a site statement holds no comment, no backslash and no `$`**.
What is left is `'text'` and `"name"`, each ended by its own quote.

That is still a rule in the app and not in the database. The control that
needs no scanner is to run a statement as a role granted only the tables
its plan named; it is not built (#134).

The list also took `ON CONFLICT (...)`, `JOIN LATERAL (...)` and a quoted
table's column list for calls. Those are let through.

## Amendment: the fourth review, and what the function list is not

A fourth spelling: Postgres calls a one-argument function written as a
field, `(x).ts_stat`, with no bracket after the name, so the list was never
consulted. This one is not a scanner reading text differently from the
database. A field taken from a bracketed value is now refused, at the cost
of `(row).column`.

Four reviews, four ways round. So, stated plainly: **the function list is
tidiness, like the rules in `tablesql.py`, and not a control.** What holds
a site statement today is that a person reads its SQL before publishing,
and that `household_site` can reach household tables and nothing else. What
the list cannot be trusted to hold is the review's line about *which*
household tables a statement reads. Until the database holds a statement
to its plan's tables (#134), a household that keeps a table it would not
want any visitor to read should not publish a site whose statements take
text from the page.

## Amendment: the database holds a statement to its plan's tables

The amendment above left one thing unbuilt and said what not to publish
until it was. It is built (#134).

`household_site`, the role an approved statement runs as, could read and
write every household table, so which tables a statement reached was held
only by the app's reading of its text. Now the role is granted no table by
default. The app grants it each table together with four row-level
policies, and each policy asks `public.site_may` whether the statement
running in this transaction was approved for that table. `statement_for`
records that, from the `reads` and `writes` saved with the statement when
its plan was taken, in `public.site_running` under the connection's pid and
transaction id. A statement that reaches any other table finds no rows in
it and changes none.

Measured against a local Postgres 16, with statements written straight
into a published version as if a fifth way round the text checks had been
found: `query_to_xml` over another table returns an empty document, where
the same statement recorded as approved for that table returns the row; a
`DELETE` elsewhere changes nothing and an `INSERT` elsewhere is refused
with 42501. With the policy made to answer yes, or the second ask allowed,
those tests fail.

Choices, and what was given up:

- **Row-level policies, not a role per site or per statement.** A function
  that is `SECURITY DEFINER` cannot `SET ROLE`, and `run` has to be one.
  Roles per statement would also be objects of the whole database cluster,
  made at run time by the owning role.
- **A table, not a setting, says what is running.** A setting can be set
  by the statement it is meant to hold. The row is written only by
  `statement_for`, and the first statement of a transaction keeps it: the
  statement's own role may call `statement_for`, and could otherwise trade
  its tables for another published statement's. Every call, a read
  included, therefore writes one small row.
- **A read of a table outside the plan is empty, not an error.** That is
  how a policy refuses. A statement that legitimately needs a table its
  plan did not show would read nothing from it and say nothing; none is
  known, since the plan is the database's own.
- **A table a statement changes it may also read.** `UPDATE ... WHERE` and
  `RETURNING` need it, so the review's "changes X" means "and may read X".
- **The policies name their table**, so the check is made once for a scan
  and not once for a row, and so they are put back inside every change and
  undo. One altered or dropped in between is mended by the next change,
  not before.

Not held by this: anything a statement could do that is not a household
table, which is whatever PUBLIC may (a temporary table, a large object, a
built-in function). The function list still stands in front of those and
is still not a control. The earlier amendment's advice about a table no
visitor should read no longer applies.

Nor is a foreign key's own action held: it runs as the table's owner and
skips the policies. A delete approved for one table cascades into a table
that refers to it `ON DELETE CASCADE`, and the plan, and so the review,
does not show that. An insert likewise learns whether the key it names
exists. Measured on PostgreSQL 16. It is the schema doing what it was
told, so it is recorded and not prevented.

`scripts/household-roles.sql` takes back the default grant an earlier
version set; existing tables are put right at the app's next start. Not
run on Neon, and not on a PostgreSQL other than 16.

The policies made one thing matter that had only been cosmetic: the list
of tables saved with a statement. The dry run that produces it wrote the
statement's argument in as the constant `'{}'::jsonb`, so the planner
folded each parameter to NULL, proved a condition such as `id = :id`
empty, and returned a plan naming no table. Such a statement was saved as
reading nothing, and under the guard returned no rows to anyone. A review
of this change found it before it merged. The stand-in is now a subquery
(`(SELECT '{}'::jsonb)`), which the planner cannot evaluate, and the
container test saves a read and a write with a parameter in their
conditions through `check` and runs them. A statement saved before this
is put right by saving it again; no site had been published.

Rolling back to an image from before this amendment leaves the policies
on the tables while that image's `statement_for` records nothing, so
every site reads empty until the newer image is deployed again. That
image also counts the guard's policies as ones a change left behind, so
it refuses every table change while a guarded table exists. Nothing is
lost, and only a household with sites switched on has the policies.

## Amendment: the public app says what it is and what it keeps

Google's consent screen asks for a home page and a privacy policy, and the
app served neither: `/` was a 404 saying "Nothing here" and `/privacy` was
the framework's own JSON 404. Both are pages now (`publicsite/about.py`),
served to anyone, with no database call, whatever else is configured.

- **The policy is written from the schema and held to it.** It names what
  `site_visitors` and `site_events` hold, what a statement may save beside
  it, both cookies and the host's access log. Tests compare the 180 days,
  the cookies, the scopes and the two tables' columns with the code, so a
  new column fails until someone has read the page. What a test cannot
  hold (not sold, deleted on request) is a promise the operator makes, and
  the template's README tells them to read it first.
- **Some of what it says is less flattering than usual, because it is so.**
  The household's AI assistant can read what visitors save, so that text
  reaches the companies behind it. Chats and notes can repeat it and never
  expire. And the log is deleted when the household's app next starts after
  180 days, not on the day; that now happens with sites switched off too.
- **Deleting a visitor is a file run by hand,
  `scripts/forget-site-visitor.sql`.** The first draft had two statements
  in a README, and a review found what they missed: a row deleted from a
  table is copied whole into `table_changes`, which nothing expires, and
  into the undo copies. So the file clears the household's whole undo
  history for its tables. Scrubbing one person out of it was not tried: a
  copy is of every table, and a record with a hole in it cannot be undone.
  The container tier runs the file. The log rows stay, tied to nobody, by
  the foreign key's `ON DELETE SET NULL`.
- **Who runs it is a setting, and a contact address is required.** The
  repository is public and every operator is someone else. `operator.json`
  gains `public_site.service_name` and `contact_email`, staged as
  `SERVICE_NAME` and `CONTACT_EMAIL`. Both are optional in the registry, so
  an operator who has not added them can still deploy their households, but
  the public app reports itself not configured without an address and lets
  nobody sign in: asking for someone's details while not saying who to ask
  about them was judged worse than not working.
- **The Google client is entered in a browser.** Saved as two secrets of
  the operator's repository, it is staged on Fly by the public app's next
  deploy, the way a household's `TYPESAFE_API_KEY` already was. Before, the
  only route was `fly secrets set`, which takes a laptop.
- **`privacy` is a reserved handle** in the public app, the registry check
  and the household module. `/` cannot be one. An address with one part was
  never a household's, so this is about `/privacy/<site>` reading as ours.
- **Crawlers may fetch these two addresses** and nothing else, in case
  Google's check of the branding reads `robots.txt`; that it does is a guess.
  Everything still carries `noindex`.

Google's own documentation, read on 2 January 2027, asks for no scope
verification for `openid email profile`. Showing the app's name on the
consent screen takes brand verification, which needs these two pages and
the root domain verified in Search Console. Its pages disagree about a
terms-of-service link, and there is none here. Not done: a brand
verification, or any real sign-in.

## Amendment: sites came up once and were refused at every start after

The app creates the functions in `site_api` at each start, and began by
taking everyone's right to call them with `REVOKE ALL ON ALL FUNCTIONS IN
SCHEMA`. `run` is in that schema and belongs to `household_site`. At the
first start it does not exist yet. At the second it does, and an owner that
is not a superuser is refused the whole statement, so sites went
`unavailable` with "setup failed" on the first restart after they were
switched on. Production showed it. The container tier had run the setup
twice and passed, because the test stack's database user is a superuser.

Now each function the owner holds is revoked by name, and `run` revokes its
own, as it already did. `tests/test_sites_boot.py` starts the app's tables
and sites three times as an ordinary owner, and fails without the change.
Nothing was lost while it was broken: the functions and tables from the
first start stay, so a published site would have gone on answering, while
the household could not design or publish one.
