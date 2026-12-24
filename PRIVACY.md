# Privacy policy

Last updated: 24 December 2026

This covers the Google Calendar connection in memory-agent, an open-source
household wiki with an AI agent. Each household runs its own private copy, and
only people that household has allowed can sign in to it. "The operator" below is
whoever runs a given copy, usually a member of the household. There is no
central service, and the project itself collects nothing.

## What it can access

If someone connects a Google account, the app receives permission to see, edit,
share and delete that account's calendars and any calendars shared with it, at
the level each was shared. Google's consent screen shows this before you agree.

- **Reading** happens when someone asks the agent something that needs it, or
  when the agent judges a request needs it. That includes event titles, times,
  places, descriptions, guests and free/busy information.
- **Creating, changing, deleting or replying to events** needs a person to click
  Allow each time.

Everyone allowed into that household's copy can ask about the connected
calendars. The app cannot limit this to one member.

The app can also be set up to connect a Gmail account. That is off by default
and is requested separately. If it is on, the agent can read that whole mailbox
and, when a person clicks Allow, write drafts. The app blocks sending mail. The
rest of this policy applies to mail in the same way.

## What it is used for

Only to answer the household's questions and do what its members ask. The app
does not sell calendar data, use it for advertising, or use it to train AI
models.

## Where it goes

- **Anthropic** runs the AI model. Calendar details the agent reads are sent to
  Anthropic's API so it can answer.
- **The operator's hosting and database providers** store the app's data.
- **Voyage AI**, only if the operator turns it on, receives the text of wiki
  pages to power search. That includes calendar details if they were written
  into a page.
- **TypeSafe**, only if the operator turns it on, receives excerpts of
  conversations and wiki pages to help with small automatic decisions. Those
  excerpts can include calendar details.

Each provider handles what it receives under its own terms. Calendar data goes
to nobody else, unless a household member asks the agent to do something that
shares it, such as inviting a guest to an event.

## What is kept

- **The Google access token** is stored as a secret on the operator's hosting.
  It is not stored in the wiki or in this repository.
- **Conversations** are saved, including answers that mention events. The
  agent's working records also hold the calendar results it read.
- **Wiki pages** keep any calendar details the agent was asked to write down.
  Earlier versions stay in the wiki's history.

There is no automatic deletion. These stay until the operator deletes them.

## The operator's access

The operator can reach everything their copy stores, including the token. Only
connect a calendar to a copy run by someone you trust with it.

## Your choices

- **Disconnect** at any time at https://myaccount.google.com/connections. The app
  then loses access to your calendars. Copies already saved are not removed.
- **Stop sharing** a calendar with the connected account, in Google Calendar's
  settings.
- **Delete saved data** by asking the operator of your copy.

## Changes and questions

Changes to this policy appear in this file's history. For questions about your
data, ask the operator of your copy. For questions about the software, open an
issue at https://github.com/bwvogler/memory-agent/issues. Issues are public, so
leave personal details out.
