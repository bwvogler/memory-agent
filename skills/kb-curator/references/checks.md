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
