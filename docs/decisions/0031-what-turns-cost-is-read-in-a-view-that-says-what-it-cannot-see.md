# 0031 — What turns cost is read in a view, and the view says what it cannot see

**Status:** accepted

## Context

The ledger has recorded what every turn cost since ADR 0022, and the only way
to read it was `GET /api/costs`: a fixed table by week and kind, as JSON. It
answered "how much" and nothing about where. Whether conversations resume
inside the prompt cache's hour, which chats cost the most, how much goes on
turns that were then reverted - each was a query someone had to write, and
nobody did.

Nobody reading rows is also how a defect in that ledger lasted a fortnight.
Every turn of a conversation after its first was recorded at its whole
session's running total (the amendment in ADR 0022), so the ledger summed to
$41 where the turns had cost $14. One turn of one model round and 953 output
tokens stood at $2.88, and no screen showed it to anyone.

The household asked for a dashboard "with all the knobs necessary to see
where problems are".

## Decision

**A fourth section, Costs, beside Tasks, Skills and Schedules** (`/costs`),
drawn by `static/costs.js` from one endpoint, `GET /api/costs/explore`.
`/api/costs` is left as it is; the live tier reads it.

- **The rows are read once and the arithmetic is Python.**
  `PostgresSessionStore.cost_rows` returns one row per recorded turn in the
  range and the equal range before it; `app/costview.py` (pure, like
  `kbview.py` and `taskview.py`) filters, groups, sums and runs the checks.
  All three pytest tiers are Python and none runs the served JavaScript, so
  this is where a sum is tested. It also means nothing from the query string
  reaches SQL except two timestamps, as parameters: a grouping is a branch in
  Python, never a column name in a statement.
- **The knobs** are the period (7, 30, 90 days, all, or two dates), bars by
  day or week, what to split by (kind, model, person, chat, skill read, how
  it ended, effort), and four filters (kind, model, person, how it ended).
  Which measure the chart draws - spend, tokens, model rounds, turns - is the
  page's own, since every measure is in the response.
- **Unknown is not zero.** A turn with no cost is counted and never priced:
  every sum is beside a `costed`, a median is over the costed turns, and "No
  cost recorded" is one of the checks.
- **A filter says how many turns it hides,** the rule the Tasks view keeps
  (ADR 0024): `total` beside `shown`, above every figure the filter changed,
  with one button that removes it.
- **Nine checks, always listed.** Cold resumes (a turn that started over an
  hour after the last in its chat, so the history was written to cache
  again), low cache hit on a warm resume, round-heavy turns, turns that did
  not end `ok`, reflection, scheduled runs, spend on a model other than the
  turn's main one, turns with no cost, and cost out of line with tokens. A
  check that found nothing says "none": an absent check and a clean one must
  not look alike.
- **No price table, and one set of ratios.** Dollars are the CLI's. The last
  check needs to know what a turn's tokens *ought* to cost relative to each
  other, so `costview.WEIGHTS` holds four ratios (a cache read is a tenth of
  an input token, a write to the hour's cache twice, output five times).
  A turn's cost over its weighted tokens should then be one number per model,
  and a turn at 2.5 times its model's median is flagged. That is the check
  that would have caught the session-total defect, and a test builds exactly
  that case.
- **A turn is ids and figures, never text.** No request, no reply. A row in a
  chat opens that chat in the chat pane, where the household already reads it.
- **The chart's colours are the one place `app.css` leaves Material roles.**
  A stack needs eight hues that stay apart for colour-blind readers and the
  scheme has four. They are a published categorical set with a dark step
  each, run through its validator against this page's own two surfaces;
  their order matters, because neighbours in a stack are the pairs that were
  checked. A series is coloured by a slot number the page chooses and keeps
  while filters change, never by anything in the data. Text never wears them.
- **One new column,** `turn_outcomes.cache_write_1h_tokens`, from the CLI's
  `usage.cache_creation`: how much of a cache write went to the one-hour
  cache. It is inside `usage`, which is per run, so it is summed like the
  other token counts.

## Consequences

- The view reads every turn in the range into memory, capped at 20,000 with a
  warning when the cap is hit. A household makes a few hundred turns a month.
  Past that the sums belong in SQL, and the tests on `costview.build` are the
  specification for it.
- Grouping by skill overlaps: a turn that read two skills is in both rows. The
  table says so and the chart is not split by skill at all.
- "Person" is who started a conversation turn. Reflection, review and `/mcp`
  turns have none and group as `unknown`.
- A turn outside a conversation has no clock, so "took" and "since last" are
  blank for it. `duration_ms` is on every result and was left out on purpose:
  whether it is per run or a running total has not been measured, and the
  cost defect came from assuming exactly that about another field.
- The ratios are true of the models this app has run. A model priced
  differently in proportion would move its own median with it, since the
  comparison is within a model, but a change in what a cache write costs
  would need the number changed.
- The extras under "Not counted above" (title calls, advisory decisions) are
  all-time and in tokens. Nothing reports their price.
- `sw.js`'s shell cache gains `costs.js` and a new cache name.

## Note on verification

- `tests/test_costview.py`: rows with known answers, including
  each check and the session-total case.
- The container tier seeds three turns of one chat and reads them back
  through `cost_rows` (the gap, the skills, the per-model split, the range
  and the limit). Its script was run against a local Postgres 16; the tier
  itself runs in CI.
- `costs.js` was drawn in a headless browser from `costview.build`'s real
  output on 160 invented turns: light, dark and a 390px phone, with a title,
  a model name and a person's name each set to an `<img onerror>` string
  (rendered as text; no element created, no href anywhere), an empty period,
  hover and keyboard focus on a bar, a sort, a legend click and a row click.
- The real page was driven with a stubbed API: `/costs` as a deep link, each
  knob refetching with the right query, a filter and its removal, Back from
  another section, and the app-bar button reopening Costs.
- Not done: no browser run against a real stack, and the view has never
  drawn production's rows. The palette was validated by the set's own script
  and looked at in both schemes, not tested with colour-blind readers.

### Amendment: what the first review found

Seven things, none of which lost data, fixed before the view merged.

- A warm resume that read *nothing* from cache was the one turn the low
  cache hit check could not see: a share of zero is falsy and was read as
  unknown.
- Split by model, turns and model rounds were stacked and summed, though a
  two-model turn stands whole under each model. Money and tokens divide
  exactly and are still stacked; for the other two measures the chart draws
  the undivided total and says why (`series.additive_counts`).
- A scheduled run was listed as a cold resume. It resumes nothing (ADR
  0030), so neither cache check looks at one.
- Two dates were unbounded: a start in the year 1000 overflowed the earlier
  period, and one in 1100 built a third of a million bars. They must now fall
  between 2025 and today and span under five years, or the preset stands.
- The page had no way to pick the two dates this record said it had. It has
  two date inputs and a button now; they are not kept between visits. A
  button, because the second review typed into them: a browser fires `change`
  at each keystroke that leaves a whole date, and the refetch redrew the
  inputs under the typing. A pair outside the server's bounds is refused on
  the page with a line saying so, and one the server still refuses is dropped
  from the knobs and leaves the preset as it was.
- "Up N% on the period before" compared against a period whose uncosted turns
  counted as nothing. With any such turn the tile says so and gives no
  percentage.
- Two quick knob changes could leave the older answer on screen. A load
  counter drops any response but the latest.

Checked in a headless browser against the real renderer, with rows built by
`costview.build`: the model split under each measure, both date inputs, and
the tile. Still not drawn from production's rows.
