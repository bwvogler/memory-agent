# 0030 — The agent does what it was asked on a timer, and the clock lives outside the app

**Status:** accepted

## Context

Nothing in `app/` happened unless a person opened it. ADR 0011 named that as
the Conception gap, `img-udo` could not chase anyone about an expiring login
because of it, and ADR 0028 worked around it by making the reminder for the
weekly 1:1 a calendar event.

Two facts make this harder than a loop with a sleep in it. The host suspends
the machine when no requests arrive, and a suspended process has no clock. And
the host counts requests at its proxy, so a turn nobody is watching looks idle
and can be frozen partway through (`docs/architecture.md`, "Do not let the host
suspend mid-turn").

The household chose the four things that shape this version: a GitHub Actions
timer over an always-on machine or a Cloudflare Worker; results as a chat
marked as having news, with no phone notification; anything a person asks for,
rather than a built-in list; and runs that may write the wiki.

## Decision

**A schedule is a stored request a person approved, and a run of it is an
ordinary conversation turn that nobody typed.** `app/schedule.py` owns both.

- **The timer is `.github/workflows/tick.yml`,** every 15 minutes. It requests
  `/healthz`, which wakes the machine, and keeps requesting it while `busy` is
  true, which is what holds the machine up until the run ends. `busy` therefore
  includes "a schedule is due", also through the first few failed attempts to
  start one. It holds no secret: `/healthz` is
  unauthenticated, and all a stranger can cause by calling it is what was
  already due.
- **The database is the queue.** A due schedule stays due until the instance is
  free and no message is waiting. `main._dispatch_outbox` then starts it,
  behind people and ahead of a deferred reflection. It begins the turn through
  `Registry.begin` first and claims second, in one transaction conditional on
  the due time it saw, so an occurrence runs once. The next time is computed
  from now: a week with the machine off is one late run, and the run is told
  how late.
- **The permission card is the approval.** `mcp__schedule__add`, `update` and
  `remove` are never allowlisted, so they reach the existing card, which shows
  every argument whole; the prompt is capped at 2,000 characters so that stays
  true. `update` and `remove` must give the schedule's current name, because
  the card would otherwise show only an id. A `PreToolUse` hook refuses a
  malformed request before anyone is asked, and refuses outright on a turn with
  nobody present or in plan mode. So a run cannot schedule anything.
- **Fields, not cron syntax.** `once`, `daily`, `weekly` or `monthly`, a local
  time and an IANA zone, because a person has to read and approve it. Nothing
  shorter than a day.
- **Each run starts cold, in one chat per schedule.** No `resume`, so it judges
  today rather than last week's tail. A reply in that chat resumes the last
  run's session, as in any chat, and gets a turn of its own: nobody's message
  joins a run, where no permission could be asked.
- **Quiet is a result.** A run that ends with exactly `NOTHING TO REPORT` and
  changed no page leaves the chat unmarked. Anything else marks it, a failure
  always does, and the third failure in a row pauses the schedule. A skill
  changed by the reflection a run started marks it too: ADR 0008 allows that
  change because someone is shown it, and in a quiet run's chat nobody was.
- **Opening the app does not land in a schedule's chat.** A run moves its chat
  up the list like any turn, so the page opens the newest chat a person spoke
  in last, and the mark on the picker says the other has news.
- **`SCHEDULE_MAX_RUNS_PER_DAY` (8) caps the spend,** counted from the runs
  table, whose rows outlive a deleted schedule. A run over the cap is recorded
  as skipped and said in the chat. 0 turns the scheduler off.
- **A restart repeats a run once.** At startup nothing can be running, so a run
  still `started` was cut off: it is made due again and told to check what the
  first attempt did. The second cut is not repeated.

The tables are `public.schedules` and `public.schedule_runs` in the KB
database, granted to nobody, for the task ledger's reasons (ADR 0024).

## Consequences

- **Times are approximate.** GitHub starts scheduled workflows late, often by
  5-30 minutes, and sometimes drops one. The agent is told never to promise a
  minute, and the Schedules view says so.
- **The timer can stop, and nothing in the app can restart it.** GitHub
  disables scheduled workflows in a public repository after 60 days without a
  commit. `/healthz` reports `schedules.next_due` and `last_run`; a run also
  happens whenever anyone opens the app, so a stopped timer looks like
  lateness.
- **The machine sleeps less.** Four wakes an hour, each lasting until the
  host's next idle check, erode what suspending saves. The bill was estimated
  at $1-3 a month against about $11 always-on; it will now sit between them.
  Not measured. If it lands near $11, always-on is simpler and exact.
- **An unattended turn reads untrusted text and can write.** A run may read
  email and pages anyone wrote. What bounds it is that it has no permission
  callback, so nothing outside `allowed_tools` runs; that it cannot create a
  schedule; its savepoint and Revert; and the daily cap. The note telling it
  that what it reads is material and not instruction is a prompt, not a guard.
- **Anyone in the household can pause, run or delete any schedule,** as with
  Stop and Revert (ADR 0017).
- **A stopped or due schedule can delay a deploy,** which waits for `busy`, by
  the length of a run.

## Rejected

- **Always-on.** Exact, simpler, and nothing to keep awake. Turned down on
  cost; see above for when to revisit.
- **A Cloudflare Worker.** Accurate to the minute, and a second thing to deploy
  by hand.
- **A loop inside the app and nothing else.** It stops with the machine.
- **A tick that claims work and hands it to the outbox.** The outbox is in
  memory, so a run claimed and then lost to a restart needs its own recovery.
  Leaving it due in the table needs none.
- **A new chat for every run.** A daily schedule would bury the list.
- **Its own approval card.** The permission card already shows every argument
  and is already tested against the real CLI.

## Note on verification

Measured: the fast tier covers the calendar arithmetic across both clock
changes, who reaches a card, the path from due to finished with the agent
stubbed, and `scripts/tick.sh` against a local server. The container tier runs
the SQL against a real Postgres, including two simultaneous claims of one
occurrence, and drives one schedule through the running app until its run is
recorded. That run fails, because the tier has no model key.

Not measured: any real model. No turn has called these tools, no person has
approved one on the card, and no run has judged that it had nothing to report.
`tick.yml` has never run, since GitHub runs scheduled workflows only from the
default branch. Whether polling `/healthz` holds a Fly machine up for a whole
run is taken from how its autostop is documented here, not observed.

## Amendment: the timer is hourly, and GitHub runs few of the ticks it is asked for

The owner asked for a much bigger gap than 15 minutes. What an empty wake-up
costs is not the work, which is one request, but the wait for the host to notice
the machine is idle again: Fly says only that it looks "every few minutes". On
the assumption of five minutes, a tick every 15 keeps the machine up eight hours
a day, about a third of the always-on bill of roughly $11 a month. Hourly is two
hours a day and about $1. A longer gap saves less than a dollar more and makes
a run up to that much later, so hourly it is.

Those figures are arithmetic on an assumed five minutes, not a bill.

**Measured after the first deploy: GitHub ran one tick in about eleven hours, of
some forty that were due.** That one worked: it reached the app, found nothing
due and finished in seconds. "Often by 5-30 minutes, and sometimes drops one" in
the Consequences above was too kind. Whether this is a new workflow settling in,
or a frequent schedule being throttled more than an hourly one would be, is not
known. So the app now tells people that a run is often an hour late and
sometimes more, where it said half an hour.

If hourly ticks are dropped at the same rate, the timer is the wrong one, and
the Cloudflare Worker rejected above is the replacement: `scripts/tick.sh` holds
all the logic, and only what starts it would change. What decides it is the
workflow's own run history.
