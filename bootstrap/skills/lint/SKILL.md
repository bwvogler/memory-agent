---
name: lint
description: >
  Health-check the wiki for contradictions, orphan pages, stale claims, missing
  concept pages, broken cross-references and index drift, and file each finding
  as a bead. Use when asked to review, audit, clean up, tidy, or check the
  health of the knowledge base, when the wiki feels stale, or after a burst of
  ingest activity. Triggers include "review the wiki", "audit the KB", "clean
  this up", "is anything out of date", and "what needs fixing".
---

# Linting the wiki

Lint is a periodic health check. Run it when the wiki feels stale, after a
burst of ingest activity, or whenever the human asks for a review.

A lint pass finds more than one session can fix. That is expected and is why
findings become beads rather than a list in chat: the pass is only worth doing
if what it finds survives the conversation.

> This skill checks the *wiki*, not the task ledger.

## Check for dupes first

Load what is already filed, so a weekly lint does not refile the same six
findings every week:

```
mcp__tasks__list
  status: "open"
  full: true
```

If a finding is already there, leave it alone. If it is already there and now
worse or more urgent, raise the priority and add a note rather than filing a
second bead:

```
mcp__tasks__update
  id: "<id>"
  priority: 1
mcp__tasks__note
  id: "<id>"
  text: "Still present as of <date>; now also on X."
```

## What to check

Contradictions and near-duplicates are semantic, not lexical - two pages can
disagree without sharing a single word Grep would match on. Use
`mcp__wiki__search` for the concepts this audit is about and read the top
passages together before concluding a page is clean; it ranks by meaning as
well as wording, which is what a grep-only pass structurally cannot do.

**Contradictions.** Pages making conflicting claims about the same fact. Do not
silently pick a winner — file it, and include both page paths and
both claims in the description.

**Orphan pages.** Pages with no inbound links from other wiki pages. Orphans are
hard to discover and quietly forgotten.

**Stale claims.** Time-sensitive assertions that have likely expired:
predictions, "current" figures, in-progress statuses. File them; do not update
them without a source.

**Missing concept pages.** Concepts mentioned repeatedly across pages with no
page of their own.

**Missing cross-references.** Pages referencing an entity or concept that has
its own page without linking to it.

**`index.md` drift.** Every page listed in `index.md`, and every entry in
`index.md` pointing at a real file.

## Tables

If you have the `mcp__tables__check` tool, the household keeps tables as well
as pages. Call it once per lint pass. It is code, not judgement: it returns
each finding with a code, what is wrong, how to fix it, and a title in
`[brackets]`.

File one task per finding, using that bracketed title as the start of the
task's title so that next week's pass finds it under "Check for dupes first"
and does not file it again. What each code means and how to fix it is in
`kb-curator`'s `references/checks.md`.

A finding marked `problem` about a wiki link to a row that is gone is a
broken link like any other: fix it in this pass if the right target is
obvious, and close its task.

## Sites

If you have the `mcp__sites__check` tool, the household has public sites.
Call it once per lint pass and file one task per finding, the same way: the
bracketed title first. Do not fix a site in a lint pass. A fix is a new draft
that a person has to publish, so the task is what tells them.

## Filing findings

One bead per finding, not one per category. The description must stand alone
for a reader who has never seen this wiki:

```
mcp__tasks__add
  title: "wiki/notes/tea.md contradicts wiki/recipes/chai.md on steep time"
  description: "tea.md says 3 minutes, chai.md says 5. Both cite no source. Need to decide which is right and correct the other in place."
  priority: 2
```

Priorities: `1` for contradictions and broken links a reader would hit today,
`2` for orphans and missing cross-references, `3` for stale claims needing a
source, `4` for nice-to-have concept stubs.

Where one fix must precede another — a concept page must exist before other
pages can link to it — record it:

```
mcp__tasks__update
  id: "<blocked-id>"
  blocked_by: ["<blocker-id>"]
```

## Fixing

Filing is safe and needs no permission. *Changing the wiki* is a different
matter: for anything beyond an obviously correct fix (a broken link, a missing
index entry), confirm with the human first. Contradictions in particular are
for the human to resolve — you usually cannot tell which page is right.

If you do fix something in the same pass, close its bead with a reason.

## After a lint pass

Report a short summary grouped by category, with the bead IDs, and say how many
were new versus already known. Then append to `log.md`:
`## [YYYY-MM-DD] lint | <N> findings (<M> new)`.
