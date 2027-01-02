# memory-agent

A personal LLM wiki agent backed by TigerFS (FUSE → PostgreSQL). Users chat
with the agent; it writes and maintains a structured markdown knowledge base in
the TigerFS workspace.

## Architecture

- `app/main.py` — FastAPI app, routes, startup lifespan
- `app/agent.py` — agent construction: system prompt, skill loading, session options
- `app/kb.py` — TigerFS helpers: mount health, SQL queries, scratch dirs, savepoints,
  hand edits to a page's body, and the task ledger's tables and their one-shot
  import from the old volume ledgers
- `app/tasks.py` — the task ledger as `mcp__tasks__*` tools for the agent, and
  `python -m app.tasks` for a laptop (`docs/decisions/0024`)
- `app/costing.py` — a turn's own share of its CLI session's running cost
- `app/costview.py` — the Costs view's sums, groupings and checks, pure
  (`docs/decisions/0031`); `static/costs.js` paints it
- `app/taskview.py` — the Tasks view's filtering, sorting and hidden-counts,
  pure (`docs/decisions/0024`); `static/tasks.js` paints it. `static/skills.js`
  paints the Skills view beside it, from `GET /api/skills`: every skill, its
  instructions and files, and the history of changes
- `app/kbview.py` — a directory's `VIEW.md` spec: normalising it, and building
  the sorted, grouped entries its index renders (`docs/decisions/0018`); also
  which two folders the tree and the root index leave to the Skills view
- `app/icons.py` — the names in the vendored Material Symbols set
  (`static/vendor/material-symbols.json`), the only values a folder's
  `view.icon` may take
- `app/signals.py` — records which skills each turn used and files a task when
  a turn is reverted, errors, or is denied a tool
- `app/guards.py` — SDK hooks enforcing two rules the prompt could not: no
  shell command may corrupt a KB file, and no turn may defer work without
  filing it
- `app/evolve.py` — bounded self-evolution: what a reflection turn may change
  about its own skills, enforced as a hook, plus the skill log (rows in
  `public.skill_log`, and the import of the old `evolution.md`) and
  the per-change records that let one change be undone alone
- `app/interact.py` — the round-trips to the human (a question tool, a
  permission callback) and the hooks that report tool results and subagents
- `app/plans.py` — plan mode: the `propose_plan` tool, and turning a person's
  decision on a plan into the conversation's next message
  (`docs/decisions/0027`)
- `app/related.py` — pages the wiki already holds about a message, put in
  front of it as a model-only note and logged as a `related` event (last
  amendment to `docs/decisions/0020`)
- `app/questions.py` — the question card: several short questions shown at
  once for the weekly 1:1, answered by the conversation's next message
  (`docs/decisions/0028`)
- `app/outbox.py` — messages accepted while the instance was busy, started by
  `main._drain_outbox` the moment it frees (amendment to `docs/decisions/0017`)
- `app/chat_search.py` — search over what was said in chat: whole messages
  rebuilt from the event log, ranked by wording, for a turn a chat started
  (`docs/decisions/0029`)
- `app/schedule.py` — what runs on a timer: when a schedule is due, its tools
  and the hook in front of them, and how a run ended
  (`docs/decisions/0030`). `static/schedules.js` paints the Schedules view
- `app/tablestore.py` — household tables: the second database connection,
  agent-written SQL, the copy taken before each change and its undo
  (`docs/decisions/0032`). `app/tablesql.py` is the rules on that SQL, pure;
  `app/tables.py` the `mcp__tables__*` tools and their two hooks;
  `app/tablecheck.py` the checks, pure; `app/tableview.py` the Tables view's
  sorting, sums and undo rules, pure. `static/tables.js` paints it
- `app/sitestore.py` — public sites in the database: designs and their
  approved statements as versions, requests to publish, the functions in
  `site_api` that are the public app's whole reach (`docs/decisions/0032`).
  `app/sitesql.py` is the rules on a statement, pure; `app/sites.py` the
  `mcp__sites__*` tools, none of which can publish, and what the Sites view
  is given; `app/sitecheck.py` the checks, pure. `static/sites.js` paints
  it. `publicsite/` is the public app, a second program
- `app/conversations.py` — the durable, household-shared event log a
  household conversation streams from; `turns.Turn` still exists per turn but
  no longer owns the stream once it belongs to one (`docs/decisions/0017`)
- `app/mcp_server.py` — the `/mcp` tools: four capabilities that each run a
  paid agent turn (`docs/decisions/0014`)
- `app/mcp_chat.py` — `/mcp/chat`, a second server for a chat held in another
  Claude app: reads, wiki writes, tasks, chat logging and the session's
  instructions, and none of the four above (`docs/decisions/0034`).
  `app/outside_data.py` adds the table and site tools to it, where the
  household has them
- `app/outside.py` — chats that happened in another Claude app, logged beside
  the household's own (`docs/decisions/0033`)
- `app/outside_writes.py` — the turn this app takes around the wiki writes
  such a chat makes, so they can be reverted (`docs/decisions/0034`).
  `plugin/` is the plugin that connects Claude to it, and
  `scripts/build_plugin.py` builds a household's copy
- `app/mcp_catalog.py` — the opposite direction: outbound MCP servers the agent
  may connect to, defined in the image and credentialed from the environment
- `app/decide.py` — the one door to TypeSafe's Jev: typed yes/no decisions that
  advise three existing rules, logged beside what the rule did, and off without
  a key (`docs/decisions/0022`)
- `app/config.py` — all config read from environment variables
- `deploy/` — how a household is made and deployed, run by an operator's
  private repository as well as this one's CI: `bin/` (the deploy and
  provisioning scripts), `terraform/modules/household`,
  `terraform/modules/public_site` (the one public sites app an operator
  has), `terraform/modules/entry` (the one address that sends each person
  to their household), and `operator-template/`, what such a repository starts from
  (third amendment to `docs/decisions/0023`)
- `skills/kb-curator/SKILL.md` — universal wiki-maintenance skill, offered to every agent session by `agent._read_skills`
- `bootstrap/` — skill files seeded into the KB on first startup (ingest, lint, reflect, views, ideas, one-on-one, sites, tables) plus example wiki folders; editable in the KB
- `static/` — web UI (chat at `/`, wiki view at `/kb`); `view.js` is the
  directory-index renderer, kept pure so a browser check can call it directly

## Key design decisions

**Scratch vs. KB.** The agent's cwd is `$WORK_DIR/{user_slug}/` (local disk),
NOT the KB mount. This keeps temp files out of the versioned wiki. KB writes
must use absolute paths to `$KB_MOUNT/memory/`.

**Attachments are files on disk, not content blocks.** An image pasted into the
chat becomes a base64 block in the message, which is right for a screenshot. A
document does not: `POST /api/turns` takes `files: [{name, data}]`, writes each
one to `$WORK_DIR/{user_slug}/uploads/{turn_id}/`, and the prompt names the
paths. A 5 MB CSV then costs nothing until the agent decides to `Read` it, and
`turn.prompt` — which a revert bead quotes — records what the turn was given.

The filename is attacker-controlled and is treated that way: `kb.safe_upload_name`
reduces it to a single path component and `kb.resolve_upload_path` asserts
containment, because `../../.beads/issues.jsonl` would otherwise overwrite the
ledger. Size is the other unbounded input — base64 in a JSON body has no natural
limit, so `MAX_UPLOAD_BYTES` and `MAX_UPLOAD_TOTAL_BYTES` are checked *before*
`registry.create`, so a rejected upload leaves no orphan turn streaming forever.

**Two-layer system prompt.** The universal layer in `agent.py` covers TigerFS
mechanics and the workspace path. The per-instance layer is loaded at runtime
from `$KB_MOUNT/memory/AGENT_GUIDE.md` — a plain markdown file the human edits
(by asking the agent) to shape behavior for their specific wiki without a
redeploy. Both are injected as appended system prompt text; neither relies on
the SDK's CLAUDE.md discovery (which is disabled via `setting_sources=[]` and
`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` for multi-tenant isolation).

**Hierarchical conventions.** Directory-specific format requirements live in a
`GUIDE.md` inside each subdirectory (e.g. `memory/recipes/GUIDE.md`). The
agent reads these before writing. The human creates them by asking the agent.

**A directory decides how it is displayed, and the spec is its own file.** A
directory may hold a `VIEW.md` whose *frontmatter is* a display spec: it drives
the generated index the centre pane shows when you click that directory, and
the labelled chips above each page at that level. `app/kbview.py` normalises it
and builds the entries; `static/view.js` paints them.

Its own file for one reason, and it is a data-loss reason rather than a
tidiness one: the store's `headers` JSONB column is **full-replace on every
write**, so a key omitted is a key deleted. A `view:` block inside `GUIDE.md`
would be destroyed, silently, by the first turn that rewrote that file's prose
without repeating it — the same shape as
`test_appending_to_a_kb_file_still_destroys_it`. Because the whole of `VIEW.md`
is the spec, rewriting it always rewrites the spec. Keys nest under `view:` and
`page:` because `title`/`author`/`encoding` are routed to dedicated columns and
would never reach `headers` at all.

That column is also why **there is no YAML parser and no new dependency here**.
TigerFS parses frontmatter on the way in, so `holder: [brian, laura]` is read
back as a JSON list. The listing query never looked at it; now it does.

The spec is **declarative on purpose, and does not flip ADR 0016** — a layout
from a fixed set plus field names, rendered by fixed JS building DOM nodes with
`textContent`. `textContent` is not the whole defence: a frontmatter *key* can
be `__proto__`, so untrusted lookups go through a `Map`; no class or id is
derived from a group key; one `fmt()` bounds every value at 200 chars and strips
bidi overrides; and **no field ever becomes an href** — the only link an index
emits is built from the entry's own path.

The fixed set is `table`, `list` and `cards` (a grid, for pages you pick
between). In all three a list value is drawn as one tag per item, an
`empty_labels` value as a muted absence, and a whole row or card opens its
entry - still only ever by the entry's own path. The page header is the same
labelled rows a card uses, in one muted card. See the amendment in
`docs/decisions/0018`.

**A folder's icon is a name in a set the image ships, and picking one is the
one SQL write to the wiki's table.** `view.icon` in a `VIEW.md` names a
Material Symbols icon; the tree draws it on the folder's row and the folder's
page draws it before its name, and both are a button that opens a picker
(`static/iconpicker.js`, pure like `tasks.js`). It stays inside the
declarative rule because the value is only ever a **key**: `icons.clean`
checks its shape and that it is in the set, the page looks it up in a `Map`,
and the path data drawn comes from `static/vendor/material-symbols.json`,
never from the wiki. Anything else is the plain folder plus a warning on the
folder's page. 3,949 names is still a fixed set; what a spec cannot do is
supply a drawing.

The file is generated by `scripts/build_material_symbols.py` from a pinned,
integrity-checked `@material-symbols/svg-400` (rounded, the style `ICONS` in
`app.js` already used), with the Apache 2.0 text beside it. It is 2.8 MB, so
it is not in the page, not in the service worker's shell cache, and not
fetched until a folder with an icon is drawn or the picker opens. The page
asks for it by `?v=<hash>` (`_stamped_index` stamps `data-icon-set` too) and a
route declared ahead of the `/static` mount answers that exact URL
`immutable` and gzipped (about 800 KB); any other `v` gets `no-cache`. The
picker draws only the rows on screen.

`PUT /api/kb/icon` (`kb.set_dir_icon`) is outside the turn system like a
ticked checkbox, and unlike every other KB write it is **SQL, not a file
write**: one `jsonb_set` on `headers.view.icon`, or `#-` to clear, or an
`INSERT` of a `VIEW.md` holding only the icon. That is the answer to the
`headers` full-replace problem above - nothing else is read or sent, so no
other key can be dropped, including by a write racing the agent's. Measured on
the pinned TigerFS: the mount reads the change back at once, `modified_at`
moves, and a savepoint captures it - but the mount's `stat` lags an SQL write
by about two seconds, so a savepoint taken inside that window misses it until
the next one. Three silent no-ops were written around: `jsonb_set` does
nothing when `view` is missing or is not a mapping (the second is refused as a
409 rather than replaced), and `ON CONFLICT` cannot be used on this table,
whose unique constraint is deferrable. An icon pick is not logged to a
conversation and has no undo of its own; a Revert of an earlier turn undoes
it without naming it.

The same measurement found that **the mount flattens nested frontmatter**: a
list or mapping is rendered as quoted JSON text, `false` as `f`, and the
string `"123"` as a number. A file read through the mount and written back
stores those - which is what `git reset --hard` does on Revert - so a reverted
`VIEW.md` came back with `fields` as one string. `kbview._unstringified` and
`_flag` read a spec the same either way, and `icons.clean` reads a whole
number as its digits. That covers specs only: a *page's* list field
(`holder: [a, b]`) restored by a revert is still a string. See the icons
amendment in `docs/decisions/0018`.

**There is no `filter`, and adding one would be a mistake.** A view may reorder
and group; it may never drop an entry. An index that hides files that exist
makes a liar of the artifact whose whole value is "the wiki says what is there",
and it is a hiding primitive an agent could write after ingesting a poisoned
page. Sorting and grouping run server-side because all three pytest tiers are
Python and none executes the served JavaScript.

The same rule is why `/api/kb/dir` returns `dirs` even though the tree already
has them. Omitting them was the plan until a browser check showed `wiki/`
rendering "Nothing here yet." over a `recipes/` visible in the tree beside it —
the identical lie, reached by omission instead of by design.

Children come from a **`parent_id` join, never a `LIKE` prefix** — no wildcard
escaping to get wrong, one scan instead of two, and it works at the workspace
root, where a prefix pattern degrades to `'/%'` and matches nothing. Two
measured facts to keep: `filetype` for a directory row is `'directory'`, *not*
the `'dir'` the TigerFS reference documents (the documented value matches
nothing and renders as an empty workspace), and the store speaks YAML 1.2 — `no`
stays `"no"`, `1:30` stays `"1:30"`.

**The KB pool has timeouts, and a read terminates a dead connection rather
than releasing it.** A browser got Cloudflare's HTTP 524 from `/api/kb/dir`: a
pooled connection had gone silent (the host suspends with sockets open, the
database closes its end), asyncpg has no default timeout, and the query waited
on a socket nothing would answer. Reproduced against a real Postgres behind a
proxy that stops forwarding, which showed the part a caller-side timeout cannot
fix: *cancelling* the stuck query hangs too, because release waits on the same
socket. So `kb._read` gives each read 5s, terminates the connection on a fault,
expires the rest of the pool (they died together) and retries once - 5s, not
never, and not the 20s that releasing instead of terminating measured. `_pool()`
also expires connections after 240s idle **on the wall clock**, since asyncpg's
own 300s idle timer runs on an event loop a suspended machine does not tick.
Only reads retry. `tests/test_kb_pool.py` is container-tier, and its first
assertion is the control: an untimed pool is still waiting.

The session-store pool (conversations, transcripts) has the same guard, as
`PostgresSessionStore._conn`, which every method uses in place of
`pool.acquire()`: 10s per statement, the same wall-clock idle expiry, and
terminate-not-release on a fault. It differs in one way that matters:
**only reads are retried** (`@_retry_read`). A write that timed out may still
have run, `append` and `record_decision` are not idempotent, and the event
flush is already retried whole by its caller - so a write on a dead connection
raises once, promptly, and the pool is healthy for the next one. Both pools
also terminate the connection on **cancel**: releasing one with a statement in
flight waited out the acquire budget (15s measured on the KB pool), which is
the wrong thing to do to a turn someone just stopped.
`tests/test_session_pool.py` shares the proxy with the KB test.

Shutdown has the same hazard: asyncpg's graceful `Pool.close()` waits on a
dead socket until it raises `TimeoutError`, which once failed every shutdown
after a long idle and skipped closing the KB pool. Both pools now close
through `app/pool_close.py` - graceful for `POOL_CLOSE_TIMEOUT_SECONDS`, then
`terminate()`, never raising - and `main._shutdown` closes each pool even if
the step before it failed (`tests/test_pool_shutdown.py`).

`GET /api/kb/dir` costs no extra queries: `GUIDE.md` and `VIEW.md` are children
like any other file. `GET /api/kb/spec` is the one-row subset so a *file* open
does not pay for its directory's children. `/api/kb/file` gained `fields` — a
wider select on a row it already fetched, and load-bearing: without it a file
opened by deep link cannot tell "empty" from "not told", and printed the spec's
`empty_labels` over data it never had. Only a browser caught that.
See `docs/decisions/0018`.

**A rendered checklist writes back to its own file, and is the one KB write
that skips every other write's machinery on purpose.** `PATCH /api/kb/checkbox`
(`kb.toggle_checkbox`) flips one `- [ ]`/`- [x]` line and rewrites the whole
file - a full read-modify-write, same as the agent's own Edit tool, never an
append (see the guards.py note above on why an append would corrupt the file).
It does not open a turn: no savepoint, no bead, no busy-turn refusal, which
also means a tick is not revertable from the UI and never appears in `kb log`.
That is a deliberate, narrower posture than every other write in this file,
chosen because a checkbox toggle is mechanical rather than something an agent
authored.

`index` is the checkbox's 0-based position among every rendered
`<input type=checkbox>` in the article, counted client-side in
`wireChecklistCheckboxes` (`static/app.js`) after `marked.parse`. The server
scan in `kb.toggle_checkbox` counts the same way without either side reading
the other's logic: a line inside a fenced code block is skipped, because
marked never turns fenced content into a real checkbox either, so a literal
`- [ ] example` in a snippet cannot shift the two counts apart. `path` goes
through `kb.resolve_kb_path`, the same containment posture as
`resolve_upload_path` - a client-controlled string, checked against
`workspace_root()` rather than trusted.

**A person can edit the open page by hand, outside the turn system, and the
diff goes to the chat.** `PUT /api/kb/file` (`kb.write_kb_body`) replaces one
page's *body*; the frontmatter block is read from the mount and written back
byte for byte, for the `headers` full-replace reason above, and the editor
never sees it. It does not call `Registry.begin`, so it works while the agent
is working, and therefore takes no savepoint either: a savepoint is a
workspace-wide `git add -A`, so one taken mid-turn would capture the agent's
half-written files. Two things stand in. `base_sha`, the hash of the body the
editor started from, turns "the page moved underneath you" into a 409 instead
of an overwrite - which is why the editor loads from `GET /api/kb/source` (the
mount) and not `/api/kb/file` (SQL): the hash must be of the bytes the write
compares against. And undo is per edit: the replaced body is kept in
`$WORK_DIR/.edits/` and `POST /api/kb/edits/{id}/undo` writes it back only if
the page still holds what that edit wrote.

The diff is a `kb_edit` conversation event with **no turn id**, drawn by
`buildEditCard` in `static/app.js` with `textContent` per line. The agent
hears about it with the next message, new turn or injected:
`conversations.unseen_edits` derives "edits since the last `user_message`"
from the event log, bounded by the seq of the message the note rides on and
computed only once that message is appended - in `_launch`, or in
`agent._input_stream` from the seq an inbox item carries - because since the
message queue a message can wait, and an edit made while it waited is its news
(so a restart loses nothing; an edit undone before the
message is dropped, and an undo of one already told about is reported), and
`agent.edit_note` puts them in front of what the model gets - but *behind* the
request in `turn.prompt` (`agent.with_edit_note`), since a revert bead quotes
that record's first 600 characters. What stays true and is only warned about:
reverting an agent *turn* is still a workspace-wide reset and takes later hand
edits with it, so the Revert button asks `GET /api/turns/{id}/revert-preview`
- the server, because an edit is logged in whichever conversation its editor
had open - and names them. See `docs/decisions/0026`.

**Search ranks; it never lists.** `mcp__wiki__search` (`app/search.py`, an
in-process SDK MCP tool registered in `agent._options` and allowlisted there)
fuses a pgvector HNSW nearest-neighbour search with a Postgres `tsvector` GIN
search by reciprocal rank fusion at k=60. Chunks live in `kb_chunks` in the
**KB** database, not the session database, because every query joins
`tigerfs.memory` in the same statement and Postgres has no cross-database
join. Each row carries `body_sha` and `source_modified_at`, and the fusion
query joins back to the live row on `modified_at`, so a chunk whose file has
been written, moved or deleted since indexing is simply not returned. That is
the whole answer to `bootstrap/skills/views/SKILL.md`'s argument against a
persisted derived index: there is no progress list to keep honest, and the
store itself is the check, on every read.

Reindexing is a hash diff (`body || title || headers::text`) run detached
after every turn, after reflection, and after a revert - never awaited inline,
since it is a network round trip to a third party and has no place between a
turn finishing and the client seeing `done`. A no-op rewrite costs no
embedding call; `backlog.md` is never indexed - it was the ledger's
projection, rewritten after every turn, and a revert can still bring a stale
copy back for a moment (see the Tasks view below).

The lexical half is always on and needs no key - full-text search over data
this app already reads is not a data-flow change. The dense half needs
`VOYAGE_API_KEY` and, when set, sends page text to Voyage to be embedded;
`embed.enabled()` is checked *before* an `httpx.AsyncClient` is ever
constructed, so an unset key means literally no outbound request, not merely
a failed one. State is reported at `/healthz` as `search.state`
(`hybrid`/`lexical`/`unavailable`), deliberately not folded into `ok` - an
unset key is a correct, supported deployment. Glob and Grep are untouched and
remain the only way to answer "what is there" (ADR 0018, ADR 0020).

**The app searches for what a person says, so the agent does not have to
remember to.** The prompt tells the agent to search before it writes. Someone
thinking aloud about an idea is not asking it to write, so it answers without
the pages the wiki already has on the subject. `app/related.py` runs that
search on the words of each message and puts a `[Related pages]` note in
front of it: paths and headings of a few pages, and the `GUIDE.md` nearest
above each. It costs no model round. The note travels with the hand-edit note
(`agent.with_edit_note`): in front of the request for the model, behind it in
`turn.prompt`. `_launch` asks for it for every message except a plan
decision, whose text is "approved" and not a subject (a question card's
answers are sent the same way and get none either) and a scheduled run, which
nobody typed and which starts without `resume`, so its first run would use
the pages up for every later one; an injected message
gets its own in `agent._input_stream`; reflection and `/mcp` turns get none.
A message sent in another Claude app gets one in its prompt hook's answer
(`related.find_outside`; see the `/mcp/chat` paragraphs below).

Four things to keep. **Pointers, never passages** - a path and a heading,
bounded and stripped of bidi controls, because this is wiki text arriving
unasked on every message. **Once per conversation**: the note stays in the
transcript across `resume=`, so a path already offered is never repeated, and
that is read back from the conversation's own `related` events rather than
held in memory - counted from the chat's last scheduled run, whose fresh
session replaces the one the earlier notes were in. **It says it is a ranking**, as every search result does.
And **any failure is no note**: no search state, a 2s timeout, an exception -
the turn runs as it did before, and only cancellation is let through. That
timeout can land inside a conversation flush the lookup started, which is
why `Conversation.flush` puts its batch back on a cancel and not only on an
error: before that, the events were in neither the pending list nor Postgres.

It has its own query, `search.candidates`, because a message is not a query.
`websearch_to_tsquery` ANDs every word, so a sentence matches only a chunk
holding all of its words - measured in the container tier, where a sentence
containing a unique marker finds nothing through `search.search` and finds
the page through `candidates`. That statement ORs the message's lexemes and
ranks by how many distinct ones a chunk holds. The lexemes are joined into a
tsquery by string, so only alphanumeric ones are kept. It registers nothing
with the reranker, so `search.observe_message` never labels it. Files that
are never offered (skills, root files, `VIEW.md`) are left out *before*
either half is ranked: `related.NEVER_OFFERED` is one regular expression,
matched by Postgres there and by Python in `select`, so keep it to syntax
both read alike. For the dense half "before" means an exact scan
(`dense_all`, MATERIALIZED): a `WHERE` beside an HNSW scan filters the 40
rows the index already returned, so never-offered chunks still used the
slots up. That statement gives up the vector index on purpose. And the embedding call has its own one-second bound inside
`candidates`, because Voyage's retry waits five and a rate-limited key would
otherwise mean no candidates where no key would have found the lexical ones.

The rule (`related.select`, pure) is agreement, and the reason is that the
fused score cannot gate anything: it is built from ranks, so the best hit for
"thanks, go ahead" scores what the best hit for a real question does. A chunk
is offered when both halves put it in their own top ten and it shares two
words with the message (`AGREE_WORDS`). The words are part of the rule: the
lexical half is an OR, so two top tens overlapping is only another rank test.
With no embedding key there is one half and nothing to agree with, so the bar
is half the message's words, between two and four. One shared word is never
enough in either mode, so a message with one word left after stop words gets
nothing on wording. Half the message was the bar with a key too until it was
run on real embeddings, where it passed over a page both halves ranked first.

**A page near in meaning that shares no word is offered under
`RELATED_MAX_DISTANCE`, which is unset in the code and set to 0.6 in
`fly.toml`.** There and not a default, because it is a number about one
embedding model: with voyage-4-lite on invented pages, the right page for a
paraphrase sat at 0.40-0.58 and the nearest page to chit-chat never under
0.68. It is not fitted on a real wiki: `scripts/related_fit.py` takes that
measurement on one, read-only, from a laptop that can reach the database.
Every message with candidates appends
a `related` event, including one that offered nothing, and the candidates
passed over are in it with their ranks and distances: that is the data to fit it
from. The event is appended when the message is handed to the model
(`related.record`, called from `agent._input_stream`), not when the pages
were found (`related.find`), because the event is what uses a page up: a
turn stopped or failed in between showed nobody the note. For a message sent
into a running turn, handed over is not read: the CLI holds it until its step
ends, so that event waits (`related.hold`) and `agent._mark_read` appends it
straight after `user_message_read`. One still held when the turn ends is
dropped. The wait is also what keeps it out of the middle of a streamed
reply, where the chat index would have broken a word in two;
`chat_search.build_passages` ignores the kind as well.

**`GET /api/related` is how you tell whether the timings or the distance are
a problem, and it reads the events, not a ledger of its own.** Each event
carries `ms`, how long the lookup took, and `fallback`, set when embeddings
are on and the lookup got no dense half. A lookup that times out or raises
now leaves an event too (`status` `timeout` or `error`, no pages, so it uses
none up): before that the only trace was a warning in the host's logs, gone
within days. `related.summarise` is pure and answers three things from the
latest `SUMMARY_LOOKUPS` events: timings over lookups that finished, with
the ones that did not counted beside them; the distances of pages offered
on meaning alone against those of candidates in the dense top ten that were
turned down, which is what moving the ceiling would add; and how many
offered pages the same turn went on to `Read`. That last is matched through
`interact.describe_tool_input`, the function that wrote the `tool_use`
line, and not a second copy of its trimming. Two things it cannot say: a
message with no candidates leaves no event, so it counts lookups and not
messages; and a page read in a later turn, where the note still is, is not
counted. The query has two partial indexes of its own in
`session_store.SCHEMA`, and the second is not optional: "later in the same
turn" otherwise walks the primary key to the end of the conversation once
per lookup, which on one 600,000-event conversation ran past the pool's ten
seconds and with the index took 20 ms. Both are built at the first startup
after the deploy, inside the schema statement's 120 seconds.

Two costs. With `VOYAGE_API_KEY` set, the text of every message of four
words or more is sent to Voyage to be embedded, where before only page text
and the agent's own queries were. And nothing draws the event yet: it is in
the durable log for a chip row under the message, which is not built. No real
agent turn has read one of these notes, so `/api/related` has summarised
only events a test wrote.

**What was said in chat is searched too, as whole messages.**
`mcp__chats__search` and `mcp__chats__read` (`app/chat_search.py`) answer
"what did we say about the boiler" from the conversations themselves, which
the wiki's search never saw. The index is not on `conversation_events`, and
that is the part to keep: a reply is stored one `text_delta` per token, so no
row holds a word that streamed in two pieces. `build_passages` joins a turn's
deltas back into the message a person read - a tool call in between becomes
a paragraph break, a message sent into the turn ends the stretch - and
`conversation_passages` holds those, with a `tsvector` over each. That
message is filed where the agent read it, as the pane draws it: at the seq of
the `user_message_read` naming it, or of the turn's terminal event if it was
never read. Two read in one step share that seq and differ by `part`.

A message over 1,500 characters is several passages sharing a seq, and a
turn's whole reply is one message, so **a passage's address is `(seq, part)`**:
search prints `part` when it is not the first, `read` takes it and bounds on
the pair. Bounded on seq alone, `read` returned the first pieces of a long
reply whichever had matched and left its middle unreachable.

Only a turn that has ended is indexed. `conversation_index_state` keeps a mark
per chat and a pass never moves it into a turn that may still be running,
which can only be the one that spoke last. So a passage is written once and
never revised. The pass is detached after every conversation turn and once at
startup, which is also the backfill.

Three choices that look arbitrary and are not. Every query term is optional
and a passage with all of them ranks first, because a question asked in
passing uses words the passage did not, and AND finds nothing. Each chat's
first three matches rank ahead of any chat's fourth, but the rest follow, and
the chat being searched from is marked rather than left out: a household that
keeps one long chat has all its history there. And it is wording only, in the
session database: no embedding, because sending chat to Voyage would be a new
place household conversation goes.

A turn gets the tools if a chat started it (`chat_search.available_to`): a
turn in a conversation, and a reflection or review a conversation turn's
signal, flag or review started - the line the wide remit is drawn on.
Reflection has them because a signal bead quotes 600 characters of a request
and what the person said next is the rest of the evidence; its prompt
(`chat_search.reflection_note`) names the tools and the chats it came from,
since it gets no `_RECALLING`. It is the only MCP server a reflection has
besides the task ledger, and `strict_mcp_config` keeps it to those two. `/mcp`
turns, the reflections they start, `POST /api/reflect` and the named
subagents get neither: `kb-query` also answers `/mcp`, and a reflection's
summary goes back to whoever called it. Every result
says it is a record of what was said then and not a request now, and notes a
turn that was later reverted or flagged; that framing is a prompt, not a
guard. A turn that a revert of an *earlier* turn took with it is `ok` in
`turn_outcomes` and stays so, since that table is the denominator for
per-skill rates; the revert route passes those turns to
`chat_search.note_undone` and the note comes from `conversation_turns_undone`
instead. A NUL or lone surrogate is dropped from a passage (`storable`),
because one refused insert used to hold a chat's mark for good; a pass the
database still refuses as data is written row by row, skipping the bad one
(`_store_passages`), and a lost connection is never handled that way. The tables are created by `chat_search.start`, outside
`session_store.SCHEMA`, so a failure turns search off rather than taking
conversations down, and `/healthz` reports `chat_search.state`
(`ready`/`unconfigured`/`unavailable`). A `/?c=<id>` link in a reply switches
chat in place (`CHAT_LINK` in `static/app.js`). No model has called either
tool yet. See `docs/decisions/0029`.

**A skill is reached because the system prompt names it, and nothing else.**
This is the load-bearing fact about skills here, and it was wrong in this file
for a long time. `ClaudeAgentOptions.skills` is the SDK's switch, but it enables
*discovered* skills and nothing in this deployment is discoverable: `add_dirs`
grants access to a path without making it a skill source, and
`setting_sources=[]` rules out the CLI's own scan. Measured rather than
reasoned — three live turns recorded **zero** skills used, and patching
`skills="all"` in changed nothing.

`agent._read_skills` is the fix and the whole mechanism: it walks both tiers
(`skills/` in the image, `memory/skills/` in the KB), reads each `SKILL.md`'s
`description` via `evolve.description_of`, and appends a listing of name,
absolute path and description to the system prompt. That is deliberately just
level one of progressive disclosure — the metadata, plus where to read the
rest — so a skill's body costs nothing on turns that do not use it, exactly as
a real skill would. It is read fresh every turn because a reflection turn's
*entire* permitted change is a description, so a cached listing would make
self-improvement land somewhere nothing re-reads.

**Reading it fresh is not enough; `_options` must also send it.** By default
the CLI records a session's system prompt on its first request and re-sends
that copy on every `resume`, so an existing chat kept its original guide, skill
listing and prompt until it compacted. `"snapshot": False` on the preset turns
that off, and `tests/test_resumed_prompt.py` runs the real CLI against a stub
API to prove it. A changed prompt costs that chat one uncached re-send of its
history; an unchanged one costs nothing, so nothing that varies per turn may go
into `_system_prompt_append`. See the last amendment in `docs/decisions/0004`.

Two rules fall out. An image skill wins over a same-named KB directory, because
`memory/skills/kb-curator/` holds only a `LEARNED.md` overlay and letting it win
would drop the real skill. And a skill whose description will not parse is left
out with a warning rather than listed blank — silently unreachable is the defect
this whole mechanism exists to end, so `tests/test_skill_listing.py` asserts
every shipped skill actually offers one.

**Bootstrap skills.** `bootstrap/skills/` contains example skills (ingest, lint,
reflect, views, ideas, one-on-one, sites, tables) seeded into `memory/skills/` at startup. They live in the KB so
the human can edit and improve them over time. `app/mcp_server.py` and the
`kb-lint` subagent also name them by path directly, which is the same mechanism
applied to one caller rather than to the prompt.

Seeding tracks a hash of what it last shipped (`.bootstrap-state.json`) so an
improved skill actually reaches existing deployments: an unmodified file is
replaced, a human-edited one is left alone with a warning. Files predating the
state file are never touched, since we cannot tell whether they were edited.

Two constraints shape what a skill here may look like, and `bootstrap/skills/GUIDE.md`
states both because neither is visible in the file that violates it. **Exactly
two frontmatter keys, `name` and `description`, and nothing else** —
`evolve.check_edit` refuses any other set of keys, and a `name` that is not
the skill's directory, so a third key locks the skill out of every change
reflection is allowed to make to it, and the refusal surfaces months later inside a reflection turn rather
than at seed time. `test_every_bootstrap_skill_can_still_be_evolved` pins it
for every skill, not just today's.

The *set*, not the order — and that was measured rather than assumed, by a
container test written to assert the wrong thing. **The store sorts frontmatter
keys**, so a skill shipped `name` then `description` is stored `description`
then `name`; the wide bound compares the set, and the narrow one's reorder
check is satisfied because both sides of its comparison come from the store. This is also why
`shipped_source` in `tests/test_seed_bootstrap.py` writes them description-first,
a detail that reads as arbitrary until you know. The fast tier cannot see any
of it: its double simulates the folded-block collapse and not the sort.

And **a skill here cannot ship a script**: `allowed_tools` holds no Bash
entry at all (ADR 0024 removed `Bash(bd:*)`, the last one) and `acceptEdits`
does not cover Bash, so any shell command falls through to `can_use_tool` — a prompt on an interactive turn, a denial on a
reflection or `/mcp` one. That inverts the usual "prefer a script for
deterministic checks" advice; a skill's feedback loop has to be expressible in
`Read`/`Glob`/`Grep`.

`views` is the one whose work does not fit in a turn, and it is the first skill
here with a `references/` directory — split by *phase*, so a turn resuming a
backfill loads the backfill file and not the layout examples. It is a seed
rather than an image skill because the procedure is a household's to rewrite;
the *vocabulary* it works with stays in the image at
`skills/kb-curator/references/directory-views.md`, where it cannot drift. That
two-level nesting under `skills/` was an unexercised seeding path until now
(`_seed_tree`'s `mkdir(parents=True)` is the whole of it), and it is covered in
both the fast and container tiers, because a reference that silently failed to
seed reads as the agent ignoring an instruction.

**The agent has a place to think about the household, and it is files, not
code.** `wiki/ideas/` is seeded with a `GUIDE.md`, a `VIEW.md` and a notebook,
and the `ideas` skill is the procedure: note a dated observation when someone
says something about how home life is going, turn a few into a hypothesis page
when asked what it has noticed, put each to the household once, and record the
answer. Nothing in `app/` knows the folder exists. That is the design for this
first version, taken deliberately: whether the observations are any good is
the open question, and it is cheaper to answer with a skill than with a new
turn kind.

Three things it relies on. Ordinary turns reach it through one subsection of
`skills/kb-curator/SKILL.md`, in the image, because the seeded
`kb-curator/LEARNED.md` and `wiki/GUIDE.md` are files a household has usually
edited and the seeder will not replace those. An idea carries no score: a count of observations was tried and dropped
before it shipped, because it measures who talks to the agent most. Its
frontmatter says who raised it and when it was `last` noticed, and how much
it matters is the household's answer. And the
rules on what may be written about people live in the folder's `GUIDE.md`
rather than a guard: routines and arrangements, never a verdict on a person,
and nothing that is private to one member, which a shared wiki cannot keep.

What it does not have: a schedule of its own, so an idea only develops when
someone talks to the agent or asks for a scheduled run (ADR 0030), and a `trying` idea's review date is a bead; and any
enforcement, so the tone rules are a prompt and nothing more. No real turn has
used it yet.

**The agent asks, once a week, and the reminder is a calendar event.**
`wiki/questions/` is seeded beside `wiki/ideas/`, and the `one-on-one` skill is
the procedure: when a person, place, school or club comes up that the wiki
cannot explain, an ordinary turn writes a stub page holding only what was said
and files at most one question; a weekly 1:1 asks up to seven of them and
writes the answers onto the pages they belong to. The aim is a map of the
household built from passing mentions, so questions are ranked by what the
wiki is missing (an unlinked name, a stub without the basics, two pages an
answer would join), never by a use the agent can name in advance.

A question page is temporary. Answered, it is deleted, and the answer lives
on the page it is about; `skipped` and `never` are the only states that stay.
There is no session log and no running list, deliberately: the first draft
kept one, and the household's objection was that everything else here is
structured in place.

A scheduled run (ADR 0030) marks a chat and does not notify a phone, so the
notification is a recurring Google Calendar event the agent creates on
request (a permission card, since calendar writes are not auto-approved)
whose description links to `/1on1`. That route serves the same page as `/`;
the client (`ONE_ON_ONE_URL` in `static/app.js`) opens `wiki/questions` in
the centre pane with the cards above the guide, lands on that pane on a
phone, and shows one button. **Opening the link sends nothing.** The
conversation starts on the click, because a URL that posted a message would
let any link make the agent act as whoever tapped it. After the click the URL
is rewritten to the folder's own, so a reload does not offer a second session.

The same three limits as the ideas folder: ordinary turns reach the skill
through a subsection of `skills/kb-curator/SKILL.md`, in the image; the rules
on what may be asked about children and other third parties are prose in the
folder's `GUIDE.md`, not a guard; and nothing seeds a people or places folder,
since production already has pages for some and the skill is told to follow
what it finds.

The quick factual gaps go on a **question card**, and it is the plan card's
sibling for the plan card's reason: ten small questions take minutes, and
`ask_user` would hold the instance on a future the whole time.
`mcp__ask__question_card` (`app/questions.py`) appends a `questions` event and
returns at once; `POST /api/conversations/{id}/questions/{card_id}` turns the
answers into the conversation's next message through `main._submit`, with the
page each question came from as a `Pending.note`. It travels on
`Pending.plan_ref`/`resolution` with a `resolution_kind`, so the card closes
on `questions_resolved` when its message *starts*, a cancelled queue hands it
back, and the id shares `Conversation.decided_plans`. Two differences from a
plan, both on purpose: showing a card does not make the turn read-only, and a
newer card does not supersede an older one. A question left blank is neither
answered nor skipped; its page stays open. `plan_ref` on a `user_message`
stays plan-only, since `agent._decided_plans` follows it back to a plan, so a
card's answers carry `card_ref`. In the client a card lives in `planCards`
and opens in the centre pane through `openPlan`.

**The agent can delete exactly one kind of file.** An answered question's
page has to go, and nothing here could remove a file: the only pre-approved
shell was `bd` (and now there is none), so `rm` is a permission card at best and a denial when nobody
is watching, after which the page stays `open` and is asked again next week.
`mcp__ask__close_question` (`questions.close`) unlinks one `.md` page directly
inside `wiki/questions/`, never `GUIDE.md` or `VIEW.md`, resolving the path
before trusting it and refusing in a plan-mode or reflection turn. It is
inside the turn's savepoint, so Revert restores the page. It refuses a
`never` page, and a `skipped` one until `SKIP_REST_DAYS` after its `skipped`
date: those are records the household left, and a skipped question can only
have been asked again, and so answered, once that month is up (one answered
sooner is set back to `open` first). It also refuses when the turn has no
savepoint, since being revertable is the reason it is pre-approved. A successful removal appends `kb_removed`,
since a deletion has no `target` and the tree is otherwise loaded once.

A card closes when its message starts, as a plan does, but unlike a plan it
is **handed back if that turn does not finish** (`questions.reopen`, called
at each of the three places a conversation turn is closed, with
`Turn.card_ref`; and `conversations.close_orphaned_turns`, which reads the
card off the orphan's `user_message` after a restart, closing the turn
either way and retrying only the card if the store cannot be read): failed, timed out,
stopped, out of model turns or ended on an error result, the turn has not
written everything down, and a card still reading "answered" would refuse
the resend. "Finished" is an allowlist (`_FINISHED`), since the CLI's other
endings are not ours to list. Reverting the turn that filed the answers
hands the card back too (`questions.reopen_after_revert`), unless a later
turn that stands answered it again.
`questions_reopened` makes `find` read the card as unanswered again, and the
client keeps what was typed. A skip or a refusal of a question that had no
page is told to write one, because the page is the only memory of it. A
skipped page
carries a `skipped` date, since `since` is when the question first came up
and would bring a skip back the following week.

The landing view and the card were checked in a headless browser against a
stubbed API, on desktop and with a phone profile. No real turn has run the
skill, called the tool or created the calendar event. See
`docs/decisions/0028`.

**Task state lives in a table, one graph per household.** The deployed ledger
is `public.tasks`, `task_blocks` and `task_notes` in the KB database, reached
by the agent through the in-process `mcp__tasks__*` server (`app/tasks.py`)
and by the app through the same `kb` functions it always called
(`create_bead`, `list_beads`, `note_bead`). Skills file discovered work as
tasks instead of reporting it into chat, and people read them in the Tasks
view (below), not in a page in the wiki. "Ready" is one query: open, with no open blocker. Who filed a task is a
column, which is the whole of ADR 0012's fix.

The tables are in `public` and granted to nobody else **on purpose**: the
restricted mount role is granted the `tigerfs` schema and `public.memory`, so
a table in either would be a writable, droppable directory on the mount and
outside every savepoint. `tests/test_mount_role.py` asserts the restricted
mount cannot see them.

They replaced a `bd` (embedded Dolt) graph per user on the volume, and the
move keeps the ids. At startup, `kb.import_volume_ledgers` copies every
`$WORK_DIR/*/.beads` once (via `bd export`, which is all `bd` is still in the
image for), recorded in `task_imports` so a second boot reads nothing. An id
held twice **blocks** the import rather than picking a winner. While it is
blocked or failed, new tasks still file, so evidence is never dropped, but
the shipped reconcile waits and the Tasks view says the list may be short. `/healthz` reports it under
`ledger`. The volume ledgers are never written, which is what makes rolling
back to an older image work, minus whatever was filed into the table since.
See the amendment in `docs/decisions/0024`.

**The ledger is read in a Tasks view, and `memory/backlog.md` is gone.** The
page was rewritten after every turn, could not sort or filter, churned every
savepoint, and - being inside savepoints while the table is not - was rolled
back by a Revert into disagreeing with the ledger. Now `GET /api/tasks` and
`GET /api/tasks/{id}` read the table, `app/taskview.py` filters, sorts and
counts (pure, like `kbview.py`, so pytest sees it) and `static/tasks.js`
paints (pure, like `view.js`, to the same `textContent`/`kbFmt`/`Map`/no-href
rules). Read-only: a task is changed by asking the agent. An unreachable
ledger is a 503 the view shows as an error, never an empty list.

It is **not a fourth pane**, on purpose: the ledger is consulted, not lived
in, so it is one icon button in the app bar (`#open-tasks`), addressable as
`/tasks` and `/tasks/<id>`, opening in the centre pane the way a plan does
and leaving by its own Close. The phone's navigation bar keeps its three
items. That button now opens **one area with sections**: a switcher (Tasks |
Skills | Schedules | Costs) sits above whichever is showing, `openBackstage(section, id)` in
`static/app.js` is the door to both, the button opens the section used last,
and `/skills`, `/skills/<name>` and `/skills/<name>/<file>` are addressable
too, as are `/schedules` and `/schedules/<id>` (ADR 0030). Later views of the
same kind (costs, signals, health) are further sections, not further icons.

It filters, which ADR 0018 forbids an index to do, under the condition that
makes it acceptable: **every active filter says how many tasks it hides**,
beside a button that removes it, and the counts add up to exactly
`total - shown` because each hidden task is charged to the first filter in a
fixed order that excludes it. The default hides `deferred` and
`signal`-labelled tasks behind one toggle - most of the ledger is that
evidence. Nothing writes `backlog.md` any more; `kb.retire_backlog_page`
deletes the old copy at startup and after every revert (a pre-release
savepoint still holds it), and only a file starting with the header the app
wrote. See the last amendment in `docs/decisions/0024`.

**One machine, and the reason is the volume.** `kb.git` and per-user scratch
live on `/work`, which attaches to exactly one machine, while the KB, and now
the task ledger, are shared through Postgres. A second machine would diverge on
both — most dangerously on savepoints, where a revert routed to the wrong
machine finds nothing to roll back for writes that are plainly there. The
ceiling that matters is not hardware anyway: savepoints are a global
`git add -A` over one workspace, so concurrent turns interfere. See
`docs/decisions/0009`.

**One turn at a time, and every caller goes through the same door.**
`Registry.begin` is that door: it refuses with `TurnInProgressError` if a turn
is already in flight, and its check and insert sit in one method with no
`await` between them, which is what makes admission atomic on an event loop.
There were four entry points and three different guards — `/mcp` held an
`asyncio.Lock`, `POST /api/reflect` and `maybe_reflect` each rolled their own
check, and `POST /api/turns` had none at all, so two browser tabs were enough
to sweep one turn's half-written files into the other's savepoint and make
reverting either roll back both. Each caller keeps its own *answer* — 409 for
a browser, a `Busy` payload for a machine, a quiet skip for reflection — but
none keeps its own rule.

For a browser message the answer is now a **queue**, not a refusal
(`app/outbox.py`, the amendment to `docs/decisions/0017`). The old objection -
a queued turn hands the browser a turn id that streams nothing, "it looked
hung" - no longer applies, because a conversation is a durable log and the
queued message is *drawn*: a `queued` event with why it waits, a Cancel
(`DELETE /api/conversations/{id}/queue/{queue_id}`), then `queue_started`,
`queue_cancelled` or `queue_dropped`. `main._drain_outbox` calls `begin()` for
the head of the queue when `Turn.finish` wakes it
(`turns.notify_instance_change`), and injects that conversation's next
attachment-free messages into the same turn. The queue lives in memory, because
attachments are not persisted before a turn stages them. A restart therefore
marks queued messages dropped (`conversations.close_orphaned_queued`), and
`/healthz` `busy` counts the queue so a deploy waits for it. `/mcp`, manual
reflect and revert still refuse.

That refusal is instance-wide, not conversation-wide, and stays that way —
what changed with conversations (`docs/decisions/0017`) is what a caller does
*before* reaching it. `POST /api/conversations/{id}/messages` checks whether
the turn already running belongs to the SAME conversation; if so the message
is injected into it (`turns.Turn.inbox`, `agent._input_stream`) instead of
calling `begin()` a second time. A message for a *different* conversation is
queued behind the running turn, and its bubble names who is busy. Injection is not a second exemption from "one
turn at a time" — it is still exactly one turn, one savepoint — it is a
second person's message joining the turn already in flight rather than
starting a competing one.

**An injected message is placed where the agent read it, not where it
arrived.** The CLI holds a message sent mid-turn until the current step ends -
a whole model reply can stream in between - so placing it at arrival put text
written before the agent saw it underneath it, as if answering it. Each
injected message now carries a uuid to the CLI (`_content_message`), and
`agent._mark_read` appends `user_message_read` the moment the CLI reports
taking it in; until then the client draws it as unread at the bottom (its own
`.unread` class, not the outbox's `.queued`), and a turn that ends first marks
it "not answered". Measured against the pinned CLI
with a stub Messages API, not assumed: the `--replay-user-messages` echo fires
on pickup, not receipt, and is the only signal for a message picked up at a
tool boundary, which the CLI folds into the tool result and no reply frame
names. `user_message_uuid(s)` on frames and the result is the backstop.
See `tests/test_injected_message_order.py`.

It also makes `run_turn` reaching a terminal state load-bearing. An unfinished
turn is never evicted, so a turn that raised before `finish()` would wedge
every later turn — which is why the savepoint and beads priming now sit inside
its `try` rather than above it. Scoping savepoints per user is the real fix and
is still open as `img-lsp`.

Raising was only half of it; *hanging* wedged the instance just as well, and
looked worse. The setup awaits sat above `asyncio.timeout(turn_timeout_seconds)`,
and `kb._run` had no bound, so one stalled `git add` or `bd` held a turn
RUNNING forever — and a running turn for the same conversation is where new
messages get injected, so the chat showed every message landing and none
answered. Now the timeout covers setup too, in `run_reflection` as well as
`_run_turn` (reflection holds `Registry.begin` like any turn, and is the turn
most likely to meet a stalled mount, since a timed-out turn files the signal
that starts it). `kb._run` kills its subprocess on timeout (120s; a revert's
`reset --hard` gets 900s, since killing one partway half-reverts the wiki) *and
on cancel*, and waits only `REAP_SECONDS` for it to die: a git blocked in a
FUSE call ignores SIGKILL until the call returns. SIGKILL cannot be trapped, so
a killed git always leaves `index.lock`, which `_reap` removes — left in place
it fails every later savepoint and revert, quietly. A git cut off by the
machine stopping leaves one too, which no `_reap` sees, so
`kb.check_savepoint_head` removes any lock it finds at startup: production
once came back from a deploy with savepoints failing on it (#137). Every exit from a
conversation turn appends `turn_done`/`turn_failed`, because the client clears
its working indicator on nothing else, and that includes a failure between
`begin()` and spawning `run_turn` in `post_message`, where nothing else could
ever finish the turn. A restart mid-turn leaves the same open-ended turn in the
durable log, so startup closes every such turn
(`conversations.close_orphaned_turns`, read from the events rather than
`conversation_turns`, which a turn stalled in setup never wrote, and without
touching `updated_at`); an orphan earlier in a conversation's history is retired
client-side when the next turn starts (`retireTurn` in `static/app.js`). Once the
input stream has queued its closing `None`, a new message is queued for the
next turn rather than shown and dropped (`Turn.inbox_closed`) — and *when* to close is
subtler than "inbox empty" (`agent._after_result`): an injected message leaves
the inbox the moment the CLI takes it, and the CLI may answer it in the current
run or a run of its own, so a pending prompt closes the stream only after a
quiet `INPUT_IDLE_GRACE_SECONDS`. See `tests/test_stuck_turns.py`.

**A file operation on the mount can wait sixteen minutes, so none may run on
the event loop.** The host suspends the machine with its database connections
open and the database closes its end. The app's pools notice in seconds;
TigerFS waits until the kernel stops resending. `_run_turn` called
`retire_memory_file()` on the loop, whose `Path.exists()` is the first thing a
turn asks the mount, and the first scheduled run after a long sleep froze the
whole app for that long: no request, no health check, and not the turn's own
timeout, which is a timer on the loop. Reproduced locally at 948 seconds.
Two things now, and both are needed. A turn's mount operations go through
`asyncio.to_thread`, and `/healthz` asks the mount through `kb.mount_health`
(a thread of its own, two seconds, one probe shared by every request that
arrives while it runs; a silent mount is a 503). The probe is not on the
shared pool because that is five threads here, and a few requests waiting on
the same mount fill it. Leaving the loop also gave up an ordering that came
for free: the app's own page writes now take `kb._page_writes`, or two boxes
ticked together lose one, and the reflection guard judges one write at a time,
or two could both pass its one-skill rule.
`tests/test_mount_off_loop.py` reads every `async def` in `app/` and fails on
a direct call to a function in its `MOUNT_CALLS`: **add a new function that
touches the mount to that set** - `Path.resolve()` counts, since it asks the
mount about every part of the path. Its exceptions are `evolve.finalise_changes`
and startup (issue #149). And `entrypoint.sh` sets `tcp_retries2` to 6 before
mounting, about 25 seconds, or the app would answer while the run itself
waited out its timeout; `/healthz` reports the value, since a host may refuse
the write. `tests/test_mount_stall.py` (container tier) stops every Postgres
backend and requires `/healthz` to keep answering. Not seen on Fly. See the
last amendment in `docs/decisions/0030`.

That split decides how you reach each tier from a laptop. The KB mounts locally
(`scripts/mount-kb.sh`, which now names the database and makes production
opt-in). The volume, and the deployed task ledger, need `scripts/fly.sh` —
read-only by default, and the only place that knows how to wake a suspended
machine and get a quoted command past `flyctl ssh -C`, which runs no shell and
strips quotes. `fly.sh tasks export|add|update|note` runs `python -m app.tasks`
on the machine, where the connection string is; `scripts/beads-pull.sh` goes
through it rather than repeating either trick.

**Reading production's database needs none of that, and has its own role.**
`scripts/prod_query.py` (the `prod-query` skill) runs one read-only query from
a developer session and prints the rows. It goes over HTTPS to the database
host's `/sql` endpoint, because a cloud session cannot open port 5432 -
measured, connection refused - and the proxy carries HTTPS. Three layers keep
it to reading, and only the first is a control: it connects as `dev_readonly`
(`scripts/dev-readonly-role.sql`: `SELECT` on everything, nothing else, and a
read-only default transaction), every query is sent as a batch the server is
told is read-only, and the script refuses what is plainly not one read before
sending it. The role may read the wiki, conversations and transcripts as well
as the ledgers; that breadth was chosen, since debugging a turn means reading
it, and the skill's rules are about not carrying that text anywhere.

The part to preserve: it reads `PROD_READONLY_DATABASE_URL` and **will not
fall back to `KB_DATABASE_URL`**, which in the cloud environment is the owning
role. A fallback would make the script work on day one and make the role
decoration. `tests/test_dev_readonly_role.py` (container tier) runs the grants
file and shows every write refused twice over - by the read-only default, and
by the missing grant once a session switches that default off. What a session
can still do then is whatever PUBLIC may: a temporary table, a large object,
any function PUBLIC may execute. And an advisory lock is taken even with the
default on, which matters because `kb.claim_schedule` uses one. The script's
every query runs in a transaction the server is told is read-only, which
closes all of those but the lock, so it refuses any query naming
`pg_advisory`. It also asks the database, before each query and as a request
of its own, whether the role it connected as can change any table, and does
not send the query if so: that is how the owner's URL, or the mount role's,
under the read-only name is caught, however it is spelled.

**Ideas about the image used to be pulled into a second ledger in git, and
no longer are.** That ledger (`.beads/`) is retired: see **The work ledger**
below. An `image` task now stays in prod's task ledger, where the Tasks view,
`scripts/fly.sh tasks export --label image` and the `prod-query` skill read
it. What follows is how the pull worked, kept because `kb-` ids, the
`docs/shipped-beads.jsonl` manifest and ADR 0010 only make sense with it. The
manifest itself is still live: it closes a task in **prod's** ledger at the
next deploy and has nothing to do with `bd`.

The agent is the
only user who sees this product from the inside, and most of what it files is
about the app rather than the wiki — which it cannot touch: no repo, no git, a
read-only image. Those tasks are labelled `image` and created `deferred`, out of
the ready list by the same mechanism signal tasks use, then pulled here with
`scripts/beads-pull.sh` into this repo's ledger (`.beads/`, prefix `img`,
`issues.jsonl` committed). This repo's ledger stays on `bd`; the pull reads
prod's table as bd-compatible JSONL and imports through `bd`, which keeps the
stale-skip.

Ids are the join key and are preserved across the pull, so a `kb-` bead in this
repo **also exists in prod's task ledger** — the prefix is not saying "about the
knowledge base". That is a rule about finishing, not about provenance: closing a
`kb-` bead here closes one of its two copies, and the other needs a manifest
line. An `img-` bead has no second copy and needs none. Wiki beads never travel;
nothing about the KB's content is committed to this repo.

The loop closes by deploying: append a line to `docs/shipped-beads.jsonl`, and
`kb.reconcile_shipped_all()` closes that task in prod's ledger at startup,
noting the commit and image ref, and records it in `task_shipped` so a
redeploy, or a task someone reopened, is left alone. No ssh, no human step.
See `docs/decisions/0010`, and **The work ledger** below for the commands.

The agent's instructions for the ledger are `agent._TASKS_GUIDE`, a short block
this repo owns, appended to every turn's and every reflection's system prompt.
It replaced `bd prime` and `_BEADS_OVERRIDES` and keeps both of the latter's
rules: memory stays in `memory/AGENT_GUIDE.md`, and the agent never runs git.

**Edited skills in a wiki may still say `bd`**, because the seeder never
overwrites a file it did not ship unchanged and reflection's only edit counts
as a change. So a `PreToolUse` hook (`guards.ledger_moved_guard_for`) refuses
any `bd` command with the tool that replaced its verb, before a person is
shown a permission card for a binary that no longer reaches the ledger. It
fails open, and a refusal counts as a guard denial, not a deployment defect.
See `docs/decisions/0006` and `0024`.

**Two rules are enforced by hooks, not by instructions.** `app/guards.py`
passes `PreToolUse` and `Stop` callbacks to the SDK. Because they are Python
objects handed to `ClaudeAgentOptions` rather than `.claude/settings.json`
entries, `setting_sources=[]` does not suppress them and the agent cannot
author them in its writable cwd.

Both exist because a prompt said the right thing and the agent did something
else anyway. `PreToolUse` refuses shell appends into the KB — the mount has no
read-modify-write, so an append zeroes what came before and truncates what came
after, which is how a user's `memory/CLAUDE.md` was once destroyed. `Stop`
refuses to end a turn whose reply defers work ("a follow-up for a later
session") without a filing to match (an `mcp__tasks__add` call; reading
the ledger does not count); without it the ledger silently
loses exactly the work it exists to hold (`kb-3cl`).

Every refusal states the safe alternative. A bare denial is what drove the
agent into inventing the shell workaround in the first place, and both guards
fail open — a guard that raised would take down the turn it was protecting.
See `docs/decisions/0007`.

**The same two rules are enforced a second time, for Claude Code on a laptop,
by sharing the code rather than restating it.** Mounting the wiki with
`scripts/mount-kb.sh` and editing it from a Claude Code session is the one way
to get a stronger model and this repo's source onto the same task — the
deployed agent has neither, by construction. It also leaves every guard above
behind, since those are Python callables living inside the app's process.

`.claude/settings.json` (the first one in this repo) wires
`scripts/kb_guard_hook.py` into `PreToolUse` and `Stop`. That file imports
`guards.kb_hazard`, `guards.GUIDANCE` and `guards.unfiled_deferral` rather than
reimplementing them, because Claude Code's hook protocol turns out to be the
SDK's hook protocol — the deny and block payloads `app/guards.py` already
returns are accepted verbatim, and `app/guards.py` imports under bare stdlib
`python3` with no `.venv` and no SDK. `unsafe_kb_write` was split to expose its
hazard scan; which commands are hazardous did not move.

The split was necessary, not tidy. **`guards._mentions_kb` does not fire on a
laptop at all**: it is a substring test against an absolute `/mnt/kb`, and a
laptop session writes `mnt/kb/memory/x.md` relatively. The hazard list was
reachable and the rule was not.

One guard is new, because the container never needed it. A laptop has two ways
to write into something that looks exactly like the wiki and is not it, both
reporting success: an unmounted mountpoint, which yields an ordinary local file
in a gitignored directory, and a read-only mount, where macOS's NFS client
caches the write and nothing reaches Postgres. The second is `prod-ops` rule 3,
documented for a long time and enforced nowhere. Both are refused now, and the
refusal **names the database** — which is why `mount-kb.sh` writes
`$WORK_DIR/.mount-state.json` rather than leaving the hook to parse `mount`
output, which answers "writable?" differently per platform and never answers
"which database?". The first write of a session also opens
`savepoint:laptop-<session_id>` through `kb.create_savepoint`, so revertability
comes back rather than being nagged about.

The deferred-work guard is scoped to sessions with a live mount, since this is
also where the app is developed, and it offers two ledgers: wiki content to
prod's task ledger (`scripts/fly.sh --write tasks add`) where the household
agent can act on it, app work to a GitHub issue on this repository, and a
command that creates one counts as filing (`filed_an_issue`).

What stays lost is stated rather than patched: no signal bead, no conversation
event, no `AGENT_GUIDE.md` in the prompt, no Revert button. The `kb-direct`
skill's job is to make the agent *say* so, because the failure to design
against is the household assuming the deployed agent made a change it has no
record of. None of this reaches production — `setting_sources=[]` is exactly
what makes file-based settings dead there (bead `img-9g8`). See
`docs/decisions/0019`.

**The human is a tool the agent can call.** "Headless: nobody is present to
answer a permission prompt" was true of the subprocess and false of the product —
there is a person holding an SSE stream open. `app/interact.py` gives the agent
`mcp__ask__ask_user`, an in-process SDK MCP tool that appends an `ask` event and
blocks on a future which `POST /api/turns/{id}/answer` resolves; `can_use_tool`
does the same for an unapproved tool, answered at
`POST /api/turns/{id}/permission`. `permission_mode` stays `acceptEdits`, so wiki
edits still never prompt.

The callback sees less than "everything outside `allowed_tools`", and this was
measured rather than assumed: the CLI approves some read-only shell commands
itself, ahead of the callback — a live test asking for `echo` ran it and raised no
prompt at all. `WebFetch` does reach the callback, which is what the live tier
asserts on. Do not build anything on a *particular* Bash command prompting; where
that line falls belongs to the CLI.

The built-in `AskUserQuestion` is in `disallowed_tools`, and that is not
tidiness: with no TTY it **resolves instantly with empty answers**
(anthropics/claude-code#50728), so the agent believes it consulted someone who
was never asked.

The two timeouts resolve in **opposite** directions, which is the part to
preserve. An unanswered question returns text telling the agent to proceed and
say that it did; an unanswered permission request is denied. A stalled turn is
the worse failure for the first, and a wasted turn budget for the second.

**A plan is a card, and approving it is the next message, not an answer into
a running turn.** The `Plan` chip in the composer sends a message in plan
mode: `Turn.plan_mode` is set, `guards.plan_guard_for` refuses every
file-editing tool for the whole turn, and the agent ends it by calling
`mcp__ask__propose_plan` (`app/plans.py`), which appends a `plan` event and
returns at once. Nothing waits on a future, on purpose: reading a plan takes
minutes, a waiting turn holds the whole instance, and neither direction of a
timeout suits a plan someone is halfway through. So `POST
/api/conversations/{id}/plans/{plan_id}` reads the plan from the durable log
and makes the decision a message through `main._submit`, the path a typed one
takes - an ordinary turn for `approve`, another plan-mode turn for `revise`,
nothing for `reject` - with the plan text as a model-only `Pending.note`, so
it works after a restart and does not depend on `resume`. The executed work
is its own turn with its own savepoint.

Five things to keep. `plan_mode` is also set by `propose_plan` itself, so a
plan volunteered mid-turn cannot then be carried out anyway. A plan-mode
message or a decision is never injected into a turn that may write, and an
ordinary message is never injected into one that may not, where it would be
read-only without saying so (`Pending.joins`). The check that a plan is
undecided has no `await` before `decided_plans.add`, or two approvals start
the work twice. `plan_resolved` is appended when the decision's message
*starts* (`_record_decision` in `_launch`), not when it is queued: a queued
approval that is cancelled, dropped or lost to a restart hands the plan back
instead of leaving one that says approved and did nothing. And in plan mode
the only shell command allowed is a single `bd` (`guards.plan_mode_shell_ok`,
an allowlist of characters - three blocklists each had a hole),
read-only or not, because the CLI approves some shell commands ahead of any
permission card and `mv` on a wiki page is an edit the guard would never see. It is this app's own tool rather than the
CLI's `permission_mode="plan"` because that could not be measured headlessly
where this was written, and `EnterPlanMode`/`ExitPlanMode` are disallowed so
there is one path. No real agent turn has exercised any of it. See
`docs/decisions/0027`.

The plan is read in the centre pane, not in chat: the chat holds a one-line
chip (`.plan-chip`) and `openPlan` in `static/app.js` moves the card's own
node into the pane, so comments typed before navigating away are still on it.
A plan that has just arrived opens there by itself; a replayed one does not
(the check is deferred 400 ms and requires its turn to be still running), or
every reload would take the pane away from the page someone opened. The card
posts to the conversation it was built in, since it can outlive a switch.

**The same server carries `mcp__ask__locate_user`, which asks the person's
device where it is.** Same future, different answerer: a `locate` event draws a
card (Share / Not now / Always on this device), the browser reads
`navigator.geolocation`, and `POST /api/turns/{id}/location` resolves it. It is
allowlisted because consent is already asked twice - the card and the browser's
own prompt. There is no geocoder and no stored position: the agent gets
coordinates, accuracy and a time zone and matches them against places the wiki
knows. Coordinates go back as the tool result and are deliberately **not** on
the `located` or `tool_result` events, which land in the durable household log
(`_on_tool_result` blanks this tool by name). That is narrower than "never
stored": the result is in the CLI transcript on the volume like any other.

"Always" is a per-device `localStorage` flag, and the three conditions on it are
each there for a failure a review found: the turn is this person's, **nobody
else has spoken in it** (`Turn.injected_by` empties the event's `for` - without
it, B's injected "near me" was answered silently with A's position), and **this
page sent a message into it** (or a laptop left open at home beats the phone in
your hand). It waits 400 ms and re-checks the card and the turn, and a cancelled
turn appends `located` too, so a replayed request that is closed or orphaned
never re-reads the device. It times out like a question (proceed without), after
`LOCATE_TIMEOUT_SECONDS`. See the amendment in `docs/decisions/0013`.

`can_use_tool` is only honoured in streaming mode — the SDK raises `ValueError`
on a string prompt — so `_stream_prompt` now wraps every turn, not just image
ones. Interactivity lives on the `Turn`, not in config: a browser turn is
interactive, an `/mcp` turn and a reflection turn are not, and a non-interactive
turn gets no callback at all while `ask_user` tells it plainly that it is alone.

A human clicking **Deny** files a `deferred` P3 signal bead, and is subtracted
from `permission_denials` alongside guard denials — without that, a person saying
no filed a P1 bead telling a future reflection to "check `allowed_tools`".
`strict_mcp_config=True` became necessary rather than tidy once `mcp_servers`
existed: `cwd` is the agent's own *writable* scratch, so it could otherwise write
a `.mcp.json` there and grant itself servers. See `docs/decisions/0013`.

**Delegation, and the bug that enabling it would have caused.** `Task` is
allowed, so the generic subagent works, and two named ones are declared:
`kb-query` (read-only) and `kb-lint`. Their prompts *point at* the KB skill file
rather than restating it, because those skills are human-edited and a copy in the
image would drift invisibly. `ingest` and `reflect` are deliberately not
subagents — `ingest` is written to check in with a person mid-task, and
`reflect`'s remit lives in `evolve.write_guard_for` plus four things an
`AgentDefinition` cannot express. Both are reachable headlessly instead.

A third, `consultant`, runs the other way: a *stronger* model
(`CONSULTANT_MODEL`, default `claude-opus-5-5`) the main one may ask about a
hard call. It is the inverse of routing a turn to a cheaper model up front -
nothing predicts difficulty, and a turn that never asks is the turn it was
before. Read-only, capped at `CONSULTANT_MAX_TURNS` rounds, and it starts cold:
it sees the brief the main model writes and nothing of the conversation, which
is why `_CONSULTING` in the prompt spends its words on what a brief must hold.
Only its final message comes back. It is the one subagent lent the chat
search tools, and only on a turn that has them itself (the amendment in
`docs/decisions/0029`). Set the variable empty and it is neither
declared nor named. Its spend is its own line under `models` in `/api/costs`.
A subagent's own tool calls no longer count towards `Turn.tool_calls`, or one
consultation would make a short turn look worth reviewing.

Switching `Task` on alone would have corrupted the transcript: `_render`
forwarded every `text_delta` regardless of `parent_tool_use_id`, so a subagent's
tokens would have spliced into the middle of a sentence the user was reading.
Subagent output now goes out as `agent_text` and the UI nests it.

**A tool call is announced before it runs, not after.** `content_block_start`
carries the tool's name and id before its arguments and before it executes, so
`_render` emits `tool_use` there and again from the `AssistantMessage` with the
arguments filled in — same `id`, so the UI updates the line rather than drawing
two. Two events instead of a server-side accumulator keeps `_render` pure and
keeps `describe_tool_input` in one language.

This exists because a turn looked hung: the agent said "Reading the CSV now.",
then read a large file. Text streams first, the message carrying the tool call
does not arrive until the model's response completes, and a *successful* tool
result is deliberately quiet — so nothing moved for the length of the read. The
other half of the fix is in the UI: the working indicator now lives for the whole
turn with an elapsed clock, rather than being removed on the first token.

**The event stream carries structure now.** New event kinds (`tool_use`,
`tool_result`, `thinking`, `todo`, `agent_start`/`agent_stop`, `ask`,
`permission`) carry a `json.dumps` payload, which passes through `_sse_escape`
untouched because it never contains a raw newline; `text_delta` and friends keep
their raw-string shape. Tool *results* come from `PostToolUse` /
`PostToolUseFailure` hooks rather than the message stream, because results arrive
on a `UserMessage` that `_render` drops — which is why a failed `Write` and a
successful one used to render identically. `TodoWrite` is allowed and rendered as
in-turn progress only: it is never persisted and never substitutes for a bead,
and the `Stop` guard still enforces that.

**A machine can call this app, which first required giving it an identity.**
`verify()` required a non-empty `email` claim, and a Cloudflare Access *service
token* carries `common_name` — so a token Access had already admitted got a 403
one layer later, which is what blocked `kb-068`. An allowlisted `common_name` now
maps to `MCP_IDENTITY_EMAIL`; empty `MCP_CLIENT_IDS` (the default) keeps the old
refusal exactly, and the mapped email still faces ADR 0005's allowlist.

`app/mcp_server.py` mounts `ingest`, `query`, `lint` and `reflect` at `/mcp` over
streamable HTTP. Each runs a **real turn** — savepoint, guards, signals, reindex
— so an MCP call is revertable from the web UI, and the response carries the
savepoint name for that. `reflect` goes through `maybe_reflect` rather than
imitating reflection. Auth there is hand-rolled because a *mounted* ASGI app does
not run FastAPI's dependencies, so `dependencies=AUTHENTICATED` would look right
and never fire. One turn at a time, and a busy instance **refuses** rather than
queueing: savepoints are workspace-wide, so two turns interfere. That rule now
lives in `Registry.begin` for every caller rather than in a lock this surface
kept for itself; what stays here is the *answer* — a `Busy` payload rather than
an exception, because a machine caller wants the diagnosis.

Every MCP turn acts as one identity, so `MCP_IDENTITY_EMAIL` must be a real
household member's address. With one graph per household (ADR 0024), a
synthetic one no longer hides `lint`'s findings from anyone, but it does
attribute them to nobody (`tasks.filed_by`).
See `docs/decisions/0014`.

**A chat held in another Claude app has a server of its own, `/mcp/chat`,
and it is never offered a tool that starts a paid turn.** `app/mcp_chat.py`
is a second `FastMCP`, mounted **ahead of** `/mcp` because mounts match by
prefix, with its own session manager entered in the lifespan beside the
first. `/mcp` holds `ingest`, `query`, `lint` and `reflect` and nothing
else: a chat model that can see a tool will sometimes call it, and a plugin
cannot hide one on a server it connects to. Authentication is
`mcp_server`'s, except that **any household member may sign in**
(`asgi_app(members=True)`): the web app's allowlist is the whole gate, and
`MCP_OAUTH_EMAILS` is not asked. That is right only while nothing here starts
a paid agent turn; a tool that did would need the list back. (A wiki write
takes a turn of ours around it, which runs no model and costs nothing.) The bare path `/mcp/chat` is answered with a 307
to `/mcp/chat/`, or it would match `/mcp`'s mount and 404.

It reads (`wiki_search`, `wiki_read`, `wiki_list`, `wiki_grep`,
`tasks_list`, `chats_search`, `chats_read`), writes (`wiki_write`,
`wiki_edit`, `tasks_add`, `tasks_update`, `tasks_note`), has the table and
site tools (below), logs (`log_turn`,
`app/outside.py`) and says how to work here (`session_context`). Chats and
every write refuse a service token (`mcp_server.is_person`, by the token's
subject, since the mapped email can equal a member's).

Four things to keep about logging. **A turn is written whole**: the message
is held in `outside_turns` until its reply comes, because a `user_message`
with no terminal event is drawn as still working everywhere. **A turn that
only talked has no row in `conversation_turns`**, or every revert would list
it as something it undoes, **and no outside turn has one in
`turn_outcomes`**, which is the failure-rate denominator and the cost
ledger. The Costs view shows such turns under their own heading with no
cost, because nothing reports one; do not add an estimate. **The author is
the verified email** and is part of the chat's derived id. And **an outside
chat is told by its id**: ours are UUID version 4, these version 5
(`outside.is_outside`), so `post_message` refuses one without a query.

**A wiki write from such a chat is a turn of ours, and that is what makes
it revertable** (`app/outside_writes.py`). The first write takes the
instance through `Registry.begin`, a savepoint and a `conversation_turns`
row of kind `outside`; `Turn.outside` holds the chat, **never
`conversation_id`**, which would have the next message someone sends
injected into it. Six rules, each with a test in
`tests/test_outside_writes.py`:

- **No savepoint, no write.** A deployed turn answers anyway; this model is
  not ours, and the savepoint is the only bound on it.
- **Someone else's turn is not written into**: a refusal naming the holder.
- **The turn takes the id its message was logged under** (the newest
  waiting row in `outside_turns`), so the savepoint, the row and the logged
  events are one turn. `Registry.begin` takes a `turn_id` for this alone.
- **A write that would be refused opens no turn**: path, existing page and
  the text to replace are checked first, as a dry run.
- **It ends when `log_turn` brings the reply, or by the wall clock**
  (`OUTSIDE_WRITE_IDLE_SECONDS` after the last write, read off
  `time.time()`, since a suspended machine ticks no timer). Later writing is
  a second turn with its own savepoint, which that reply also ends.
- **A turn that wrote does not wait a day for its reply.** Ended on the
  clock, its lines are kept for the reply to log. If none comes,
  `settle_written` logs it as unanswered once its message is an hour old
  (`REPLY_WINDOW_SECONDS`): until a turn is in the log no chat shows the
  page and no button reverts it. Only a reply ends a stretch still writing.
- **A write with no logged message is still shown**: written whole, when
  the turn ends, to a per-person chat titled "Written from Claude (chat not
  logged)".

Such a turn has no `turn_outcomes` row, files no signal and starts no
reflection, so `flag_turn` answers 409 for it and a Revert of one skips
`signals.on_revert` (`main._taken_elsewhere`). Only `.md` pages, no path
part starting with a dot, no delete and no move. The task tools open no
turn, since the ledger is outside every savepoint. Startup closes a write
turn a restart cut off (`outside_writes.close_orphaned`). A write refused
for want of a savepoint is taken out of the list Revert names
(`kb.forget_failed_savepoint`), since it changed nothing. And `wiki_read`
gives the page as the file on the mount, frontmatter and all, because that
is the text `wiki_edit` matches and `wiki_write` replaces; the store's copy
is laid out as a file only when the mount is away.

**Tables and sites there are the in-app tools, called, not copied**
(`app/outside_data.py`): `mcp__tables__run` is `tables_run`, and
`tests/test_outside_data.py` holds the two sets and their arguments equal, so
a tool added to `app/tables.py` or `app/sites.py` needs its function there
too. Three things to keep. They take no turn and no savepoint, since a table
change has its own copy and Undo and a site draft replaces nothing, so they
are never refused as busy; two edits of a site may therefore overlap, so an
edit or a request made from a draft that has moved is refused
(`sitestore._lock_newest`). A change needs a person, never a service token,
and nothing there can publish: `sites_propose_publish` leaves the request on
the site's page in the web app. And they are listed only while the feature is
on, filtered at list time (`mcp_chat._ChatServer`), because tables become
ready after the module is imported. Wording that says where to look differs
by door (`undo_from`, `outside=True`); do not write "card" or "beside the
chat" into a result both doors share. A change is not drawn in the logged
chat (#153).

**Hooks are the mechanism and the fallback does less, on purpose.** The
plugin (`plugin/`) is one http server, a skill, and three `mcp_tool` hooks.
`UserPromptSubmit` and `Stop` call `log_turn`. The session's instructions
(`mcp_chat.context_for`: how to work here, the guide, the skill listing,
under 9,000 characters because hook output over 10,000 reaches the model as
a file path) ride on **the first message's `log_turn` answer**, as
`additionalContext`, because a `SessionStart` `mcp_tool` hook fails at
launch: the session's servers are not connected yet (measured). The
plugin's `SessionStart` hook is matched to `compact|clear` only. A tool
called with `hook=<event>` answers with a hook output object, since that is
the only shape a hook reads; called by a model it answers in words. Whether
hooks run at all follows the Claude account (they did on an organisation's
and not on a personal one), and without them the server's `instructions`
and the plugin's skill send the model to `session_context`, writes still
work and are revertable, and the chat is not logged. Nothing asks a
hookless model to log itself: a record with holes reads as a record.

**The prompt hook's answer also carries the related-pages note.** Every
message reaches `log_turn` to be logged, so `outside.offer_related` runs
`related.find_outside` on it and the note goes into `additionalContext`,
behind the instructions on a first message; the two share the cap and the
instructions give way (`context_for(limit=...)`). Five things to keep.
Paths are the ones `wiki_read` takes, never absolute: that model has no
mount. The `related` event is kept with the held message
(`outside_turns.related`) and logged with the turn, so "once per chat" is
read from the log *and* from messages still waiting. It is written when the
hook is answered, since nothing says whether that model was shown the
answer. Only a message heard for the first time is searched for
(`log_turn`'s `new`), and only from a hook, with no reply beside it. And
`related.summarise` counts such a lookup everywhere but in reading
(`unwatched`), because nothing reports what that model read. With
`VOYAGE_API_KEY` set this sends the text of a message typed in another
Claude app to Voyage. A session without hooks gets no note. See the
amendment in `docs/decisions/0034`.

**Nothing at `/mcp/chat` may be renamed, removed or made required**, because
an installed plugin calls it by name on its own schedule.
`tests/test_plugin.py` holds `plugin/hooks/hooks.json` to the server's own
tool list, and to `plugin:<plugin>:<server>`, the only name a plugin's
server answers to in a hook. Each hook sends `contract`
(`mcp_chat.PLUGIN_CONTRACT`); one below `MIN_PLUGIN_CONTRACT` is told to
update. `scripts/build_plugin.py` writes a household's copy with its address
filled in, as a marketplace naming the plugin beside it; the address is the
only thing about a household in it, since the repository it goes to is
public. The plugin says `source: "claude"`, a third label beside `claude.ai`
and `claude-code`, because a hook is not told which app it runs in.

Run end to end with Claude Code 2.1.358, the built plugin, a stand-in model
and the real image: message logged, context delivered, page written, reply
logged, the write shown in the web app, and Revert removing the page. Not
tried: any of it from claude.ai, where whether a hook may call this server
decides whether logging works at all, and sign-in discovery at the
`/mcp/chat` path. Not built: a plugin repository per household pushed by
the deploy, and the app saying how to install it. See
`docs/decisions/0033` and `0034`.

**A second, real-per-person path reaches the same surface, and does not
collapse.** Cloudflare Access's Managed OAuth toggle — on the *same*
self-hosted Application, not a second one — turns real OAuth 2.1 + PKCE login
into the identical `Cf-Access-Jwt-Assertion` header the browser already sends,
so `auth.verify()` needed no changes at all; measured from live traffic, not
assumed. `MCP_OAUTH_EMAILS` is a second, dedicated allowlist checked in
`_authenticate` — separate from ADR 0005's browser list, for the same reason
`MCP_CLIENT_IDS` already is — and a caller on it keeps their own real identity
rather than being mapped onto `MCP_IDENTITY_EMAIL`. That reopens ADR 0012's
backlog/ledger collision through a new surface, accepted rather than fixed. See
the amendment in `docs/decisions/0014`. That list guards `/mcp` only, because
what it guards is a paid turn nobody is watching: `/mcp/chat` admits any
household member (above).

**And this app can call other MCP servers, which is the opposite direction and
easy to confuse.** `/mcp` is this app *as a server*; `app/mcp_catalog.py` is
this app *as a client*. Nothing had been able to fill the second role at all:
`setting_sources=[]` and `strict_mcp_config=True` between them close every
documented way of configuring an MCP server, leaving only the `mcp_servers=`
dict, which held one hard-coded entry. That is why `kb-068` blocked `kb-b82`
rather than following it.

Definitions now live in `CATALOG` in the image and secrets in the environment,
where an entry *names* the variable it needs and never holds the value. It ships
empty, so adding one is a reviewed, deployed change.

That immutability is the decision, not an implementation detail. A catalog entry
is a `command` this container executes, and launching a stdio server is the SDK
spawning a subprocess *before* the model acts — so no `PreToolUse` hook fires and
`can_use_tool` is never consulted. A writable catalog would be a hole straight
through the `Bash(bd:*)` allowlist, reached by writing a file rather than by
asking. Worse, it would not need to invent a secret to abuse one: it could aim an
existing secret at a command of its choosing, and the resolver would inject the
value. Splitting definitions from secrets protects the value at rest and says
nothing about where it gets pointed. Underneath both: savepoints cover
`$KB_MOUNT/memory` and do not cover your calendar — content is revertable so the
agent writes it, capability is not so a human does. The agent's channel for
wanting a server is a bead.

`Server.auto_approve` is the other half. Listed tools are allowlisted by name
(never a wildcard, which would pre-approve whatever the next version learns to
delete with); everything else still works but falls through to `can_use_tool`,
so a person clicks Allow. That is how "read the calendar freely, ask before
writing" is expressed. Credentials are household-shared and this is stated rather
than buried: enabling a server enables it for everyone, and behind one token the
app cannot tell household members apart. Reflection gets no catalog at all.

**The catalog now holds Google Calendar and Gmail, and filling it in contradicted
three things ADR 0015 assumed.** All three are recorded as an amendment there
rather than quietly fixed.

`secrets` names a *value*, and Google credentials are *files* — a
`gcp-oauth.keys.json` and a saved token, from a browser flow that cannot happen
in this container. `Server.files` names the variable holding a file's contents
and `_materialise` writes it to `MCP_STATE_DIR` once per process — once, because
these servers write refreshed tokens back and rewriting per turn would discard
the refresh. Container-local is the containment that matters, not the 0600: not
the volume, not the KB, outside `add_dirs`. `scripts/google-auth.sh` runs the
consent flow on a laptop and prints the `fly secrets set` line; its loudest
warning is that a consent screen left in **Testing** expires refresh tokens after
seven days, so the integration works and then dies a week later.

Gmail cannot use the household-hub model Calendar uses. A Gmail token reaches
only its own mailbox; consumer delegation exists but is web-UI only, and the API
answers `403 Delegation denied`. So the entry reads the household account's *own*
inbox, and per-person forwarding filters are what make that useful.

`Server.deny` is a third tier, and it exists because Google's `gmail.compose`
scope grants **sending** — one scope, not two, measured by booting the server and
listing its tools at each scope. The five sending tools go into `disallowed_tools`.
Say the cost: that is our config enforced by the CLI, weaker than not holding the
scope, and the deliberate price of `draft_email`. It is a real control though, and
that was verified rather than assumed — a live test drives the real CLI with a
stub server whose handler records whether it was entered, and deny wins even over
an explicit `allowed_tools` entry. Which also demotes `__post_init__`'s overlap
check: it refuses a contradiction because two fields disagreeing about intent is
unreadable later, not because it would leak.

Both servers are pinned in the Dockerfile, and so is **Node itself** — a
checksummed tarball, because the Gmail server declares `node >=22.23.1`, Debian
ships v20, and npm reports that as a warning and installs anyway. The image got
*smaller* (1.57 GB → 1.53 GB): the servers cost 148 MB after `*.d.ts`/`*.map` are
stripped — 443 MB before, since `googleapis` carries typed clients for all 323
Google APIs, twice — and the pinned Node replaced more than that. Do not try to
delete the unused API directories; `apis/index.js` requires all 323 eagerly.

A server whose secret is unset is dropped rather than launched to fail later,
warned about once per distinct fault, and reported by `/healthz` under
`mcp_catalog` — because "the tools are gone" must not look like "the tools never
existed". See `docs/decisions/0015`.

**Present is not alive, and `/healthz` says which.** `missing()` answers a
question about our own config; it says nothing about whether Google still honours
the token, and those come apart — a seven-day Testing clock, a revocation, a
client disabled by publishing a consent screen with restricted scopes. Each entry
now reports a `state` (`missing`, `ready`, `expiring`, `expired`) plus a separate
`refresh` verdict, so "ready, and Google confirmed it" and "ready, and nobody has
asked yet" stop being the same string.

Two signals, because neither covers the other: the countdown is arithmetic on the
stored `expiry_date` and catches the clock, while a `grant_type=refresh_token`
POST catches the failures that have no date attached. A timeout is `unknown`, not
`expired`.

The bit to preserve is where the token is read from. **The environment variable,
never the materialised file** — both servers write refreshed tokens back to those
files, so a grant date derived from one reads "6 days, 23 hours left" forever, a
countdown that never counts. A test pins this because a mutation pointing the
lookup at the file passes every other test in the suite.

Two rules go with it. A dead credential does **not** drop the server: `_live()`
stays presence-only and network-free, or an outage at Google would silently strip
the agent's tools — this section's own confusion through a new door. And
`/healthz` never awaits Google; it reads a cache and schedules a refresh at most
every 15 minutes, because it is unauthenticated and drives the host's suspend
decision. Neither is folded into `ok`: no restart fixes an expired token. See the
`img-xak` amendment in `docs/decisions/0015`.

**Tool search is on, set explicitly, and the prompt says so.** The CLI defers
MCP tool schemas behind `ToolSearch` by default, which `mcp_catalog.summaries()`
spent several weeks denying - a false claim added after the agent invented
calendar tool names, and one that pushed it toward inventing more.
`config.tool_search` (`AGENT_TOOL_SEARCH`, default `"true"`) now passes
`ENABLE_TOOL_SEARCH` on ordinary turns, `"false"` on reflection, and the prompt
tells the agent to search before its first call to a service and never to guess
a name. `"true"` rather than `"auto"` because auto flips at a context-share
threshold that moves when a server is added. `wiki` and `ask` are deferred too:
`alwaysLoad` is unreachable for in-process servers in the pinned SDK and in
0.2.166, and the prompt names both tools instead. A deny-listed tool is proven
to stay denied when deferred by a live test, mutation-checked. See
`docs/decisions/0021`, including the live-tier 409 cascade it records:
auto-reflection holds the instance after any turn that files a signal, so live
tests POST through `conftest.post_when_free`.

**What a turn costs is recorded, and it was not before.** The CLI reports
`usage`, `total_cost_usd` and `num_turns` on every `ResultMessage`;
`signals.observe_message` used to read three other fields and drop those, so
"Anthropic tokens dominate" was a claim nothing here could check.
`signals.usage_of` now copies them onto `Turn.usage`, `record_turn` writes
them to `turn_outcomes` with the turn's `kind` (`chat`, `mcp`, `reflection`),
and `GET /api/costs` reports them by week and kind. The CLI's own figure
rather than a price table of ours: it already covers subagents and whichever
model actually served the turn. A missing figure is `NULL`, never zero, and
`costed` sits beside `turns` so a week from before the columns existed does
not read as free. The titling call is deliberately **not** a row there: those
rows are the denominator for per-skill failure rates, and a title is not a
turn. It goes to `side_calls` instead, in tokens, since a direct Messages call
reports no cost.

A turn's total is built by `signals.add_usage`, not read off its last result,
because a turn with an injected message has several and the CLI counts them
two ways - measured, not assumed: `usage` and `num_turns` restart with each
run and are summed, `total_cost_usd` and `model_usage` are running totals and
the latest is kept. Summing the second pair would charge the first run twice.
`model_usage` is stored whole (`turn_outcomes.model_usage`) and `/api/costs`
reports it as `models`: the same money as `weeks` divided by model, which is
what tells a subagent's spend from the main model's.

Those two running totals are the **session's**, not the turn's, and that was
missed at first. A conversation's later turns resume its session and the
totals come back with it - measured, three resumed turns reported 0.0378,
0.0400, 0.0422 - so recording the total as the turn's cost charged the first
turn again on every later one, and production's ledger summed to $41 where
the turns had cost $14. `app/costing.py` takes a turn's share as the total
less what the session's previous turn recorded (`session_baseline`), per
model too; a total below its baseline is a session that started over.
`signals.per_turn` applies it once in `record_turn` and leaves it on
`Turn.usage`. The totals stay beside it in `session_cost_usd` and
`session_model_usage`, because the next baseline is read from them, and a
baseline that cannot be read records the cost as NULL rather than as the
total. `repair_session_costs` re-measures older rows at startup. `usage`
(the token columns) was always the turn's own. See the amendment in ADR 0022.

**The ledger is read in a Costs view, the fourth backstage section.**
`/costs` is drawn by `static/costs.js` (pure, to the rules `tasks.js`
follows) from `GET /api/costs/explore`; `/api/costs` stays as the fixed
weekly table the live tier reads. `store.cost_rows` returns one row per turn
for the period and the equal period before it, and `app/costview.py` (pure,
like `taskview.py`) does every sum, so pytest sees the arithmetic and nothing
from the query string reaches SQL but two timestamps. Four rules to keep. A
turn with no cost is counted and never priced: every sum sits beside a
`costed`. A filter says how many turns it hides. All nine checks are always
listed, and one that found nothing says "none". And a turn is ids and figures,
never its text; a row opens its chat instead.

There is no price table. The one check that needs to know what tokens ought
to cost relative to each other uses four ratios (`costview.WEIGHTS`) and
compares a turn only with others on its own model: cost over weighted tokens
should be one number per model, and a turn far above it was charged for
something its tokens do not show. That is the check that would have caught
the session-total defect above. `turn_outcomes.cache_write_1h_tokens` is the
part of a cache write that went to the one-hour cache. `duration_ms` was left
out on purpose: nobody has measured whether it is per run or a running total.

The chart's eight series colours are the one place `app.css` holds colours
that are not Material roles. They are a validated categorical set with a dark
step each, and their order is part of the validation. A series is coloured
by a slot number (`costSlotFor` in `app.js`, kept while filters change),
never by a class or colour built from its name. Checked in a headless
browser against `costview.build`'s own output and a stubbed API, never
against production's rows. See `docs/decisions/0031`.

**Every turn starts at a set effort, and the level it ran at is recorded.**
`AGENT_EFFORT` (default `medium`) is passed as `ClaudeAgentOptions.effort` on
every turn and reflection, because the CLI's own default differs by model and
has moved between versions. Every hook input carries the level in effect, so
`interact.note_effort` copies it onto `Turn.effort` from each observer hook,
and a `Stop` observer (`interact.effort_for`) covers a turn that calls no
tool. It sits in the `Stop` list beside the guard, not in `_observer_hooks`,
whose keys are spread afterwards and would replace the guard. A hook fired
inside a subagent is skipped: the row is about the main model.
`turn_outcomes.effort` holds it and `/api/costs` reports `effort`, the same
money as `weeks` divided by level, with `not reported` as its own row.

Measured with CLI 2.1.353 against a stub Messages API, no effort set: Sonnet
4.6 is sent `high`, Sonnet 5.5 and Opus 5.5 `medium`, and the hook reports
what the request carried. The image installs the SDK by range, so its CLI may
differ; the ledger is the answer for production.

**Jev may raise a conversation's effort, upward only and once.** The `effort`
purpose (`agent._effort_for`) puts the first 600 characters of each request
in a conversation to Jev as one question (never an `/mcp` prompt, which is
the caller's material, nor a plan or card decision, which is one line); at 0.7 or above the verdict is `high`. In shadow, the
default, that is logged and settled against how the turn went
(`agent.effort_outcome`). Enforcing, the raise is kept on the `Conversation`
and later turns are not asked: a wrong raise costs money, a wrong drop would
cost a skipped check nothing notices, and a level that moved every turn could
re-bill the cached history every turn. Held in memory, so a restart returns a
conversation to `AGENT_EFFORT`. Whether a raise costs a cache miss on Sonnet
5.5 is not measured. See the last amendment in `docs/decisions/0022`.

**A cheap model may advise; it may not act until the ledger says it was
right.** `app/decide.py` asks TypeSafe's Jev - a model that returns a
probability per typed question and writes no text - about three decisions a
blunter rule already makes: whether a filed signal is worth a reflection turn
(`agent._reflection_gate`), which search candidates are relevant
(`search.rank_for_agent`), and whether a `_DEFERRAL` regex hit really deferred
anything (`guards._false_alarm`). A fourth, `effort`, came later and is
described above. Three rules hold for all of them:

- **No key, no request.** `decide.mode()` is checked before an
  `httpx.AsyncClient` exists, exactly as `embed.enabled()` is. A test
  transport raises if touched.
- **`None` means "do what you did before".** `ask` never raises and never
  retries; a timeout, a 429, a partial answer and an unset key are all `None`,
  and every caller treats `None` as yesterday's behaviour.
- **Asked is not acted.** `JEV_PURPOSES` is what may be *sent* (default: all
  of them); `JEV_ENFORCE` is what may *act* (default: nothing). In shadow the
  question runs on a detached task, so collecting evidence adds no latency.
  That holds for all three now and did not at first: the reflection gate
  awaited its answer between a turn finishing and `Registry.begin`, so a
  message arriving in that gap took the reflection's place.
  `agent.reflect_on` starts the reflection first and asks afterwards; only
  an *enforcing* gate is waited for.

The price is not the argument - the whole Jev bill here is cents a year. The
saving is only the main-model rounds a *correct* decision avoids, so the part
to preserve is the measurement: every decision lands in `jev_decisions` with
the rule's `baseline`, Jev's `verdict`, whether it `acted`, and an `outcome`
the app fills in for free - did the reflection that ran change anything, which
search result did the agent `Read` next and where did each ordering put it,
did the round the block forced file a bead. `GET /api/decisions` groups them.
For `search` the label is a function of the two ranks and nothing else
(`search.outcome_label`), because the agent only ever sees one ordering and
the table must not measure which. A file either ordering put first, or that
either would not have shown, is `set_aside`; swapping the orderings swaps the
label and does no more, and a test asserts exactly that. "Would not have
shown" includes what an enforcing rerank trims, not only what falls past
`limit`: that is `jev_shows`, read off `rerank()`'s own result so the label
cannot drift from the trim it models, and rows settled before it existed are
corrected at startup (`mark_trimmed_search_reads`).
The thresholds are TypeSafe's starting points, not values fitted here; that
table is how they get fitted, and a purpose goes into `JEV_ENFORCE` only after
it.

Each enforced decision has a recovery cheaper than its mistake, and that is
what bounds an instruction injected into the state (Jev follows them): a
skipped reflection loses no bead and `REFLECT_BACKSTOP` reflects anyway after
five skips, counted from the ledger so a deploy does not reset it; a trimmed
search result says how many passages it omitted and never goes below three;
the deferral block clears only at <= 0.2, so "not sure" still blocks. The
deferral question is asked about the text around *every* phrase the regex
matched (`guards.deferral_excerpt`), never just the end of the reply, and not
at all if they do not fit: a partial view may not clear a block. Jev is
never asked about `kb_hazard`, a tool permission, or what an index shows.

`/healthz` reports `decisions` (`off`/`ready`/`unavailable`, plus `asking`
and `enforcing`), not folded into `ok`. The model is pinned to a version, not
`jev-latest`, because the thresholds are numbers about one model. The shapes
were taken from TypeSafe's OpenAPI document and then checked against the
service: `tests/test_live_decide.py` (needs `--live` and a key) passes, and
the amendment in ADR 0022 records the first measured answers and latencies.
That proves the wire format and that a passage inside a question is read; it
fits no threshold, so `img-u33` (issue #90) still gates enforcing anything. `conftest.py`
blanks the key for every fast-tier
test and for the container stack in both tiers, for the reason it blanks
Voyage's. See `docs/decisions/0022`, including what each purpose sends.

**Signals are captured, not acted on.** `app/signals.py` observes every turn:
which skills it read, whether it errored, exhausted `max_turns`, or was denied
a tool. A Revert click is the valuable one — an explicit, human-labelled "that
was wrong" bound to an exact turn — and files a bead quoting the prompt, the
skills involved, and the diff that was rolled back.

Nothing consumes these yet, on purpose. Bead `kb-3sv` gates that decision on
looking at real signals first, and blocks every Stage 3 bead. `GET /api/signals`
reports per-skill outcome rates so the gate can be answered with data.

Two rules the code depends on: signal beads are `deferred` so evidence never
reaches the ready list, and *every* turn is recorded, not just failing ones —
`kb-curator` loads on every turn, so without the denominator it appears in
every revert by construction. See the amendment in `docs/decisions/0006`.

**A Flag is a revert with nothing to roll back, and unlike a revert it
reflects.** The commonest wrong turn writes no file - a wrong answer, a link
that opens nothing - so Revert had nothing to undo and no signal was filed at
all: a turn that completes is `ok` however wrong it was. `POST
/api/turns/{id}/flag` (`signals.on_flag`) files a deferred `flagged` bead
quoting the prompt, the reply and the person's note, marks the outcome
`flagged` (never over a `reverted`, the stronger label, via `Turn.human_label`),
and starts a reflection through `agent.reflect_on_flag`. The note is handed to
that reflection *directly* (`evolve.reflection_prompt`'s `trigger_detail`,
appended rather than `.format()`ted since it quotes a person and a reply), so
it is the first thing reflection reads rather than one bead among two dozen,
and nobody has to repeat it in the thread.

`reflect_on_flag` differs from the signal path twice, both found in review.
It skips the Jev gate: `signals.describe` reads the commonest flagged turn as
a clean `ok`, and a cheap model guessing from that must not overrule a person
saying "that was wrong". And it **waits** for a busy instance rather than skipping, since a flag
usually arrives while someone's turn, or the flagged turn's own reflection,
still holds it - and a skip would lose the note from the prompt. It used to
poll and could give up. Now it is folded into the one pending reflection
(`agent.defer_reflection`, a JSON file on the volume), which survives a restart
and starts once nothing is queued.

**Reflection yields to people.** A message sent while a reflection runs is
queued and pauses the reflection (`agent.preempt_reflection`). The reflection
re-checks each skill file it touched against its own savepoint, using the
write guard's bound and not a content hash, since the store re-serialises
markdown. If every file is intact, its edits are kept and logged to
the skill log as paused, and it later resumes its own session. If any file
is torn, it is rolled back and restarts from scratch. A signal reflection that
finds a message queued is deferred the same way. A pause records
`signals.OUTCOME_PREEMPTED`, which files no bead, since a bead would start
another reflection. Stop refuses a reflection, because the task it holds is
only there so a message can pause it. See the amendments to
`docs/decisions/0008` and `0017`.

**Flag and Revert work on turns from before a restart.** The `Registry` is a
dict in this process, so every deploy emptied it while the conversation -
buttons and all - replayed from Postgres, and both buttons answered 404.
`main._load_turn` now rebuilds a finished conversation turn from
`conversation_turns`, its events, `turn_outcomes` and `turn_skill_uses`
(`store.conversation_turn_facts`, one query) and never puts it back in the
registry. The reply a flag quotes is read from Postgres too, never the
in-memory tail, which holds nothing of an old turn after a restart and drops
the start of one after 5,000 events. Reflection and `/mcp` turns have no
durable record and still 404 once gone.

That made Revert's reach explicit, because the registry had been its only
bound. **Reverting a turn undoes every turn that started after it**, anyone's:
a savepoint is the whole workspace at that moment and the undo is
`git reset --hard`. So `kb.savepoints_after` lists the savepoints after the
turn's own in HEAD's history, and the first call answers 409 with `later` -
who, when, where and what for a conversation turn, the kind for anything
else - and changes nothing. The revert happens only when `confirm` names
exactly that list, so a turn that started between the question and the click
is asked about rather than swept in. A revert is also refused while another
turn runs, and for a savepoint an earlier revert already rolled back past.
The reset is preceded by `git add -A`
(`kb.undo_to_savepoint`): `reset --hard` leaves a file git was never told
about, so reverting the newest turn used to keep every page it had created
(the last amendments in `docs/decisions/0003`; `kb.diff_since_savepoint`
stages first too, or the record of a revert left out the pages it deleted).
And it **holds the instance** for its whole length, taking a turn through
`Registry.begin` like everything else: a check before the reset was not
enough, since the reset is the slow part, and a turn admitted during it would
savepoint a half-reset tree. While it holds, a message gets the usual 409, a
flag's waiting reflection keeps waiting, and a deploy waits.

**A savepoint that fails is said, and Revert names what no savepoint
does.** Failing open is still the rule - the turn answers - but a crash once
left HEAD's commit object zero bytes and every savepoint failed for four
months with nothing on screen. Now a conversation turn appends
`savepoint_failed` (a plain-words reason, never git output) and the chat
draws it under the turn; `/healthz` reports `savepoints`
(`ok`/`failing`/`broken`/`unknown`, not in `ok`); startup runs `git cat-file
-e HEAD^{commit}` (`kb.check_savepoint_head`) because `rev-parse` alone
passed on the broken repository; and a failed `git add` fails the savepoint
rather than committing an index that is not the workspace. Revert's `later`
also lists every conversation turn since the target with no savepoint, and
any reflection or `/mcp` savepoint this process saw fail, marked
`no_savepoint` and named `turn-<id>`/`reflect-<id>` so `confirm` must name
them; `unlisted` says what cannot be named. See the amendment in
`docs/decisions/0003`.

**What happens after `turn_done` is told to the conversation.** Signals are
recorded, and reflection starts, after the turn has already streamed `done` -
so until this nothing on screen said a bead was filed or a reflection ran.
`agent.announce` appends `signal`, `flag` and `reflection`
(`started`/`skipped`/`done`/`failed`) events to the durable log and flushes,
the same move auto-titling makes; the client draws them as a muted status
line under the turn, found by `data-turn-id` rather than through `turnUI`,
since they can arrive long after another turn has started. A reflection's
`done` event carries `agent.reflection_trace` - its tool calls with
success/failure and what it said, capped at `TRACE_MAX_CHARS` and saying so
when cut - because the reflection turn's own events live in a private buffer
the registry evicts, and this copy is the one a later visit replays.

The reflection knows its conversation as `Turn.origin`, **never as
`conversation_id`**: that field would make `post_message` treat the
reflection as the conversation's running turn and inject the next message
someone sends into it. `origin` is set only for a reflection a conversation
turn's signal started; manual and `/mcp` reflections announce nothing. The
"started" announcement waits until after `Registry.begin` and `spawn`, for the
no-await-before-begin reason in `reflect_on`.

**A turn that read no skill is its own bucket, and it used to be invisible.**
Attribution counts a skill only when the turn actually *read* it — the SDK
`Skill` tool, or a `Read` of a `SKILL.md` — never when one was merely offered
in the system prompt. That is deliberate and is what makes the per-skill rates
mean anything, but it leaves a hole: a turn that read nothing joins no row in
`skill_signal_summary`, so a failure mode that only ever happens with no skill
loaded reads as "no evidence about any skill" rather than as what it is. Such a
bead now carries the `no-skill-context` label (`signals.NO_SKILL_LABEL`,
applied in `_file_signal` for every signal type), `store.no_skill_totals()`
buckets those turns by outcome, and both `GET /api/signals` and the reflection
prompt's own evidence block name the count.

This is not bookkeeping. A reflection turn read two dozen signal beads, found a
recurring pattern (shelling out with `cat`/`cp` instead of `Write` for KB
files), correctly observed that no skill was loaded on any occurrence, and
concluded from that that nothing could be done — dismissing as "base-model
behaviour" a gap that actually belongs in `AGENT_GUIDE.md` or in the universal
system prompt. "No skill change is warranted" and "no skill *can* be at fault,
because none was loaded" are different findings wearing the same sentence, and
only the second one points anywhere.

The ledger write and the bead filing are separate `try` blocks, and the order
matters: losing the denominator is survivable, losing the evidence that a turn
went wrong is not. They shared one block once, with the ledger first, so a
session store that lost its boot race silently filed no signals at all. The
store now retries at startup and `/healthz` reports `transcripts` as `ready`,
`unconfigured` or `unavailable` — deliberately not folded into `ok`, since a
turn that cannot reach its ledger should still answer the user, but never again
invisible. `_wait_for_health` in the test suite gates on it.

**The agent rewrites its own skills without asking, and the bound is that
each change is shown and undone alone.** A reflection turn may change ONE
knowledge-base skill: rewrite its description and its instructions, add
markdown files in its `references/`, create it if it does not exist, or retire
it. `app/evolve.py` enforces that as a `PreToolUse` hook over the whole
proposed file (`check_edit`), never by instruction. **Only a reflection a
conversation started gets that remit** (`evolve.wide_remit`, set from
`_origins(turn)` in `run_reflection`): `/mcp` `reflect`, `POST /api/reflect`
and a signal from an `/mcp` turn have nowhere to show a card, so they keep
the old narrow bound, and the real `Turn` defaults to narrow. One skill per
reflection is carried across a pause in the pending record, because the
resumed half is a new `Turn` - and lifted when a new trigger is folded in
beside it, since a flag about another skill would otherwise reach a prompt
that could only file a bead. Out of reach, as before:
image skills, `AGENT_GUIDE.md`, wiki pages, `Edit` itself,
and capability - a skill is prose and cannot add a tool.

The remit used to be a description rewrite and an append under `## Learned`,
nothing else, because the only undo was Revert on the reflection turn and a
savepoint is the whole workspace. Smallness stood in for a narrower undo.
Now `evolve.finalise_changes` saves a record per skill
(`$WORK_DIR/.skill-changes/`): each file as it was before the first write, and
a hash of the file **as it reads back**, never of the text sent - the store
re-serialises markdown, so a record keyed on the sent text would call every
undo a conflict. The reflection's conversation gets a `skill_change` card
(`buildSkillChangeCard` in `static/app.js`), and
`POST /api/skills/changes/{id}/undo` restores those files only if each still
holds what the change left - newest first, or a 409. An undo files the same
`REJECTED self-edit` bead a Revert does. It runs outside the turn system and
takes no savepoint, for the reason a hand edit does not (ADR 0026) - and with
the same cost: reverting a turn that started before the undo brings the
change back, so `revert-preview` returns `skill_undos`
(`evolve.undone_since`) and the Revert button names them.

What the wide bound (`evolvable_skill_edit`) still refuses is whatever would
make a skill unreachable or unevolvable: frontmatter other than `name` and
`description`, a `name` that is not its directory, an empty or over-long
description, a body over 16k, a new skill named like an image skill (that copy
would shadow it), more than 40 skills. Two files keep the old narrow bound:
every `LEARNED.md` overlay, and the `reflect` skill's own `SKILL.md` - the
procedure for changing skills is the one skill a reflection does not rewrite.

Widening it lost a check the narrow bound gave for free. A write cut off
halfway used to fail "the text above `## Learned` is byte-identical"; now a
truncated skill is still a valid skill. So the guard keeps the last text it
approved (`Turn.skill_proposed`) and `evolve.landed_whole` compares bodies,
ignoring the store's reformatting. And a reflection that times out or raises
after a write no longer leaves it unrecorded (`agent._salvage_reflection_edits`):
intact edits get their record and card, torn ones are put back, and a
half-written *new* skill is removed - `git reset --hard` to the savepoint
would not do that, since a file created after a savepoint is untracked.

**Reflection also starts from a turn that went well.** A signal is a failure,
so a turn that worked out a good procedure taught the skills nothing.
`agent.review_turn` runs after a chat turn that filed no signal;
`signals.worth_reviewing` passes the few worth it without asking a model (8+
tool calls, a failed tool call recovered from, a message added partway), and
never a plan-mode turn, which reads at length and has shown nothing to work.
The turn that carries an approved plan out is offered, and its digest is given
the plan (`agent._decided_plans`), since the approval itself is one line. A
review is a reflection with `Turn.review` set: its own prompt
(`evolve.REVIEW_PROMPT`, whose expected answer is "nothing worth keeping"),
its own `review` kind in the cost ledger, and no Jev gate. It is a whole agent
turn nobody asked for, so `REVIEW_MAX_PER_DAY` caps it, counted from
`turn_outcomes`; a ledger that cannot count means no review, and the test
stack sets it to 0. The digest it reads (`agent.turn_digest`) is the least
trusted text a reflection is handed - a turn that read an email quotes it -
so `evolve.review_detail` fences it and defangs its closing marker. That is
hygiene; what bounds an injection is the remit and the Undo.

**Retiring is the one change with a floor in code.** A reflection writes
`retired: <why>` as a skill's whole `SKILL.md`; the guard *denies* that write
with a message saying it was recorded, so the marker never lands, and the
files move to `memory/retired-skills/<name>/` when the reflection finishes.
Refused for a skill the image or the seeder ships, for one changed or read in
the last 30 days, and outright when the ledger cannot say. "Read" is by an
ordinary turn: `skill_signal_summary`'s `last_used` leaves out `reflection`
and `review` rows (that column only - the counts keep every kind, as
`turn_totals` does), since one of those opening a `SKILL.md` to judge it made
an unread skill "used today" and renewed the 30 days on every look. The
evidence block
lists knowledge-base skills no recorded turn has read, which are otherwise
invisible there. `GET /api/skills` shows every skill's tier, usage and recent
changes.

Nothing here is evidence that reflection improves the skills; `kb-3sv`'s gate
is overridden a second time, and replay-testing a change before keeping it
(`kb-56n`) is still not built. See the "shown and undone alone" amendment
in `docs/decisions/0008`.

A skill shipped in the image is still unwritable, but its *lessons* are not: it
keeps an overlay at `memory/skills/<skill>/LEARNED.md`, seeded from
`bootstrap/` like any other file, which its body tells the agent to read. The
overlay carries no frontmatter and no description, so it is data rather than a
second skill competing for the router's attention. Reflection appends to it
under an append-only bound (`bounded_overlay_edit`); ordinary turns rewrite it freely, which is
what makes it prunable and is where human-stated curation preferences land
instead of `AGENT_GUIDE.md`. Because an image skill's body cannot absorb
anything, its `consolidate` bead asks for a prune plus a proposed repo change
for whatever has outgrown the overlay — the only route from a production lesson
into a shipped skill, and it runs through a human.

Reflection is an ordinary Turn, so it savepoints
and reverts like any other; a Revert also files a `REJECTED self-edit` bead,
without which the loop oscillates forever on the same evidence. Every accepted
change lands in the skill log, written by the application rather than
the agent, because the failure mode to design against is not a bad edit but an
unnoticed one.

**That log is a table read in a Skills view, and `memory/evolution.md` is
gone.** The page was inside every savepoint, so a Revert took lines out of
the record of the very things it undoes; it could not be sorted or acted on;
and it was the only long-lived history, since change records keep the newest
200. Now `evolve.log_changes`/`log_undo` insert into `public.skill_log` in
the KB database (created by `kb.ensure_ledger`, in `public` and granted to
nobody, for the task ledger's reasons), `GET /api/skills` returns the rows as
`log` (`?skill=` narrows them), and `static/skills.js` paints every skill,
its use and the history, to the rules `tasks.js` follows.

Four things to keep. `undoable` is the volume's fact, not the table's
(`evolve.annotate_log`): the record must still be in `.skill-changes/` and
not undone, and a record with no row - a log write that failed - is still
listed. A Revert marks rows rather than removing them
(`kb.mark_skill_log_rolled_back`, for the reverted savepoint and the
confirmed `later` list), and a marked row offers no Undo. The old page is
imported before it is deleted (`evolve.import_evolution_log`: `legacy` rows
and the `skill_log_imports` row in one transaction, then the unlink), at
startup and after every revert, because old savepoints hold the page, and a
file without the app's header is left alone. The import decides **per entry,
never per file**: a unique hash of each entry's text (`entry_sha`) is why a
restored copy adds nothing, and why a page an older image writes after a
rollback is not deleted unread. It also gives every change record still on
the volume the `change` (and `undo`) row it never had - those were logged to
the page, so the view would otherwise call each a failed log write and a
Revert could not mark it - and drops an old entry that only repeats such
rows. An entry naming exactly one skill is stored with it; for the rest,
`?skill=` returns `log_unattributed` and a skill's page says older entries
are in the full history rather than "has not changed". And a log that cannot be read
is `log: null` with `log_error`, never an empty list. A pause can land while
the log write waits on the database, and the pause handler logs again, so
the table has a unique index on `(change_id, kind)`; a timeout landing there
reaches `_salvage_reflection_edits`, which logs under the records already
saved instead of saving a second set. See the Skills-view amendment
in `docs/decisions/0008`.

**A skill is read and edited in the Skills view, and `skills/` and
`retired-skills/` are not in the file tree.** A skill's page shows its
instructions in full and lists its other files; a file opens in the same pane
at `/skills/<name>/<file>` with a way back. That is an exception to ADR
0018's "an index never drops an entry that exists" (the tree and the root's
index both omit the two folders, by `kbview.SKILLS_VIEW_DIRS`, at the root
only), and it stands on a condition a test holds: **every file under the two
folders that `kb.sql_list_files` returns is listed in the view** - on a
skill's page (`evolve.skill_files`, `files`) or under "Other files" on the
list (`evolve.loose_skill_files`, `loose_files`: `skills/GUIDE.md`, or a
directory with no `SKILL.md`) - **and every such path still opens there.**
Either list is null with `files_error` when the listing could not be read,
never empty.

The second half is client code, so it is one function: `skillsLocOf` in
`static/app.js` says where a path under either folder goes, and `openKbPath`,
`openKbFile` and `openKbDir` each ask it first. Do not add a fourth way to
open a wiki path without it: a chat link, an agent write followed into the
pane, a search hit, a `/kb/skills/...` deep link and both chat cards all rely
on it. `/api/kb/files` still returns every path as `files`, since links are
checked against that, plus `tree`, what the left pane draws (two lists now,
`wiki` and `outside`; see **The left pane is the wiki** below); the split is
on the server so pytest can hold what is left out to those two folders and
the agent guide.

The built-in `kb-curator` is two parts and its page says so: the image's
instructions, read-only, under a line saying they change only by a
repository change and a deploy, then the wiki's `LEARNED.md` in full with
Edit, labelled as the part that evolves (`evolve.mark_inline`). The image's
files come from `GET /api/skills/source`, the one route that reads the
image's disk for a client: the skill must match a directory the image holds
before any path is built, and the file is resolved, then checked for
containment, for being markdown and for size
(`evolve.read_image_skill_file`). Knowledge-base files use the wiki's own
routes, so hand edits are ADR 0026's unchanged - the view draws its own Edit
per file from the server's `editable` (never the image, never `VIEW.md`), the
app-bar Edit is hidden there, and the editor returns to the skill or file it
came from. Markdown reaches `skills.js` only through
`h.renderMarkdown`, app.js's sanitising renderer; a built-in file's relative
link is followed only to another listed file of the same skill. See the
amendments in `docs/decisions/0018`, `0008` and `0026`.

It fires on a Stage-2 signal or a turn worth reviewing, and can be triggered directly with
`POST /api/reflect`. The manual path is not a convenience: bead `kb-3sv` gated
Stage 3 on real signal data, the ledger held 6 turns and 0 reverts, and the
user chose to proceed anyway — so a signal-only trigger would have shipped
unexercised self-modification. See `docs/decisions/0008`, which records the
override honestly.

**A finding reflection cannot act on is filed by the code, not by the model.**
The remit's denial text always said "file a bead describing it instead", and
nothing checked that one ever was — the same shape as every other rule in ADR
0007 that a prompt stated and a turn then ignored, except this failure is
silent rather than destructive. Two things close it, because "the write was
refused" and "reflection never even tried" are different shapes:

- `evolve.write_guard_for` files a **`guide-gap`** bead itself when a
  reflection turn aims a `Write` outside the skill tree entirely
  (`AGENT_GUIDE.md`, a wiki page), carrying the content it
  was about to write — the proposal is the valuable part, since it is the exact
  wording a human would apply. It dedupes by title and escalates priority on
  repeat, exactly like `request_consolidation`; one recurring gap is one job
  that got more urgent, not five jobs. An *image skill's* `SKILL.md` is
  deliberately excluded: that refusal names the overlay, and the overlay is
  inside the remit, so filing there would be noise about a case with a correct
  local answer.
- `guards.reflection_stop_guard` covers the case actually observed, where
  reflection reasoned "no skill fix" and stopped without ever attempting a
  write. It arms **only** when `signals.no_skill_failures()` is non-zero,
  counted before the turn starts from the same ledger the prompt is built from
  so the guard and the evidence can never disagree, and it blocks at most once
  — "this is nobody's guidance to fix" stays a legitimate ending, it just has
  to be said rather than arrived at silently. This is a deliberate, narrow
  exception to `_reflection_options` otherwise installing no `Stop` hook.

`guide-gap` is a *reporting* escalation and not a new write capability:
reflection still cannot touch `AGENT_GUIDE.md` or `agent.py`. What it can now
do is say, durably, that the fix belongs there.

**Memory is a section of `AGENT_GUIDE.md`, not a file of its own.** Facts that
should affect every turn go under `## Notes` there; a preference tied to one
activity goes in its skill or folder guide, and a fact about a person on their
wiki page. The wiki's `CLAUDE.md` is gone. The rule is in the system prompt as
well as in `kb-curator`, because a turn may never open that skill.
`agent.retire_memory_file` moves an existing file's notes into the guide at
startup, and before each conversation turn since a revert can bring the file
back, and deletes it only after reading them back. See the amendment in
`docs/decisions/0004`.

**Proposed, not built: the Fair Play deck as the wiki's spine.** ADR 0011
argues that a Fair Play card is a capability contract, because the system's own
Conception / Planning / Execution split is already an agent-capability split —
Planning is beads and works, Execution has skills but no integrations, and
Conception had nothing at all until schedules (ADR 0030). Cards
would carry YAML frontmatter (a documented exception to the wiki's prose
convention, because code reads them across 105 files), skills would be earned
rather than generated one-per-card, and the deck reaches every turn through one
line in `memory/skills/kb-curator/LEARNED.md` rather than a new skill.

ADR 0012 is its blocker, and it is a live defect rather than a design
preference. `bd` discovers its graph by walking up from cwd, so each user's
scratch holds a private ledger, while `kb.export_backlog` writes the *shared*
`memory/backlog.md` from whichever user just took a turn. A second login makes
the two overwrite each other — the exact failure ADR 0009 documented for two
machines, arriving through a different door. The fix is to initialise one graph
at `$WORK_DIR`, on the discovery path of every user, which makes this deployment
explicitly one household rather than many tenants.

Neither is implemented. Both are `**Status:** proposed`.

**A second household is a second deployment, and the pipeline now knows
there can be several.** ADR 0023 answers "could someone else have their own
wiki" with a whole second copy of this deployment - Fly app, volume, both
databases, secrets, Access application - rather than a tenant inside the
process. The tenant key is the hostname and that deployment's own
`ALLOWED_EMAILS`, not a login email, because the unit here is the household.
The reason is isolation: in one process two wikis are two directories in one
filesystem namespace, kept apart only by permissions and hooks.

Its two prerequisites have landed (the amendment in ADR 0023), and no second
household exists yet. `households.json` is the registry, one entry per
deployment with its app, URL, host and bead prefix, and it lives in the
operator's private repository, not here (below).
`scripts/deploy_plan.py` diffs each
household against the commit *that household's app* reports running; `fly deploy`
is a matrix over the households it selects. `BEADS_PREFIX` (default `kb`) is
validated by `config.validate()` against the same rule the registry uses,
passed by the deploy with `--env` and reported by `/healthz`. It decides
only a household's *first* ledger: after that the volume decides, since a
prefix is fixed at creation. Startup reads every ledger's prefix, a new
ledger takes the volume's, and the deploy fails if `/healthz`'s
`ledger_prefixes` disagree with the registry - so a registry edit, or a hand
`fly deploy` that drops the flag and falls back to `kb`, cannot start new
users on a second prefix. The order is the owner's: several households on Fly first, then
any one of them able to graduate to a home host. That is why each registry
entry names its own `host` rather than one `deploy/target` for the repository,
as the unmerged Pi branch has it.

The registry is public, because this repository is, and so are the logs that
deploy each household. That is accepted while the only household is the
owner's. A second amendment in ADR 0023 rejects hiding it in a secret here
(GitHub withholds secret-derived job outputs, which is what the matrix is
built from). The fix it records for when another household joins is a
private deployment repository that holds the registry, the deploy workflow and
the tokens, and checks this one out. It also records two things no
arrangement changes: every household runs what main holds, and the operator
can reach every household's data until that household hosts itself.

**That private repository holds config and secrets, and nothing that does
work.** The third amendment in ADR 0023 turned the split round so that
another person can run their own households on their own domain from a copy
of `deploy/operator-template/`: `operator.json` (their accounts, their
domain, and which commit or branch of which app repository they run),
`households.json`, and two thin workflows that check this repository out at
that ref and run its scripts. A fix to a deploy step reaches every operator
following the ref. One private repository per operator, never shared: its
secrets can deploy every household in it.

Three things the move forced, each of which the old arrangement got for free.
**The app says which commit it runs**: the deploy passes `--env APP_COMMIT`,
`/healthz` reports `commit`, and that is the planner's base, because a
deployment recorded by a private repository carries that repository's commit
and not the app's. An app that does not answer is deployed when a person or a
poke asked and never by the hourly timer, or a dead app would be redeployed
every hour. **A deploy token is a repository secret named for its household**
(`FLY_API_TOKEN_<NAME>`, `deploy_plan.secret_suffix`), since GitHub Free has
no environments in a private repository. **CI's verdict is read, not waited
on**: with no `needs:` edge the planner asks for the commit's check runs by
name (`REQUIRED_CHECKS`, held to `ci.yml`'s job names by a test) and deploys
nothing it cannot confirm passed. A commit can carry a job more than once (a
pull request's head has two check suites, and a branch pushed while it points
at main's head adds its run to main's commit), so a name passes when a run of
it succeeded and none failed or is still going. A cancelled or skipped run is
left out of that: CI cancels a branch's run when the branch is pushed again,
and counted, it vetoed main's own green run on three of main's last forty
commits.

`deploy/bin/deploy_household.sh` is the idle wait, the secret staging,
`flyctl deploy` and the `/healthz` check, moved out of `ci.yml` so every
operator runs the same steps; this repository's own deploy job calls it too.
It also fails unless the app comes back reporting the commit it was sent.
From an operator's repository it is told which commit of *that* repository
the run was planned from (`CONFIG_REPO`, `CONFIG_REF`, `CONFIG_SHA`) and
deploys nothing once that branch has moved: a pinned app commit cannot move,
but the pin is a line in `operator.json`, and a re-run of an old run still
carries the old one.
`deploy/` is not image-relevant, so editing it restarts nobody.

Terraform makes a household except on Fly, which has had no provider since
2024: `deploy/terraform/modules/household` creates the Neon project and both
databases, the DNS record, the Access application and policies, and runs
`deploy/bin/fly_household.sh`, which only ever adds what is missing. Keep
four things. No database password is in the state: connection strings come
from ephemeral resources and reach Fly on stdin. The mount role is made **by
SQL** (`deploy/bin/mount_role.sh`), because a role made through Neon's API
joins `neon_superuser`; the script refuses a role that is a member of
anything and never changes the password of a role the app already holds a
connection string for, since a staged secret does not reach a running app
until its next deploy. It asks Fly which case it is in, because the password
is made fresh each run and kept nowhere: a role the app holds nothing for is
one an earlier run failed to hand over, and that one gets a new password.
Every listing either script reads from Fly or GitHub is read whole before it
is searched, and the search's answer is read into a variable before it is
tested: inside an `if`, a listing that failed, a `jq` that is missing or
output that is not the list expected all read as "not there", and what
follows is a second volume, a second token or a changed password. Nothing is
destroyed by an apply (`prevent_destroy` on the project and the Access
application), so removing a registry entry fails the plan. Taking one down
is `deploy/bin/remove_household.sh`, run by the template's `remove
household` workflow and by hand only: it refuses a household or a Fly app
the registry still lists, deletes nothing without the words `remove <name>`,
and finds each thing by the name the module gave it, so it does not need
the Terraform state. A listing that fails or comes back in another shape is
a failure, never "already gone", and the state is left alone unless
everything else went. A household's deploy
token is not one Fly issued: Fly refuses an organization token that request
(measured on the first real apply), so the script narrows the organization
token itself to the one app, the builder and reads
(`flyctl tokens attenuate`, no request to Fly), and never without that
app's own numeric id, which comes from Fly's Machines API because
`flyctl apps list --json` always prints it as 0 (measured). That copy is
revoked with the organization token. Terraform hides a provisioner's output when it was
handed an ephemeral value, so both provisioning scripts also write each
outcome line to the run's summary (`say`), never a secret.
Fly accepts it for a deploy: the throwaway household's first pipeline
deploy after its apply ran on one (measured). And a provisioned
household's Fly region travels to the deploy (`deploy_plan.region_of`,
`--primary-region`): a first deploy creates the machine, and in `fly.toml`'s
region it would find no volume and make a second one away from its database.

Four settings on an Access application are left as the dashboard has
them (`ignore_changes`): Managed OAuth, the identity providers allowed,
auto-redirect and the cookie setting, plus `connection_rules` on a policy.
Terraform reads a setting the configuration leaves out as one to clear, and
the first plan against a household made by hand would have switched Managed
OAuth off. Only those: any other setting changed in the dashboard is still
cleared by the next apply. A service token cannot be protected the same
way. The provider defaults `client_secret_version` to 1, so an imported
token's first plan sets it, and a secret is replaced when that number goes
up: read the token's version before applying an import.

The registry check refuses an unknown key inside `infra`
(`deploy_plan.INFRA_KEYS`, held to the module's `variables.tf` by a test),
because Terraform does not: converting to the module's object type drops a
key the type does not name, so `region` for `fly_region` made the household
in the default region without a word.

**Tables and public sites are provisioned the same way, and one step is
left to a person.** `infra.tables` runs `deploy/bin/table_roles.sh`, which
makes `household_agent`, `household_site` and `site_public` by SQL, runs the
two grants files, and stages `KB_TABLES_DATABASE_URL` on the household's app
and `SITE_DATABASE_<HANDLE>` on the public app. The module refuses `tables`
without `mount_role`. A `public_site` object in `operator.json` makes the
public app through `deploy/terraform/modules/public_site`: no Access
application, no volume (`VOLUME_GB=0`), and a `SESSION_SECRET` staged only
when the app holds none (`APP_SECRETS_ONCE`), since a new one signs every
visitor out. What a person still does is make the Google sign-in client,
which Google has no API for, and set its id and secret on Fly.

Four things to keep there. The role scripts share `deploy/bin/roles_lib.sh`,
and its rule is per secret: a role whose connection string an app already
holds keeps its password, and both apps' secrets are listed before any role
is made. **A connection string a Python app opens leaves `channel_binding`
out** (`stage_role_url ... asyncpg`): asyncpg sends a parameter it does not
know to the server as a setting and the connection is refused, measured.
The mount's string is passed whole, since TigerFS opens it. The root module
works out each household's sign-in origin itself for `PREVIEW_ANCESTORS`
rather than reading the household module's output, because that module
reads the public site's: the other way is a cycle. And `public-site` is the
name the app is deployed by and its token stored under, so the registry
check refuses a household that name when there is such an app, and two
households the same handle (`check_handles`, `load_site`; `SITE_KEYS` is
held to the module's `variables.tf` by a test, as `INFRA_KEYS` is). An
operator's workflows only plan the public app once they pass
`--operator operator.json`, so an existing copy of the template is
unaffected until it is copied again. None of this has run against Fly, Neon,
Cloudflare or Google, and removing a household does not yet take its
credential off the public app (#129). See the last amendments in
`docs/decisions/0032` and `0023`.

**One address can send each person to their household, and it serves
none of them.** An `entry` object in `operator.json` makes `app.<zone>` (or
`entry.hostname`) the address everyone is given:
`deploy/terraform/modules/entry` puts a Cloudflare Worker there behind its
own Access application. A member of one household is redirected to its
address with the path and query they asked for; a member of several gets a
page naming theirs and nobody else's; anyone else gets one sentence. It is
an entry point, not a tenant layer: the hostname is still the tenant key,
nothing is forwarded, and `/mcp` there is a 404 because a connector belongs
to one household's Access application. No Fly app, no script, no deploy.

Five things to keep. **The Worker checks the Access token itself**
(signature against the team's keys, issuer, its own application's audience,
expiry, and that there is an email, which a service token lacks), so a
request that reached it any other way is a stranger. **The host of a
redirect comes from the table, never the request**, and the result is
checked to be on it; that is why any path may be kept. **Members' addresses
are a `secret_text` binding**, never the Worker's source, which is public;
Cloudflare and the Terraform state already held them, and the Worker logs
nothing. The table must fit one secret, and the module refuses one over
5 KB at plan time. **The policy and the table are worked out from the same
registry values**, and only households with `infra` are in either. And
**`/sw.js` is answered in place**, with a service worker that removes
itself, because a household that used to live at the address left one in
its members' browsers. That one does not stop the redirect, but a browser
will not follow a redirect to replace it, so nothing else would remove it.

`worker.mjs` is one file with no dependencies, so it is uploaded as it is;
`worker.test.mjs` runs it under Node and `tests/entry.tftest.hcl` checks
what the module computes against a stand-in provider, both in `deploy
checks`. `deploy_plan.py --check --operator` holds `entry`'s keys to the
module (`ENTRY_KEYS`) and refuses an entry address that is a household's
own, and a household named `entry` beside one, since both would be
"memory-agent entry" at Cloudflare and a household is taken down by name. It has run
against Cloudflare once, for one operator with one household: the apply
made all five resources with `Workers Scripts: Edit` added to the token,
and the operator reported landing on the household with no second sign-in,
and a `/1on1` link keeping its path. The chooser, the refusal and the
retiring service worker have only been seen in tests, and whether the secret binding shows a
change on a later plan is not known. See the two entry-address amendments
in `docs/decisions/0023`.

A bead prefix must also not be one `docs/shipped-beads.jsonl` names, unless
the registry claims it (`manifest_prefixes`, `--own-prefix`): the manifest
closes ids in every deployment running the image, so another operator's
household named `kb` would have its tasks closed by this repository's
shipped work.

Done: the owner's private repository ran by hand against production and
answered "already deployed", and this repository's deploy jobs, its
`deploy/households.json` and `tick.yml` are gone (the fourth amendment in
ADR 0023). The module has been proven on a throwaway
household: Terraform and the scripts made it, the pipeline deployed it on a
deploy token narrowed from the organization's, sign-in worked, and its
operator reported it mounted on the restricted role (not read here). The existing household
has since been imported (the last amendment in ADR 0023): its first plan
would have switched Managed OAuth off, which is where the `ignore_changes`
above and `infra.neon_database`, `neon_role`, `sessions_database` and
`neon_pooled` come from. An import's first apply stages the app's settings
again, so compare `fly secrets list` digests with the deployed ones before
the deploy. The one that differed was the database URL, and only by the
order of its two parameters: Neon's API gives `channel_binding` first and
its console `sslmode` first (measured). The module now stages the console's
order (`local.app_uris`), so that a URL copied from the console and the one
an apply stages are the same secret. Not yet seen on an apply: keep
comparing digests until one has shown it. The throwaway
household was then taken down by `remove_household.sh`: a listing run, then
the real one, which deleted the Fly app, the Neon project, the Access
application and policy, the DNS record and the token secret (as the run
reported; not read here). Not exercised: Managed OAuth, the script's own
`terraform state rm` and its service-token step (that household had been
taken out of the state by hand and had no token), and the `household` input
run by hand.

**The work ledger is a table** (ADR 0024, accepted); see **Task state lives
in a table** above. The KB database rather than the session one, because the
session store is optional and signal evidence must not depend on it. What
remains: `bd` leaves the image in the release after the import has run, and
the old volume ledgers are deleted by hand after that.

**The mount is the whole database, and only `memory/` is the wiki.** TigerFS
shows every table its role can see as a directory at the mount root, each row
a directory of column files, and plain file writes update, insert and delete
rows - and drop the table, through `<table>/.delete/sql` then `.commit`. A
second schema does not hide a table; a mount role without rights on it does.
`add_dirs` is the whole mount under `acceptEdits` and savepoints cover only
`memory/`, so `kb_chunks` was reachable by `Write`. Measured on TigerFS 0.7.0,
which is what production runs, against a local Postgres 16; never through a
real agent turn. See the two amendments in `docs/decisions/0024`.

Three things stand in front of it. TigerFS is **pinned** in the Dockerfile,
because what the mount exposes is that binary's behaviour. `guards.
workspace_guard_for` refuses a file-editing tool aimed inside the mount but
outside `memory/`, or at `memory/.delete/`, which drops the wiki's own table the
same way - a lexical path check that fails open, so a stopgap. Until the role
below is live, a write through any spelling it misses still reaches the
database as the owner. And
`KB_MOUNT_DATABASE_URL` lets `entrypoint.sh` mount as a different database
role from the app's pool, which is the actual fix. `scripts/kb-mount-role.sql`
is the five grants that role needs, and `tests/test_mount_role.py` runs that
file in the container tier: mounted a second time as the role, the wiki reads,
writes, renames and deletes, the root shows only `memory`, and DROP and
workspace creation are refused by the database. One grant names
`public.memory`, because a workspace is a `tigerfs` table presented through a
view in `public` - "rights on the `tigerfs` schema only" does not mount a
wiki. Production mounts with such a role (`KB_MOUNT_DATABASE_URL` is set
there, and the role is a member of nothing, on its operator's report);
`mount_exposes` there has not been read from this repository.
`/healthz` reports `mount_exposes` - the names beside `memory/` at the mount
root - so `[]` is how you know it worked.

**The agent runs on a timer, and the clock is outside the app.** A schedule is
a stored request a person approved; a run is an ordinary conversation turn
nobody typed (`app/schedule.py`). The deploy workflow in the operator's
private repository runs `scripts/tick.sh` every hour, which requests
`/healthz`, which wakes the suspended machine, and keeps
requesting it while `busy` is true - the host counts proxy requests, so that
polling is what stops an unattended run being frozen halfway. `busy` therefore
includes a due schedule (`schedule.due_now`, cached, never a query).

What to keep. **The database is the queue**: a due row stays due until
`main._dispatch_outbox` finds the instance free and nobody waiting, and
`_start_scheduled` begins the turn *before* `kb.claim_schedule` spends the
occurrence. The next time is computed from now, so a missed week is one late
run. **`add`, `update` and `remove` must never be allowlisted**: leaving them
out is what puts the permission card in front of them, and is the whole
approval. `schedule.gate_for` refuses first what could only fail, and
everything on a turn with nobody present, so a run cannot schedule anything;
the tool refuses again behind it, since hooks fail open. A run has
`interactive=False`, no `resume`, `Turn.kind` `scheduled`, is never offered for
review, and is never joined by a message (`Pending.joins`). Its stored prompt
is left out of chat search, being the same text every time.

`NOTHING TO REPORT` with no page changed leaves the chat unmarked; anything
else sets `conversations.news_at`, which each device compares with what it last
opened. "Changed" is read from the store's copy of the turn, since the in-memory
tail drops a long run's early write, and counts `kb_removed`. A failure always
marks it and the third in a row pauses the schedule. A skill change a run's
reflection made marks it too (`schedule.mark_skill_change`), because the wide
remit rests on someone being shown it. A run lifts its chat in the list, so
`list_conversations` returns `unattended` (from `conversation_turns.kind`) and
the page lands in the newest chat without it. A start that fails keeps `busy`
true for `HOLD_MISSES` tries a minute apart, or the retry would run with nothing
holding the machine. A
run left `started` is one a restart cut off: it is made due once more, which is
why `schedule.finish` does nothing once `schedule.stop()` has been called - the
cancel a shutdown sends looks like someone pressing Stop. Times are "around",
never exact, and GitHub drops most ticks: at 15 minutes it ran one of about
forty in its first eleven hours. It also turns the timer off after 60 days
without a commit. No model has called any of it. See
`docs/decisions/0030`.

**A permission card shows the whole call.** `describe_tool_input` is one
argument clipped to 200 characters, which is right for a tool line and was
all a person saw when approving - for an email draft, the start of the body
and neither recipient nor subject. The `permission` event now also carries
`arguments` (`interact.describe_tool_arguments`): every argument, each up to
`MAX_ARGUMENT_CHARS`, with `omitted` counting any cut so a truncation is
never silent. The card draws them with `textContent`. Not yet looked at in a
browser.

**A household table is a real Postgres table, and the agent's SQL runs as a
role that can reach nothing else.** Rows, not prose - presents, days without
childcare, what was lent to whom - live in schema `household`, and
`mcp__tables__run` creates and restructures them with SQL the agent writes
(add the new column, `UPDATE` it from the old, drop the old, in one
transaction). Three things make that tolerable, and the first is the only
control. The SQL runs over a second pool (`app/tablestore.py`) as
`household_agent`, which owns `household` and `household_undo` and has no
other grant (`scripts/household-roles.sql`); `tests/test_household_roles.py`
shows the wiki, the ledgers and `SET ROLE` refused by the database.
`app/tablesql.py` then keeps the schema to plain tables, before the
statement by its leading keyword and after it by reading the catalog, so a
serial column or a view cannot commit. Each statement is sent by
`tablestore._one`, over the extended protocol, **never `conn.execute`**:
that runs every command in its text, and a string continued across a
newline once hid a `COMMIT` from the splitter, ending the transaction
ahead of every check in it. That half is tidiness: it is what
makes a copy able to put everything back. And every change is undone alone.

Four rules to keep. **`KB_TABLES_DATABASE_URL` never falls back to
`KB_DATABASE_URL`**, and `tablestore.start` checks rather than trusts: a
connection that is a superuser, can read `public.table_changes` or the
wiki, or can create a schema is the owner's, and tables stay off (`/healthz` `tables.state` is `refused`).
**The owning role never reads or writes `household.*`** - everything there
was written by the agent, and that is the one way something in it could run
as the owner. So the change record is the other way round: `table_changes`
is in `public`, written by the owner's pool, where the role being recorded
cannot edit it. **Unset is off**: no tool, no server, no hook, no prompt
paragraph, and the Stop list keeps its two entries. **A reflection gets none
of it**, by `strict_mcp_config` and not by a refusal.

Undo is a copy, not a savepoint. Before each `run`, inside its transaction,
every table is copied into `household_undo` as `c<id>__<name>`, with the
links between tables and each identity column's next value kept in the
record; undo drops the schema's tables and rebuilds them from the copy.
Changes are undone newest first, and an undo and the change it undid cancel
out, so the one before can then be undone too (`tableview.history` and
`tablestore.undo` apply the same rule; the view only predicts it). A cell
edit, an added row and a deleted row are records of their own, undone by
value and refused if the row has moved. The newest 50 copies are kept. **A
Revert does not touch tables**: `revert-preview` returns `table_changes` and
the dialog names what it will leave standing (`null` when it cannot tell).

A person edits a table in the Tables view (`/tables`, `/tables/<name>`,
`/tables/<name>/<key>`; a "Tables" group in the left pane), outside the turn
system like a hand edit to a page. `PATCH /api/tables/{name}/rows/{id}`
carries the row's `xmin` as its version, so a row that moved is a 409, and
casts the typed text to the column's catalog type, so a bad value is the
database's own message. It needs a single-column primary key; without one
the table is read-only and says why. Numbers travel as text when a float
would change them (`12.50`). `app/tableview.py` sorts, searches with a
hidden count and sums in Python, to `taskview.py`'s rules, and
`static/tables.js` is pure like `tasks.js`: `textContent` only, and a cell
is a link only when its whole text is a known wiki path. A row's address is
followed in place from chat and from an article (`TABLE_LINK` in
`static/app.js`), and one whose row is gone says so.

**The checks are code** (`app/tablecheck.py`, eight codes, one test each),
because a skill here cannot ship a script and a rule in a prompt gets
skipped. They are reached three ways. `run` returns the wiki links its
change just broke with its result, and `tables.stop_guard_for` sends a turn
back once if it leaves them broken and files nothing (it looks again first,
so a turn that fixed its pages ends quietly). `mcp__tables__check` runs all
of them for the lint skill, the `kb-lint` subagent and `/mcp` `lint`, each
finding under a stable `[code] subject` title so a weekly pass does not file
it twice. And a table's page lists every check, "none" included. What a code
means is in the image at `skills/kb-curator/references/checks.md`, and a
test fails if a code is added without a section there.

What a row says is data: a query's result is quoted line by line under a
header saying so, and rows are never indexed by search or offered as related
pages. That is a prompt, not a guard. The `table_change` event carries which
tables and columns changed and how many rows, never the rows.

How to choose a table's columns is the seeded `tables` skill, not the
prompt: types, fixed lists as a `CHECK`, and the rule that a column naming a
person or a thing refers to a row of that thing's own table, whose `page`
column holds its wiki path. It exists because the first real table put two
names in one text cell. The view draws a link table as a table of its own,
so "several per row" is clumsy to edit until that is built.

Two things not done. On a mount that uses the owning role, a household
table is a writable directory on the mount (the amendments in ADR 0024), so
production's restricted mount role comes first. And no agent turn has called
a table tool.

**A public site's whole access to a table is SQL a person approved, and the
database is what holds it to that.** One rule first: only a person's click
changes what the public can see or do. A site is a design (one HTML
document) and a short list of named statements, saved together as a version
in `public.site_versions`, so publishing version *n* approves exactly both
(`app/sitestore.py`; `app/sitesql.py` is the pure half). A read is one
`SELECT`, joins included; a write is one `INSERT`, `UPDATE` or `DELETE` on
one table. Parameters are named (`:id`), and `sitesql.compile_statement`
turns each into a typed lookup in the statement's single JSON argument, so
no value a page sends is ever concatenated into SQL. `:visitor`,
`:visitor_name` and `:visitor_email` cannot be declared: the server fills
them from who signed in, over anything the page sent. A statement may call
only the functions in `sitesql._FUNCTIONS`: one that runs query text
(`query_to_xml`, `ts_stat`) reads tables the plan cannot show, and a list of
refused names kept missing one. The statement also holds no comment, no
backslash, no `$` and no `(x).name`, each a way a call was hidden from that
list. **The list is tidiness, not a control**: four reviews found four ways
round it.

**The database holds a running statement to the tables its plan named.**
`household_site` is granted no table by default. `tablestore._guard` grants
it each table together with four row-level policies (`site_read`,
`site_add`, `site_change`, `site_remove`), and each policy asks
`public.site_may(table, mode)`: was the statement running in this
transaction approved for this table? `statement_for` answers that by
writing the statement's saved `reads` and `writes` to `public.site_running`
under the connection's pid and transaction id, just before it hands the SQL
to `run`. So a statement that reaches another table, by a function that
runs query text or any other way, finds no rows in it (a read is empty, not
an error), changes none, and an insert is refused. Five things to keep:

- **The first statement of a transaction keeps the row.** `statement_for`
  answers `busy` if one is already there. The role a statement runs as can
  call `statement_for` itself, and would otherwise swap its tables for
  another published statement's.
- **The guard is put back inside every change and every undo**
  (`_run`, `_undo_run`), and at startup (`guard_all`), because a policy
  names its table and an undo drops and rebuilds every table. A table
  already as it should be is not touched, so a change locks only its own.
- **A table with no policies has no grant.** With no `site_may` to ask
  (sites never set up), the role is given no table at all.
- **A table a statement writes it may also read**, since a write has a
  `WHERE` and a `RETURNING`.
- `site_may` is in `public`, not `site_api`: the tables' owner writes the
  policies and has no right to look inside `site_api`. The policies are
  left out of the "a change left a row-level policy" count by name, and
  any other policy is dropped when the guard is put back.

What this does not hold: what a statement may do that is not a table
(a temporary table, a large object, any function PUBLIC may execute). The
function list is still what keeps those out, and it is still not a control.
Nor a link between tables: a foreign key's own action runs as the table's
owner, past the policies, so a delete approved for one table still cascades
into a table that refers to it `ON DELETE CASCADE`, and an insert learns
whether the key it names exists. That is the schema doing what it says.

The list the policies hold a statement to is only as good as the plan it
came from, so **the dry run's argument is a subquery, never a constant**
(`sitesql.CHECK_ARG`). Given `'{}'::jsonb` the planner folded every
parameter to NULL, proved `id = :id` empty and named no table: the
statement was saved as reading nothing and, once guarded, returned nothing.
A statement saved before that fix is put right by saving it again. And an
image from before the guard does not record what is running, so rolled
back onto guarded tables, every site reads empty, and every table change is
refused for leaving a row-level policy, until it is deployed forward again.

The public app will connect as `site_public`, which may execute the
functions in schema `site_api` and nothing else (`scripts/site-public-role.sql`).
The app creates those functions at startup. `run` is the one that touches
household data and it is **owned by `household_site`**, so an approved
statement executes as a role that reaches `household` and nothing else,
and there only the tables that statement was approved for; it asks
`statement_for` (the owner's, granted only to `household_site`) for the SQL,
and that function is where published state, audience, the write cap and the
`site_events` log live. To own it, `sitestore.ensure` creates `run` after
`SET LOCAL ROLE household_site`, lending that role `CREATE` on the schema
for the length of the transaction; the owner is granted the right to switch
to it and inherits nothing from it. A read is executed wrapped as a
subquery, so it cannot be anything but a read. A failure returns its
SQLSTATE and never its message.

Three things at save time, none of them the control. A statement is
dry-run with `EXPLAIN` on the tables connection, never on the owner's: one
that names the wiki fails there, before any card, and the plan gives the
tables it reads and writes for the card to show
(`sitesql.tables_of`). The same dry run, inside a table change's
transaction, is why **a restructure that would break a published statement
is rolled back** naming the site (`sitestore._still_work`, registered in
`tablestore.commit_checks`). And **a table change is not undone over a
visitor's write**, since the copy it restores does not hold their row
(`tablestore.visitor_wrote_since`). `publish` takes a `publish_id` that is
a primary key in `site_publications`, which is what makes two clicks one
publication. A preview token shows the newest draft and its reads, and
never writes. **It is made unasked only for statements a person has seen
run**: the published ones, or ones a preview was already allowed for
(`sites.preview_reads`). The agent saves a draft's statements without
asking and the pane opens a preview by itself, so otherwise
`mint_preview` answers `needs_click` and the pane shows a button; and the
token is good for those statements only (`site_previews.reads`). `SITE_PUBLIC_URL` and `SITE_HANDLE` turn it on; `/healthz`
reports `sites`.

`tests/test_site_public_role.py` is the acceptance test, container tier:
controls first, then as `site_public` no table readable, no role
assumable, only a published site's own statements runnable, and the visitor
always the signed-in one.

**The public app is a second program in this repository, and it holds
nothing but narrow credentials.** `publicsite/` imports nothing from `app/`
and has its own `Dockerfile`, `requirements.txt` and `fly.toml`: no agent,
no volume, no wiki. Its secrets map a household's handle to that household's
`site_public` connection string, so the handle in an address
(`/<handle>/<slug>`) is the whole registry and two households cannot
collide. One secret per household, `SITE_DATABASE_<HANDLE>` (capitals, `-`
as `_`; a handle cannot hold an underscore, so the name maps back to one
handle), which is what provisioning writes; `SITE_DATABASES`, one JSON
object, is still read for a local run, and a handle given both ways with
different values makes the app report itself not configured. Every statement it sends is `SELECT site_api.<one of six names>(...)`
(`publicsite/db.py`).

Sign-in is Google's OpenID Connect code flow (`publicsite/google.py`) with
`state`, `nonce` and PKCE held in a signed cookie between the two requests;
the ID token is checked against Google's keys for issuer, audience, expiry
and `email_verified`, and a visitor is keyed on `sub`. Scopes are
`openid email profile`. The session is a signed cookie
(`publicsite/session.py`, standard library only): HttpOnly, Secure,
SameSite=Lax, `__Host-` prefixed. The redirect address is built from
`PUBLIC_URL`, never from a request. Sign-in returns only to a site's own
address (`_safe_next`).

**A page the agent wrote is never served as one of ours.** `GET
/<handle>/<slug>` is our wrapper: a thin bar and a frame. `.../frame` is the
agent's HTML with `Content-Security-Policy: sandbox allow-scripts;
default-src 'none'` and inline script and style allowed back
(`pages.frame_csp`). The header is on the response and not only on the frame
element, so opening that address directly is confined the same way (and is
redirected to the wrapper when the browser says it is not a frame load). The
page's one door is `window.site`, a bridge `pages.frame_document` puts in
front of it: `me` (a display name, never an address), `statements`,
`query`/`run`, `onChange`, `open`. It posts a message; `static/wrapper.js`
POSTs `.../call`, which runs one approved statement as the signed-in
visitor. `site.open` shows the address and asks. The wrapper's own policy
allows only its own script, and `frame-src 'self'` is what stops the frame
being navigated to another site with data in the address.

Measured in headless Chromium against the app and a real Postgres, from
inside the frame: origin `null`; `document.cookie` and `localStorage` throw;
`fetch`, XHR, WebSocket, beacon, image, script, stylesheet and prefetch to
this server and to another are all blocked; a popup, top navigation, a form
post, `eval` and `alert` do nothing; navigating the frame to another site,
by `location` or a meta refresh, ends on the browser's error page with no
request reaching that site. **One thing is not blocked: `RTCPeerConnection`
still works**, so `webrtc 'block'` in the policy is not enforced by that
browser and a script could signal out through a STUN address. What that can
carry is what the page's approved reads return to that visitor.

Three rules to keep. **A visitor's id is asked of the database on every
request and never remembered in the process**: a cached id outlived a
restored database in testing and the app acted as a different visitor.
**A POST must come from our own page** (`Origin` equal to `PUBLIC_URL`'s,
plus a header), which is the whole check for a preview since a preview has
no cookie. And **a preview is the only thing that may be framed**, by the
origins in `PREVIEW_ANCESTORS`; a published site is framed by nobody.
`/healthz` there is unauthenticated, names no household, and reports
`api.mismatched`: the wiki app creates the database functions, so the two
programs can be a deploy apart.

A write is logged before it runs, so the cap counts attempts, and
`site_api.settle` then records how many rows it changed. Only a write that
changed a row counts as a visitor having written
(`sitestore.wrote_since`).

It is deployed by the operator's workflow, like a household, and is not a
household: `scripts/deploy_plan.py` plans it from the commit it reports at
`/healthz` and against `publicsite/` alone (`SITE_RELEVANT`), so changing it
restarts no wiki and changing the wiki app does not rebuild it, and the
hourly tick does not hold it awake. `deploy/bin/deploy_public_site.sh` is
the steps; it fails until a person has set the Google client, saying so.
Nothing an operator chooses is in `publicsite/fly.toml`.
`tests/test_publicsite.py` is the fast tier (database and Google stubbed);
`tests/test_publicsite_image.py` builds the real image in the container
tier and takes a visitor's click through to a row. No real Google sign-in has run, and the app has never been
deployed.

**The agent designs a site and cannot publish one.** `app/sites.py` is
eight tools: `list`, `read`, `check`, `create`, `write` (the whole
document), `edit` (exact replacements, each matching once), `set_statements`
and `propose_publish`. All eight are allowlisted, and that is safe for one
reason: none of them changes what the public can see. `sites.py` never calls
`sitestore.approve`, `publish` or `unpublish`, and a test reads its source to
hold that. Every draft tool saves a new version, returns what the site
checks found, and is refused in plan mode; a reflection gets none of it, by
`strict_mcp_config`. Drafts live in `site_versions`, never in a wiki file.

`propose_publish` writes a row in `public.site_proposals` and appends
`site_publish_proposed`. The card in chat carries no SQL and decides
nothing: its button opens the site's page (`/sites/<name>`). The review
there is fetched from the server for that request (`sites.proposal_view`):
who can use the site, every statement under a line worded from the tables
the *database* said it touches (`sites.plain`), its SQL, a carried table
change, and what the checks found. `POST /api/site-proposals/{id}` does the
publish itself. Four rules to keep:

- **A request is claimed once** (`UPDATE ... WHERE decision IS NULL`), so two
  clicks are one publication and the second is a 409.
- **A newer draft lapses a pending request** (`save_version` marks it
  `superseded`). Approving publishes the version the request names, so
  otherwise the preview beside the button would be showing something else.
- **A turn with nobody present cannot ask.** A person can ask from the
  site's page instead (`POST /api/sites/{name}/proposals`), and gets the
  same review, so there is one way to publish and it always shows the SQL.
- **A publish can carry a table change**, because a restructure that would
  break a published statement is rolled back. `set_statements` takes
  `after_sql` and dry-runs the statements as if that change had been made
  (`tablestore.explain(sql, after=...)`, inside the transaction it rolls
  back); `propose_publish` takes `restructure_sql`; `sitestore.approve` runs
  the change, publishes, undoes the change if the publish fails, and
  releases the claim on any failure.

**The preview is a frame onto the public app, and it follows the chat.** The
wiki mints a token (`POST /api/sites/{name}/preview`) and frames
`<SITE_PUBLIC_URL>/preview/<handle>/<token>`, sandboxed again here. That is
the one place this page frames another origin, and nothing the agent
designed is drawn on the wiki's own. It only works if the public app lists
the wiki's origin in `PREVIEW_ANCESTORS`; "New tab" is the way round when it
does not. `interact.describe_tool_target` gives a successful draft call a
`{kind: "site", name}` target, and `followSiteDraft` in `static/app.js`
opens or refreshes that site's page, 400 ms later and only while the turn is
still running, as a new plan does. So a replayed chat leaves the pane alone,
and a page loaded anywhere while such a turn runs is taken to the site.

`static/sites.js` is pure like `tables.js` and reuses its helpers:
`textContent` only, no href built from a value (an address opens through a
callback that checks it is `http(s)`), and a test reads the file for
`innerHTML` and `.href`. The nine checks (`app/sitecheck.py`) are listed on
a site's page with "none", returned by the draft tools, shown on the review,
and run by `mcp__sites__check` for the lint skill, `kb-lint` and `/mcp`
`lint`. What a code means is in `skills/kb-curator/references/checks.md`,
held by a test; the `window.site` reference the agent writes pages from is
`skills/kb-curator/references/sites.md`, and the procedure is the seeded
`sites` skill.

Driven in a headless browser with both apps running locally and the tools'
handlers called by a script: draft, preview, edit, request, review, two
Publish clicks at once (one publication), a visitor's write showing in the
household's table, Unpublish. **No model has called a site tool or designed
a page**, and nothing is deployed. See `docs/decisions/0032`.

**Proposed, not built: image ideas filed as GitHub issues.** ADR 0025 would
replace the pull for new image ideas with one single-purpose in-process tool,
`mcp__ideas__file`, that is never auto-approved: a person reads the exact text
on the permission card first, and a turn with nobody present only writes a
draft. The target must be private - this repository is public - and the app
checks. Deterministic leak checks and Jev run before the card and can only
hold a draft back, never clear one, because the text they read is what an
injection would shape.

**One page, three panes: tree, renderer, chat.** `/`, `/kb` and
`/kb/{path:path}` now serve the same `static/index.html`; the old
`static/kb.html` navigated away from the chat entirely, which lost the
session, so a turn that said "I updated your recipes index" gave you no way
to look without leaving. `/` is authenticated now that it *is* the wiki. The
tree is the wiki without `skills/` and `retired-skills/`, which are read in
the Skills view (below, under the skill log). The
centre pane is driven by the tree, and separately pushed to by chat: a
successful KB write auto-opens (`interact.describe_tool_target` adds a
`target` to the `tool_use` payload, correlated against `tool_result`'s `ok`
by tool id so a *failed* write never moves the pane), while an upload only
opens on click — you already know what you attached, the agent's write is
the thing that's news. `GET /api/uploads/{turn_id}/{name}` serves upload
bytes back, ownership proved by path (the slug comes from `Identity`, never
the URL) rather than by the in-process, evictable `Registry`. The renderer
gained a sanitizer at the parser (`marked`'s `html` token is escaped, and any
`href`/`src` outside `http(s):`/`mailto:` is dropped) because the centre pane
now renders uploaded documents too, not just agent-written wiki pages — see
docs/decisions/0016, including the reload-resume bug that first cut of this
shipped with (`onerror` clearing the same localStorage marker a page reload
needs intact) and the fix (clear only on an authoritative `done`/`failed`).

**The left pane is the wiki, and every path has exactly one place.** The
pane is titled "Wiki"; `wiki/`'s children are its top level and the `wiki` row
is not drawn. The title is a button that opens the wiki's front page
(`openKbDir('wiki')`) and is highlighted when that is showing; paths are
unchanged, so links and `expandAncestors` work as before. `kbview.place` puts
each listed path in one of four places - `wiki`, `outside` (a muted "Outside
the wiki" group at the bottom, absent when empty), `skills` (the Skills view)
or `guide` (`AGENT_GUIDE.md`, which has its own button in the pane header) -
and `outside` is the fallthrough, so nothing is dropped. `GET /api/kb/files`
returns `tree` as `{wiki, outside}`; `tests/test_wiki_pane.py` holds the
exactly-one-place rule for awkward names. The match is the whole first path
component, case-sensitive: `Wiki/` and `wiki.md` are outside. No `wiki/` at
all reads "The wiki is empty.", never a failure. The tree is built with
`Map`s, because a folder named `constructor` or `__proto__` lost its row in a
plain object. See the last amendment in `docs/decisions/0016`.

**The page names its scripts and stylesheet by their contents.** `index()`
serves `index.html` through `main._stamped_index`, which adds `?v=<hash>` to
each `.css` and `.js` it loads. `Cache-Control: no-cache` was the whole
defence, and it is a request: after the plan-mode deploy Chrome on a phone
showed the new page with the previous `app.css` and `app.js`, so the new Plan
button was unstyled and did nothing. The holder was the browser's own HTTP
cache - purging Cloudflare and clearing the site's cookies and data changed
nothing, and deleting "cached images and files" fixed it. Why Chrome kept a
`no-cache` response without revalidating was not found; the origin answered
200 with the new file to every conditional request tried. The font keeps its
plain URL, since `app.css` fetches it by that.

**A chat link is normalised before it is followed, because the agent's paths
drift.** The prompt once told it to use "the exact path you used in your tool
call" (absolute) with "no leading slash", and it split the difference as
`memory/wiki/x.md` - which resolves against a workspace root that already *is*
`memory/`, and opens nothing. The prompt now gives an example built from
`kb.workspace_root()`, and `normaliseKbPath` in `static/app.js` strips a
leading `/`, `mnt/kb/`, `memory/` and `kb/` in turn, only while the path as
written names nothing the tree knows, so a real `kb/` directory is never
stripped. It runs at click time, because chat re-renders on every streamed
chunk, possibly before the tree has loaded; article links are left alone.
`linkifyKbPaths` also links a `<code>` span whose whole text is a known file
(the agent's favourite way to name one, which the text walker rightly skips),
and re-runs once the tree loads, so a replayed conversation is linked too.
A tool line's argument is linked the same way (`linkifyToolArgs`), as soon as
it arrives and only when the whole of it is a known file: a read never moves the
pane by itself, but clicking one opens the page.

**The three panes now collapse, swipe, and land in true chronological
order — see the amendments in `docs/decisions/0016`.** The flex-row layout had
never been tried below its own 772px floor: no width-based media query existed
anywhere in `app.css`, and `body { height: 100vh }` doesn't shrink for an
on-screen keyboard. Two header buttons (`#toggle-tree`/`#toggle-chat`) collapse
a sidebar on desktop, persisted in `localStorage` beside the existing width
keys. Below 820px the layout becomes a CSS scroll-snap carousel — one pane per
screen, a tab strip in the header, no touch-gesture code — landing on chat at
boot; the auto-navigate-on-write behavior above gets a dot on the Article tab
when its target pane is off-screen, since silently not-navigating would be the
same lie by omission ADR 0018 names for `dirs`. `visualViewport` (not `dvh`
alone, which tracks browser chrome but not a keyboard) drives an `--app-h`
custom property so the composer never ends up hidden behind the keyboard.
Enter sends only where `matchMedia('(pointer: fine)')` matches, checked live
at each keydown rather than cached at boot.

Separately, the chat transcript is chronological now, which it never actually
was: the client had always rendered every stretch of a turn's prose into one
fixed `div.body`, with every tool call, thought and subagent box appended as a
*later sibling* of it — so a turn's final answer sat at the top, above
whatever tool activity followed it, regardless of when anything actually
happened. (The server side was already correct: one monotonic seq counter in
`Conversation.append`, and `_render_stream` emits a `tool_use` at
`content_block_start` specifically so it interleaves with the surrounding text
deltas.) `app.js` now tracks which block — a prose `div.body` or a collapsed
`details.activity` run — is currently open, and opening one closes the other,
so blocks land in the DOM in the order they actually happened, with
consecutive tool/thinking/subagent/todo activity folded into one
click-to-expand run rather than left as bare siblings. `ask`/`permission`
still bypass the run entirely (a question buried behind a disclosure could
strand a turn nobody notices needs an answer), and a failed step forces its
whole run open rather than requiring anyone to expand it to find out why the
turn stalled.

**The page is Material Design 3, as a token block in `app.css` and not as a
library.** `static/app.css` opens with `--md-sys-color-*`, typescale, shape and
motion tokens and everything below is plain selectors; there are no `<md-*>`
elements, because `@material/web` needs a bundler and this page has no build
step. The rule to keep: a colour is a role, paired only with its own `on-`
role, never a raw hex. Both schemes are generated from one sage seed
(`#5E8C61`, `SchemeTonalSpot`) - regenerate both blocks together rather than
hand-tuning one role. Roboto Flex is self-hosted in `static/vendor/` and in
`sw.js`'s shell cache (the app is private and offline-installable, so no
Google Fonts); icons are Material Symbols path data in `app.js`'s `ICONS`,
built by `icon()` with `createElementNS`, and static markup asks for one with
`data-icon`. (Folder icons are the
exception: the whole set, in its own file, loaded on demand - see the folder
icon paragraph above.) On a phone the pane tabs are now a navigation bar at the bottom
(same `.pane-tabs` element, same `data-pane` buttons), hidden while a keyboard
is open via a `keyboard-open` class set from `visualViewport` rather than
`:focus`. `.claude/skills/material-3/` is the vendored reference skill, for
Claude Code only - it never reaches the deployed agent. See the Material 3
amendment in `docs/decisions/0016`, including the three defects the redesign
turned up.

**The conversation is the unit, not the turn.** `app/conversations.py`'s
`Conversation` is a durable, household-shared, seq-numbered event log —
`conversation_events`/`conversation_turns`/`conversations` in
`session_store.SCHEMA` — that a `turns.Turn` streams into when it belongs to
one (`Turn.conversation_id`, set only by the browser path; reflection and
`/mcp` turns keep their old private per-turn buffer unchanged). `GET
/api/conversations/{id}/events` replays the WHOLE conversation from seq 0 on
a fresh `EventSource`, not just whatever turn happened to be running, which
is what `docs/decisions/0016` flagged as "not a general transcript-durability
fix." `POST /api/turns` and `GET /api/turns/{id}/events` are gone, replaced
by `GET`/`POST /api/conversations` and `POST /api/conversations/{id}/messages`.
`GET /api/turns/{id}` is kept, deliberately: it is a polling fallback the
`--live` test tier actually depends on (it polls a turn in a loop rather than
holding an SSE connection open through a multi-minute model call), which
`pytest --container` caught missing after the first cut removed it too. For a
conversation turn its `events` are filtered out of the conversation's own
buffer by `turn_id`, since `turn.events` itself stays empty once a turn has a
`conversation_id`.

**A chat is saved when something first happens in it, not when it is opened.**
`POST /api/conversations` returns an id and writes nothing;
`main._ensure_saved` writes the row before the first event, from a message or
a hand edit. Anything new that appends to a possibly unused conversation must
call it first: events have a foreign key to that row, and a flush that fails
on it is retried forever. Startup deletes the empty rows an earlier version
left (`conversations.delete_empty`), and a tab still open on one keeps working
because its first message writes the row again.

Ownership checks on `/revert`, `/answer` and `/permission` are dropped, not
narrowed: any allowlisted household member can watch, answer, or revert any
turn (`auth.verify()`'s allowlist is the real boundary, and always was). A
message sent while a turn is already running for the SAME conversation is
injected into it (`Turn.inbox`, `agent._input_stream`) rather than refused —
see the amendment above and `docs/decisions/0017`. `POST
/api/turns/{id}/stop` cancels the running task; `_run_turn` treats
`CancelledError` as a clean stop, not a failure
(`signals.OUTCOME_STOPPED`), and every turn is now also wrapped in
`asyncio.timeout(config.turn_timeout_seconds)` — a backstop `img-r7o` asked
for, independent of ever revisiting `ClaudeSDKClient.interrupt()`, which stays
avoided for the reason that bead documents.

Attribution matters once more than one person can speak in one conversation:
`auth.display_name_for` (backed by a `HOUSEHOLD_NAMES` config map) is
prefixed onto the message TEXT sent to the model — not a separate content
block, so it survives into the CLI's own transcript across a `resume=` — and
a system-prompt note tells the agent "you" is not guaranteed to mean the same
person twice.

Not done in this pass, each for a stated reason in `docs/decisions/0017`:
presence/typing indicators, the `SessionStore` SDK-protocol rewrite that
would close `img-2jj`, and most of the Phase-5 backlog (`@agent` addressing,
KB provenance links, revert-to-a-message, a context budget warning). Search
over the conversations came later, as `docs/decisions/0029`.

**Auto-titling landed separately from that backlog, as its own small piece.**
A titleless conversation gets a name from `agent._maybe_title_conversation`,
fired via `spawn()` from `_run_turn`'s `finally` block after every `DONE` turn
- never awaited inline, since the client is already told the turn is `done`
and `Registry.begin` must free up for the next turn immediately. It is a
plain `anthropic.AsyncAnthropic` Messages call, deliberately not the
claude-agent-sdk `query()` every other turn uses: one non-agentic
classification call needs no tools, no system prompt, and no CLI subprocess,
and `anthropic` is declared explicitly in `requirements.txt` because
claude-agent-sdk does not pull it in. `_TITLE_MODEL` is hardcoded to Haiku
rather than reading `AGENT_MODEL`, on purpose - the two concerns should not
move together. `needs_title`/`set_conversation_title_if_unset` (an atomic
`WHERE title IS NULL OR title = ''`) make this self-healing and idempotent:
offered after every successful turn, a no-op once a title exists, so a
conversation whose opening turn errored still gets titled from whichever
turn first succeeds, and two racing attempts can never both win. The winner
also appends a `title` conversation event and flushes it, since this lands
seconds after `turn_done` already streamed - a client with the conversation
open needs telling, not just a row in Postgres it would only see on reload.

## Local dev

See the `dev-checks` skill for the setup commands, the chat/wiki URLs, and the
`static/` vs `app/` bind-mount nuance.

**`docker compose down -v` destroys the local ledger.** The dev stack's `/work`
is a named volume, so the bead graph, `kb.git` and every savepoint go with it.
That is how five beads cited in this file and in the ADRs came to point at
nothing. The repo's own ledger is in git and survives; the local stack's does
not, so treat anything it holds as scratch.

## Tests

See the `dev-checks` skill for setup and the exact tier commands. Both slow
tiers (`--container`, `--live`) are opt-in — a bare `pytest` needs no Docker,
database, or API key — and `--live` implies `--container`.

**Only `--live` gets a real key, and `--container` is now forced onto a
placeholder even when you have one.** That overwrite is deliberate. The smoke
tier asserts on a turn that fails fast, so a real key makes it call the model,
blow `wait_until_idle`'s deadline and bill you for a tier documented as free.
`conftest.py` used to load `.env` unconditionally, which meant the tier passed on
CI and failed on any developer machine with a key - two tests, for reasons
nothing to do with the change under test.

The container tier builds the real image and runs the real stack under its own
compose project name, so its teardown (`down -v`) can never touch a dev stack's
volumes. It exists because this system's failure mode is silence: `kb.py`
deliberately logs-and-continues when beads is unreachable (a turn that cannot
reach its ledger should still answer the user), which means a completely broken
`bd` looks identical to a working one at runtime. Only running it tells the two
apart.

The live tier is the only thing that catches permission regressions —
`permission_mode="acceptEdits"` does not cover Bash, so without the
`allowed_tools` allowlist the agent writes to the wiki normally and is silently
blocked from ever reaching its ledger (`bd` once, the `tasks` tools now). It
asserts on mechanism (the ledger changed), never on what the model chose to
say.

It is also the only tier that can prove `can_use_tool` is wired at all, for the
same reason: the callback is only honoured in streaming mode, so a regression
that put a plain string back into `query(prompt=...)` raises `ValueError` on
every turn and no unit test would see it. The live tests answer a real
permission prompt through the real route and then assert the tool ran, and
separately assert that a real subagent's output never reached the reply.

## Linting and types

See the `dev-checks` skill for the commands and where each pin lives.

Config is in `pyproject.toml`, which exists for these two tools and nothing
else — there is no `[project]` table, because the image pip-installs
`requirements.txt` and copies `app/` rather than installing a package.

ruff selects `ALL` and then opts out, with the reason written next to each
ignore. The reason is the part that goes stale silently, so it lives beside the
rule rather than in a commit message. Test-only idioms (bare `assert`, reaching
into private state, unused fixture arguments) are handled by `per-file-ignores`,
not by weakening the rule set for `app/`.

Both tools are **pinned exactly** in `requirements-dev.txt`, and the same
versions appear in `.github/workflows/ci.yml` — change both together. ruff can
add rules to `ALL` in a patch release and ty is pre-1.0; either drifting turns an
unrelated PR red, which is how a team learns to ignore CI. The commit hook is not
a third place, because it reads the pins out of `requirements-dev.txt`.

CI runs five jobs on every push: ruff, ty, the fast pytest tier,
`pytest --container`, and `deploy checks` (shellcheck, actionlint,
`terraform fmt` and `validate` over `deploy/`, and the entry module's
`terraform test` and its Worker's tests under Node, none of which the
Python jobs read). A push to `main` adds `notify deploy`,
which needs all five (see **Deploying**). The commit hook deliberately runs only the static checks —
a commit hook that stands up Docker and Postgres gets bypassed with
`--no-verify` until it may as well not be installed. `dev-checks` has the
`scripts/install-hooks.sh` and blame-ignore setup commands.

**Why that is a script and not `pre-commit install`.** `bd` sets
`core.hooksPath` to `.beads/hooks` for its own hooks, and `core.hooksPath`
*replaces* `.git/hooks` rather than adding to it — so everything pre-commit
writes there is dead. pre-commit knows and refuses (`Cowardly refusing to
install hooks with core.hooksPath set`), with no flag to write elsewhere, and
unsetting the config would disable beads' hooks to enable ours. So the two share
the file: `git rev-parse --git-path hooks` reports whichever directory is live,
and `bd hooks install` rewrites only the region between its own `BEGIN/END BEADS`
markers. Both of those were measured, not assumed (`img-bl4`).

The hook itself is two lines calling `scripts/pre-commit-checks.sh`. `.beads/hooks`
*is* committed here, so the block usually arrives with a checkout — but it is
generated by the installer, so changing it would mean every checkout re-running
that, while the script it calls is source, and gets linted, typed over and tested
like anything else. What a clone does not inherit is `core.hooksPath` itself,
which is local config; the installer targets whatever `git rev-parse --git-path
hooks` reports, so it is correct before and after `bd` redirects it. The gate skips a commit that stages no Python, refuses if `.venv` is absent rather
than letting ty pass by resolving nothing, and never `--fix`es — an auto-fixing
hook commits something other than what was staged. It reads the working tree
rather than the index and says so when they differ.

## Environment variables

See `app/config.py` for the full list. Required: `ANTHROPIC_API_KEY`,
`KB_DATABASE_URL`. Notable optional: `KB_MOUNT` (default `/mnt/kb`),
`WORK_DIR` (default `/work`), `AGENT_MODEL` (default `claude-sonnet-5-5`),
`AGENT_EFFORT` (default `medium`; empty leaves the level to the CLI),
`CONSULTANT_MODEL` (default `claude-opus-5-5`; empty declares no consultant),
`MAX_UPLOAD_BYTES` / `MAX_UPLOAD_TOTAL_BYTES` (10 MB per attachment, 25 MB per
request — the UI mirrors the first of these, and the server is the authority),
`ASK_TIMEOUT_SECONDS` / `PERMISSION_TIMEOUT_SECONDS` (600 / 300 — how long a turn
waits for a person, and they resolve in opposite directions).
`LOCATE_TIMEOUT_SECONDS` (60) is how long `locate_user` waits for a device.
`MAX_EDIT_BYTES` (1 MB) caps the body a hand edit may save.
`RELATED_MAX_PAGES` (5) is how many wiki pages may be offered in front of a
message (`app/related.py`); 0 turns that off. `RELATED_MAX_DISTANCE` (unset
in the code, 0.6 in `fly.toml`) is the cosine distance within which a page is
offered on meaning alone.
`REVIEW_MAX_PER_DAY` (3) is how many turns that went well may be reviewed for
a skill worth keeping per 24 hours; each is a whole agent turn, and 0 turns
reviews off without touching reflection on failures.

`TCP_RETRIES2` (6) is read by `entrypoint.sh`, not the app: how many times
the kernel resends on a connection nobody answers, which is how long a read
of the mount waits on a dead one. Empty leaves the kernel's 15.

`SCHEDULE_MAX_RUNS_PER_DAY` (8) is how many scheduled runs may start per 24
hours across every schedule; 0 turns the scheduler off.

`OUTSIDE_WRITE_IDLE_SECONDS` (120) is how long after its last wiki write a
chat in another Claude app holds the instance, if its reply is not logged
first (`app/outside_writes.py`).

Outbound MCP servers (`app/mcp_catalog.py`) add their own variables, one set per
entry in `CATALOG`, named by the entry rather than listed in `config.py`. Today
that is three, because one OAuth client serves both Google servers:
`MCP_GOOGLE_OAUTH_KEYS`, `MCP_GCAL_TOKEN` and `MCP_GMAIL_TOKEN`, all produced by
`scripts/google-auth.sh`. `/healthz` reports each entry's `state` under
`mcp_catalog`; unset is the shipped state and leaves every turn exactly as it was.
`MCP_STATE_DIR` (default `/tmp/mcp-catalog`) is where the credential files are
written and should stay container-local.

`MCP_CLIENT_IDS` and `MCP_IDENTITY_EMAIL` together enable the `/mcp` surface, and
must be set together: the `common_name` values of the Cloudflare Access service
tokens allowed in, and the household member every machine call acts as. Leaving
`MCP_CLIENT_IDS` empty (the default) refuses every machine caller exactly as
before. `/healthz` reports `mcp` so "off" is distinguishable from "on and
refusing everything".

`KB_MOUNT_DATABASE_URL` is the connection string TigerFS mounts with, when it
should differ from the app's own: a role granted by
`scripts/kb-mount-role.sql`, so app tables such as `kb_chunks` do not appear
on the mount. Unset
mounts with `KB_DATABASE_URL`, as before, and logs a warning.

`MCP_OAUTH_EMAILS` enables `/mcp` (not `/mcp/chat`, which needs nothing set
and admits any household member) for a second, non-collapsing path:
real per-person OAuth login via Cloudflare Access's Managed OAuth, gated
independently of `MCP_CLIENT_IDS`/`MCP_IDENTITY_EMAIL` — this path needs
neither. A caller on this list keeps their own real email rather than being
mapped onto `MCP_IDENTITY_EMAIL`. Empty (the default) refuses every real
identity here exactly as before.

`KB_TABLES_DATABASE_URL` turns household tables on: the connection string
of the `household_agent` role from `scripts/household-roles.sql`. Unset (the
default) means no tables and no table tools. It must not be the owning
role's URL; the app checks and stays off, and `/healthz` reports `tables`
(`off`/`ready`/`refused`/`unavailable`), not folded into `ok`.

`SITE_PUBLIC_URL` and `SITE_HANDLE` together turn public sites on: the
public app's address and this household's handle there. They need tables.
Unset (the default) means no site tool and no Sites group; `/healthz`
reports `sites`. The public app's own variables are in `publicsite/config.py`
and are not read here: `SITE_DATABASE_<HANDLE>` per household (or
`SITE_DATABASES`, one JSON object), `PUBLIC_URL`, `SESSION_SECRET`,
`GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and `PREVIEW_ANCESTORS`, the wiki
origins allowed to frame a preview. Provisioning stages all of them but the
two Google ones (below, under the Terraform paragraphs).

`TYPESAFE_API_KEY` enables `app/decide.py`; unset (the default) means no
request is ever made. `JEV_PURPOSES` (default `reflect,search,deferral,effort`; set
but empty asks nothing) is what may be sent, `JEV_ENFORCE` (default empty) is
what may act, and `JEV_MODEL` is pinned to `jev-1.14.0`. `config.validate()`
reports a misspelt purpose, because the alternative is one that is silently
never asked. In `docker-compose.yml` the purposes default is spelled out
rather than `${JEV_PURPOSES:-}`, which would turn "unset" into "ask nothing",
and with `-` rather than `:-`, which would turn "empty" into "ask everything".

`PROD_READONLY_DATABASE_URL` is not read by the app at all. It belongs to a
developer session's environment and is the URL of the `dev_readonly` role,
for `scripts/prod_query.py`. A person creates the role and sets the variable;
see `scripts/dev-readonly-role.sql`.

## Deploying

**Merging to `main` deploys, and the deploy runs in the operator's private
repository.** `notify deploy`, the last job in `.github/workflows/ci.yml`,
runs once lint, types, both test tiers and the deploy checks pass, with no
approval step - the merge is the decision. It deploys nothing itself: it
starts the `deploy` workflow in the private repository named by the
`DEPLOY_REPO` variable (`deploy/operator-template/` is what that repository
holds). That workflow reads this commit's check runs, runs
`scripts/deploy_plan.py` against its own `households.json`, and for each
household that is behind runs `deploy/bin/deploy_household.sh`, which
waits for `/healthz` to stop reporting `busy` so a running turn is not cut off
(30 minutes at most, since a turn past its own 15-minute timeout is wedged and
a restart is the cure), runs `flyctl deploy --remote-only`, and fails unless
`/healthz` then reports `kb_mounted`, `transcripts: ready` and the commit it
was sent. **A green run here therefore says the poke was sent, not that the
deploy passed**: the deploy's result is a run in the private repository.

The part to preserve is what the plan diffs against: **the commit each
household's app reports running** (`/healthz` `commit`), never the previous
push. That is what makes everything around it safe to lose. GitHub keeps
only one *pending* run per concurrency group and a newer one replaces it, a
poke can fail to arrive, and a deploy can fail; in each case the app still
reports the old commit, so the next run, poked or hourly, deploys it. The
same workflow runs every hour, which is the backstop for a lost poke and the
clock behind scheduled runs. A hand deploy passes no `APP_COMMIT`, so the
app then reports no commit and the next run deploys it again; do not run one
while a pipeline deploy is in flight, since two deploys restart the one
machine twice. The way to redeploy a household that is already on the
commit is the workflow's `household` input, which the planner takes as
`--force`: that one household is deployed anyway, through the same script,
and a timer or an unknown name asking is refused.

Two tokens, in two places. The poke's is `DEPLOY_DISPATCH_TOKEN` on this
repository's `deploy-notify` environment, which only `main` may use: a
fine-grained token with Actions: write on the private repository and nothing
else. It expires, a year at most; `notify deploy` then goes red and deploys
arrive on the hourly run until it is replaced. Each household's deploy token
is a repository secret in the private repository, `FLY_API_TOKEN_<NAME>`:

```sh
fly tokens create deploy -a memory-agent-proud-island-3747
```

stored whole, `FlyV1 ` prefix included. This repository holds no Fly token.

One app secret travels through the pipeline instead of `fly secrets set`:
`TYPESAFE_API_KEY_<NAME>`, if set as a secret in the private repository, is staged on Fly
as `TYPESAFE_API_KEY`
(`flyctl secrets import --stage`, value on stdin) just before `flyctl deploy`,
which applies it without a second restart. Unset is skipped; set-but-unstageable
fails the job, because a deploy that silently dropped the key would look like
the feature being off. Two things to know: it only reaches Fly when something
deploys, so rotating it does nothing until the next image-changing merge; and
whether a *deploy* token may set secrets was not confirmed when this was
written - Fly's docs do not say - so the first deploy with the secret set is
the test. Deleting the secret from GitHub stops the staging and does not remove
the key from Fly; that takes `fly secrets unset TYPESAFE_API_KEY`.

Bootstrap seeding (`AGENT_GUIDE.md`, `memory/skills/`) runs automatically at
startup when the KB mount is live. It is idempotent — existing files are never
overwritten.

## The work ledger

**This repository's bead ledger is retired.** Do not file, close, pull or
export a bead: no `bd create`, `bd close`, `scripts/beads-pull.sh` or
`bd export`, and no `.beads/issues.jsonl` in a commit.

**Work on the app or this repository is tracked as GitHub issues on this
repository.** Something found and not done is filed as an issue, in the same
session that found it, and named in the pull request's description; saying it
in chat is not filing it. The pull request that does the work closes the issue
(`Fixes #N`). A decision worth keeping still goes in an ADR. From a cloud
session:

```sh
gh api repos/bwvogler/memory-agent/issues -f title="Short, specific title" \
  -F body=@issue.md -f 'labels[]=bug'     # or enhancement
```

and `gh issue create` does the same from a laptop. Write the body for someone
with no memory of the session: what needs doing, where, and why.

Two limits. **This repository is public, so an issue is public**: it never
quotes wiki content, chat text, a production row or anything else about the
household, and a defect found by reading production is described, not pasted.
And an issue is for the app. Work on the wiki's *content* (a page to write, a
folder to restructure) goes to production's task ledger, where the household
agent can act on it: `scripts/fly.sh --write tasks add`, with the person's
say-so.

`.beads/issues.jsonl` stays in the repository as the frozen record of the old
ledger. The beads that were open on the day it stopped and still worth doing
are issues now, labelled `from-beads`; `.beads/MOVED.md` maps each bead id to
its issue, and says which were already done. An `img-` or `kb-` id in this
file, an ADR or a commit message still names a line in `issues.jsonl`, and
that table says where it went.

Three things are not retired, and are easy to take for part of it:

- **The deployed task ledger** (ADR 0024) is a table and is in use. The
  `prod-ops` skill reaches it.
- **`docs/shipped-beads.jsonl`** still closes a task in prod's ledger at the
  next deploy. Append a line when a change resolves a task that exists there.
- **`.beads/hooks`** is where git's hooks live (`core.hooksPath`), so the
  ruff and ty commit check runs from there. Leave the directory alone.

The rest of this section is the history of the `bd` ledger: what went wrong
with it and why. It describes nothing a session should do now.

This section was about **this repository's** ledger, which stayed on `bd`; the
deployed one is a table (ADR 0024, above). `bd ready` was the source of truth for
what was open here. The
`prod-ops` skill has the commands for reaching the deployed ledger, and `ship`
has what is left of the ritual for a change that resolves a prod task.

**With one exception, and it is upstream's: a blocking edge between the two
prefixes does not block.** `bd dep add kb-x img-y` is accepted, stored, and
rendered by `bd show` and `bd dep tree` — which will say `[BLOCKED]` — while
`bd ready` offers the blocked bead anyway and `--explain` calls the open blocker
"resolved" in the same breath as listing it as ready. Reproduced from scratch on
the pinned bd, and the variable is the *prefix*, not the pull: an imported bead
carrying a native prefix blocks correctly, so `beads-pull.sh` is not implicated
(`img-523`). Upstream has it root-caused and open as
[#4647](https://github.com/gastownhall/beads/issues/4647) —
`isCrossPrefixDep` files the edge as `DepTargetExternal`, the same bucket as a
GitHub URL, which `bd ready`'s materialised `is_blocked` column never consults.
It is not a pin problem: it reproduces on the tested 1.1 line too, so no upgrade
available today fixes it (see `img-4r2` before touching that pin at all).

So a cross-prefix edge is **documentation only**. State the ordering in the
description as well, the way `img-n7g` does, because the edge you can see in
`dep tree` is not enforcing anything.

**Every ledger is on bd 1.2.2 at schema v53, and getting there cost a data
migration.** This is settled history, kept because the next pin bump will want
it. bd 1.2.1 was retracted upstream as an accidental untested release, but not
before it migrated every database here from v53 to v65. 1.2.2 is the tested
1.1.2 code re-released, so it speaks v53 and **refuses a v65 database
outright** — which made the fix a per-database Dolt cursor rollback
(upstream's `docs/RECOVERY-1.2.1.md`, not ours; we have no such file), not a
version change. Both ledgers have had it, and upstream's optional follow-up to
re-track the audit `events` table was applied to both as well.

The lasting lesson is about direction, and it will apply verbatim next time.
A binary refuses a database *ahead* of it, and a newer bd may migrate on first
run without asking — so an unpinned bump is not reversible by reinstalling the
old binary. `kb.py` logs-and-continues when bd is unreachable, so the symptom is
never an error; it is a ledger that quietly stops recording. Assume any bump
needs a migration plan.

Two things worth keeping from the measurements. The rollback is **lossless** —
on this repo's ledger and again on prod's, the full export compared
record-for-record identical across the change, dependency edges and `bd ready`
included. And `BD_IGNORE_SCHEMA_SKEW=1`, the escape hatch that bridged the
deploy, is not read-only: under it 1.2.2 creates, notes, closes, exports and
computes `ready` against a v65 database. It is out of `fly.toml` now, and
`fly.toml` says why it must not come back.

`bd sql` is not the tool for any of this: it answers `not yet supported in
embedded mode`, and embedded is what this deployment runs. The recovery used a
checksum-matched `dolt` binary in the container's `/tmp`, which a redeploy
discards. Do not put `dolt` in the image for it.

Moving the pin also cost one flag, and the loss was silent. `bd create --status`
is 1.2.x-only; on 1.2.2 it is `unknown flag: --status` and **nothing is created**.
Every signal bead is created `deferred` precisely so evidence stays out of
`bd ready`, so the whole signal-capture path went quiet - and quietly, because
`create_bead` logs-and-returns-`None` and its callers are all written to survive
an unreachable ledger. `kb.create_bead` then set status in a second
`bd update` call, which worked on both lines; since ADR 0024 the deployed
ledger is a table and the status rides on the one `INSERT`, so the gap between
the two calls, when a signal sat in `ready`, is gone too. Anything else reaching for a bd flag
should assume the 1.1 surface until the container tier says otherwise.

The application code was only half of it, and the other half sat broken for
longer. `skills/kb-curator/SKILL.md` documented the same dead flag in the
`bd create ... --labels image --status deferred` command it tells the agent to
run when it notices something about the *app* rather than the wiki — so every
image bead the agent tried to file that way printed `unknown flag` and created
nothing. Found while writing the `views` skill, which was about to copy the
command; reproduced from scratch on a throwaway ledger before changing it. It
is now the same two-step `create` then `update --status` that `kb.create_bead`
uses. Worth taking as a general lesson rather than a fixed bug: a bd invocation
living in *prose* is not covered by any tier, so the flags in a skill file are
only as current as the last person who ran them.

The ordering hazard is asymmetric, and it is the part to remember if a rollback
is ever needed again. Upstream warns that a leftover 1.2.1 silently re-migrates
a recovered database. *This* repo was protected by accident: `.beads/config.yaml`
sets `sync.remote`, so 1.2.1 hit the remote-migrate gate and refused the write
loudly. The ledger on the volume has no remote, so nothing there would have
stopped it. **Never roll back a volume ledger while an image pinning the older
binary can still take a turn** — the next turn undoes it and says nothing. Deploy
first, always.

**Getting what prod has filed.** Only `image`-labelled tasks travel: tasks
about the KB's *content* stay in prod's table, where the agent that filed them
can also work them, and signal tasks stay there as evidence. The `prod-ops`
skill has the pull command and its upsert/stale-skip mechanics.

**The two ledgers are expected to disagree, and the disagreement is safe.** A
bead worked here drifts from its prod twin immediately — rescoped, retitled,
repointed — while prod keeps whatever the agent filed on the day it filed it.
That looks like a sync problem and is not one, for two reasons. Both copies are
`deferred` on prod, so nothing there ever claims them; and `bd import` compares
`updated_at` and **skips a row older than the one it would overwrite**, saying
so as `N stale skipped`. A locally edited bead is by definition newer, so a pull
cannot revert deliberate local work — which is measured, not assumed: prod's
`kb-068` still carries the pre-split title, description, priority *and the
reversed dependency edge*, and replaying a pull against a copy of this ledger
left all four untouched.

What that leaves is one narrow case worth watching. `stale skipped` is a
guarantee about *ages*, not about intent, so a prod-side edit made after a local
one wins — which is exactly how `kb-nb4` correctly picked up the design doc the
prod agent wrote. Read the changed-field list the pull prints, and never reach
for `--allow-stale`.

So: do not `--write` prod to reconcile a bead you are actively working. The
divergence costs nothing and closes itself, because `docs/shipped-beads.jsonl`
closes the prod copy by id and a closed bead's description no longer matters.

**Looking without pulling** is read-only and touches no local state — it is
also how you spot a bead that *should* have travelled and did not, since the
`image` label is the only filter `beads-pull.sh` applies. **Mutating prod's
ledger needs `--write`, and past the flag there is no confirmation and no
undo** — no savepoint covers it. The guard is a list of verbs, which makes it exactly as good as that list
is complete: a verb nobody added is not a weaker guard, it is *no* guard, and
silently (`bd sql` proved this once, with no flag needed at all). The
`prod-ops` skill has the full verb list, the read-vs-write recipes, and the
recovery commands for an accidental mutation.

**Closing a bead after shipping is not the same as shipping the code.**
Because ids survive the pull, a `kb-` bead exists in two ledgers and `bd
close` here closes only one — prod keeps showing it open until a line
in `docs/shipped-beads.jsonl` reaches `reconcile_shipped` at the next
startup. An `img-` bead has no second copy and needs no manifest line. The
`ship` skill has the full ritual. The failure mode that bit this project once,
a close refused on prod for an open blocker and recorded as applied, cannot
recur there: the task ledger closes whatever is in front of it. Locally `bd`
still refuses, so ship blockers first and never reach for `--force`.

**Before committing ledger changes**, run `bd export -o .beads/issues.jsonl`. The
Dolt database beside it is gitignored and the JSONL is what git tracks.
`beads-pull.sh` does this for you; a bead you create or close by hand does not.

That step survives beads owning a `pre-commit` hook, which is the obvious reason
to think it is stale, so here is why it is not. bd does have an auto-export, and
`bd hooks run` refuses to perform it: `auto-export: skipping — running as git
hook`. The refusal is unconditional — it holds with `export.auto: true` in
`.beads/config.yaml`, which otherwise works and writes the same file — so a
commit made after `bd close` carries a `issues.jsonl` that predates it, silently
and with the hook reporting success. That was measured in a throwaway repo, since
"the hook probably handles it" is the kind of guess this paragraph exists to
settle (`img-uc6`).

We leave `export.auto` off rather than turning it on and deleting the paragraph,
for two reasons that both survive it: the export still needs `git add`, so a
manual step remains either way, and every write would then print bd's
`no Dolt remote configured` warning, which teaches a reader to skip bd's output.

**Something here pushes to GitHub, and it is not you.** `bd backup status`
reports `enabled=true (auto: git remote detected)`: bd turned its own off-machine
backup on because `.beads/config.yaml` carries a `sync.remote`, and it publishes
by pushing the branch. `git reflog show origin/<branch>` says `update by push`
against commits nobody pushed by hand.

The trigger is not the commit, which is what makes it hard to reason about. A
backup runs when the **bead database has changed** since the last one and the
`interval` (15m) has elapsed — and the push then carries every commit that
happens to exist at that moment. So a commit touching only source code can sit
local indefinitely, and then be published by an unrelated `bd close` twenty
minutes later. Both halves were observed: five commits show up as push targets
and each follows a bead write, while two source-only commits stayed local with
the interval long expired.

Documented rather than disabled. The backup is worth having — this project has
already lost a ledger to `docker compose down -v` — and a feature branch reaching
GitHub is not the failure. Being wrong about it is: two sessions of summaries
here described these commits as local and unpushed, confidently, which is not a
claim a reader can check by reading the code. So the rule is: **check `git
ls-remote`, do not infer.** If a commit must stay local, `git-push: false` under
`backup:` in `.beads/config.yaml` keeps the local backup and drops the push.

Related and easy to conflate: `.beads/backup/` is 1.6 MB of Dolt backup data and
is gitignored by bd's own `.beads/.gitignore`, so none of this bloats the repo.
`.beads/interactions.jsonl` — a per-machine field-change log bd writes beside the
ledger — is ignored from the root `.gitignore` instead, because bd generates
`.beads/.gitignore` and may rewrite it.
