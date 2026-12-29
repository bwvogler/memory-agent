# 0018 — A directory decides how it is displayed, and the spec is its own file

**Status:** accepted

## Context

A KB directory had almost no presence in the UI. Clicking one in the tree
toggled its disclosure triangle and, if it happened to hold a `SKILL.md` or
`GUIDE.md`, opened that one file; a directory with neither rendered nothing at
all. The files inside were a flat alphabetical list of labels in the sidebar.
There was no way to see `wiki/recipes/` as a table of cuisines and cook times,
or ADR 0011's deck as cards grouped by category with the undealt ones visible.

`GUIDE.md` was the only per-directory convention and it is prose for the
*agent* — "here is how to write a file in this directory". Nothing told the
renderer anything, and `bootstrap/skills/ingest/SKILL.md` asks the agent to
hand-maintain an `index.md` catalog in every source directory: a generated view,
written by hand, that goes stale the first turn that forgets.

Three facts, all measured against the real store during this change, decided
almost the whole design.

**Frontmatter is already parsed and structured in Postgres.** The backing table
carries `title`, `author`, `headers` (JSONB), `body` and `encoding` beside
`id`/`parent_id`/`filename`/`filetype`. `_PATHS_CTE` selected four of them and
nothing read the rest. So `holder: [brian, laura]` arrives as a JSON list, not
as a string to regex — there is **no YAML parser in this feature and no new
dependency**, which is the opposite of what the plan for it assumed.

**`headers` is full-replace on every write, and `body` is always replaced.**
Omitting a key removes it. A `view:` block living in `GUIDE.md`'s frontmatter —
or a fenced block in its body — would therefore be **silently deleted** by any
turn that rewrote that file's prose without repeating the block. That is the
same shape of data loss as `test_appending_to_a_kb_file_still_destroys_it`, and
it ruled out the two locations that otherwise looked most natural. It is also
the fact a plain reading of the design would have got wrong: putting config in
the file that already exists is the obvious move, and it is the one that loses
the config.

**`filetype` is `'directory'`, not `'dir'`.** The TigerFS reference documents
the latter. A children query filtering on the documented value matches nothing,
which renders as an empty workspace rather than as an error.

## Decision

**A directory may hold a `VIEW.md` whose frontmatter *is* a display spec.** It
controls the directory's generated index and the field header shown above each
page at that level.

Its own file, because that makes full-replace *correct* rather than dangerous:
the whole file is the spec, so rewriting it always rewrites the spec and there
is nothing to forget. Frontmatter rather than a fenced block or a `VIEW.json`,
because the store already parses it into `headers` and hands it back as data.
Nested under `view:` and `page:` keys rather than at the top level, because
`title`, `author` and `encoding` are routed to dedicated columns and a spec key
with one of those names would silently never arrive.

`GUIDE.md` is unchanged and keeps its job. Prose for the agent, config for the
renderer, one file each — so a turn revising the prose cannot break the
rendering.

**The spec is declarative, and this does not flip ADR 0016.** That ADR ends its
sanitizer section with *"This trade flips the moment raw HTML in wiki pages is
wanted as a feature."* It is not wanted. A spec names a layout from a fixed set
and a list of field names; `static/view.js` builds DOM nodes and assigns
`textContent`. No templates, no HTML, no expressions, and therefore no iframe
sandbox and no `postMessage` bridge.

`textContent` is not the whole defence, because the values are frontmatter an
agent may have written after reading a fetched page or an emailed document:

- A frontmatter **key** can be `__proto__`, `constructor` or `toString`, and an
  object-literal lookup returns a prototype or a function that `textContent`
  then prints. Every lookup built from untrusted keys goes through a `Map`.
- No `class`, `id` or `name` is ever derived from a group key or field name —
  `active`/`collapsed` collide with app.css, and an id collides with
  `getElementById('content'|'input'|'send')`.
- One `fmt()` bounds every value: 200 characters, C0/C1 controls and the bidi
  overrides stripped, nested objects dropped.
- **No field ever becomes an `href` or `src`.** The only link an index emits is
  built from the entry's own path. A field that could carry a URL is a phishing
  primitive in the pane the reader trusts most.
- `page.header` renders above the prose, so it is human-directed injection
  surface. The mitigation is shape, not escaping: always a labelled, muted chip,
  never a heading.

**There is no `filter`, and there should not be one.** A view may reorder and
group; it may never drop an entry. An index that omits files that exist makes a
liar of the one artifact whose value is "the wiki says what is there", and it
would be a hiding primitive an agent could write after ingesting a poisoned
page. `build_groups` sweeps anything it fails to place into the empty group
rather than losing it, and a test asserts the property directly.

**Sorting, grouping and normalising happen on the server.** All three pytest
tiers are Python and none executes the served JavaScript, so every decision
that can live on that side of the wire is one that gets tested by default. The
client paints. `app/kbview.py` is pure — dicts in, dataclasses out — which is
also what lets a browser check call `renderDirView` directly with hostile input
and assert on the DOM it built.

**Children come from a `parent_id` join, not a path prefix.** A
`LIKE $1 || '/%' AND path NOT LIKE $1 || '/%/%'` formulation works and is worse
three ways: `%` and `_` in a directory name are wildcards needing correct
escaping every time, it scans the materialised paths twice, and it silently
matches nothing at the workspace root where `path` is `''` and the pattern
degrades to `'/%'`. `_PATHS_CTE` also gained a depth bound — an unbounded
`WITH RECURSIVE` hangs on a cycle, and a directory endpoint makes that reachable
on an ordinary click rather than only at startup.

**Two routes, and the second one exists for a cost.** `GET /api/kb/dir` needs
no extra queries at all — `GUIDE.md` and `VIEW.md` are children of the
directory like any other file, so both arrive with the entries.
`GET /api/kb/spec` is the one-row subset, so that opening a *file* does not pay
for its directory's children. Bolting a `page` key onto `/api/kb/file` instead
would have put a second lookup on every tree click, which is the per-click cost
ADR 0016 split `_PATHS_CTE` to remove.

`/api/kb/file` did gain `fields`, and that is a wider select on a row it was
already fetching rather than a second lookup. It is load-bearing: without it a
file opened by **deep link** cannot tell "this value is empty" from "I was
never told", so it printed the spec's `empty_labels` — "Unfiled", "not timed
yet" — over data it simply did not have. Both halves looked correct on their
own; only a browser caught it.

**A bad spec never costs the reader the page.** `normalise` degrades to the
default view and returns a warning naming the problem, which renders in a box
above the entries. Nothing raises: the input is written by an agent and read by
someone who did not write it, and the person who can fix it is the one looking
at the page, not at a console.

**The vocabulary is taught through the image skill, not the bootstrap file.**
`_seed_tree` only replaces a bootstrap file whose *stored* hash still matches,
so any deployment where `wiki/GUIDE.md` was edited never receives new text, with
a log warning as the only trace. `skills/kb-curator/SKILL.md` ships in the image
and is offered every turn; it points at a new `references/directory-views.md`
holding the schema.

> **Amendment.** "Loads every turn" was false when this was written, and stayed
> false until a live probe measured it: no skill had ever loaded, because
> nothing made one discoverable. It is true now only because
> `agent._read_skills` names every skill and its path in the system prompt. The
> reasoning below — that the image skill is the reliable channel and the
> bootstrap file is not — survives intact, since the image tier still cannot be
> edited or hash-skipped. But it was resting on a mechanism that did not exist. `bootstrap/wiki/GUIDE.md` and the `AGENT_GUIDE.md` starter are
updated too, but nothing depends on them arriving.

A third channel was added after the fact, and it is a different kind of thing:
`bootstrap/skills/views/` is the *procedure*, where the reference is the
*vocabulary*. The reference is enough to change a view whose fields already
exist; giving a directory its first view is a survey, a decision made with the
human, and a backfill that rarely fits in one turn, and none of that was
written down anywhere. It is a seed rather than an image skill because a
household should be able to rewrite its own procedure, while the vocabulary
stays in the image where it cannot drift. `kb-curator` points at it, which is
what makes it reachable at all — a bootstrap skill is not routed.

## Consequences

`bootstrap/wiki/recipes/` now ships — a `VIEW.md`, a `GUIDE.md` and two
recipes. It is the feature's first-boot demo and the fixture the browser checks
need, since nothing previously seeded carried frontmatter at all. It also means
a fresh KB is no longer empty, which is a change in what "bootstrap" means here.

The wiki's frontmatter rule from ADR 0011 — *frontmatter when code will read
it, prose when only people will* — now has a second consumer and a real risk of
over-application. A directory of free prose should not grow frontmatter because
it could; the reference document says so explicitly.

A skill directory keeps opening its `SKILL.md` rather than a generated index.
The folder is one document plus its references, not a collection. `kb-1m7`
covers that surface separately.

Three pre-existing bugs were fixed in passing because the refactor exposed them:
`loadFiles()` no longer chooses the centre pane (which is why the ↻ button used
to navigate you away from what you were reading, and why opening one file
reloaded the whole tree); `popstate` no longer pushes the entry it just popped;
and a directory header now always carries `dataset.path`, where it was set only
when there was a file to open — leaving exactly the guide-less directories that
now gain a view unable to ever show as active.

Two rapid navigations could already race in `openKbFile`; the directory fetch is
heavier, so it would have lost more often. Every pane render now takes a
sequence token before its first `await` and gives up if the token moved on.

## What was rejected

**A `view:` key in `GUIDE.md`, and a fenced ```` ```view ```` block in its
body.** Both lose the spec to full-replace on the first prose rewrite. This was
the plan of record until the store was measured.

**A `VIEW.json` parsed with stdlib `json`.** The fallback if `headers` had
mangled nested structure. It did not: a container test writes a spec with
nested maps and a list through the real mount and reads it back with `fields`
order intact.

**PyYAML.** Unnecessary once `headers` is read as a column, and
`requirements.txt` argues at length that every dependency be floored, capped
and re-verified. Worth noting that `evolve._fields` refuses to parse YAML for a
reason that does *not* transfer — it compares two documents for byte-shape
equality and a parse would hide the reformatting it exists to notice.

**A `cards` layout.** A third CSS surface and a third failure mode in a 720px
column; `table` and `list` cover both real cases.

**Omitting subdirectories from `/api/kb/dir`.** Rejected during the build,
having initially been the plan. The client already builds the full tree from
`/api/kb/files`, so listing folders again duplicates a fact it holds and opens a
window where tree and index disagree — but the alternative is worse, and a
browser check is what showed it: `wiki/` rendered "Nothing here yet." over a
`recipes/` visible in the tree beside it. That is the same lie as a filter,
reached by omission rather than by design, and the no-filter rule above has no
force if the index quietly drops folders instead of files.

## Note on verification

The measurement came first and was the gate: `test_a_view_spec_survives_the_store`
and `test_rewriting_a_neighbour_does_not_erase_the_spec` were written and run
against the real mount before any renderer existed — the same move ADR 0016 made
with `test_the_path_the_ui_would_open_is_the_path_the_api_accepts`. Both stay in
the suite as the regression that catches a TigerFS upgrade changing its mind, as
does `test_the_store_speaks_yaml_1_2_and_does_not_coerce`, which contradicted the
assumption it was written to confirm: `no` stays `"no"` and `1:30` stays
`"1:30"`, so the reference document warns about no coercion footguns.

`tests/test_kbview.py` covers normalisation and grouping in the fast tier;
`tests/test_container.py` covers the routes against a real TigerFS table,
including a directory named `dir_probe%odd`, which is what stops anyone
reintroducing the prefix query.

Because no pytest tier executes the served JavaScript, the renderer was checked
with the `browser-test` skill against the real stack. Its purity is what made
those checks possible without a fixture: `renderDirView` was called directly
with `<script>` in a title, `<img onerror>` in a group key, `__proto__` in both
a label map and a field map, a 50 000-character value, a bidi override, a nested
object, and a `../../etc/passwd` path. No element was created, no global was
polluted, values were bounded at 200 characters, and the traversal path rendered
as text with no link at all. The collapse-toggle regression from `1fe5cff` was
re-asserted on the new directory-click path, and the boot-order change was
checked by reading the pane before and after the tree finished loading.

## Amendment: a third layout, and fields that are drawn rather than printed

`cards` joins `table` and `list` in `kbview.LAYOUTS`. It is the same spec read
a third way - title, optional excerpt, and `fields` as labelled rows, in a
responsive grid - so it adds no key and no new way for a spec to be wrong. It
exists because a table answers "compare them all" and a list answers "read
about each", and neither answers "pick one", which is what a household does
with recipes and with a deck of cards.

The set growing does not move the boundary this ADR drew. A layout is still a
name from a fixed set that selects fixed JS, and `cards` was added by a
reviewed, deployed change to the image, not by anything a spec can say. A copy
of `view.js` cached from before this change paints a `cards` directory as a
list, which is also what the server does with a layout it has never heard of.

Three things changed in how every layout draws a field, all in `static/view.js`:

- **A list value is one tag per item**, not a comma-joined run
  (`kbDisplayItems`). Cleaning, the 200-character bound and `value_labels`
  apply per item exactly as before, and a list is cut at twelve tags so one
  page's frontmatter cannot fill the index.
- **An `empty_labels` value is drawn as an absence** - muted and italic - so
  "not timed yet" stops looking like a time somebody entered.
- **A row, list item or card opens its entry wherever it is pressed.** The
  target is still `entry.path` through `kbSafePath` and nothing else; the title
  link remains the only focus stop, and a press that is selecting text or
  lands on the link is left alone. No field became a link.

The page header keeps the rule it was written under: a label and its value,
together, always muted, in one fixed card - never a heading, never anything a
value could style. It moved from a row of chips to the same labelled rows a
card uses, so a field reads the same in the index and on the page.

`counts` now shows the number as a badge beside the heading instead of `(n)`
inside it. No class is derived from a group key, a field name or a value; the
list in the hostile-input check below is the complete set.

Checklists gained a progress bar and a struck-through done state in
`wireChecklistCheckboxes`. Both are counted from the boxes on screen, which
are the boxes `kb.toggle_checkbox` counts; nothing is stored, and the write
path is unchanged.

### Note on verification

`test_every_known_layout_is_accepted_without_a_warning` covers the set in the
fast tier. The renderer was checked in Chromium against stubbed API responses,
not the real stack: `renderDirView` in `cards` and `renderPageHeader` were
called directly with `<script>` in a title, `<img onerror>` in a group key, a
value label and an excerpt, `__proto__` and `constructor` as field names, a
50 000-character value, a 500-item list, a nested object, a bidi override and
a `../../etc/passwd` path. No element was created, nothing was polluted, every
value was bounded at 200 characters, the traversal entry got no link and no
press target, and pressing the other card opened exactly its own path. The
fourteen classes present were all `kbview-*` literals. WebKit was not tested.

## Amendment: the tree and the root index leave two folders to the Skills view

This ADR says a view "may reorder and group; it may never drop an entry", and
that `/api/kb/dir` lists `dirs` because a `recipes/` visible in the tree and
absent from the index is the same lie reached by omission. This amendment
makes one exception to both, deliberately, and states the condition it stands
on.

**`skills/` and `retired-skills/` at the workspace root are no longer in the
file tree or in the root's index. They are read in the Skills view.** The
household asked for it: a skill is not a wiki page, the Skills view (the
amendment in ADR 0008) already listed every skill with its use and history,
and reading one meant leaving that view for a folder in the tree - while the
built-in `kb-curator` skill, whose instructions are on the image's disk, could
not be read anywhere. Two places to find a skill, one of them incomplete, was
worse than one.

The rule this ADR was protecting is "the wiki says what is there". An index
that hides files is acceptable only if what it hides is said somewhere a
person will look, completely. ADR 0024's Tasks view met that by counting what
each filter hides. This meets it differently:

1. **Every file under the two folders is listed in the Skills view.** A
   skill's page lists all of its files (`evolve.skill_files`: from the image,
   from `skills/<name>/` and from `retired-skills/<name>/`, each marked), and
   the list page has an "Other files" group for whatever belongs to no listed
   skill (`evolve.loose_skill_files`: `skills/GUIDE.md`, and anything in a
   directory with no `SKILL.md`). Both are built from `kb.sql_list_files`,
   the listing the tree is built from, and sorted into exactly those two
   places with no third outcome. That has to hold for any directory name
   the store will hold, not only the ones a reflection can make: the route
   once cut the requested name to 64 characters and stripped it, so a skill
   named with 70, or with a trailing space, had its files on neither page.
   The name is now used exactly as asked.
   `test_every_file_the_tree_stopped_showing_is_listed_in_the_skills_view`
   holds it, with a name both live and retired, a shadowed copy of a built-in
   skill and a loose file in each folder.
2. **Every such path still opens, in that view.** `skillsLocOf` in
   `static/app.js` says where a path under either folder goes, and
   `openKbPath`, `openKbFile` and `openKbDir` each ask it first, so a link in
   chat, an agent write followed into the pane, a search hit, a
   `/kb/skills/...` deep link and both chat cards arrive at the skill or the
   file rather than at nothing. `/api/kb/files` still returns every path as
   `files` (links are checked against it) and adds `tree`, the subset the
   tree draws.
3. **A listing that could not be read is said, not drawn as none.** `files`
   and `loose_files` are null with `files_error`, and the page says the files
   could not be listed. An empty list here would be this ADR's lie exactly.

It is two folders by name, at the root only (`kbview.SKILLS_VIEW_DIRS`), and
the split is made on the server so a test can hold it there: `wiki/skills/` is
an ordinary folder and stays in the tree. It is not a mechanism a spec can
reach - no `VIEW.md` key hides anything, and there is still no `filter`.

What this costs. The agent still works with these files by path, and a person
no longer sees those paths as a tree, so "open `skills/views/SKILL.md`" in a
reply reads as a path with no folder beside it; the link still works. The
listing is markdown only, as the tree always was, so a non-markdown file under
either folder is in neither place, as before. And `GET /api/kb/dir?path=skills`
still answers; nothing in the page asks it.

### Note on verification

Measured: the fast tier holds the three rules above and each was
mutation-checked (a loose file dropped, a non-skill directory dropped, the
retired folder not gathered, the requested name cut or stripped, the filter
widened to `wiki`, matched at any
depth, or applied below the root, an unread listing returned as empty, `files`
losing the hidden paths). The routing was run in headless Chromium against the
real `static/` with the API stubbed, desktop light and dark and a phone
profile: each of the doors in rule 2 was used and landed in the Skills view,
with the address bar corrected from `/kb/skills/...`. Not measured here: the
container test that checks the same completeness against the paths the real
store returns was written and left to CI.

## Amendment: a folder's icon is a name in a shipped set, and the picker writes one key in SQL

A folder may now say which icon it is drawn with: `view.icon` in its
`VIEW.md`, the name of a Material Symbols icon. The tree draws it on the
folder's row, the folder's page draws it before its name, and either one is a
button that opens a picker over the whole set.

**It is still a fixed set.** This ADR's rule is that a spec picks from what
the renderer knows and supplies nothing the renderer executes. 3,949 names is
a longer list than three layouts, and the same kind of thing: `icons.clean`
accepts a value only if it has the shape `[a-z0-9_]{1,64}` and is a key of
`static/vendor/material-symbols.json`, a file the image ships. The page looks
the name up in a `Map` and draws that file's path data with `createElementNS`.
No name becomes markup, a class, an id or a URL, and no path data comes from
the wiki. A value that is not a name is the plain folder and a warning on the
folder's page, and the rest of the spec is kept.

The set is generated, not hand-copied: `scripts/build_material_symbols.py`
packs a pinned `@material-symbols/svg-400`, checks npm's integrity hash,
checks each SVG is one path on the expected view box, and writes the names and
paths with the Apache 2.0 text beside them. Rounded, weight 400, because that
is what the page's own icons already were.

**The file is too large to be part of the page.** 2,816,171 bytes, 807,766
gzipped. So it is not in `index.html`, not in the service worker's shell
cache, and not requested until a folder that has an icon is drawn or the
picker is opened. The page names it by content hash, as it does its scripts,
and a route ahead of the `/static` mount answers exactly that URL with
`Cache-Control: public, max-age=31536000, immutable` and gzip. Any other `v`
gets `no-cache`, so an old page cannot pin new bytes under an old name. If it
does not arrive, every folder is the plain folder and the picker says the
icons could not be loaded, with a way to ask again. The picker is a modal
`<dialog>` holding a listbox that draws only the rows on screen.

**The picker's write is SQL.** `PUT /api/kb/icon` cannot rewrite `VIEW.md`
through the mount: `headers` is full-replace, the app has no YAML writer, and
a read-modify-write would race the agent. So `kb.set_dir_icon` runs one
statement against `tigerfs.memory`: `jsonb_set` on `{view,icon}`, `#-` to
clear, or an `INSERT` of a `VIEW.md` whose whole frontmatter is the icon when
the folder has none. No other key is read or sent. It is the first write this
app makes to the wiki's table other than through the mount, and it is outside
the turn system, as a ticked checkbox is: no savepoint of its own, no
conversation event, allowed while a turn runs. The path is resolved and
checked for containment first; the root and the two folders the Skills view
owns are refused.

What it costs. An icon pick is not logged anywhere a person can see and has
no undo but picking again; reverting an earlier turn undoes it without the
Revert prompt naming it. A `VIEW.md` whose `view:` is not a mapping is refused
(409) rather than repaired. And a spec can now be changed by something other
than a turn, so "the agent wrote this `VIEW.md`" is no longer the whole
history of one.

**The mount flattens nested frontmatter, and a revert stores the flattened
form.** Found while measuring the write. The mount renders a nested list or
mapping as quoted JSON text (`fields: '["serves","time"]'`), `false` as `f`,
and the string `"123"` as the number `123`. Reading a file through the mount
and writing it back stores exactly that, and `git reset --hard` does it to
every file a revert touches. Before this change a reverted `VIEW.md` was read
as one column named `["serves","time"]`. `kbview._unstringified` and `_flag`
now read a spec the same in either form, and a whole number is read as an
icon's digits. This is tolerance in the reader, for specs only. A page's own
list field (`holder: [a, b]`) restored by a revert is still a string, and
that is not fixed here.

### Note on verification

Measured, against TigerFS 0.7.0 (the pinned version) on a local Postgres 16,
with the app running against that mount and the container test's own
measurement driven over HTTP:

- A `jsonb_set` on `headers` is read back by the mount immediately, with every
  other `view:` and `page:` key and the body intact; `modified_at` moves by
  the table's trigger.
- A row inserted by SQL is served by the mount as an ordinary `VIEW.md`.
- A savepoint captures both - but the mount's `stat` trails an SQL write by
  about two seconds, so a savepoint taken sooner does not see the change and
  the next one does. Setting the file's time through the mount did not close
  the gap. The test polls rather than sleeps.
- `view:` with no value, `view: null` and `view: ~` are each stored as
  `{"view": null}`, a present key of type `null`, not a dropped one; the set
  statement treats that like an absent key, since the page reads it as the
  default view and it holds nothing to lose.
- `jsonb_set` returns its target unchanged, without error, when `view` is
  absent and when `view` is not an object. `ON CONFLICT` is refused on this
  table ("does not support deferrable unique constraints").
- The flattening above, and that a view reads identically after a revert.

Four mutants of the statements and the reader were run against that stack and
each failed the measurement (the write replacing the `view` block, a
non-mapping `view` not refused, clear dropping the block, flattened values not
parsed). The fast tier holds name validation, containment, the refusals and
how the file is served; 19 mutants there were killed and two were equivalent.
The page was run in headless Chromium against the real `static/` with the API
stubbed, desktop light and dark and a phone profile.

Not measured: the same test in the Docker stack is CI's to run
(`tests/test_folder_icon_store.py`); the local Postgres needed a `uuidv7()`
shim the image's database does not. No real browser cache was observed
honouring `immutable`, and no screen reader was used - the roles and names
were read from the DOM.
