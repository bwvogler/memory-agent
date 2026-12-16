# 0023 — A person may write the wiki directly, and the diff is the record

**Status:** accepted

## Context

Every change to a wiki page went through the agent. Fixing a typo meant
describing the typo, waiting for a turn, and paying for one. The only write a
person could make themselves was a checkbox tick (`kb.toggle_checkbox`).

The obvious design is to make a hand edit a small turn: go through
`Registry.begin`, take a savepoint, get the existing Revert button for free.
That was the first plan and it was rejected for what it costs. `Registry.begin`
admits one turn at a time, instance-wide, so a save would be refused for as
long as the agent is working, and the time the agent is working is exactly
when a person has a spare minute to fix a page.

Taking only the savepoint, without the admission, is worse than taking
neither. A savepoint is `git add -A` over the whole workspace (ADR 0003, ADR
0009). One taken while a turn is in flight captures that turn's half-written
files, and reverting to it rolls the agent's later writes back with the edit.

## Decision

**A hand edit is a direct write outside the turn system, guarded by a content
hash, undone per edit, and recorded as a diff in the conversation it was made
beside.**

- `PUT /api/kb/file` replaces one page's *body*. The frontmatter block is
  read from the mount and written back byte for byte (`kb.write_kb_body`),
  because the store's `headers` column is full-replace and a block that is not
  re-sent is a block deleted (ADR 0018). The editor never sees it. A body may
  not begin with a `---` block in a file that has none, so a body-only editor
  is not a way to set fields.
- `base_sha` is the hash of the body the editor started from. A page whose
  body has moved on is a 409, not an overwrite. This is what replaces
  admission: the save does not need the agent to be idle, it needs the page to
  be the one the person was looking at.
- The editor's starting text comes from `GET /api/kb/source`, which reads the
  mount, not from `/api/kb/file`, which reads by SQL. The hash has to be of
  the bytes the write will compare against.
- Undo is per edit. The replaced body is kept on the volume
  (`$WORK_DIR/.edits/`, newest 200) and `POST /api/kb/edits/{id}/undo` writes
  it back only if the page still holds what that edit wrote.
- The diff is appended to the active conversation as a `kb_edit` event with no
  turn id, so every household member sees it and a reload replays it.
- The agent is told with the next message in that conversation, new turn or
  injected: `conversations.unseen_edits` reads the edits after the last
  `user_message` out of the event log, and `agent.edit_note` prepends them to
  what the model receives. The `user_message` event keeps what was typed.

## Consequences

- **Reverting an agent turn still rolls back hand edits made during or after
  it.** A turn's revert is a workspace-wide reset. The UI asks for
  confirmation and names the pages; it does not prevent it.
- A hand edit never appears on its own in `kb log`. It is swept into the next
  turn's savepoint.
- Undo has no merge. Once a page changes again, the button refuses.
- The agent is not interrupted. If it is mid-turn on the same page, its own
  Edit fails the tool's changed-since-read check and it re-reads. A window of
  milliseconds remains between the hash check and the write in which the
  agent's write could be overwritten; a turn-wide lock is the only thing that
  would close it, and that is the cost this decision declined.
- Only the conversation the edit was logged in tells its agent. Another
  conversation's agent finds out by reading the file.
- No signal bead is filed for an edit or its undo. A person fixing their own
  page is not evidence about the agent.
- `backlog.md` and `evolution.md` are refused (the app rewrites them), as is
  `VIEW.md` (it is all frontmatter).
- This is a second KB write, after the checkbox, that skips the savepoint. The
  difference is that this one leaves a record and an undo.

## Note on verification

Measured: the fast tier covers the frontmatter round trip, conflict,
containment, the undo, and that a save succeeds with a turn running
(`tests/test_kb_edit.py`). The editor, the card, the dirty guards and the undo
were driven in headless Chromium at desktop and phone sizes, against the real
`static/` files with the API mocked.

Not measured when this was written: the frontmatter round trip against the
real store. `test_a_hand_edit_keeps_the_frontmatter_on_the_real_store` in the
container tier asserts it, and was written without a Docker daemon to run it
on. The store re-renders frontmatter on the way out (sorted keys, `title` in
its own column), so "write back what the mount served" is reasoned to be
safe, since it is what the agent's Edit tool already does, but that test is
the proof and CI is its first run.

## Amendments
