---
name: tables
description: >
  Design, create or restructure one of the household's tables - rows of the
  same few facts about many things, such as days that need childcare,
  presents, what was lent to whom, or a sign-up list. Use before creating a
  table, before adding, removing or retyping a column, and when a column
  should point at people, places or other things kept elsewhere. Triggers
  include "make a table for", "track these in a table", "add a column",
  "split this column", "restructure the table", "who is it for", "link this
  to the people table".
---

# Tables

A table is cheap to make and awkward to live with when its columns are wrong.
Most of this skill is about choosing columns. The tools are
`mcp__tables__list`, `query`, `run` and `check`; if you do not have them,
tables are not set up in this deployment. Say so and stop.

## Before creating one

1. **List what exists.** `mcp__tables__list`. Add to a table that already
   holds this kind of thing; do not start a second one beside it.
2. **Decide it is a table.** The same few facts about many things, which
   someone will sort, count or add up. A description, a decision or anything
   with a story is a wiki page.
3. **Look for rows to start with.** Search the wiki for a page that already
   lists these things. If one does, put its rows in the table and say where
   they came from. If you find none, say the table is empty.
4. **Ask when the shape is unclear, once.** One message with at most two
   questions, such as "one row per trip, or one per person per trip?". If the
   request already answers it, do not ask.

## Choosing columns

- **Every table:** `id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY`.
  Without it rows cannot be edited or linked to.
- **A real type for a real thing.** A day is `date`, a time `time`, an amount
  `numeric`, a yes or no `boolean`. Not text: text cannot be sorted or summed,
  and "3pm", "15:00" and "afternoon" end up in one column. Two times are two
  columns (`start_time`, `end_time`), not "9 to 5".
- **One fact per column.** "Ada and Ben" in one cell is two facts. So
  is "Mum, 07700 900123".
- **A value from a short fixed list** (a status, a kind) is `text NOT NULL`
  with a `CHECK (status IN ('idea', 'booked', 'done'))` and a default.
  Not free text, which grows a second spelling. Not an enum type: a type of
  its own is refused here.
- **Free text only for what is free:** a note, a reason, a name.
- **`NOT NULL` where a row means nothing without the value**, and nowhere
  else. An unknown is empty, never `'?'` or `'TBD'`.
- **No column for what a query can work out:** a total, a count, a weekday.

## A column that points at something

When a column says who or what or where - a person, a place, an item - and
that thing matters in more than one table or has a page in the wiki, do not
write its name into the cell.

- **Give the things their own small table.** `people (id, name)`,
  `places (id, name)`. Before making one, check `mcp__tables__list`: use
  the one that is there.
- **If some of them have a wiki page, add a `page` column** holding that
  page's path, empty for the ones without. Write the path as the wiki's
  links do, from the workspace root: `wiki/people/ada.md`. Not the absolute
  path you read the file by, which the Tables view shows as plain text
  instead of opening. Leave the column out while none of them has a page:
  the checks report a column no row fills.
- **One per row:** a column that refers to it.
  `person_id bigint REFERENCES people(id)`. The view shows the id, opens
  the row it names, and a person editing by hand types the id. Say so when
  you choose this shape, since they will see a number where a name was.
- **Several per row:** a link table with one row per pair.

  ```sql
  CREATE TABLE trip_people (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trip_id bigint NOT NULL REFERENCES trips(id),
    person_id bigint NOT NULL REFERENCES people(id),
    UNIQUE (trip_id, person_id)
  );
  ```

  No `ON DELETE CASCADE`: a row deleted by hand in the Tables view is
  undone alone, and rows a cascade removed with it would not come back. To
  delete a row that has links, delete its link rows first, in the same
  change.

  The view shows a link table as a table of its own, which is clumsy to
  edit by hand. So:
- **When the list is two or three and will not grow** (the children of this
  household), one `boolean NOT NULL DEFAULT false` column each is the better
  shape. Say that you chose it and why.
- **Do not key on a wiki path.** A page that is renamed or moved breaks
  every cell that names it. A path belongs in one place, the `page` column
  of the thing's own row. A one-off pointer, such as a "notes" column that
  opens a page, is fine.
- **Do not use an array column** for this. Nothing keeps its entries valid
  and the view shows it as text.

To fill a table of things from a wiki folder, read the folder and insert one
row per page, with its path in `page` in that form. Say how many you added.

## Restructuring a table that has rows

One `mcp__tables__run` call, so it is one change with one Undo:

1. Add the new column or table.
2. `UPDATE` or `INSERT ... SELECT` it from the old data.
3. Add the `NOT NULL` or `CHECK` the new column needs, now that it is full.
4. Drop the old column.

Before it, query the distinct values of the old column
(`SELECT who, count(*) FROM trips GROUP BY 1`), so you know every
spelling the `UPDATE` has to handle. After it, say how many rows were
changed and name any value you could not place. Do not guess one: leave it
empty and say so.

If the result names wiki pages whose links broke, fix them in the same turn.
If the change is refused because a published site reads the table, the
`sites` skill says what to do.

## After

Say in a sentence or two what the table holds and link to it as
`[trips](/tables/trips)`. Name any choice the household may
want different. Do not list every column and its type.
