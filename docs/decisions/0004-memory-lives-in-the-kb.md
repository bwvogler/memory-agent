# 0004 — Agent memory lives in the knowledge base, loaded explicitly

**Status:** accepted

## Context

The agent SDK's `SessionStore` mirrors *transcripts only* — not `CLAUDE.md`
memory files or other working-directory artifacts. Those need a separate
strategy. The obvious options are a mounted volume, an object-store sync, or
putting them in the knowledge base itself.

An initial objection to the third option turned out to be wrong and is worth
recording, because it is an easy mistake: it *seems* like memory content would
sit in the cached system-prompt prefix, so agent-edited memory would thrash the
prompt cache and re-charge full input tokens every turn. Not so. The SDK injects
CLAUDE.md-style content **into the conversation, not the system prompt**, and the
docs state directly that "CLAUDE.md content doesn't affect the system prompt
cache." TigerFS-backed memory is free in caching terms.

## Decision

Memory lives at `memory/CLAUDE.md` inside the TigerFS mount. The application
reads it and passes it as an appended system prompt, rather than letting the SDK
discover a `CLAUDE.md` by walking the filesystem.

## Why explicit loading rather than file discovery

**A missing memory file is silently skipped.** No error, no warning. If the mount
is not up when a session starts, the agent quietly loses its instructions and
just acts a bit dumber — the worst class of bug, because nothing looks broken.
Explicit loading lets us log a warning and surface it on `/healthz`.

**`@path` imports outside the working directory trigger a one-time approval
dialog.** Nobody is present in a headless container to answer it.

**`setting_sources=[]` is required for multi-tenant isolation anyway.** Without
it, filesystem settings and one user's memory leak across sessions. Explicit
loading is compatible with that; discovery is not. Note that auto memory (at
`~/.claude/projects/<project>/memory/`) loads regardless of `setting_sources`,
so it must be disabled separately with `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`.

## Consequences

Memory gets versioning, history, and atomic undo for free — the same machinery
as the rest of the knowledge base. An agent that writes its own accumulated
notes becomes safe to allow, because every note is a versioned row you can roll
back.

Memory loads at session start and is re-injected on every request; a mid-session
edit does not take effect until the next session. This is fine for accumulated
notes and wrong for anything that needs to change within a conversation.

Instructions and skills deliberately do **not** live here. They ship in the
container image and are reviewed in version control: you want them diffed and
deployed atomically, and you do not want the agent editing its own operating
instructions by accident. Reference content and memory are data; instructions
are code.

## To verify

`autoMemoryDirectory` (pointing auto-memory into the mount) and the precise
re-read-on-compaction behaviour came back muddled in research. Confirm both
against current docs before depending on them.

## References

- <https://code.claude.com/docs/en/memory>
- <https://code.claude.com/docs/en/agent-sdk/modifying-system-prompts>
- <https://code.claude.com/docs/en/agent-sdk/session-storage>

## Amendment: the guide is the memory, and `CLAUDE.md` is gone

Two files at the workspace root were loaded on every turn: `AGENT_GUIDE.md`,
meant as the human's conventions, and `CLAUDE.md`, meant as the agent's notes.
Both were prose the agent edits when asked, so the split decided nothing except
which file a fact was lost in. Now there is one, `AGENT_GUIDE.md`, with a
`## Notes` section. Explicit loading, and the reasons for it above, are
unchanged; the unreadable-file warning moved to the guide.

**The system prompt contradicted the old rule and never stated it.** It said the
only files allowed at the workspace root were `AGENT_GUIDE.md` and
`backlog.md`. Where a preference belongs was written only in the `kb-curator`
skill. In 24 trial turns no turn opened that skill, and none of the six turns
that saved something under that prompt wrote to `CLAUDE.md`. The rule is now one
paragraph in the prompt. Those trials ran the real prompt and options against a
plain folder with invented pages, before this change; the new wording has not
been put to a model.

**Existing notes are moved, not dropped.** `agent.retire_memory_file` appends
the old file's notes to the guide, reads the guide back, and deletes the old
file only if every line is there. A failure leaves the file, puts the guide back
as it was, and logs a warning. It runs at startup and again before each
conversation turn's savepoint, because the file can return: reverting to a
savepoint from before the move restores it, and a skill a household has edited
may still name it. An untouched seed stub is deleted without being copied.

The cost: reflection may not write `AGENT_GUIDE.md`, and could not write
`CLAUDE.md` either, so nothing is lost there. But conventions and notes now
share one file, and a turn that rewrites the notes carelessly can damage the
conventions. Savepoints and version history are the recovery.

## Amendment: an existing chat did not see an edited guide

"Loaded on every turn" was true of this app and not of what reached the model.
The CLI records a session's system prompt on its first request and re-sends the
recorded copy on every `resume`, until the session compacts. `_options` built a
fresh prompt each turn and the CLI discarded it. So in a chat that already
existed, an edited `AGENT_GUIDE.md`, a skill description reflection had
rewritten and a prompt changed by a deploy all did nothing.

Measured with SDK 0.2.205 and CLI 2.1.358, the versions production ran, using
the app's own `_options` against a stub Messages API: edit the guide, resume,
and the old text was sent; after `/compact`, or in a new chat, the new one.
Production's contexts were typically 26-36k tokens, far too small to compact by
themselves, so the stale prompt could last as long as the chat.

`_options` now sets `"snapshot": False`, and the prompt is rebuilt on every
request. **The cost** is that a changed prompt misses the cache, so the next
turn of each continued chat re-sends its history: about $0.08 at those sizes on
Sonnet 5.5, and nothing extra if the five-minute cache had already expired. The
SDK's documentation advises against this in production, for that cost and
because the model can lose its earlier thinking when the prompt changes. It is
accepted here because the guide is the agent's memory. What it asks in return
is that `_system_prompt_append` stays byte-identical while its files do.

**Losing the earlier thinking is a rejected request, and the CLI recovers.** A
thinking block is bound to the system prompt it was produced under. The CLI
replays old blocks beside the changed prompt and does not say what to do about
a mismatch, so the API may answer 400. Measured on the same versions with a
stub that rejects them: the CLI strips the thinking, retries, and the turn
succeeds. If a release stopped doing that, one edit to the guide would break
every chat with thinking in its history, so the test covers it.

A failed read of the guide now reaches existing chats too, which the recorded
prompt used to hide. `_read_guide` falls back to the last copy it read.

A paused reflection still resumes with its recorded prompt; it is a short
continuation of one piece of work, told separately what changed. `tests/
test_resumed_prompt.py` drives the bundled CLI, so an SDK release that changes
what the option means fails there.
