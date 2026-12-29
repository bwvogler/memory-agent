# 0016 — One page, three panes

**Status:** accepted

## Context

`/` was the chat and `/kb` was the wiki, joined by two plain anchors. Nothing
was shared between them — the theme tokens, the header bar, the centred-column
idiom were all duplicated, and had already diverged: `kb.html` carried a
`* { margin:0; padding:0 }` reset and a `--sidebar` token `index.html` never
had. That divergence was cosmetic. The real cost was that **navigating lost
the conversation** — `sessionId` lived in a JS variable, so clicking
"Knowledge Base →" ended the session, and the wiki is the thing you most want
open *while* talking to the agent, because the agent is writing it as you
talk. A turn would say "I've updated your recipes index" and the only way to
look was to leave.

Three facts turned "merge two pages" into more than a layout change.

**The SSE stream didn't carry the path a write touched.** `tool_use`'s
`detail` (`interact.describe_tool_input`) is a 200-char display string with
only `config.kb_mount` stripped, and `tool_result` carries `{id, name, ok,
detail}` — no path at all. Neither is enough to know *what to open* when the
agent writes a KB file.

**No route could read a file back out of `$WORK_DIR`.** An uploaded document
lands at `$WORK_DIR/{slug}/uploads/{turn_id}/{name}` (`kb.resolve_upload_path`)
and stays there — grep for `FileResponse`/`StaticFiles` across `app/` found
only the two static pages and the `/static` mount. A centre pane that shows
uploads needed a new route, over a directory that also holds the bead ledger.

**The renderer had no sanitizer.** `kb.html`'s vendored `marked` overrides
`html({text:e}){return e}` — raw HTML in a wiki page already executes today.
That was tolerable while the only content source was the KB. It stops being
tolerable once the same `innerHTML` call also renders an uploaded document,
because uploads are exactly "a document someone sent you" — attacker-supplied
by construction.

## Decision

One document, `static/index.html`, served at `/`, `/kb` and `/kb/{path:path}`
(`app/main.py`'s `index()`). Left pane: the KB tree, carried over from
`kb.html` mostly unchanged. Centre pane: a renderer for KB articles, agent
writes, and uploads. Right pane: chat, carried over from the old `index.html`.
Drag-resizable gutters, widths in `localStorage`. Assets split into
`static/app.css`, `static/app.js`, `static/vendor/marked.min.js` — the
`/static` mount already existed and was unreferenced.

**A pure sibling to `describe_tool_input`, not a new event kind.**
`interact.describe_tool_target(name, tool_input)` strips
`f"{kb_mount}/{WORKSPACE_NAME}/"` (not just the mount — API paths are rooted
at `$KB_MOUNT/memory`, confirmed against a real TigerFS table by
`test_the_path_the_ui_would_open_is_the_path_the_api_accepts`, a container
test written specifically to gate this assumption before any UI was built) and
returns `{"kind": "kb", "path": ...}` for `Write`/`Edit`/`MultiEdit`/
`NotebookEdit`, `{}` otherwise. `Read` is excluded on purpose — following every
read would flicker the pane through the corpus while the agent researches.
Added as a `target` key on the existing `tool_use` payload rather than a
second kind, because it still needs the same id-correlation with `tool_result`
to know the write succeeded, and a `kb_write` event would just be that
correlation with extra steps. The client stashes `target` by tool id and
navigates only on a matching `tool_result` with `ok: true` — `tool_use` fires
*before* the tool runs, and a failed `Write` must not move the pane.

**`GET /api/uploads/{turn_id}/{name}`, ownership proven by path, not by
Turn.** The slug comes from the verified `Identity` and never appears in the
URL, so no caller can name another user's directory — stronger than a
`turn.user_email` check, which would also 404 a valid file once the
in-process, 200-turn-bounded `Registry` evicts it. `turn_id` is checked
against `\A[0-9a-f]{32}\Z` *before* touching the filesystem, and
`uploads_dir_for`/`scratch_dir_for` grew a `create=False` path
(`kb.upload_path_for_read`): without it a GET on a URL-supplied `turn_id`
would `mkdir(parents=True)` on the volume, and `resolve_upload_path`'s
containment check would pass regardless, because the escape already happened
one call up. Only `uploads/` is servable — never arbitrary scratch, which also
holds the bead ledger.

**Content-type from an allowlist, never `mimetypes.guess_type`.** `.md/.txt/
.csv/.json` as `text/plain`, images as their real type, everything else
`application/octet-stream` plus `Content-Disposition: attachment` and
`X-Content-Type-Options: nosniff`. `text/html` and `image/svg+xml` are
deliberately absent — both are scripting contexts on an origin that can also
`POST /api/turns`.

**One event carries the attachment, appended before `spawn`, cleared only on
an authoritative `done`/`failed`.** `GET /api/turns/{id}/events` replays from
`Last-Event-ID`, and a fresh `EventSource` (no id of its own) replays from
zero — so a page **reload** during a turn just needs the browser to ask for
the same turn id again for the whole transcript, including the attachment
chip, to reappear. That only works if the persisted turn id
(`localStorage`) survives the reload, and the first cut of this got it
backwards: `finish()` cleared the marker from a shared code path that
`es.onerror` also called, and a reload closes the `EventSource` exactly the
way a dead connection does — closing the tab fires `onerror` synchronously in
the *dying* document, before the reloaded page's `boot()` ever runs. Confirmed
live: a Playwright reload mid-turn showed `send.textContent === 'Send'` and no
resumed chip, and the server log showed exactly one `GET .../events` instead
of two. The fix: the marker is removed only inside the `done`/`failed`
listeners. `onerror` on a *resuming* stream instead confirms via
`GET /api/turns/{id}` before clearing it, so a genuinely-gone turn (the
Registry's eviction, or a stale id) doesn't loop forever, while an ordinary
reload — or any other transient drop — leaves the marker alone and
self-heals the next time a real terminal event arrives. Verified against the
real dev stack: a reload mid-turn re-opened the SSE stream, replayed the
attachment event, and a click on the resumed chip fetched real bytes from
`/api/uploads/...` (no local blob survives a reload).

**Sanitize at the parser, not a sandboxed iframe.** `marked.use({renderer:
{html: ({text}) => escapeHtml(text)}})` removes the raw-HTML vector, and a
post-parse pass drops any `href`/`src` whose scheme isn't `http:`, `https:`,
or `mailto:` (`marked`'s own `encodeURI` does not stop `javascript:` or
`data:text/html`). The threat model is not "who reads this app" but "what did
the agent ingest": `WebFetch`, the Gmail catalog entry, and an upload
explicitly described as "a document someone sent" are all laundered
attacker content, and script executing on this origin is not a stolen cookie —
it's a confused deputy holding an agent with `acceptEdits` over the wiki and
`Bash(bd:*)`, that can answer its own permission prompt at
`POST /api/turns/{id}/permission`. An iframe sandbox is the stronger control
and was rejected on cost: the centre pane needs same-page link handling,
chat-driven navigation, and the theme's CSS custom properties, none of which
survive `sandbox` without `allow-same-origin` and a `postMessage` bridge for
every interaction. **This trade flips the moment raw HTML in wiki pages is
wanted as a feature.**

**`/` becomes authenticated.** It was harmless open while it was an empty
shell whose every fetch was itself authenticated. Once `/` *is* the wiki, an
open shell that 403s its own tree fetch is worse than the Access login
redirect it gets instead — and Access only issues that redirect for a request
it protects. `fly.toml` probes `/healthz`, not `/`.

**`sql_read_file` stopped fetching the whole corpus per click.** It re-ran
the full recursive CTE — `path` *and* `body*, for every `.md` file — to find
one row. Split into `_PATHS_CTE`; the listing query drops `body` entirely
(never used it) and the read query gained a `WHERE path = $1`. In scope
because the merge multiplies the call rate: every tree click, every agent
write, every deep link.

## Consequences

Uploads only render inline for a fixed set of safe types; everything else is
an opaque download, by the same allowlist that sets the response header — a
PDF or spreadsheet attachment is never previewed, only downloadable.

A reload during a turn cannot reconstruct the user's own message text or
images — nothing on the event stream carries them, only `turn.prompt`
(internal, unexposed) does. Only the attachment chip survives, as a
synthetic "you" bubble built purely from the replayed event. Good enough to
keep the upload clickable; not a general transcript-durability fix.

`Identity.slug`'s collisions (`a.b@x`, `a_b@x`, `a+b@x` all fold to the same
directory) are now load-bearing for a *read* as well as scratch/beads/KB, all
of which already shared this property. Bounded by ADR 0005's allowlist and an
unguessable 32-hex `turn_id`; not fixed here — a collision-free slug would be
a data migration on an unreplicated volume, filed as a bead instead.

`static/kb.html` is deleted; nothing references it.

## What was rejected

**Re-fetching the tree and diffing it to find what changed.** The listing has
no sizes or mtimes, so an *edit* to an existing file — the common case — is
invisible to a diff.

**A `Turn.files` field for attachments.** Would be a second copy of a fact
`turn.prompt` already carries via `_attachment_note`, and the event stream
already has to name the file for the reload case regardless.

**Auto-opening the centre pane for a file the user just uploaded.** You
already know what you attached; only a file the *agent* wrote is news. The
chip is a link, not a push, for exactly one caller: a successful
`tool_use`/`tool_result` pair.

## Amendment: the three panes had never been tried below 772px

The layout above has always been a flex row with per-pane `min-width`s and no
width-based media query anywhere in `app.css`. Summed, the floors are 772px
(`nav` 160 + gutter 6 + `main` 280 + gutter 6 + `aside#chat` 320) — below that
the row simply overflows, and `.layout { overflow: hidden }` clips it rather
than scrolling. A phone cannot show this layout at all, there was no way to
collapse a pane at any width, and `body { height: 100vh }` does not shrink
when a virtual keyboard opens, so the composer ends up behind it.

**Desktop: two header buttons, not a third control per gutter.** `#toggle-tree`
and `#toggle-chat` flip a `.no-tree`/`.no-chat` class on `.layout`, persisted in
`localStorage` beside the existing width keys — collapsing preserves the
dragged width, so restoring returns the pane to exactly where it was. A
per-gutter chevron was the other option considered; a header button is
reachable without first finding the 6px gutter, and doubles as the mobile tab
strip's visual idiom.

**Mobile: CSS scroll-snap, not a touch gesture handler.** Below 820px (chosen
because it clears the 772px floor with margin), `.layout` becomes a
horizontally-snapping track with each pane at `100%` width, and the desktop
gutters are hidden — dragging a 6px target with a finger was never going to
work anyway. This gets momentum, rubber-banding and accessibility for free,
and there is nothing to conflict with the tree's own vertical scrolling. A
tab strip (`.pane-tabs`) drives the same `scrollIntoView`, and boot() lands on
the chat pane rather than the tree, since chat is what you opened the app for.

**The auto-navigate-on-write behavior needed a signal once its target pane
could be off-screen.** A successful KB write moves the centre pane
(`interact.describe_tool_target`, above). On the mobile carousel that pane is
one swipe away, so silently not-navigating would be the identical failure ADR
0018 later named for `dirs`: a lie by omission rather than by design. A dot on
the Article tab (cleared when that pane becomes active) says "this changed"
without the disruptive jump — the same tradeoff `openInPane` already made for
uploads at 0016's "What was rejected."

**`visualViewport`, on top of `100dvh`, because `dvh` alone doesn't move for a
keyboard on iOS.** `dvh` tracks the *browser chrome* (address bar
showing/hiding); it does not shrink for a virtual keyboard, which is a
different visual-viewport event entirely. `app.js` writes the measured
`visualViewport.height` into `--app-h`, which `body`'s height cascade prefers
over `dvh` once set. The companion fix — `window.scrollTo(0, 0)` on every
`resize`/`scroll` of the visual viewport — undoes an iOS quirk where focusing
the field scrolls the *outer* (layout) viewport to reveal it, which is pure
damage on top of an app that is already sized to the visual one.

**Enter sends only where `pointer: fine` matches, read live rather than
cached.** A touch keyboard has no easy Shift+Enter, so Enter has to stay a
plain newline there or composing more than one line becomes a fight with the
Send button. The media query is checked at keydown time, not memoized at
boot, so a tablet that gains a keyboard mid-session starts behaving like a
desktop immediately, and a device that loses one falls back just as fast.

### Note on verification

The 772px floor was computed from the CSS constants, not observed — nothing
in this deployment had run below 1280×900 before. The behaviors above were
each confirmed live against the isolated `browser-test` stack: a Playwright
context toggling `#toggle-tree` and reloading, to prove the collapsed state
and the restored width both survive a reload; a 390×844 context confirming
`boot()` lands on the chat pane and the composer's bounding box stays fully
inside the viewport; a `pointer: fine` versus `has_touch`/`is_mobile` context
pair confirming Enter submits on one and inserts a newline on the other,
routed through the real submit handler (a stubbed `409` on the messages route
proved the request was — or wasn't — actually sent, rather than trusting the
textarea's contents alone).

## Amendment: the transcript was never actually chronological

Every event kind shared one monotonic seq counter server-side
(`Conversation.append`), and `_render_stream` was already emitting a `tool_use`
at `content_block_start` — before the tool ran — specifically so it would
interleave correctly with the surrounding text deltas
(`app/agent.py`'s `_render_stream`). None of that mattered: the client
flattened it into two segregated columns. `addMessage` built one
`div.body` at a fixed position in the turn's wrapper, and every stretch of
assistant prose for the *entire* turn appended into that same node; every
tool call, thought, subagent box and todo list was inserted as a later
sibling of it. The shape was always "all prose, then all activity, then the
spinner" — so a turn's actual final answer sat at the *top*, above however
much tool activity followed it, and reading it meant scrolling up past a
transcript that had already finished.

**The fix reifies "which block is currently receiving content" as state,
instead of assuming it's always the one div `addMessage` built.**
`turnUI.currentBody` and `turnUI.currentActivity` are mutually exclusive:
opening one closes the other. `appendText` opens a fresh `div.body` — inserted
immediately before the turn's spinner, i.e. after everything that has
happened so far — whenever `currentBody` is null; `activitySteps()` opens a
fresh `details.activity` the same way whenever `currentActivity` is null.
Tool lines, thinking, subagent boxes and todo updates all route into whichever
run is currently open (`insert`); prose always lands in whichever body is
currently open (`appendText`). The result is a true chronological sequence of
blocks, with consecutive activity folded into one collapsed, click-to-expand
run rather than left as bare siblings — a middle ground between "everything
interleaved and noisy" and "everything at the end and wrong."

**Two things stay turn-scoped rather than per-run, deliberately.**
`toolLines`/`toolTargets` (a `tool_result` can arrive long after the run that
started it closed, and still has to find its line) and `agents` (a subagent's
box must stay reachable by key across however many runs the turn ends up
split into, since its own events don't line up with run boundaries).
`thought` and `todos`, by contrast, reset to null on every new run — thinking
or a plan update that resumes after a stretch of prose is a new visible run,
not a silent backfill of one already closed and gone from view.

**`ask` and `permission` are the two kinds that bypass the run entirely.**
Both need a click to resolve, and collapsing either behind a `<details>`
risked a turn silently stalled on a question nobody saw. `insertTop` places
them as top-level siblings and closes whatever run was open, so the tool call
that follows starts a visibly new one rather than reopening the old.

**A failed step forces its whole run open.** `.tool.failed` already existed
so a failure wouldn't look like success on the line itself; folding lines into
a collapsed run made that insufficient on its own; `tool_result` now also
marks the enclosing `details.activity` `.failed` and sets `.open = true` when
`ok` is false, so a failure is visible without anyone expanding anything.

### Note on verification

Confirmed live, not just read from the diff: a Playwright page drove the
real, unmodified `wireStreamHandlers` (a classic, non-module script, so its
top-level `function`/`let` bindings are reachable from `page.evaluate` without
any export) with a synthetic event sequence — prose, a successful tool call,
a failing one, more prose — and asserted the resulting DOM order directly:
`body → details.activity.failed[open] → body`, the final answer last. A
second sequence confirmed a `permission` event lands as a top-level sibling
and that the tool call following it opens a new, separate run rather than
reappending to the one the permission request interrupted.

## Amendment: the page is Material 3 now, as tokens rather than as a library

The UI worked and looked like a prototype: one flat off-white, a hairline
border around everything, a system font, and emoji standing in for icons
(`📎`, `↻`, `+ New`). The ask was Material Design 3, using the
`hamen/material-3-skill` skill, vendored unmodified at
`.claude/skills/material-3/`.

**Material 3 here is a token block and nothing else.** The skill is
Compose-first and says so; for the web it offers `@material/web` custom
elements or "MD3 token values as CSS custom properties (no `<md-*>`
elements)". The second is the one that fits, and the reasons are this
repository's rather than taste:

1. **There is no build step**, and `@material/web` is distributed as bare
   module imports that need a bundler. Adding one to ship a restyle is the
   decisive cost.
2. The library is in maintenance mode and M3 Expressive is not implemented on
   the web at all, so the dependency would buy less than its name suggests.
3. Every renderer on this page builds DOM with `textContent` for the reasons
   in the Decision above. Custom elements with their own shadow DOM and
   slotted content are a second rendering model to hold to that standard.

So `static/app.css` opens with `--md-sys-color-*`, `--md-sys-typescale-*`,
`--md-sys-shape-corner-*` and motion tokens, and everything below it is plain
selectors on the HTML that was already there. The old nine ad-hoc variables
(`--bg`, `--panel`, `--line`, ...) are gone.

**The scheme is generated, not chosen.** Light and dark are `SchemeTonalSpot`
from one sage seed (`#5E8C61`), produced once with
`@material/material-color-utilities` and pasted in; the generator is not
shipped. To change the colour, regenerate both blocks from a new seed —
hand-tuning one role is how an `on-` pair drifts out of contrast in the scheme
nobody was looking at.

Depth is tonal, with no shadow anywhere: the body is `surface-container`, the
article and chat panes are rounded `surface` cards on it, and the tree sits on
the floor directly. The gutters between them survived as the gap between two
cards, with the always-visible handle the first amendment argued for redrawn
as a pill carrying the same directional chevron.

**Two assets are self-hosted, and neither could have been a CDN link.**
Roboto Flex is one 35 KB file (Latin subset, weight axis only) in
`static/vendor/`, listed in `sw.js`'s `SHELL_ASSETS`. The app is private
behind Cloudflare Access and installable offline; a Google Fonts request would
be a third-party call on every load and a hole in the shell cache. Icons are
fourteen Material Symbols as path data in `app.js`'s `ICONS`, built by
`icon()` with `createElementNS` — the Symbols font is megabytes, and an inline
`<svg>` assembled as a string would have been the first `innerHTML` of
non-markdown content in the file.

**On a phone the tab strip moved from the header to a navigation bar at the
bottom**, which is where M3 puts three destinations and where a thumb is. It
is the same `.pane-tabs` element with the same `data-pane` buttons, so the
carousel logic from the first amendment is untouched; the unseen-change dot
became a badge on the Article icon. The bar hides while a keyboard is open —
from `visualViewport`, as a `keyboard-open` class, and deliberately not from
`:focus`: a tap on Send blurs the textarea on Android, and a bar that
reappeared on that blur would move Send out from under the finger mid-tap.

Chat messages are bubbles now — yours right-aligned on `primary-container`,
another household member's on `secondary-container` under their name, the
agent's on `surface-container-high` — which replaces the dashed border that
used to be the only thing telling a person from the agent.

### What it found

**A thought or a plan that opened an activity run threw, and lost its text.**
`thinkingInto()` assigned `turnUI.thought` and then called `insert()`; when
that was the first step of a new run, `insert()` opened the run, and opening a
run resets `turnUI.thought` to `null` — so the next line dereferenced it. The
`todo` handler had the identical shape. Both now assign after `insert()`. This
predates the redesign and was found only because the check below replays a
`thinking` event directly after prose.

**`#content` is itself a `.prose`**, so `.prose ul` and `.prose table`
out-rank the single-class `.kbview-*` rules despite the comment in `app.css`
saying the directory index is "a sibling of .prose, never a child of it". The
sub-directory list had been indented by a rule it never wanted since ADR 0018.
The index's own rules are now scoped under `.kbview` to win.

**A `hidden` attribute loses to an author `display`.** The Stop button is
toggled with `hidden` and became `display: inline-flex` in this pass, which
would have shown it permanently. `[hidden] { display: none !important }` is
now global.

### Note on verification

Measured in a browser, but **not against the running app**: the image does
not build in the sandbox this was written in (the Dockerfile's Node download
fails TLS behind its proxy), so the `browser-test` stack never came up.
Instead Playwright served the real, unmodified `static/` files and stubbed
every `/api/*` route, including a scripted conversation event stream. What
that covers: desktop Chromium and a Pixel 6 Pro profile, each in light and
dark; no console errors; no request leaving the origin; the font actually
loading (`document.fonts.check`); a gutter click collapsing the chat pane;
search results; 48px touch targets and a 16px composer on the phone profile;
and the navigation bar hiding under `keyboard-open`.

What it does not cover: WebKit (not installed there, so no iPhone profile),
a real on-screen keyboard, and anything about the server. No Python changed.

Contrast was computed rather than eyeballed, for every `on-`/container pair
the stylesheet uses, in both schemes: every text pair clears 4.5:1 and the
lowest value overall is `outline` on `surface` at 4.28:1, against the 3:1 a
non-text boundary needs.

## Amendment: the left pane is the wiki, and what is outside it is said

Once skills left the tree (the second amendment in ADR 0018), the left pane
held one collapsible `wiki` row under the title "Files", and nothing beside
it. Every visit began by opening that row. The pane was the wiki in all but
name, behind one click that did nothing but confirm it.

**The pane is titled "Wiki", `wiki/`'s children are its top level, and the
`wiki` row is not drawn.** The title is a button that opens the wiki's own
front page (`openKbDir('wiki')`: its `GUIDE.md` and its index), which is what
the row's label opened, and it carries the active highlight when that page is
showing. Paths do not change: a row is still `wiki/recipes/soup.md`, so deep
links, chat links, `expandAncestors` and the highlight work as before. The
agent guide sits beside `wiki/`, not in it, so it has its own icon button in
the pane's header rather than being the title's target. On a phone the
navigation bar's first item is "Wiki" with the book icon.

Flattening is exactly the kind of change that breaks ADR 0018's rule quietly:
a page at the top of the workspace, beside `wiki/`, would have no row and
nobody would have decided that. So **every listed path has exactly one of four
places, and the server says which** (`kbview.place`):

1. `wiki` - under `wiki/`, drawn in the tree.
2. `outside` - anything else, drawn under a muted "Outside the wiki" heading
   at the bottom of the pane, which is absent when there is nothing to put
   under it.
3. `skills` - under the two folders the Skills view owns.
4. `guide` - `AGENT_GUIDE.md` at the top level, opened by its button.

`outside` is the fallthrough, so a path nothing else claims is drawn there and
not dropped. The match on `wiki` is the whole first path component, compared
case-sensitively: `Wiki/`, `wikis/`, `wiki /` and a page called `wiki.md` are
outside. `GET /api/kb/files` returns `tree` as `{wiki, outside}`; it was one
list. A page from before this change, meeting that, falls back to deriving
its tree from `files`, which that page already did for a server older than
itself, and the new page does the equivalent for a server that still sends a
list.

Three smaller things the flattening forced.

- **A knowledge base with no `wiki/` says so.** The pane reads "The wiki is
  empty." above whatever is outside it, and the title's page says the same
  instead of "Failed to load" - only for `wiki`, and only on the server's
  404, which means exactly "no such folder". Any other failure is still drawn
  as a failure with its reason.
- **Files that describe a folder were hidden as rows because the folder's own
  row opens them.** At the top of the wiki that row is now the title, which
  covers `GUIDE.md` and `VIEW.md` (opening either opens the folder). At the
  top of the outside group no row exists, so a top-level `GUIDE.md`, `VIEW.md`
  or `SKILL.md` is drawn like any other file. Before this they had no row
  anywhere, which nobody had noticed.
- **The tree is built with `Map`s.** It was a plain object keyed by folder
  name, where a folder called `constructor` found `Object` already there and
  one called `__proto__` set a prototype instead of a key; both lost their
  rows. Folder names now come from anywhere in the workspace's top level, so
  this stopped being theoretical. Un-nesting a skill's `references/` also no
  longer replaces a sibling folder of the same name.

What this costs. The workspace root's own index (`/kb/`, which is also what
the centre pane shows on a fresh visit) is no longer reachable from the tree;
it was not before either, since the old title opened the agent guide as a
file. And "outside" is decided from the markdown listing, as the tree always
was: a non-markdown file at the top level is in no list, as before.

### Note on verification

Measured: `tests/test_wiki_pane.py` holds the exactly-one-place rule over a
listing with awkward top-level names (300 characters, spaces, `%?#`, dots,
non-ASCII, `__proto__`, near-misses of `wiki`, `skills` and the guide), the
no-`wiki/` case and the route's shape; ten mutants were each killed (the
outside list dropped, top-level files dropped, `wiki` matched by prefix, by
case or after a strip, the guide matched at any depth, the route sending one
list or a shortened `files`). The page was run in headless Chromium against
the real `static/` with `/api/kb/*` answered by the real route functions over
an in-memory wiki, desktop light and dark and a phone profile: every path the
server put in either list had a row or was one of the folder-describing files
above, the title, guide button, deep links, chat links and oddly named
outside folders opened and highlighted, the group was absent with nothing
outside, and an old server's two shapes drew the same rows. Not measured
here: the container test's check of the split against the real store's paths
was written and left to CI.
