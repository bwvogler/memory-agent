# 0028 — The agent asks once a week, and a calendar event is the reminder

**Status:** accepted

## Context

The wiki learns about the household only from what someone chooses to tell
it. Most of what a household knows is never said outright: a name dropped
while arranging pickup, a club mentioned on the way to something else. The
`ideas` folder (seeded shortly before this) notes such remarks, but it is
passive in the same way - it waits to be told.

The request was the reverse: the agent should notice what it only half-knows
and ask directly, in a scheduled weekly 1:1, with a notification the person
actually sees. The stated aim is a map of the household - family, friends,
school, kids - grown from passing mentions.

Three constraints shaped the answer.

**Nothing here runs on a timer.** There is no scheduler in `app/`, the
production machine suspends when idle and wakes only on an HTTP request
(`auto_stop_machines = "suspend"`), and there is no push code: `static/sw.js`
handles install, activate and fetch and nothing else. Web push would need
VAPID keys, stored subscriptions, a service-worker handler and an external
timer to wake the machine, and on an iPhone it works only for an app added to
the Home Screen.

**A batch of questions does not fit `ask_user`.** That tool holds its turn on
a future with a timeout (ADR 0013). Ten small questions take minutes to
answer, a waiting turn holds the whole instance (ADR 0009), and a timeout
would resolve a half-filled form. ADR 0027 met the same shape with a plan and
solved it.

**What will be useful cannot be predicted.** One line of research scores a
clarifying question by whether its answer helped finish the task at hand. A
household map has no single task, and the household said so when it was
proposed: requiring a named use for every question would starve the thing it
is meant to grow.

## Decision

**The agent writes down what it does not know as pages, asks about them in a
weekly conversation the person starts from a calendar reminder, and files the
answers where the rest of the knowledge lives.**

- **A question is a temporary page.** `wiki/questions/` holds one page per
  unknown, with frontmatter (`status`, `about`, `topic`, `since`) that the
  folder's `VIEW.md` draws as cards. Answered, the page is deleted and the
  answer is written onto the page it is about. `skipped` and `never` are the
  only states that persist. There is no session log and no running list. An
  earlier draft kept verbatim session pages; the household's objection was
  that everything else here is structured in place, and the wiki's own
  history already keeps what was there.
- **A passing mention becomes a stub at once.** An ordinary turn that meets a
  person, place, school or club the wiki cannot explain writes a stub in the
  folder that kind of thing already lives in, holding only what was said, and
  files at most one question linking to it. The map grows even when nobody is
  asked anything; the 1:1 fills stubs in. Nothing is asked mid-task.
- **Questions are ranked by what the wiki lacks**, not by a use: something
  mentioned repeatedly that links to nothing, then a stub without the basics
  for its kind, then an answer that would join two existing pages, then
  anything merely new. Seven at most in one sitting.
- **The reminder is a Google Calendar event.** The agent creates one
  recurring event on request, through the catalog's calendar server, whose
  description links to `/1on1`. The phone's calendar does the notifying and
  opening the link wakes the machine. Creating an event is not auto-approved,
  so a person clicks Allow (ADR 0015).
- **`/1on1` shows the questions and sends nothing.** It serves the same page
  as `/`; the client opens `wiki/questions` with the cards above the guide
  and one button, *Start this week's 1:1*. The conversation begins on the
  click. A URL that posted a message on load would let any link make the
  agent act as whoever tapped it.
- **Factual gaps go on a card.** `mcp__ask__question_card` (`app/questions.py`)
  is the plan card's sibling: it appends a `questions` event and returns at
  once, and `POST /api/conversations/{id}/questions/{card_id}` turns the
  answers into the conversation's next message through `main._submit`, with
  the page each question came from as a model-only note. It reuses
  `Pending.plan_ref` and `resolution`, with a `resolution_kind` so the card
  closes on `questions_resolved` when the message actually starts.

- **One narrow deletion.** `mcp__ask__close_question` removes a single
  answered page directly inside `wiki/questions/` and nothing else. Without
  it "the page is deleted" had no tool behind it: the agent's only
  pre-approved shell is `bd`, so an `rm` is a permission card or a denial,
  and an undeleted page is asked again. A review of this change found that,
  along with a skipped question having no date of its own; a skipped page
  now carries `skipped`. A second pass found four more: the tool would
  remove a `skipped` or `never` page, which are records (it now refuses);
  a skip or refusal of a question with no page left no trace (the note now
  asks for a page to be written); the tree did not redraw after a removal
  (`kb_removed`); and a card stayed "answered" when the turn carrying its
  answers failed or was stopped (`questions.reopen` hands it back). A third
  pass: a restart mid-turn and a turn out of model turns hand the card back
  too, and a skipped question may be removed once its month is up, since by
  then it can have been asked again and answered. A fourth: an error
  result and a Revert hand the card back as well, and the Start button posts
  its opener directly, so it no longer sends a half-typed draft, an
  attachment or the Plan setting along with it. A fifth: the landing holds
  against writes replayed from the newest conversation, a replayed removal
  no longer refetches the tree, and the tool removes nothing in a turn
  whose savepoint failed. Later passes: the landing ends with any message
  sent, a failed run is remembered across an injected message's clean one,
  an orphaned turn is always closed and only its card is retried, and
  queued answers that are cancelled go back to the card, never into the
  composer. An eighth: the landing ends only once the opener is accepted,
  so a refused start is said on the bar that is still showing and the
  button tries again in the same conversation; and the lookup of which
  card a turn answered reads the store when the in-memory tail does not
  reach back to the turn's first message.

The procedure is the seeded `one-on-one` skill, and the rules on what may be
asked are the folder's `GUIDE.md`. Ordinary turns reach the skill through a
subsection of `skills/kb-curator/SKILL.md`, in the image, for the reason the
`ideas` pointer is there: a household has usually edited the seeded
`LEARNED.md` and `wiki/GUIDE.md`, and the seeder leaves edited files alone.

## Consequences

**The whole feature depends on a habit.** If the calendar event is ignored,
nothing asks. That is accepted for a first version: whether the questions are
any good is the open question, and it is cheaper to learn that before
building push.

**A stub is a page nobody confirmed.** Written from one overheard sentence,
it can be wrong, and it stays wrong until a 1:1 corrects it. The stub line
says so on the page, and the skill forbids guessing a relationship or a
spelling to make a page look finished. Nothing enforces either.

**The rules about other people are prose.** Children, friends and relatives
never agreed to be written about. The guide limits questions to what a
household needs - who someone is, how they are connected, dates, logistics -
and nothing about health, money or troubles that was not volunteered. No
guard checks this, exactly as with the ideas folder's tone rules.

**Everything asked and answered is shared.** The questions folder, the 1:1
conversation and every answer are visible to the whole household, as all
conversations are (ADR 0017). A private 1:1 would need per-person
conversation visibility and a private area of the wiki, neither of which
exists.

**Nothing seeds a people or places folder.** Production already has pages
for some, organised in ways not visible from the repository. The skill is
told to follow what it finds and to ask before creating a folder, so the
first 1:1 is where any mismatch will show.

**Two differences from a plan card, both deliberate.** Showing a question
card does not make the rest of its turn read-only, since a card of questions
promises nothing about what the turn will do. And a newer card does not
supersede an older one: approving the older of two plans starts the wrong
work, while answering an older question is still an answer. `plan_ref` on a
`user_message` stays plan-only, because `agent._decided_plans` follows it
back to a plan for the review digest; a card's answers carry `card_ref`.

**What would change this:** a scheduler. With one, the agent could prepare
the week's questions ahead of time and a missed 1:1 could be noticed. Web
push becomes worth its machinery at the same moment.

## Rejected

- **Web push first.** Real notifications from the installed app, at the cost
  described in Context. Left for after the habit is proven.
- **A session log.** Verbatim records of each 1:1, kept in the wiki. Dropped
  for the reason given in the Decision.
- **Ranking by downstream use.** Dropped for the reason given in Context.
- **Asking on the spot.** Interrupting a task to ask who someone is costs
  more than waiting for the time the person set aside.
- **A link that starts the conversation by itself.** One tap fewer, and a
  way for any link to speak as the person who opened it.

## Note on verification

Measured: the fast tier passes, including `tests/test_questions.py` (showing
a card, answering, a second send refused, answering after a simulated
restart, queued answers recorded only when their message starts, a cancelled
queue handing the card back). The container tier passed in CI with the seeded
folder, which also shows `wiki/questions/` seeds against the real store. The
`/1on1` landing and the card were driven in headless Chromium against a
stubbed API, at desktop size and with a Pixel profile: opening the link sent
no message and created no conversation, the button created exactly one and
posted exactly one message, a double click on Send posted once, and question
text containing markup was drawn as text.

Not measured: any real agent turn. No turn has written a stub, filed a
question, run a 1:1, called `question_card` or created the calendar event, so
whether the skill's prose produces the behaviour described here is unknown.
The stubbed browser check does not exercise the server's event stream. The
research cited in the plan was read from search summaries, not the papers.
Whether the household calendar's notifications reach a given phone was not
checked.

## Amendment: a scheduler exists now, and the reminder is still a calendar event

This record says nothing in `app/` runs on a timer. Since ADR 0030 that is no
longer true: a person can ask for a weekly run that prepares the 1:1. The
calendar event stays, because a scheduled run reaches people as a mark on a
chat and not as a notification on a phone, which is what the 1:1 needs.
