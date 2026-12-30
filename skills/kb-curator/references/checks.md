# Table checks: what each code means and how to fix it

`mcp__tables__check` returns findings from code in the app, not from a prompt.
Each finding has a code, a subject (a table, a `table.column`, or a page and
the address it links to), a severity, and a stable title in `[brackets]` to
file it under. The same checks run on a table's own page in the Tables view,
where every one is listed and one that found nothing says "none".

Severity: a **problem** is wrong now, a **warning** will go wrong, a **note**
is worth a look. Fix a problem in the turn that caused it. For a note, ask
before changing data: the household may want it as it is.

Every change you make to a table is one `mcp__tables__run` call with its own
Undo, so a fix is safe to make and easy to take back.

## table-no-key

The table has no single-column primary key. Its rows cannot be edited by hand
in the Tables view and have no address to link to.

Fix: `ALTER TABLE <t> ADD COLUMN id bigint GENERATED ALWAYS AS IDENTITY
PRIMARY KEY`. Existing rows are numbered as the column is added.

## table-dead-link

A wiki page links to `/tables/<name>` or `/tables/<name>/<row>` and the table
or row is not there. The row was deleted, or the table was dropped or renamed.

Fix: edit the page. Point the link at the row or table that replaced it, or
remove the link and keep the words. If you cannot tell what it should point
at, file a task naming the page and the address; do not guess.

`mcp__tables__run` reports these in its own result when the change it just
made caused them. Fix them before the turn ends.

## table-empty-column

No row has a value in this column.

Fix: fill it in if the values are known. Otherwise ask whether the column is
still wanted, and drop it with `ALTER TABLE <t> DROP COLUMN <c>` only on a yes.

## table-text-numbers

A text column in which every value is a number, or every value is a date. It
sorts as text ("10" before "9") and cannot be added up.

Fix: `ALTER TABLE <t> ALTER COLUMN <c> TYPE numeric USING
replace(<c>, ',', '')::numeric`, or `TYPE date USING <c>::date`. If some
values would not convert, the statement fails and nothing changes: correct
those rows first, in the same call.

## table-orphan-reference

A column named like a pointer at another table (`thing_id`, with a table
`thing` or `things`) holds values that match no row there, and the link is
not declared, so nothing stopped it.

Fix: correct or clear the stray values, then declare the link in the same
call: `ALTER TABLE <t> ADD FOREIGN KEY (<c>) REFERENCES <other> (id)`. Ask
before clearing a value you cannot correct.

## table-duplicate-rows

Two or more rows are identical in every column but the key.

Fix: ask which to keep. Two presents for the same person at the same price
may be two presents.

## table-empty

The table has no rows, and no page or site uses it.

Fix: ask whether it is still wanted before `DROP TABLE`. A table made
yesterday for something that starts next week is fine.

## table-large

The table is past the size where copying every table before each change is
cheap. Changes still work and are still undoable; they get slower.

Fix: ask whether old rows can move out, for instance to a dated archive page
in the wiki. If the household wants them kept, say so in the task and leave
the table alone.

# Site checks

`mcp__sites__check` returns findings in the same shape, about public sites.
The tools that change a draft return the same findings for that draft, the
card a person publishes from shows them, and a site's page in the Sites view
lists every check.

None of these is what keeps a site safe: the database decides what a visitor
can reach and the browser confines the page. They catch a page that will not
work, and two patterns that make a published site less safe than it looks.

Fixing a site means a new draft and a new request to publish. You cannot
publish; say that the fix is waiting for a person.

## site-statement-broken

A published statement no longer runs against the tables as they are. Every
visitor's call to it fails. This should not happen through `mcp__tables__run`,
which refuses a change that would cause it; a hand edit or an undo can.

Fix: change the statement to match the tables with
`mcp__sites__set_statements` and propose a publish, or undo the table change.

## site-unknown-statement

The page calls `site.query` or `site.run` with a name that is not one of the
site's statements. That call fails for everyone.

Fix: add the statement, or change the page to call one that exists.

## site-unused-statement

A statement is in the list and the page never names it. It is access nobody
needs, and a person approving the site is asked to read it for nothing.

Fix: remove it with `mcp__sites__set_statements`, or use it.

## site-open-write

A write statement does not use `:visitor`. For an `UPDATE` or `DELETE` that
means any visitor can change any row the statement can match, including other
people's. For an `INSERT` it means nothing records who added the row.

Fix: add a condition such as `AND claimed_by = :visitor`, and store
`:visitor` when a row is added. If any visitor really should be able to
change any row (a shared tally), say so to the person before proposing, and
leave the finding standing.

## site-unsafe-html

The page uses `innerHTML`, `outerHTML`, `insertAdjacentHTML` or
`document.write`. If text from a row goes through one of them, a visitor's
text runs as script in the next visitor's browser and can act as them.

Fix: build elements with `createElement` and set `textContent`. The check
cannot tell whether the text came from a row, so it flags every use.

## site-outside-address

The page loads a file from another address, calls a server directly, has an
ordinary link to another site, or submits a form. The sandbox blocks all
four, so that part of the page does not work.

Fix: put styles, scripts and images in the page; read and write only through
`site.query` and `site.run`; open another site with `site.open(url)`.

## site-guessable-address

The site's address ends in a word someone chose, and its audience is anyone
with the link. A stranger who guesses the word can sign in and use it.

Fix: ask whether to limit it to named email addresses. That is chosen when
publishing, so it means a new request to publish.

## site-stale-draft

A newer design has been waiting weeks without being published. Visitors
still see the older one, and the household may think the change is live.

Fix: ask whether to publish it. If it was an experiment, restore the
published version as the draft from the site's page.

## site-unopened

The site has been public for two weeks and nobody has opened it.

Fix: ask whether the link was ever sent. If the site is not wanted, a person
can unpublish it from its page.
