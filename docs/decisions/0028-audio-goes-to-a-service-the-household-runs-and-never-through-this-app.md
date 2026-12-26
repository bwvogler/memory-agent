# 0028 — Audio goes to a service the household runs, and never through this app

**Status:** proposed

## Context

Issue #63 asks for a Voice tab: several people at one microphone, either
talking to the agent in turn or recording a discussion and reviewing it
afterwards, with speakers the household teaches the system over time.

Three constraints shape it, and only one of them is about speech.

**This app cannot do the inference, and should not carry the audio.** It is
one suspendable Fly machine (ADR 0009) whose only durable store is a wiki. A
thirty-minute recording, a transcription model and a diarization pass belong
on hardware the household already owns. And a household's voices are the most
sensitive thing this product would ever touch: an embedding of a voice is not
a password that can be rotated. The issue's own rule is "do not silently relay
audio through Fly".

**Every write here is a turn.** A savepoint, a Revert button and a signal bead
all hang off `Registry.begin` (ADR 0003, ADR 0017). A recording that wrote to
the wiki as it went would be a write with none of them.

**A page that can open a microphone must never do it by itself.** A reload, a
dropped connection and an unplugged headset all leave a page that *could*
carry on. Carrying on is the failure: nobody in the room knows it is
recording again.

There is also a constraint from where this was written: no household hardware
and no speech model. So this record separates a contract that could be built
and tested from choices that can only be measured on the real thing.

## Decision

**The browser sends audio straight to a voice service on the household's own
hardware, paired per device, and this app's server is not on that path.**
`static/voice.js` is the page's whole side of it and contains no call to
`/api/`. In a passive discussion the agent is sent nothing, and the way that
is kept true is that the module has no code that could.

**The contract is fixed before the models are.** `voice/stub_service.py` is a
stand-in that speaks the wire contract and has no speech model: it counts and
discards audio and answers from a fixed script. The Voice tab is built against
it, and `tests/test_voice_stub.py` pins the parts a real service must also
keep. It is not in the image.

The contract is the issue's proposed API with these additions, each one forced
by building the page:

- `GET /capabilities`, unauthenticated, says what the service can do and
  whether it is a stand-in. The page prints "this transcript is a fixed
  script" from it, on the setup form and again on the review.
- `POST /pair` exchanges a code the service shows for a token that expires.
  REST calls carry it as a bearer token. A browser cannot set a header on a
  WebSocket and a token in a URL reaches logs, so the stream's **first
  message** is the token.
- `POST /sessions` refuses without `consent: true`. The checkbox is the
  page's; the refusal is the service's, so a second client cannot skip it.
- A chunk is a binary frame: sequence number and duration, 4 bytes each,
  then audio. The service acknowledges each one **after** sending every
  segment revision it caused, so an ack also means "you have seen everything
  this chunk changed". A sequence number already stored is acknowledged again
  and not counted; one ahead of what is expected gets `nack` with the number
  wanted.
- **Gaps are recorded by the service's clock, not the page's.** `pause` and
  `resume` are messages on the stream, and a stream that closes without a
  pause opens a gap too, because the page that caused it may be gone.
- Speakers are a map on the session (`s1` → label, optional name), and a
  segment points at a key. Renaming someone everywhere is therefore one write
  (`PATCH /sessions/{id}/speakers/{key}`), not one per line, and
  `POST /sessions/{id}/speakers` adds a person the diarizer never separated.
  `guest`, `unknown` and `ignore` are in every session and cannot be renamed.
- **A correction is stored beside what the machine said, never over it.**
  `PATCH .../segments/{id}` with a value sets it, with `null` takes it back.
  That is what lets the reprocess after Stop leave a correction alone, and
  what lets Undo leave no "corrected" mark behind.

**The microphone opens from a press of Start or Resume and from nothing
else.** Opening Voice, pairing and filling in the setup form do not touch it.
Pause and Stop stop the recorder and the tracks in the same tick. A lost
connection, a lost device and a reload all end in one state, `interrupted`,
which says the microphone is off and why, and waits. After a reload the page
asks the service what it has and shows it; it does not reconnect the stream.

**Nothing leaves the service for the wiki or the agent in this step.** There
is no Save, no recap and no Talk yet. When they come they go through the door
every message uses (`main._submit`), as one turn with one savepoint, and the
recap runs under the guard plan mode already has (`guards.plan_guard_for`,
ADR 0027), which refuses every file-editing tool for a whole turn.

**It ships dark.** The Text | Voice switch appears only on a device that has
opened the app once with `?voice=1` (`?voice=0` turns it off). Until a
household runs a service there is nothing to pair with, and a tab that leads
to a form nobody can fill in is noise.

## What is built, and what is not

Built: the switch, pairing, the setup form with its "where this goes" list,
Discussion in Passive, pause and resume, the three interruptions, Stop,
review with text edits, relabelling one line or every line of a speaker with
a preview, an undo stack, Discard, and a recording indicator with Stop in the
app bar on every pane.

Not built, and said so on screen where it shows: Talk (the option is there,
disabled, "Not built yet"); On demand and Facilitator; replay; recap; Save
selected; anything about remembered voices.

## Open, and not to be settled by reasoning

1. **Can the hosted page reach the service at all?** This is the issue's
   first spike and nothing here measures it. An https page may call only
   https, or plain http on its own machine; `serviceOrigin` in `voice.js`
   encodes exactly that and no more. A certificate a phone trusts for a
   machine on the home network, and whatever a browser asks before a public
   page talks to a private address, are both unmeasured. If it cannot be made
   to work the fallback is a companion page served by the service itself.
2. **What the audio is.** The page sends `MediaRecorder` chunks and names the
   format in a `format` message. That is a container stream, a different one
   per browser, and a new one after every Resume. Raw PCM from an
   `AudioWorklet` would be the same everywhere and costs more to send. The
   service decides, on the hardware.
3. **Who may pair.** A code on the service's screen proves someone was in the
   room once. It does not tie a device to a household member, and the service
   knows nothing of Cloudflare Access. Whether this app should instead mint
   the credential for someone it has already authenticated is undecided. The
   token lives in `localStorage` for its twelve hours.
4. **One submission per request.** `POST /api/conversations/{id}/messages`
   has no idempotency key today. Talk and Save both need one before they are
   built, or a retry is a second turn.
5. **Finding an old transcript.** The issue's API has no way to list
   sessions, so "Start another" leaves the previous one on the service and
   unreachable from the page. The page says so before doing it.
6. **Replay.** The issue's API has no endpoint that returns audio.

## Consequences

- Text chat is untouched and works with no service: the Voice view hides the
  log and the composer and empties neither.
- While a recording is open the conversation picker is disabled. The
  recording is bound to the conversation it started in, and after a reload it
  stays bound to that one even if another is open, which the capture bar
  states.
- A reload mid-recording loses whatever audio the service had not
  acknowledged: unsent chunks live in memory. The service records the gap as
  a lost connection, because from its side that is what it was.
- The service is a second thing to run, secure and keep alive, on hardware
  this repository does not deploy to. `voice/` is linted and typed with
  `app/` and is outside the image.
- The app's server learns nothing about a recording. That is the point, and
  it also means nothing here appears in a conversation's log, in `kb log`, or
  in a signal bead until something is deliberately saved.

## Note on verification

Measured: `tests/test_voice_stub.py`, twelve tests in the fast tier, against
the stand-in service. And the page itself, driven in headless Chromium with a
fake microphone against that service and a mocked `/api`, at desktop size and
under Pixel 6 Pro emulation: the microphone is not opened before Start or
after a reload or a dropped stream (counted by wrapping `getUserMedia`), Pause
and Stop leave no live track, the transcript does not move while paused, each
interruption leaves a gap on the record, three corrections and three undos
return the transcript to what it was, and the mocked server saw no request
other than reads for the whole session. That harness is not committed.

Not measured: anything with a real voice, a real model, a real phone, Safari,
a real network between a hosted page and a home machine, or a recording
longer than a minute. The 30-minute two-person acceptance run in the issue
has not been done.
