# Where the open beads went

This repository's bead ledger is retired (`CLAUDE.md`, "The work ledger").
`issues.jsonl` beside this file is the frozen record and is not edited. On the
day the ledger stopped it held 22 open beads and one deferred. The ones still
worth doing were moved to GitHub issues, labelled `from-beads`.

| Bead | Issue | Title |
|---|---|---|
| `img-u33` | #90 | Decide which Jev purposes have earned JEV_ENFORCE |
| `img-1ry` | #91 | Front door: one Jev request per incoming message |
| `img-rlx` | #92 | Incremental lint: let changed chunks be checked against their neighbours |
| `img-peh` | #93 | Model routing, skill suggestion and a scheduler - needs its own ADR |
| `img-886` | #94 | @agent addressing so two household members can talk without spending a turn |
| `img-0og` | #95 | Take the cheap model changes that need no Jev: kb-query and titling on a smaller model, AGENT_MODEL to the current Sonnet |
| `img-r7o` | #96 | Switching _run_turn from query() to ClaudeSDKClient hung indefinitely in prod |
| `img-2jj` | #97 | PostgresSessionStore never persists: agent_sessions has 0 rows on prod despite healthz=ready |
| `img-z3x` | #98 | mount-kb.sh aborts on a .env line whose key is not a shell identifier |
| `img-hiq` | #99 | [bug] mcp is capped below 2.0; port app/mcp_server.py to the 2.x surface |
| `img-df9` | #100 | Review the two Google MCP packages on every version bump |
| `kb-56n` | #101 | Eval-gate a candidate skill by replaying the turn that produced the signal |
| `img-57r` | #102 | Teach ingest to stop hand-maintaining index.md where a view covers it |
| `img-2kf` | #103 | Presence and typing indicators for shared conversations |
| `img-udo` | #104 | No reminder reaches anyone when a connected service is about to expire |
| `img-5l7` | #105 | This repo has no Stop guard on its own Claude Code sessions |
| `img-0pv` | #106 | Scope savepoints per user so concurrent turns can actually run |
| `img-n7g` | #107 | MCP management UI: surfacing, add/remove, and per-user OAuth |
| `img-w7p` | #108 | A scheduled run marks a chat but reaches no phone |

Not moved:

| Bead | Why |
|---|---|
| `img-hb0` | Done: a conversation is titled after its first successful turn (`agent._maybe_title_conversation`). |
| `img-idq` | Done: `cards` is the third directory-view layout (amendment in `docs/decisions/0018`). |
| `kb-1m7` | Done: a skill's page in the Skills view shows its instructions and lists its other files. The id also exists in production's task ledger, and that copy was not checked or closed here: if it is still open it needs a line in `docs/shipped-beads.jsonl`, after the id is verified against production (the `ship` skill). |
| `kb-3sv` | Deferred, never decided: `docs/decisions/0008` records the gate as overridden twice. #101 names it. |
