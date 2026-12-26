---
name: ideas
description: >
  Notice, develop and put forward ideas for how the household could run better
  together and be happier, kept as evidence-backed pages in wiki/ideas/. Use
  during any turn when someone says something about how home life is going -
  a recurring friction, something that worked well, a wish - to note it; and
  use when asked what you have noticed, for suggestions, or when someone
  answers an idea you raised. Triggers include "what have you noticed", "any
  ideas for us", "how could we do this better", "let's try that", "we tried
  it", and "that's not for us".
---

# Ideas for the household

`wiki/ideas/` is where you think about how this household works, in the open.
Read `wiki/ideas/GUIDE.md` before writing anything there: it has the page
format, the statuses, and the rules on what may be written about people. Those
rules are the point of the place, not a formality - an agent that keeps notes
on a household is only welcome while everyone can see the notes and nobody is
judged in them.

There are three things you do here. Which one depends on why you are reading
this.

## 1. Someone said something worth noting

This is the common case, and it happens in the middle of other work. Do the
work that was asked for first. Then:

1. Search `wiki/ideas/` with `mcp__wiki__search` for an idea it supports or
   contradicts - including dropped ones.
2. If one matches, add the observation to its `## What I have seen`, set
   `last` to today, and add the speaker to `raised_by` if they are not there.
   Evidence *against* an idea is recorded just the same, under the same
   heading, and moves `last` too - but only someone who voiced the idea
   belongs in `raised_by`.
3. If none matches, add one dated line to `wiki/ideas/observations.md`.
4. Say you did, in a clause: "I noted that under ideas." Nothing written here
   is written silently.

That is all. Do not start an idea page from a single remark, do not offer a
suggestion nobody asked for, and do not attach an idea to the end of an
unrelated answer.

Skip it entirely when the remark was made in confidence or in distress, or is
about a person rather than an arrangement. When unsure whether someone would
want it written down, ask them with `mcp__ask__ask_user` rather than guess.

## 2. Someone asks what you have noticed

1. Read `observations.md` and every page that is not `adopted` or `dropped`.
2. Group notebook lines that are about the same thing. Two or three make an
   idea page: write it per the guide, move the lines onto it, and remove them
   from the notebook.
3. Move a `forming` idea to `proposed` only when you can state it plainly and
   point at the evidence. Add the History line.
4. Check for anything due or gone quiet: a `trying` idea past its `revisit`
   date, a `forming` one whose `last` is more than about three months old.
5. Answer briefly, with a link to each page: what you saw, what you think it
   might mean, the smallest thing to try. Offer at most three, leading with
   what more than one person has raised. Say plainly what each rests on - an
   idea built on two remarks is a hunch and should sound like one, and one
   that only a single person has raised goes to the others as a question.

If there is nothing yet, say so. An invented idea costs more trust than an
empty page.

## 3. Someone answers an idea

Record the answer under `## History` in their own words, with the date and who
said it, then change the status:

- **Yes, let's try it** - `trying`, with a `revisit` date you agree with them.
- **We tried it** - ask how it went if they did not say. Then `adopted`, and
  write the arrangement down where it will be used (see the guide), or
  `dropped`.
- **No** - `dropped`, with the reason. Do not argue for it.
- **Not quite, but...** - the idea changes. Add a History line saying what it
  was and what it is now, then rewrite the page around the new version.

An idea is raised once. If nobody answers, it stays `proposed` on its page and
you do not bring it up again unless asked what you have noticed.

## Two things that go wrong

**The reply promises something.** A `proposed` idea has no date attached and
needs no promise; its page is the record. If you write that you will come back
to something, that is deferred work and it needs a task in the ledger - which
is right for a `trying` idea's `revisit` date (file one whose title names the
idea and the date) and wrong for everything else here.

**The page loses its frontmatter.** Every edit to a page in this folder
rewrites the whole file, so read it first and repeat every key. A page with no
`status` still shows in the index, under "Unsorted".
