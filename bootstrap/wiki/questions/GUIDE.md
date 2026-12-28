# questions/

What the agent does not know yet about this household - the people, places,
schools, clubs and plans that came up in passing and that the wiki cannot
explain. Each page is one thing to ask, and it is meant to disappear: once it
is answered, the answer lives on the page it is about and the question is
deleted. So this folder is always exactly what is still open.

The `one-on-one` skill is the procedure. This file is what a page looks like
and what may be asked.

## A question page

One page per unknown, named for it (`who-is-maya.md`). Give it this
frontmatter, because the folder's index is built from it:

```yaml
---
title: Who is Maya?
status: open
about: [maya]
topic: friends
since: 2026-03-08
---
```

| field | meaning |
|---|---|
| `status` | `open`, `skipped` or `never` - see below |
| `about` | the people, places or things it concerns, lower case, as they are named elsewhere in the wiki |
| `topic` | one word: `friends`, `family`, `kids`, `school`, `home`, `work`, `health`, `money`, `plans`; reuse ones already in use |
| `since` | the date it first came up |
| `skipped` | the date it was last skipped; only on a `skipped` page |

Repeat every key whenever you rewrite the page. The store replaces frontmatter
wholesale, so a key left out is a key deleted.

Below the frontmatter, keep it short:

```markdown
# Who is Maya?

Came up on 2026-03-08: Sam said "Maya's mum is doing pickup Thursday".

Stub: [Maya](../people/maya.md)

Worth knowing: whose friend she is, and who her parents are.
```

Say where it came up, in the words that were used. Link the stub page if one
was written. Then the two or three things that would turn the stub into a
real page.

## Where a question stands

| status | means |
|---|---|
| `open` | to be asked at the next 1:1 |
| `skipped` | the person passed on it; leave it a month from its `skipped` date before asking again |
| `never` | the household said not to ask. Only a person changes this |

**An answered question is deleted.** Write the answer onto the page it belongs
to - the person's page, the school's, an idea - link that page to whatever it
mentions, and remove the question with `mcp__ask__close_question`. The
wiki's history keeps what was asked.
There is no log of past sessions here and there should not be one: what was
learned is in the pages it was learned about.

## What may be asked

- **Never what the wiki or the calendar already answers.** Search first, every
  time. Asking someone something they have already told you costs more trust
  than not knowing it.
- **At most seven in one sitting.** If more are open, ask the ones the wiki is
  most lacking and leave the rest.
- **One page per unknown.** If Maya is already a question, add to that page.
- **About other people, ask what a household needs to know**: who they are,
  how they are connected to this family, dates, and logistics. That goes
  double for children and for friends, who never agreed to be written about.
  Nothing about anyone's health, money, beliefs or troubles unless a household
  member volunteered it, and then only what they said.
- **Everything here is shared.** The whole household reads this folder and
  every answer. Do not ask one person something another said in confidence.

## What to ask first

There is no way to know in advance which fact will matter, so do not rank by
usefulness. Rank by what the wiki is missing:

1. something mentioned several times that links to nothing;
2. a stub page without the basics for its kind - for a person, how the
   household knows them, who they belong to and where they are; for a school
   or club, which child, who to contact and when;
3. an answer that would connect two pages that already exist;
4. anything merely new.

The most recent wins a tie.
