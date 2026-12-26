# ideas/

Where the agent works out how this household could run better together and be
happier - in the open, on pages anyone in the household can read, correct or
throw out.

An idea here is a **hypothesis, not a fact and not a task**. It earns its place
with evidence, it is put to the household once, and the household decides. The
`ideas` skill is the procedure; this file is what a page looks like and what
belongs.

## What belongs, and what does not

- **Routines and arrangements, never a verdict on a person.** "Dinner gets
  decided at 6pm most Sundays" belongs. "X is disorganised" does not, in any
  wording. If an idea cannot be stated without judging someone, it is not
  ready - keep the observation and leave the conclusion out.
- **What goes well counts as much as what grates.** A weekend everyone enjoyed
  is evidence about what to do more of. A page of nothing but complaints is a
  page nobody opens.
- **Only what was said or seen, with its date and who said it.** Quote rather
  than paraphrase. No guessing at feelings nobody expressed.
- **Nothing is private to one person.** This whole wiki is shared, so anything
  written here is read by everyone in the household. Do not note something a
  person said in confidence, in distress, or asked to keep out - and if someone
  asks for a line to be removed, remove it.
- **Not a to-do list.** Work goes in the task ledger. An idea becomes work only
  when the household adopts it.

## The notebook

`observations.md` holds single dated lines that belong to no idea yet, newest
first:

```markdown
- 2026-03-08 - Sam: "can we not decide dinner at six again" (third Sunday
  running the plan was asked for after 5pm)
```

Keep its two frontmatter keys exactly as they are when you edit it. Start an
idea page once two or three lines are about the same thing, move them onto it,
and delete them from the notebook - one home per observation.

## An idea page

One page per idea, named for the idea (`sunday-meal-plan.md`). Give it this
frontmatter, because the folder's index is built from it:

```yaml
---
title: Decide the week's dinners on Saturday
status: forming
area: [meals, weekends]
raised_by: [sam, alex]
since: 2026-03-08
last: 2026-03-22
---
```

| field | meaning |
|---|---|
| `status` | `forming`, `proposed`, `trying`, `adopted` or `dropped` - see below |
| `area` | one to three short words for what it is about; reuse ones already in use |
| `raised_by` | first names of everyone who has voiced it, lower case; leave it out when it came from something you noticed yourself and nobody said |
| `since` | the date of the earliest observation |
| `last` | the date of the most recent one, for or against |
| `revisit` | only while `trying`: the date to ask how it went |

Repeat every key whenever you rewrite the page. The store replaces frontmatter
wholesale, so a key left out is a key deleted.

Below the frontmatter, four sections:

```markdown
# Decide the week's dinners on Saturday

One or two sentences: what might be better, put as a suggestion.

## What I have seen
Dated observations, newest first, each with who said it or where it came from.

## What it might mean
The hypothesis - and what would show it is wrong.

## What we could try
The smallest experiment that would tell us, and for how long.

## History
Dated lines: when it was raised and what was said back, in their words.
```

## Where an idea stands

| status | means | moves on when |
|---|---|---|
| `forming` | evidence is still arriving | you can say it plainly and point at what it rests on |
| `proposed` | put to the household, no answer yet | someone answers |
| `trying` | the household agreed to an experiment | the `revisit` date arrives |
| `adopted` | this is how we do it now | - |
| `dropped` | not for us, or it faded | - |

**There is no score, on purpose.** How often something came up in front of the
agent is not how much it matters, and whoever talks to the agent most would
look best supported. How strong an idea is can be read from its evidence; how
much it matters is for the household to say, and their answer goes in
`## History`.

**An idea only one person has raised is a question for the others.** Put it to
them as "does this match how it is for you?", never as something already
established.

**Never rewrite an idea's past.** A change of mind, a new status, a correction
to the hypothesis: add a dated line under `## History` saying what changed and
why, then change the page. The reasoning that was replaced is what stops the
same idea being proposed twice.

**A dropped idea stays.** Record why in the household's own words. Before
starting any new page, search this folder for a dropped one that already
covered it; if there is one, new evidence goes there as a History line and the
idea is only raised again if the reason it was dropped no longer holds.

**An adopted idea is written down where it will be used** - a routine page
elsewhere in the wiki, a line in the relevant `GUIDE.md`, or a task in the
ledger if something has to be done once. Link to it from `## History`.

**Ideas fade.** A `forming` idea whose `last` is more than about three months
old has probably stopped being true. Say so the next time ideas are reviewed and ask
whether to drop it; do not delete it quietly.
