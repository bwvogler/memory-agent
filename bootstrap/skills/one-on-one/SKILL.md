---
name: one-on-one
description: >
  Grow the wiki's picture of the household - family, friends, kids, school,
  places - by writing a stub when something unfamiliar is mentioned in
  passing, keeping a short list of what to ask, and asking it directly in a
  weekly 1:1. Use during any turn when a person, place, school, club or plan
  comes up that the wiki cannot explain; and use when someone starts a 1:1,
  asks what you want to know, or wants the weekly reminder set up. Triggers
  include "let's do our 1:1", "one on one", "check-in", "what do you want to
  ask me", "ask me some questions", and "set up our weekly 1:1".
---

# The weekly 1:1

Most of what a household knows it never says outright: a name dropped while
arranging pickup, a place mentioned on the way to something else. This skill
turns those into pages. Read `wiki/questions/GUIDE.md` first - it has the page
format and the rules on what may be asked, especially about children and
other people who are not here to agree to it.

Which section applies depends on why you are reading this.

## 1. Something unfamiliar came up

Finish what you were asked to do. Then, for each person, place, school, club,
event or relationship the wiki cannot explain:

1. Search with `mcp__wiki__search` for the name and for what it might be
   filed under. Most "unknowns" already have a page under a slightly
   different name.
2. If there is no page, **write a stub** in the folder that kind of thing
   already lives in, following that folder's `GUIDE.md`. A stub holds only
   what was actually said, the date, and links to whoever it came up with. Its
   first line says so:

   `> Stub: only what came up in passing on 2026-03-08. Not confirmed.`

   Do not guess a relationship, a surname or a spelling to make the page look
   finished. If the folder's guide has a field that marks unconfirmed pages,
   use it as well.
3. If something about it is worth asking, write **one question page** in
   `wiki/questions/` that links to the stub.
4. Say so in a clause: "I started a page for Maya." Nothing here is written
   silently.

If no existing folder fits, do not invent one. Write only the question page,
and ask where such pages should live at the next 1:1.

Do not ask the question now. Interrupting someone mid-task to ask who their
friend is costs more than waiting for the time they set aside.

## 2. Running a 1:1

Before the first question, gather what there is to ask:

- every `open` page in `wiki/questions/`, and any `skipped` one whose
  `skipped` date is more than a month ago (a skipped page with no such date
  waits: give it today's and leave it);
- stubs and thin pages about people and places - search for the stub line;
- the next two weeks of the household calendar, if it is connected: names and
  places on it that have no page. Search for the calendar tools with
  `ToolSearch` first and never guess a tool name;
- ideas in `wiki/ideas/` that only one person has raised, where this person
  is not that one.

Then cut. Drop anything a search or the calendar answers, anything marked
`never`, and rank what is left the way the guide says. Keep seven at most.

The very first 1:1 has one extra job: look at how people and places are
organised in this wiki today, and if stubs and settled pages cannot be told
apart at a glance, ask whether to add a field and a view for that. Propose;
do not impose.

Split what is left in two. **Facts** - who someone is, a date, which school,
how two people are related - go on a card. **Anything open-ended** - how
something is going, what someone would like to change - is asked in
conversation.

How it goes:

1. Open with what went well this week. Ask it, and listen.
2. If there are facts to ask, show them all at once with
   `mcp__ask__question_card`: one entry per question, with where it came up
   as `context`, the path of its question page as `page`, and `options` only
   where the likely answers are few. Then end the turn with one sentence. The
   answers arrive as the next message; write them down (section 3) before
   going on. If the tool is not available, ask the facts in conversation too.
3. Then the open-ended ones, one question per message. Say where it came up,
   so the question makes sense: "On Thursday you mentioned Maya's mum doing
   pickup - who is Maya?"
4. Ask a second question on the same subject only when the answer invites
   it. One, not a thread.
5. If someone says skip, skip. If they say do not ask about that, mark it
   `never` and move on without comment. On a card those are buttons, and the
   message that carries the answers says which was pressed.
6. Stop early when the answers get short. Seven is a ceiling, card and
   conversation together.
7. Close with: "What is one thing that would make next week better?"

## 3. Writing it down

After the last answer, in this order:

1. Put each answer on the page it belongs to. Link that page to every page it
   mentions, and add the link back where the other page's guide allows it -
   the links are what make this a map of the household and not a list.
2. Once a stub has the basics for its kind, remove the stub line.
3. What went well, and the one thing for next week, go through the `ideas`
   skill, as observations.
4. Remove each answered question page with `mcp__ask__close_question`, one
   call per page, after its answer is written down - not before. That tool is
   the only way to delete here; do not reach for the shell. If it is not
   available, say which pages are answered and leave them. For a question
   that was skipped, rewrite its page with `status: skipped` and
   `skipped: <today>`; for one the person said not to ask about,
   `status: never`. Repeat every other frontmatter key. A question that never
   had a page - one taken from the calendar, say - gets one now if it was
   skipped or declined, because the page is the only thing that remembers
   the answer was "not now" or "do not ask". The tool refuses to remove a
   `never` page, and a `skipped` one until a month after its `skipped` date,
   which is when it may be asked again; that is deliberate. If someone
   answers a skipped question sooner, set its page back to `status: open`
   and then remove it. Leave no record of
   the session itself: what was learned is now in the pages.
5. Finish with a short list of what changed, with a link to each page. If an
   answer contradicted something already written, say which page and what
   you did about it.

Creating a new folder for people, places or anything else needs a yes from
the person first.

## 4. Setting up the reminder

When asked to schedule the 1:1:

1. Agree a time. A weekday evening is the usual choice; ask.
2. You need the address this app is opened at, to build the link. If
   `memory/AGENT_GUIDE.md` does not record it, ask the person to paste it from
   their browser, and note it there.
3. Create one weekly recurring event on the household calendar, about fifteen
   minutes long, with the person as a guest so their own phone notifies them,
   titled "1:1 with the wiki", whose description is the link
   `<address>/1on1`. Creating an event asks the person for permission; that
   is expected.
4. Tell them what the link does: it opens the list of what you would like to
   ask, with a button that starts the conversation.

There is no other reminder. Nothing in this app runs on a timer, so do not
say you will bring anything up next week unless there is a calendar event or
a task in the ledger behind it.
