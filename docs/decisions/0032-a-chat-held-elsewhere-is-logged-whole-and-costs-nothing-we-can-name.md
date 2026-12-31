# 0032 — A chat held elsewhere is logged whole, and what it cost is not ours to name

**Status:** accepted

## Context

The household talks to Claude in more places than this app: on claude.ai, and
in Claude Code. Neither knows what the wiki holds, and nothing said there is
found by `mcp__chats__search`. The owner asked for both directions: let those
chats see everything here, and log them into the chat store, attributed to
the person, tagged with where they happened, with an honest line in the cost
log.

`/mcp` already lets a person in as themselves (ADR 0014's amendment), so the
way in existed. What it offered did not fit:

- `query` runs a whole agent turn to answer a question. It costs money, takes
  a while and is refused while anything else runs (ADR 0009).
- ADR 0029 kept the chats from every `/mcp` caller, because the callers it had
  in mind were machines acting for the household as a whole.
- There was no way to write a chat that this app did not itself hold.

## Decision

**Direct reads, one tool that logs a turn, and a table of its own for turns
nobody here ran.**

**The reads are rows this app already serves to a browser.** `wiki_search`,
`wiki_read`, `wiki_list`, `tasks_list`, `chats_search` and `chats_read` run no
turn and no model, so they answer while a turn is running and need no
savepoint. A long page or list comes in parts and says how much is left. A
wiki that could not be read says that, never that it is empty.

**Chats are open to a person and still closed to a machine.** A member signed
in as themselves can open every chat in a browser already. A service token
still gets none: that half of ADR 0029 stands. The two are told apart by the
token's subject, not the email, since a service token is mapped onto a real
member's address and the two can be equal.

**A turn is written whole or not at all.** The message arrives when it is
sent and the reply minutes later. A `user_message` with no terminal event is a
turn every client draws as still working. So `log_turn` holds the message in
`outside_turns` and writes both when the reply comes. A message whose reply
never comes is written when a later turn in that chat finishes, or at the
first startup a day on, and says that no reply was logged.

**The author is whoever signed in.** There is no argument for it. The account
on claude.ai does not matter: a person may use this from a work account there
and be themselves here. The email is part of the chat's derived id, so one
person cannot write into another's logged chat.

**The id says it is outside.** Ours are random (UUID version 4) and these are
derived (version 5) from author, app and that app's own chat id. The same chat
lands in the same place with no lookup, and `outside.is_outside` needs no
query.

**It is a record, not a conversation.** A message posted to one is a 409: the
agent was not in it and has no session to resume, and an answer would look as
if it had read it. No Revert, since it wrote nothing here, and no Flag, since
the reply was not this agent's. The page does not open one by itself, and the
list counts its limit separately for each kind, or a week of logged chats
would push the household's own off it. Search credits a reply to "Claude, on
claude.ai", so the agent does not take it for its own words.

**No row in `conversation_turns`.** A revert lists every row there with no
savepoint as something it would also undo (ADR 0003's amendment). Every revert
would have claimed to undo whatever was said on claude.ai since.

**No row in `turn_outcomes`, and no cost.** That table is the denominator for
failure rates, and nobody here saw how such a turn ended. It is also the cost
ledger, where an uncosted turn sets off "No cost recorded" and takes away the
comparison with the period before. The Costs view shows these turns under
their own heading: how many, in how many chats, and the model and effort their
app reported. There is no cost, no token count and no column for either,
because nothing reports them. An estimate from the visible text would leave
out thinking, tool calls and cached context, which is most of a turn, and ADR
0031 already refused a price table. "Not reported" is a value; zero is not.

## Consequences

- **Everything logged is read by the whole household.** There is no private
  chat here (ADR 0012), so a chat about someone's work, or about another
  member, is open to all of them. What keeps that right is what a person
  chooses to log. A plugin should be installed on the account whose chats
  belong here, not on every account a person has.
- A search made from claude.ai goes to Voyage when `VOYAGE_API_KEY` is set, as
  a search made here does. And what these tools return becomes part of a chat
  held by Anthropic under that account's terms.
- A logged reply may quote a web page or an email, and a reflection can find
  it by search. This is the risk ADR 0029 accepted for chats held here, with a
  wider mouth. What bounds it is the same: a reflection's remit and its Undo.
- `source` and `account` are what the caller said. They are labels.
- A model switched partway through a turn, and any subagent's, is not seen.
- A turn's time is when it was logged. For one settled late, that is late.
- Nothing deletes a logged chat but SQL. It can be archived, as any can.
- Not built: joining an `/mcp` turn's cost to the outside chat that asked for
  it. Those turns are in the ledger as `mcp`, with their real cost.

## Note on verification

Measured on a real Postgres 16: each rule above that is about rows, in
`tests/test_outside.py`, including two copies sent at once, a write whose
answer was lost, a NUL in a message, and an upgrade from the schema before
this one. Ten deliberate faults (the lock, the subject check, the settling
order and so on) each fail a test.

Measured end to end: Claude Code 2.1.358 with `mcp_tool` hooks on
`UserPromptSubmit` and `Stop`, a stub model, and this code over HTTP. Two
turns, the second resumed with `--continue`, landed in one chat with their
model and effort. The hook's input carried no token count and no cost, which
is what the paragraph on cost rests on.

Looked at in a headless browser on a stubbed API, phone and desktop: the list,
a logged chat, the Costs section, and an `<img onerror>` as an account and a
model name.

Not verified: a claude.ai chat. Whether its hooks may call a connector is not
documented. Nor has any model called the read tools, and the container tier
has not been run on this change by its author.
