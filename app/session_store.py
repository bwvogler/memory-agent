"""Postgres-backed SessionStore for agent transcripts.

By default the agent SDK writes session transcripts to local disk, where they
are lost on restart, scale-down, or a move to another node. A SessionStore
mirrors them to durable storage.

Three things worth knowing about how SessionStore behaves:

  * Transcripts only. It does NOT mirror CLAUDE.md memory files or other
    working-directory artifacts. Those need their own strategy - in this
    project, they live in the TigerFS mount (docs/decisions/0004).
  * Mirror, not replacement. The subprocess writes to local disk first and the
    store receives a copy of each batch; local writes stay authoritative.
  * Rejected batches are retried up to three times, then dropped with a
    `{"type": "system", "subtype": "mirror_error"}` message. Alert on those if
    durability matters to you.

Reference: https://code.claude.com/docs/en/agent-sdk/session-storage

This adapter reuses the same database that backs the knowledge base, so a
deployment needs exactly one Postgres.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import time
from typing import TYPE_CHECKING, Any

import asyncpg

from . import costing
from .pool_close import close_pool

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from datetime import datetime

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_sessions (
    session_id TEXT PRIMARY KEY,
    user_email TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS agent_session_lines (
    session_id TEXT NOT NULL REFERENCES agent_sessions(session_id) ON DELETE CASCADE,
    seq BIGSERIAL,
    line JSONB NOT NULL,
    written_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, seq)
);

CREATE INDEX IF NOT EXISTS agent_session_lines_session_idx
    ON agent_session_lines (session_id, seq);

-- The skill-usage ledger (app/signals.py). Deliberately here rather than in a
-- store of its own: this class already owns the durable-Postgres role and the
-- pool, and one more small table is cheaper than a second connection path.
--
-- Every turn is recorded, not just failing ones. A skill that loads on every
-- turn appears in every failure by construction, so a table of failures alone
-- cannot distinguish a bad skill from a common one.
CREATE TABLE IF NOT EXISTS turn_outcomes (
    turn_id TEXT PRIMARY KEY,
    user_email TEXT,
    outcome TEXT NOT NULL,
    terminal_reason TEXT,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS turn_skill_uses (
    turn_id TEXT NOT NULL REFERENCES turn_outcomes(turn_id) ON DELETE CASCADE,
    skill TEXT NOT NULL,
    PRIMARY KEY (turn_id, skill)
);

CREATE INDEX IF NOT EXISTS turn_skill_uses_skill_idx ON turn_skill_uses (skill);

-- What each turn cost, as the CLI itself reported it on the turn's final
-- ResultMessage (app/signals.py). ADD COLUMN IF NOT EXISTS rather than a new
-- CREATE TABLE: this table already exists in every deployment, and CREATE
-- TABLE IF NOT EXISTS above would silently leave an old one without them.
-- All nullable - a turn recorded before these existed, or one that died
-- before its result arrived, has no figures, and NULL says so where 0 would
-- claim the turn was free. `kind` is chat, mcp or reflection.
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS kind TEXT;
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS input_tokens BIGINT;
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS output_tokens BIGINT;
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS cache_read_tokens BIGINT;
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS cache_write_tokens BIGINT;
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS cost_usd DOUBLE PRECISION;
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS model_rounds INTEGER;
-- The CLI's own split of the turn by model: {model: {input_tokens, ...,
-- cost_usd}}. It is how a subagent's spend is told from the main model's.
-- NULL for a turn recorded before this existed, like the columns above.
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS model_usage JSONB;
-- `cost_usd` and `model_usage` are THIS TURN's. The CLI reports both as
-- running totals for its session, which later turns resume (app/costing.py),
-- so the totals are kept as reported in these three and the turn's own share
-- is the difference from the session's previous row. NULL `session_cost_usd`
-- on a row with a cost marks one written before this existed, whose
-- `cost_usd` is still a session total: repair_session_costs fixes those.
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS session_id TEXT;
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS session_cost_usd DOUBLE PRECISION;
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS session_model_usage JSONB;
CREATE INDEX IF NOT EXISTS turn_outcomes_session_idx
    ON turn_outcomes (session_id, recorded_at);
-- The part of `cache_write_tokens` written to the one-hour cache (2x an input
-- token; the rest, to the five-minute one, 1.25x). NULL when not reported.
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS cache_write_1h_tokens BIGINT;
-- The reasoning effort the CLI reported for the turn's own model. NULL for a
-- turn from before this existed, and for one whose hooks never said.
ALTER TABLE turn_outcomes ADD COLUMN IF NOT EXISTS effort TEXT;

-- Model calls that are not turns. Today that is one: the conversation title
-- (agent._maybe_title_conversation). They are kept out of turn_outcomes
-- because those rows are the denominator for per-skill failure rates, and a
-- title is not a turn - but a call nothing records is a cost nobody can see.
-- Tokens and the model, not dollars: a direct Messages call reports no cost,
-- and this app keeps no price table (see signals.usage_of).
CREATE TABLE IF NOT EXISTS side_calls (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    called_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    purpose TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens BIGINT,
    output_tokens BIGINT
);

-- Every question app/decide.py put to Jev, beside what the existing rule did
-- (`baseline`), what the answer said to do (`verdict`), whether that changed
-- anything (`acted`) and - where the app later learns it - what happened
-- (`outcome`). `detail` carries probabilities and references, never a copy of
-- the text that was sent. See docs/decisions/0022.
CREATE TABLE IF NOT EXISTS jev_decisions (
    id TEXT PRIMARY KEY,
    asked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    purpose TEXT NOT NULL,
    turn_id TEXT,
    model TEXT,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    baseline TEXT NOT NULL,
    verdict TEXT NOT NULL,
    acted BOOLEAN NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    outcome JSONB
);

CREATE INDEX IF NOT EXISTS jev_decisions_purpose_idx
    ON jev_decisions (purpose, asked_at);

-- Household-shared, durable chat conversations (app/conversations.py). A
-- conversation is the unit a reload rejoins and multiple people watch live;
-- see docs/decisions/0017. `data` is TEXT, not JSONB: Event.data is sometimes
-- a JSON payload and sometimes a raw string (text_delta, session), and
-- app/main.py's _sse_escape depends on that distinction - round-tripping
-- through jsonb would reorder keys and break byte-identical replay.
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT,
    session_id TEXT,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    archived BOOLEAN NOT NULL DEFAULT false
);

-- When a scheduled run last left something here nobody has been told about
-- (app/schedule.py). Each device compares it with when it last opened the chat.
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS news_at TIMESTAMPTZ;

-- Set on a chat that happened in another Claude app and was logged here
-- (app/outside.py, docs/decisions/0033): which app, and which of the person's
-- accounts there. Both are what the caller said, a label and not proof. NULL
-- on every chat held here.
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS source TEXT;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS source_account TEXT;

CREATE TABLE IF NOT EXISTS conversation_events (
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    seq BIGINT NOT NULL,
    turn_id TEXT,
    kind TEXT NOT NULL,
    data TEXT NOT NULL,
    actor TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (conversation_id, seq)
);

-- GET /api/related reads the latest `related` events, and for each the tool
-- calls later in its turn, out of a log that is mostly text deltas. Both are
-- partial, so an ordinary event's insert pays two predicates and no entry.
-- Without the second, "later in the same turn" walks the primary key from
-- the event to the end of its conversation, once per lookup: measured on one
-- 600,000-event conversation, that ran past this pool's ten seconds.
CREATE INDEX IF NOT EXISTS conversation_events_related_idx
    ON conversation_events (created_at) WHERE kind = 'related';
CREATE INDEX IF NOT EXISTS conversation_events_tool_use_idx
    ON conversation_events (conversation_id, turn_id, seq) WHERE kind = 'tool_use';
-- One per turn: the CLI session a turn began or resumed. session_baseline
-- asks whether a scheduled run got as far as beginning one.
CREATE INDEX IF NOT EXISTS conversation_events_session_idx
    ON conversation_events (conversation_id, turn_id) WHERE kind = 'session';

CREATE TABLE IF NOT EXISTS conversation_turns (
    turn_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    actor_email TEXT NOT NULL,
    savepoint TEXT,
    state TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at TIMESTAMPTZ
);
-- `Turn.kind`: `chat`, `scheduled`, or `outside` for the wiki writes a chat
-- held in another Claude app made (app/outside_writes.py). Null for turns from
-- before the column.
ALTER TABLE conversation_turns ADD COLUMN IF NOT EXISTS kind TEXT;

CREATE INDEX IF NOT EXISTS conversation_turns_conv_idx
    ON conversation_turns (conversation_id);

-- Turns that ran in another Claude app (app/outside.py). NOT in
-- conversation_turns: a revert lists every row there with no savepoint as
-- something it would undo, and a chat on claude.ai is not. NOT in
-- turn_outcomes: those rows are the denominator for failure rates and the
-- cost ledger, and nobody here saw how such a turn ended or what it cost.
-- There is no cost or token column on purpose: nothing reports either.
--
-- `message` holds a message whose reply has not arrived, and is cleared when
-- the turn is written to conversation_events, which is where its text lives.
-- `related` is the same for the `related` event of the pages offered with
-- that message (app/related.py): it is logged with the turn.
CREATE TABLE IF NOT EXISTS outside_turns (
    turn_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    actor_email TEXT NOT NULL,
    source TEXT NOT NULL,
    account TEXT,
    message TEXT,
    related TEXT,
    model TEXT,
    effort TEXT,
    replied BOOLEAN,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    logged_at TIMESTAMPTZ
);
-- For a database made before the column was in the statement above.
ALTER TABLE outside_turns ADD COLUMN IF NOT EXISTS related TEXT;
CREATE INDEX IF NOT EXISTS outside_turns_waiting_idx
    ON outside_turns (conversation_id) WHERE logged_at IS NULL;
CREATE INDEX IF NOT EXISTS outside_turns_logged_idx ON outside_turns (logged_at);
"""


# Search over what was said in chat (app/chat_search.py, docs/decisions/0029).
# NOT part of SCHEMA, and run by its own method: SCHEMA is one statement, so a
# failure in a search table would take conversations and transcripts down
# with it - the reason app/search.py gives for keeping kb_chunks out too.
#
# A table of its own rather than an index on conversation_events, because a
# reply is stored one `text_delta` per token: no single row holds a word that
# was streamed in two pieces, let alone a sentence. A passage is a whole
# message, or a paragraph-bounded piece of a long one.
#
# `conversation_index_state` is how far each conversation has been read. It
# is a table rather than a column on `conversations` so everything this
# feature owns can be dropped without touching a table something else needs.
PASSAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_passages (
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    seq BIGINT NOT NULL,
    part INTEGER NOT NULL DEFAULT 0,
    turn_id TEXT,
    role TEXT NOT NULL,
    actor TEXT,
    said_at TIMESTAMPTZ NOT NULL,
    content TEXT NOT NULL,
    tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
    PRIMARY KEY (conversation_id, seq, part)
);
CREATE INDEX IF NOT EXISTS conversation_passages_tsv_idx
    ON conversation_passages USING gin (tsv);

CREATE TABLE IF NOT EXISTS conversation_index_state (
    conversation_id TEXT PRIMARY KEY
        REFERENCES conversations(id) ON DELETE CASCADE,
    indexed_seq BIGINT NOT NULL
);

-- A turn whose wiki writes were rolled back because an EARLIER turn was
-- reverted. The turn someone clicked Revert on is `reverted` in
-- turn_outcomes; the later turns its workspace-wide reset took with it are
-- not, on purpose - nobody called them wrong, and that table is the
-- denominator for per-skill failure rates. But a reply saying "I've added it
-- to the boiler page" is no longer true of them either, and search must say so.
CREATE TABLE IF NOT EXISTS conversation_turns_undone (
    turn_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    undone_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

# Every term is optional (`any_term`), because a question asked in passing -
# "what did we say about the boiler last month" - names words the passage
# never used, and AND-ing them finds nothing. A passage holding all of them
# still comes first. The OR query is built from plainto_tsquery's own text,
# cast back rather than re-parsed, so each lexeme is stemmed exactly once.
#
# `within` is a passage's place among its own chat's matches. The first few
# from each chat are ranked ahead of the rest, so one long conversation about
# a subject does not push every other chat off the page - but the rest still
# follow, because a household that keeps a single chat has nowhere else for
# its matches to be. The headline is computed in the outer select, for the
# rows returned and no others.
# The event kinds whose payload a chat-index pass needs. Named here because
# the query that drops every other payload is here, and a kind added to
# `chat_search.build_passages` without being added to this arrives empty.
INDEX_DATA_KINDS = ("user_message", "text_delta", "text", "user_message_read")

_PASSAGE_SEARCH_SQL = """
WITH q AS (
    SELECT plainto_tsquery('english', $1) AS all_terms,
           replace(plainto_tsquery('english', $1)::text, '&', '|')::tsquery
               AS any_term
),
matched AS (
    SELECT p.conversation_id, p.seq, p.part, p.turn_id, p.role, p.actor,
           p.said_at, p.content,
           (p.tsv @@ q.all_terms) AS has_all,
           ts_rank_cd(p.tsv, q.any_term, 1)::float8 AS score
    FROM   conversation_passages p, q
    WHERE  p.tsv @@ q.any_term
      AND  ($4::timestamptz IS NULL OR p.said_at >= $4)
      AND  ($5::timestamptz IS NULL OR p.said_at < $5)
),
ranked AS (
    SELECT m.*,
           row_number() OVER (
               PARTITION BY m.conversation_id
               ORDER BY m.has_all DESC, m.score DESC, m.said_at DESC,
                        m.seq, m.part
           ) AS within
    FROM   matched m
)
SELECT r.conversation_id, r.seq, r.part, r.turn_id, r.role, r.actor,
       r.said_at, r.has_all, r.score, c.title, c.source, o.outcome,
       (u.turn_id IS NOT NULL) AS undone,
       ts_headline('english', r.content, q.any_term,
           'MaxFragments=2, MinWords=8, MaxWords=30, '
           'StartSel=**, StopSel=**, FragmentDelimiter= … ') AS snippet
FROM   ranked r
JOIN   conversations c ON c.id = r.conversation_id
LEFT   JOIN turn_outcomes o ON o.turn_id = r.turn_id
LEFT   JOIN conversation_turns_undone u ON u.turn_id = r.turn_id,
       q
-- A total order, for the reason app/search.py gives: without one, the rows a
-- larger LIMIT returns first need not be the rows a smaller one returned.
ORDER  BY (r.within <= $3) DESC, r.has_all DESC, r.score DESC,
          r.said_at DESC, r.conversation_id, r.seq, r.part
LIMIT  $2
"""

# The passages either side of one, oldest first. Two bounded scans of the
# primary key rather than a window over the whole chat.
#
# A passage is addressed by (seq, part), never by seq alone: a message over
# the cut is several rows sharing a seq, and a turn's whole reply is one
# message. Bounding on seq alone returned the first pieces of a long reply
# whichever piece had matched, and left its middle reachable from nowhere.
_PASSAGE_AROUND_SQL = """
(SELECT p.seq, p.part, p.turn_id, p.role, p.actor, p.said_at, p.content,
        o.outcome, (u.turn_id IS NOT NULL) AS undone,
        (SELECT max(x.part) FROM conversation_passages x
         WHERE x.conversation_id = p.conversation_id AND x.seq = p.seq)
            AS last_part
 FROM   conversation_passages p
 LEFT   JOIN turn_outcomes o ON o.turn_id = p.turn_id
 LEFT   JOIN conversation_turns_undone u ON u.turn_id = p.turn_id
 WHERE  p.conversation_id = $1 AND (p.seq, p.part) < ($2::bigint, $4::int)
 ORDER  BY p.seq DESC, p.part DESC
 LIMIT  $3)
UNION ALL
(SELECT p.seq, p.part, p.turn_id, p.role, p.actor, p.said_at, p.content,
        o.outcome, (u.turn_id IS NOT NULL) AS undone,
        (SELECT max(x.part) FROM conversation_passages x
         WHERE x.conversation_id = p.conversation_id AND x.seq = p.seq)
            AS last_part
 FROM   conversation_passages p
 LEFT   JOIN turn_outcomes o ON o.turn_id = p.turn_id
 LEFT   JOIN conversation_turns_undone u ON u.turn_id = p.turn_id
 WHERE  p.conversation_id = $1 AND (p.seq, p.part) >= ($2::bigint, $4::int)
 ORDER  BY p.seq ASC, p.part ASC
 LIMIT  $3 + 1)
ORDER BY seq ASC, part ASC
"""


# The same hazard app/kb.py documents for the KB pool, on the pool that holds
# conversations and transcripts: a pooled connection can go silent without
# this process hearing (the host suspends with its sockets open and the
# database closes its end), asyncpg has no default timeout, and the next
# statement then waits on a socket nothing will answer. Here that is the chat
# pane that never loads, or a turn whose events are never written.
#
#   COMMAND   one statement. Everything in this file is a small read or write;
#             ten seconds is already "something is wrong".
#   CONNECT   opening a connection, including a hosted database waking up.
#   SCHEMA    start()'s migration, which creates indexes and may be slow once.
#   IDLE      after this long without a statement the pool's connections are
#             replaced before use. Wall clock on purpose - see kb.py.
SESSION_COMMAND_TIMEOUT_SECONDS = 10.0
SESSION_CONNECT_TIMEOUT_SECONDS = 15.0
SESSION_SCHEMA_TIMEOUT_SECONDS = 120.0
SESSION_IDLE_EXPIRE_SECONDS = 240.0
# The one read that is not small: every event of a chat past its mark, which
# on the first pass after a deploy is the chat's whole history. It runs
# detached (app/chat_search.py), so nobody is waiting on it.
SESSION_INDEX_READ_TIMEOUT_SECONDS = 60.0


def _jsonb(value: object) -> Any:
    """A JSONB column as Python. asyncpg hands one back as its text."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


# What a dead or dying connection raises. A SQL error is not in here.
_CONNECTION_FAULTS = (
    TimeoutError,
    OSError,
    asyncpg.PostgresConnectionError,
    asyncpg.InterfaceError,
)


def _retry_read[**P, R](
    method: Callable[P, Awaitable[R]],
) -> Callable[P, Awaitable[R]]:
    """Run a read-only store method once more if its connection was dead.

    Only for methods that write nothing. A write is never retried here: a
    statement that timed out may still have run, `append` and
    `record_decision` are not idempotent, and the caller that flushes
    conversation events already retries a failed flush whole. By the time the
    retry runs, `_conn` has terminated the dead connection and marked the rest
    of the pool stale, so it lands on a fresh one.
    """

    @functools.wraps(method)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await method(*args, **kwargs)
        except _CONNECTION_FAULTS as exc:
            log.warning(
                "session store read hit a dead connection (%s); "
                "retrying on a fresh one",
                type(exc).__name__,
            )
            return await method(*args, **kwargs)

    return wrapper


class PostgresSessionStore:
    """Minimal SessionStore: append transcript batches, read them back.

    The SDK's SessionStore protocol is small but versioned; if your SDK release
    expects different method names, adapt here - nothing else in the project
    touches transcript persistence.
    """

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None
        self._last_used = 0.0

    async def start(self) -> None:
        self._pool = await asyncpg.create_pool(
            self._dsn,
            min_size=1,
            max_size=4,
            command_timeout=SESSION_COMMAND_TIMEOUT_SECONDS,
            timeout=SESSION_CONNECT_TIMEOUT_SECONDS,
        )
        async with self._conn() as conn:
            await conn.execute(SCHEMA, timeout=SESSION_SCHEMA_TIMEOUT_SECONDS)
        log.info("session store ready")

    async def close(self) -> None:
        """Close the pool, bounded and without raising (see app/pool_close.py)."""
        if self._pool:
            pool = self._pool
            self._pool = None
            await close_pool(pool, "session store")

    def _ready(self) -> asyncpg.Pool:
        """The pool, or a message saying what actually went wrong.

        Every method below used to open with `assert self._pool is not None`.
        python -O strips asserts, and then the same methods fail with
        "NoneType has no attribute acquire" - which says nothing about the
        store never having been started. Startup already tolerates an
        unreachable database (see _start_session_store in main), so being
        called before start() is a reachable state, not an impossible one.
        """
        if self._pool is None:
            raise RuntimeError(
                "session store used before start() succeeded; "
                "check /healthz for transcripts=unavailable"
            )
        return self._pool

    @contextlib.asynccontextmanager
    async def _conn(self) -> AsyncIterator[asyncpg.Connection]:
        """One pooled connection, which is never left waiting on a dead socket.

        Every method goes through here rather than `pool.acquire()`, for three
        things the pool does not do by itself:

        - connections are replaced before use after a long idle gap;
        - when the body fails with a connection fault, or is cancelled, the
          connection is *terminated*. Releasing it instead makes the pool
          reset it first, which waits on the same socket - measured at more
          than eight seconds for a cancel, where a stopped turn should stop;
        - a connection fault also marks every other pooled connection stale,
          since they went quiet together.

        `conn.transaction()` needs no help: measured, a transaction that dies
        on a dead socket costs one timeout, the same as a bare statement.
        """
        pool = self._ready()
        now = time.time()
        if now - self._last_used > SESSION_IDLE_EXPIRE_SECONDS:
            await pool.expire_connections()
        self._last_used = now

        conn = await pool.acquire(timeout=SESSION_CONNECT_TIMEOUT_SECONDS)
        try:
            yield conn
        except _CONNECTION_FAULTS:
            conn.terminate()
            await pool.expire_connections()
            raise
        except asyncio.CancelledError:
            conn.terminate()
            raise
        finally:
            await pool.release(conn)

    async def register(self, session_id: str, user_email: str) -> None:
        async with self._conn() as conn:
            await conn.execute(
                """
                INSERT INTO agent_sessions (session_id, user_email)
                VALUES ($1, $2)
                ON CONFLICT (session_id)
                DO UPDATE SET updated_at = now()
                """,
                session_id,
                user_email,
            )

    async def append(self, session_id: str, lines: list[str]) -> None:
        """Append a batch of JSONL transcript lines."""
        if not lines:
            return
        async with self._conn() as conn, conn.transaction():
            await conn.executemany(
                "INSERT INTO agent_session_lines (session_id, line) "
                "VALUES ($1, $2::jsonb)",
                [(session_id, line) for line in lines],
            )
            await conn.execute(
                "UPDATE agent_sessions SET updated_at = now() WHERE session_id = $1",
                session_id,
            )

    @_retry_read
    async def read(self, session_id: str) -> list[str]:
        async with self._conn() as conn:
            rows = await conn.fetch(
                "SELECT line::text FROM agent_session_lines "
                "WHERE session_id = $1 ORDER BY seq ASC",
                session_id,
            )
        return [r[0] for r in rows]

    # -- skill-usage ledger -------------------------------------------------

    async def record_turn_outcome(
        self,
        turn_id: str,
        user_email: str,
        outcome: str,
        terminal_reason: str | None,
        skills: list[str],
        *,
        kind: str | None = None,
        usage: dict[str, Any] | None = None,
        effort: str | None = None,
    ) -> None:
        """Record one finished turn, the skills it used and what it cost.

        `usage` is the turn's own figures as signals.per_turn left them,
        with the session's running totals beside them; a key it does not
        carry is stored as NULL, not 0.
        """
        usage = usage or {}
        models = usage.get("models")
        session_models = usage.get("session_models")
        async with self._conn() as conn, conn.transaction():
            await conn.execute(
                """
                INSERT INTO turn_outcomes
                    (turn_id, user_email, outcome, terminal_reason, kind,
                     input_tokens, output_tokens, cache_read_tokens,
                     cache_write_tokens, cost_usd, model_rounds, model_usage,
                     effort, session_id, session_cost_usd, session_model_usage,
                     cache_write_1h_tokens)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11,
                        $12::jsonb, $13, $14, $15, $16::jsonb, $17)
                ON CONFLICT (turn_id) DO UPDATE
                    SET outcome = EXCLUDED.outcome,
                        terminal_reason = EXCLUDED.terminal_reason,
                        kind = EXCLUDED.kind,
                        input_tokens = EXCLUDED.input_tokens,
                        output_tokens = EXCLUDED.output_tokens,
                        cache_read_tokens = EXCLUDED.cache_read_tokens,
                        cache_write_tokens = EXCLUDED.cache_write_tokens,
                        cost_usd = EXCLUDED.cost_usd,
                        model_rounds = EXCLUDED.model_rounds,
                        model_usage = EXCLUDED.model_usage,
                        effort = EXCLUDED.effort,
                        session_id = EXCLUDED.session_id,
                        session_cost_usd = EXCLUDED.session_cost_usd,
                        session_model_usage = EXCLUDED.session_model_usage,
                        cache_write_1h_tokens = EXCLUDED.cache_write_1h_tokens
                """,
                turn_id,
                user_email,
                outcome,
                terminal_reason,
                kind,
                usage.get("input_tokens"),
                usage.get("output_tokens"),
                usage.get("cache_read_tokens"),
                usage.get("cache_write_tokens"),
                usage.get("cost_usd"),
                usage.get("model_rounds"),
                json.dumps(models) if models else None,
                effort,
                usage.get("session_id"),
                usage.get("session_cost_usd"),
                json.dumps(session_models) if session_models else None,
                usage.get("cache_write_1h_tokens"),
            )
            if skills:
                await conn.executemany(
                    "INSERT INTO turn_skill_uses (turn_id, skill) "
                    "VALUES ($1, $2) ON CONFLICT DO NOTHING",
                    [(turn_id, skill) for skill in skills],
                )

    @_retry_read
    async def session_baseline(
        self, session_id: str, turn_id: str
    ) -> dict[str, Any] | None:
        """The running totals the session's latest earlier turn recorded.

        What `turn_id`'s own cost is measured from (app/costing.py). None for
        a session's first recorded turn. `turn_id` itself is left out so that
        recording a turn twice does not measure it from itself.

        One case is answered ahead of the session's own rows. If the latest
        costed turn before this one in its conversation is a row the startup
        repair has not reached - the repair failed, or an older image wrote
        it after a rollback - that row still holds the session's total in
        `cost_usd`, and it is newer than anything a row naming the session
        can say. Measuring from it is what stops this turn being charged the
        whole total, which is the defect the repair exists to undo. A
        scheduled run is never measured this way: it starts a session of its
        own, so nothing came before it.
        """
        async with self._conn() as conn:
            row = await conn.fetchrow(
                """
                SELECT o.cost_usd AS session_cost_usd,
                       o.model_usage AS session_model_usage,
                       (o.session_cost_usd IS NULL
                        AND o.session_model_usage IS NULL
                        AND (o.cost_usd IS NOT NULL
                             OR o.model_usage IS NOT NULL)) AS unrepaired
                FROM   conversation_turns mine
                JOIN   conversation_turns t
                       ON  t.conversation_id = mine.conversation_id
                       AND t.turn_id <> mine.turn_id
                JOIN   turn_outcomes o ON o.turn_id = t.turn_id
                WHERE  mine.turn_id = $1
                  AND  mine.kind IS DISTINCT FROM 'scheduled'
                  -- A scheduled run that began a session counts with or
                  -- without figures: nothing before it is this turn's
                  -- baseline, and the search stops there. Its `session`
                  -- event is the proof it began one; a run that failed in
                  -- setup has none, and the old session carries on past it.
                  AND  ((t.kind = 'scheduled' AND EXISTS (
                            SELECT 1 FROM conversation_events e
                            WHERE  e.conversation_id = t.conversation_id
                              AND  e.turn_id = t.turn_id
                              AND  e.kind = 'session'))
                        OR o.cost_usd IS NOT NULL OR o.model_usage IS NOT NULL
                        OR o.session_cost_usd IS NOT NULL
                        OR o.session_model_usage IS NOT NULL)
                ORDER  BY t.started_at DESC, o.recorded_at DESC
                LIMIT  1
                """,
                turn_id,
            )
            if row is None or not row["unrepaired"]:
                row = await conn.fetchrow(
                    """
                    SELECT session_cost_usd, session_model_usage
                    FROM   turn_outcomes
                    WHERE  session_id = $1
                      AND  turn_id <> $2
                      AND  (session_cost_usd IS NOT NULL
                            OR session_model_usage IS NOT NULL)
                    ORDER  BY recorded_at DESC
                    LIMIT  1
                    """,
                    session_id,
                    turn_id,
                )
        if row is None:
            return None
        return {
            "cost_usd": row["session_cost_usd"],
            "models": _jsonb(row["session_model_usage"]),
        }

    async def repair_session_costs(self, limit: int = 5000) -> int:
        """Turn costs recorded as session totals into each turn's own.

        Rows written before `session_cost_usd` existed carry the CLI's running
        total in `cost_usd` and `model_usage`. For a conversation's turns that
        total grew with every turn, so each is re-measured from the one before
        it in the same conversation, in the order they started; a turn outside
        any conversation (reflection, review, MCP) ran in a session of its
        own, and its total already was its cost. Either way the total moves to
        the `session_*` columns, which is also what marks a row as done - a
        second run finds nothing. The conversation's current session id is
        written on its rows so the next live turn measures from the last of
        them. Returns how many rows were rewritten.

        A conversation's already-repaired rows are read too, and only read:
        an unrepaired row is measured from whatever came before it, repaired
        or not. Without that, rows an older image wrote after a rollback, or
        the rest of a conversation a `limit` had cut in two, were measured as
        if their session had just begun and the money counted twice. `limit`
        bounds the rows rewritten in one run, not the rows read.

        A scheduled run starts a session of its own (`resume` is not passed),
        and the chat's later turns resume that one, so its row is measured
        from nothing. A total that does not fall is otherwise indistinguishable
        from a continued session, and that is the limit of this repair: a
        fresh session started for any other reason, whose first total
        happens to be above the old session's last, is under-charged by the
        old total.
        """
        async with self._conn() as conn, conn.transaction():
            rows = await conn.fetch(
                """
                WITH todo AS (
                    SELECT o.turn_id, t.conversation_id
                    FROM   turn_outcomes o
                    LEFT   JOIN conversation_turns t USING (turn_id)
                    WHERE  o.session_cost_usd IS NULL
                      AND  o.session_model_usage IS NULL
                      AND  (o.cost_usd IS NOT NULL OR o.model_usage IS NOT NULL)
                    ORDER  BY t.conversation_id NULLS LAST,
                              COALESCE(t.started_at, o.recorded_at), o.recorded_at
                    LIMIT  $1
                )
                SELECT o.turn_id, o.cost_usd, o.model_usage,
                       o.session_cost_usd, o.session_model_usage,
                       t.conversation_id, t.kind AS turn_kind, c.session_id,
                       o.turn_id IN (SELECT turn_id FROM todo) AS unrepaired,
                       (o.session_cost_usd IS NULL
                        AND o.session_model_usage IS NULL) AS total_in_cost
                FROM   turn_outcomes o
                LEFT   JOIN conversation_turns t USING (turn_id)
                LEFT   JOIN conversations c ON c.id = t.conversation_id
                WHERE  (o.cost_usd IS NOT NULL OR o.model_usage IS NOT NULL
                        OR o.session_cost_usd IS NOT NULL
                        OR o.session_model_usage IS NOT NULL)
                  AND  (o.turn_id IN (SELECT turn_id FROM todo)
                        OR t.conversation_id IN (
                             SELECT conversation_id FROM todo
                             WHERE  conversation_id IS NOT NULL))
                ORDER  BY t.conversation_id NULLS LAST,
                          COALESCE(t.started_at, o.recorded_at), o.recorded_at
                FOR UPDATE OF o
                """,
                limit,
            )
            updates = []
            last: tuple[str | None, float | None, Any] = (None, None, None)
            for row in rows:
                conversation = row["conversation_id"]
                if not row["unrepaired"]:
                    # Read, not rewritten: a repaired row's totals are in its
                    # session columns; one past the limit still has them in
                    # `cost_usd` and waits for the next run.
                    held = ("cost_usd", "model_usage")
                    if not row["total_in_cost"]:
                        held = ("session_cost_usd", "session_model_usage")
                    last = (conversation, row[held[0]], _jsonb(row[held[1]]))
                    continue
                total, models = row["cost_usd"], _jsonb(row["model_usage"])
                same = (
                    conversation is not None
                    and conversation == last[0]
                    and row["turn_kind"] != "scheduled"
                )
                cost, share = costing.turn_share(
                    total, models, last[1] if same else None, last[2] if same else None
                )
                last = (conversation, total, models)
                updates.append(
                    (
                        row["turn_id"],
                        cost,
                        json.dumps(share) if share else None,
                        row["session_id"],
                        total,
                        json.dumps(models) if models else None,
                    )
                )
            if updates:
                await conn.executemany(
                    """
                    UPDATE turn_outcomes
                    SET    cost_usd = $2, model_usage = $3::jsonb,
                           session_id = $4, session_cost_usd = $5,
                           session_model_usage = $6::jsonb
                    WHERE  turn_id = $1
                    """,
                    updates,
                )
        return len(updates)

    async def mark_turn_outcome(self, turn_id: str, outcome: str) -> None:
        """Overwrite a finished turn's outcome, e.g. when it is reverted."""
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE turn_outcomes SET outcome = $2 WHERE turn_id = $1",
                turn_id,
                outcome,
            )

    @_retry_read
    async def skill_signal_summary(self) -> list[dict]:
        """Per-skill turn counts by outcome - the denominator kb-3sv needs.

        `reverted` alone says nothing: a skill loaded on every turn is present
        in every revert. `turns` is what makes the rate meaningful.

        `last_used` is the epoch time of the latest turn that read the skill -
        a number rather than a timestamp so the row stays plain JSON. It is
        what tells a skill nothing reaches any more from one that works.

        `last_used` leaves reflection and review turns out, and is NULL for a
        skill only they have read. One of them opening a SKILL.md to judge it
        is not the skill being used, and counting it made a skill nothing
        reads look "used today" after a single look - which also refused its
        retirement for another 30 days, every time. Only that column: the
        counts beside it keep every kind, as `turn_totals` does, so the two
        share a denominator. A row from before `kind` existed counts as chat.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                SELECT u.skill,
                       count(*)                                        AS turns,
                       count(*) FILTER (WHERE o.outcome = 'reverted')  AS reverted,
                       count(*) FILTER (WHERE o.outcome = 'error')     AS errored,
                       count(*) FILTER (WHERE o.outcome = 'max_turns') AS max_turns,
                       count(*) FILTER (WHERE o.outcome = 'flagged')   AS flagged,
                       extract(epoch FROM max(o.recorded_at) FILTER (
                           WHERE coalesce(o.kind, 'chat')
                                 NOT IN ('reflection', 'review')
                       ))::float8                                      AS last_used
                FROM   turn_skill_uses u
                JOIN   turn_outcomes o ON o.turn_id = u.turn_id
                GROUP  BY u.skill
                ORDER  BY reverted DESC, turns DESC
                """
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def turn_totals(self) -> dict:
        """Overall turn counts by outcome, for context around the per-skill rates."""
        async with self._conn() as conn:
            row = await conn.fetchrow(
                """
                SELECT count(*)                                      AS turns,
                       count(*) FILTER (WHERE outcome = 'reverted')  AS reverted,
                       count(*) FILTER (WHERE outcome = 'error')     AS errored,
                       count(*) FILTER (WHERE outcome = 'max_turns') AS max_turns,
                       count(*) FILTER (WHERE outcome = 'flagged')     AS flagged
                FROM   turn_outcomes
                """
            )
        return dict(row) if row else {}

    @_retry_read
    async def no_skill_totals(self) -> dict:
        """Turn counts by outcome for turns that read no skill at all.

        The blind spot `skill_signal_summary` has by construction: a turn that
        used no skill joins to no row there, so a failure mode that only ever
        happens with no skill loaded is invisible in every per-skill rate while
        still being real. A large bucket is not itself alarming - most turns
        legitimately use no skill - but a failure concentrated here cannot be
        fixed by editing a skill, which is the distinction reflection needs.
        """
        async with self._conn() as conn:
            row = await conn.fetchrow(
                """
                SELECT count(*)                                        AS turns,
                       count(*) FILTER (WHERE o.outcome = 'reverted')  AS reverted,
                       count(*) FILTER (WHERE o.outcome = 'error')     AS errored,
                       count(*) FILTER (WHERE o.outcome = 'max_turns') AS max_turns,
                       count(*) FILTER (WHERE o.outcome = 'flagged')   AS flagged
                FROM   turn_outcomes o
                WHERE  NOT EXISTS (
                           SELECT 1 FROM turn_skill_uses u
                           WHERE  u.turn_id = o.turn_id
                       )
                """
            )
        return dict(row) if row else {}

    # -- cost ledger ---------------------------------------------------------

    @_retry_read
    async def cost_summary(self) -> list[dict]:
        """Spend by week and kind of turn, newest week first.

        `turns` counts every recorded turn and `costed` only those that carry
        a figure, so a week of turns recorded before the cost columns existed
        reads as "12 turns, 0 costed" rather than as twelve free ones. The
        median is beside the total because one long ingest moves a week's sum
        further than fifty ordinary turns do.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                SELECT to_char(date_trunc('week', recorded_at), 'YYYY-MM-DD') AS week,
                       COALESCE(kind, 'unknown')                  AS kind,
                       count(*)                                   AS turns,
                       count(cost_usd)                            AS costed,
                       COALESCE(sum(cost_usd), 0)::float8         AS cost_usd,
                       (percentile_cont(0.5) WITHIN GROUP (ORDER BY cost_usd))::float8
                                                                  AS median_cost_usd,
                       COALESCE(sum(input_tokens), 0)::bigint       AS input_tokens,
                       COALESCE(sum(cache_read_tokens), 0)::bigint
                                                                  AS cache_read_tokens,
                       COALESCE(sum(cache_write_tokens), 0)::bigint
                                                                  AS cache_write_tokens,
                       COALESCE(sum(output_tokens), 0)::bigint      AS output_tokens,
                       COALESCE(sum(model_rounds), 0)::bigint       AS model_rounds
                FROM   turn_outcomes
                GROUP  BY 1, 2
                ORDER  BY 1 DESC, 2
                """
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def cost_by_effort(self) -> list[dict]:
        """Spend by week, kind of turn and reasoning effort, newest week first.

        The same money as `cost_summary`, divided by the level the CLI said
        the turn's own model ran at. `not reported` is a turn from before the
        column existed or one whose hooks never said, kept as its own row so
        it is not read as a level.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                SELECT to_char(date_trunc('week', recorded_at), 'YYYY-MM-DD') AS week,
                       COALESCE(kind, 'unknown')                  AS kind,
                       COALESCE(effort, 'not reported')           AS effort,
                       count(*)                                   AS turns,
                       count(cost_usd)                            AS costed,
                       COALESCE(sum(cost_usd), 0)::float8         AS cost_usd,
                       (percentile_cont(0.5) WITHIN GROUP (ORDER BY cost_usd))::float8
                                                                  AS median_cost_usd,
                       COALESCE(sum(output_tokens), 0)::bigint    AS output_tokens,
                       COALESCE(sum(model_rounds), 0)::bigint     AS model_rounds
                FROM   turn_outcomes
                GROUP  BY 1, 2, 3
                ORDER  BY 1 DESC, 2, 3
                """
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def cost_rows(
        self, start: datetime | None, end: datetime, limit: int
    ) -> list[dict]:
        """One row per recorded turn in [start, end), newest first, with what
        the Costs view cuts them by (app/costview.py does the arithmetic).

        `prev_ended_at` is when the turn before it in the same conversation
        ended, and is taken over the conversation's WHOLE history, not the
        range: the first turn inside a range still resumed whatever came
        before it. No request text and no reply - ids, times and figures.

        `limit + 1` rows are asked for, so the caller can say the range was
        cut short rather than show a total that is quietly not the total.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                SELECT o.turn_id, o.recorded_at, o.kind, o.outcome, o.effort,
                       o.cost_usd, o.model_rounds, o.model_usage,
                       o.input_tokens, o.output_tokens, o.cache_read_tokens,
                       o.cache_write_tokens, o.cache_write_1h_tokens,
                       t.conversation_id, t.actor_email AS person,
                       t.started_at, t.ended_at, t.prev_ended_at, c.title,
                       ARRAY(SELECT u.skill FROM turn_skill_uses u
                             WHERE  u.turn_id = o.turn_id ORDER BY 1) AS skills
                FROM   turn_outcomes o
                LEFT   JOIN (
                         SELECT turn_id, conversation_id, actor_email,
                                started_at, ended_at,
                                lag(ended_at) OVER (
                                    PARTITION BY conversation_id
                                    ORDER BY started_at, turn_id
                                ) AS prev_ended_at
                         FROM   conversation_turns
                       ) t ON t.turn_id = o.turn_id
                LEFT   JOIN conversations c ON c.id = t.conversation_id
                WHERE  ($1::timestamptz IS NULL OR o.recorded_at >= $1)
                AND    o.recorded_at < $2
                ORDER  BY o.recorded_at DESC, o.turn_id
                LIMIT  $3 + 1
                """,
                start,
                end,
                limit,
            )
        out = []
        for r in rows:
            row = dict(r)
            row["models"] = _jsonb(row.pop("model_usage"))
            out.append(row)
        return out

    @_retry_read
    async def cost_by_model(self) -> list[dict]:
        """Spend by week, kind of turn and model, newest week first.

        From the CLI's own per-model split of each turn. `turns` is how many
        turns in that week and kind used the model at all, so a subagent's
        model shows up beside the main one with a smaller count.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                SELECT to_char(date_trunc('week', o.recorded_at), 'YYYY-MM-DD') AS week,
                       COALESCE(o.kind, 'unknown')                AS kind,
                       m.key                                      AS model,
                       count(*)                                   AS turns,
                       COALESCE(sum((m.value->>'cost_usd')::float8), 0)::float8
                                                                  AS cost_usd,
                       COALESCE(sum((m.value->>'input_tokens')::bigint), 0)::bigint
                                                                  AS input_tokens,
                       COALESCE(sum((m.value->>'cache_read_tokens')::bigint), 0)::bigint
                                                                  AS cache_read_tokens,
                       COALESCE(sum((m.value->>'cache_write_tokens')::bigint), 0
                               )::bigint
                                                                  AS cache_write_tokens,
                       COALESCE(sum((m.value->>'output_tokens')::bigint), 0)::bigint
                                                                  AS output_tokens
                FROM   turn_outcomes o,
                       jsonb_each(o.model_usage) AS m
                WHERE  jsonb_typeof(o.model_usage) = 'object'
                GROUP  BY 1, 2, 3
                ORDER  BY 1 DESC, 2, 3
                """
            )
        return [dict(r) for r in rows]

    async def record_side_call(
        self,
        purpose: str,
        model: str,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "INSERT INTO side_calls (purpose, model, input_tokens, output_tokens) "
                "VALUES ($1, $2, $3, $4)",
                purpose,
                model,
                input_tokens,
                output_tokens,
            )

    @_retry_read
    async def side_call_summary(self) -> list[dict]:
        """Model calls that are not turns, by week, purpose and model."""
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                SELECT to_char(date_trunc('week', called_at), 'YYYY-MM-DD') AS week,
                       purpose,
                       model,
                       count(*)                                   AS calls,
                       COALESCE(sum(input_tokens), 0)::bigint     AS input_tokens,
                       COALESCE(sum(output_tokens), 0)::bigint    AS output_tokens
                FROM   side_calls
                GROUP  BY 1, 2, 3
                ORDER  BY 1 DESC, 2, 3
                """
            )
        return [dict(r) for r in rows]

    # -- Jev decision log (app/decide.py) ------------------------------------

    async def record_decision(
        self,
        decision_id: str,
        purpose: str,
        turn_id: str | None,
        model: str,
        input_tokens: int,
        baseline: str,
        verdict: str,
        *,
        acted: bool,
        detail: dict[str, Any],
    ) -> None:
        async with self._conn() as conn:
            await conn.execute(
                """
                INSERT INTO jev_decisions
                    (id, purpose, turn_id, model, input_tokens, baseline,
                     verdict, acted, detail)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb)
                """,
                decision_id,
                purpose,
                turn_id,
                model,
                input_tokens,
                baseline,
                verdict,
                acted,
                json.dumps(detail),
            )

    async def set_decision_outcome(
        self, decision_id: str, outcome: dict[str, Any]
    ) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE jev_decisions SET outcome = $2::jsonb WHERE id = $1",
                decision_id,
                json.dumps(outcome),
            )

    async def mark_trimmed_search_reads(self, keep: int, drop_below: float) -> int:
        """Relabel search reads settled before the label knew about the trim.

        A `search` outcome written before img-mx6 compared any read inside
        `limit`, including one of a passage an enforcing rerank would have
        dropped for scoring under `drop_below` (past the `keep` it always
        keeps). Those rows carry no `jev_shows` key, and what is needed to add
        one is in the row: the read's Jev rank, and every candidate's score.
        The score at Jev rank r is the r-th largest.

        Except `limit`, which old rows do not record. A read Jev ranked past
        it was already `set_aside` by the old label, so such a row gets
        `jev_shows: null` - unknown - rather than a guess that would mean
        something different from the live path's `false`. A row compared by
        the old label was inside `limit` by definition, so for it the score
        alone decides.

        Returns how many rows changed from a comparison to `set_aside`.
        Idempotent - a row is touched once, because touching it adds the key
        this looks for - so it runs at every startup and normally does
        nothing. A write, so it is not retried; see _retry_read.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                WITH old AS (
                    SELECT d.id,
                           (d.outcome->>'jev_rank')::int <= $1
                           OR COALESCE((
                               SELECT (c->>'relevance')::float8
                               FROM   jsonb_array_elements(d.detail->'candidates') c
                               ORDER  BY 1 DESC
                               OFFSET (d.outcome->>'jev_rank')::int - 1
                               LIMIT  1
                           ), 0) >= $2 AS shows
                    FROM   jev_decisions d
                    WHERE  d.purpose = 'search'
                      AND  d.outcome ? 'jev_rank'
                      AND  NOT d.outcome ? 'jev_shows'
                )
                UPDATE jev_decisions d
                SET    outcome = d.outcome
                           -- A row already set aside keeps null: its read may
                           -- have been past `limit`, which old rows do not
                           -- record, so "would Jev show it" is unknowable.
                           -- Null rather than no key, so it is touched once.
                           || jsonb_build_object(
                                  'jev_shows',
                                  CASE WHEN d.outcome->>'result' = 'set_aside'
                                       THEN NULL ELSE old.shows END)
                           || CASE
                                WHEN old.shows
                                  OR d.outcome->>'result' = 'set_aside'
                                THEN '{}'::jsonb
                                ELSE jsonb_build_object(
                                    'result', 'set_aside',
                                    'relabelled_from', d.outcome->>'result')
                              END
                FROM   old
                WHERE  d.id = old.id
                RETURNING d.outcome ? 'relabelled_from' AS changed
                """,
                keep,
                drop_below,
            )
        return sum(1 for r in rows if r["changed"])

    @_retry_read
    async def reviews_since(self, seconds: float) -> int:
        """How many review turns were recorded in the last `seconds`.

        The daily cap in agent.review_turn reads this. From the ledger, not a
        counter in memory, so a deploy does not hand out a fresh allowance.
        """
        async with self._conn() as conn:
            return await conn.fetchval(
                """
                SELECT count(*) FROM turn_outcomes
                WHERE  kind = 'review'
                  AND  recorded_at > now() - make_interval(secs => $1)
                """,
                float(seconds),
            )

    @_retry_read
    async def reflect_skips_since_reflection(self) -> int:
        """Reflections Jev's answer skipped since a reflection turn last ran.

        The backstop in agent._reflection_gate reads this: a wrong "skip"
        must only ever delay reflection, so after enough of them one runs
        regardless. Counted from the ledger rather than held in memory so a
        deploy does not reset it.
        """
        async with self._conn() as conn:
            return await conn.fetchval(
                """
                SELECT count(*)
                FROM   jev_decisions
                WHERE  purpose = 'reflect' AND acted
                  AND  asked_at > COALESCE(
                           (SELECT max(recorded_at) FROM turn_outcomes
                            WHERE  kind = 'reflection'),
                           '-infinity'::timestamptz)
                """
            )

    @_retry_read
    async def decision_summary(self) -> list[dict]:
        """Per purpose: how often Jev was asked, agreed, acted, and was right.

        One row per (purpose, verdict, result), where `result` is the label
        the caller settled the decision with, or `unknown` while none has
        arrived - which is most rows, since a skipped action has no outcome
        to observe. `agreed` is verdict = baseline: the share of the time
        Jev would have done what the existing rule did.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                SELECT purpose,
                       verdict,
                       COALESCE(outcome->>'result', 'unknown')  AS result,
                       count(*)                                 AS decisions,
                       count(*) FILTER (WHERE verdict = baseline) AS agreed,
                       count(*) FILTER (WHERE acted)            AS acted,
                       COALESCE(sum(input_tokens), 0)::bigint   AS input_tokens
                FROM   jev_decisions
                GROUP  BY 1, 2, 3
                ORDER  BY 1, 2, 3
                """
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def sessions_for(self, user_email: str, limit: int = 20) -> list[dict]:
        async with self._conn() as conn:
            rows = await conn.fetch(
                "SELECT session_id, created_at, updated_at FROM agent_sessions "
                "WHERE user_email = $1 ORDER BY updated_at DESC LIMIT $2",
                user_email,
                limit,
            )
        return [dict(r) for r in rows]

    # -- conversations --------------------------------------------------
    #
    # A conversation is household-shared (docs/decisions/0012), so unlike
    # everything above it these methods take no user_email filter - every
    # allowlisted member sees every conversation. See docs/decisions/0017.

    async def create_conversation(
        self, conversation_id: str, created_by: str, title: str | None = None
    ) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "INSERT INTO conversations (id, created_by, title) "
                "VALUES ($1, $2, $3) ON CONFLICT (id) DO NOTHING",
                conversation_id,
                created_by,
                title,
            )

    # -- chats that happened in another app (app/outside.py) -----------------

    async def create_outside_conversation(
        self,
        conversation_id: str,
        created_by: str,
        *,
        title: str,
        source: str,
        account: str | None,
    ) -> None:
        """Write the chat's row if it has none. A title it already has stays:
        the first message names it, and a person may have renamed it since."""
        async with self._conn() as conn:
            await conn.execute(
                "INSERT INTO conversations "
                "(id, created_by, title, source, source_account) "
                "VALUES ($1, $2, $3, $4, $5) ON CONFLICT (id) DO NOTHING",
                conversation_id,
                created_by,
                title,
                source,
                account,
            )

    @_retry_read
    async def outside_turn(self, turn_id: str) -> dict | None:
        async with self._conn() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM outside_turns WHERE turn_id = $1", turn_id
            )
        return dict(row) if row else None

    async def hold_outside_message(
        self,
        turn_id: str,
        conversation_id: str,
        actor_email: str,
        *,
        source: str,
        account: str | None,
        message: str,
    ) -> None:
        """Keep a message until its reply arrives. The first copy wins."""
        async with self._conn() as conn:
            await conn.execute(
                "INSERT INTO outside_turns (turn_id, conversation_id, "
                "actor_email, source, account, message) "
                "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (turn_id) DO NOTHING",
                turn_id,
                conversation_id,
                actor_email,
                source,
                account,
                message,
            )

    async def keep_outside_related(self, turn_id: str, event: str) -> bool:
        """Keep the `related` event of a message still waiting for its reply.

        False if there was nothing to keep it with: the turn is logged
        already, or it holds one. The first copy wins, as the message does.
        """
        async with self._conn() as conn:
            done = await conn.execute(
                "UPDATE outside_turns SET related = $2 "
                "WHERE turn_id = $1 AND logged_at IS NULL AND related IS NULL",
                turn_id,
                event,
            )
        return done.endswith(" 1")

    @_retry_read
    async def outside_turns_waiting(
        self, conversation_id: str | None = None, *, older_than_seconds: float = 0
    ) -> list[dict]:
        """Turns with a message and no reply yet, oldest first."""
        async with self._conn() as conn:
            rows = await conn.fetch(
                "SELECT * FROM outside_turns WHERE logged_at IS NULL "
                "AND ($1::text IS NULL OR conversation_id = $1) "
                "AND received_at <= now() - make_interval(secs => $2) "
                "ORDER BY received_at, turn_id",
                conversation_id,
                float(older_than_seconds),
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def outside_turns_waiting_from(
        self, actor_email: str, *, within_seconds: float
    ) -> list[dict]:
        """One person's messages still waiting for a reply, newest first.

        The turn a wiki write from their chat belongs to is the one they most
        recently asked something in (app/outside_writes.py).
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                "SELECT * FROM outside_turns WHERE logged_at IS NULL "
                "AND actor_email = $1 "
                "AND received_at >= now() - make_interval(secs => $2) "
                "ORDER BY received_at DESC, turn_id",
                actor_email,
                float(within_seconds),
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def outside_chat_known(self, conversation_id: str) -> bool:
        """Whether anything was ever logged, or held, for this chat."""
        async with self._conn() as conn:
            return bool(
                await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM outside_turns "
                    "WHERE conversation_id = $1)",
                    conversation_id,
                )
            )

    @_retry_read
    async def outside_turn_wrote(self, turn_id: str) -> bool:
        """Whether this turn wrote to the wiki: it has a row in
        `conversation_turns`, which a turn that only talked never gets."""
        async with self._conn() as conn:
            return bool(
                await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM conversation_turns "
                    "WHERE turn_id = $1 AND kind = 'outside')",
                    turn_id,
                )
            )

    @_retry_read
    async def outside_turns_written_unlogged(self, *, due_seconds: float) -> list[dict]:
        """Messages still waiting for a reply whose turn wrote to the wiki
        and is no longer writing, oldest first. `due` says the message is
        older than `due_seconds`, which is when it is logged without one."""
        async with self._conn() as conn:
            rows = await conn.fetch(
                "SELECT o.*, "
                "o.received_at <= now() - make_interval(secs => $1) AS due "
                "FROM outside_turns o "
                "JOIN conversation_turns t ON t.turn_id = o.turn_id "
                "WHERE o.logged_at IS NULL AND t.kind = 'outside' "
                "AND t.state <> 'running' "
                "ORDER BY o.received_at, o.turn_id",
                float(due_seconds),
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def running_outside_turns(self) -> list[dict]:
        """Write turns from other apps that nothing ever ended. At startup
        these are ones the last process was stopped in the middle of."""
        async with self._conn() as conn:
            rows = await conn.fetch(
                "SELECT t.turn_id, t.conversation_id, t.actor_email, "
                "c.source, c.source_account AS account "
                "FROM conversation_turns t "
                "JOIN conversations c ON c.id = t.conversation_id "
                "WHERE t.kind = 'outside' AND t.state = 'running' "
                "ORDER BY t.started_at"
            )
        return [dict(r) for r in rows]

    async def finish_outside_turn(
        self,
        turn_id: str,
        *,
        replied: bool,
        model: str | None = None,
        effort: str | None = None,
    ) -> None:
        """The turn is in the event log: drop the held copy of its message."""
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE outside_turns SET message = NULL, related = NULL, "
                "logged_at = now(), replied = $2, model = $3, effort = $4 "
                "WHERE turn_id = $1 AND logged_at IS NULL",
                turn_id,
                replied,
                model,
                effort,
            )

    @_retry_read
    async def outside_turn_rows(
        self, start: datetime | None, end: datetime, limit: int
    ) -> list[dict]:
        """One row per logged turn in [start, end), for the Costs view's line
        about turns nothing here paid for. `limit + 1`, as `cost_rows` does."""
        async with self._conn() as conn:
            rows = await conn.fetch(
                "SELECT conversation_id, source, account, model, effort, replied "
                "FROM outside_turns WHERE logged_at IS NOT NULL "
                "AND ($1::timestamptz IS NULL OR received_at >= $1) "
                "AND received_at < $2 ORDER BY received_at DESC, turn_id "
                "LIMIT $3 + 1",
                start,
                end,
                limit,
            )
        return [dict(r) for r in rows]

    async def delete_empty_conversations(self) -> int:
        """Delete every conversation holding nothing at all; returns how many.
        A title or an agent session counts as something."""
        async with self._conn() as conn:
            result = await conn.execute(
                """
                DELETE FROM conversations c
                WHERE c.session_id IS NULL
                  AND coalesce(c.title, '') = ''
                  AND NOT EXISTS (SELECT 1 FROM conversation_events e
                                  WHERE e.conversation_id = c.id)
                  AND NOT EXISTS (SELECT 1 FROM conversation_turns t
                                  WHERE t.conversation_id = c.id)
                """
            )
        return int(result.split()[-1])

    @_retry_read
    async def list_conversations(self, *, limit: int = 100) -> list[dict]:
        """Newest first. `last_actor` is whoever started the most recent turn.

        `unattended` is a chat the page does not open by itself: one a
        scheduled run spoke in last, with nobody in it since, or one that
        happened in another app (`source`). A chat with news and no turn at
        all holds only a note that a run was skipped.

        `limit` is counted separately for chats held here and chats logged
        from elsewhere, so a week of the second does not push the household's
        own chats off the list.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                WITH listed AS (
                    SELECT c.*, row_number() OVER (
                               PARTITION BY c.source IS NULL
                               ORDER BY c.updated_at DESC, c.id) AS place
                    FROM conversations c
                    WHERE NOT c.archived
                )
                SELECT c.id, c.title, c.created_by, c.created_at, c.updated_at,
                       c.archived, c.news_at, c.source, c.source_account,
                       (SELECT t.actor_email FROM conversation_turns t
                        WHERE t.conversation_id = c.id
                        ORDER BY t.started_at DESC LIMIT 1) AS last_actor,
                       c.source IS NOT NULL OR coalesce(
                           (SELECT coalesce(t.kind, 'chat') = 'scheduled'
                            FROM conversation_turns t
                            WHERE t.conversation_id = c.id
                            ORDER BY t.started_at DESC LIMIT 1),
                           c.news_at IS NOT NULL) AS unattended
                FROM listed c
                WHERE c.place <= $1
                ORDER BY c.updated_at DESC
                """,
                limit,
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def get_conversation(self, conversation_id: str) -> dict | None:
        async with self._conn() as conn:
            row = await conn.fetchrow(
                "SELECT id, title, session_id, created_by, created_at, "
                "updated_at, archived FROM conversations WHERE id = $1",
                conversation_id,
            )
        return dict(row) if row else None

    async def set_conversation_session(
        self, conversation_id: str, session_id: str
    ) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE conversations SET session_id = $2, updated_at = now() "
                "WHERE id = $1",
                conversation_id,
                session_id,
            )

    async def set_conversation_news(self, conversation_id: str) -> None:
        """Mark a chat as holding something new. Brings an archived one back:
        a schedule still reporting into a chat nobody can see is lost news."""
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE conversations SET news_at = now(), archived = false "
                "WHERE id = $1",
                conversation_id,
            )

    async def set_conversation_title(self, conversation_id: str, title: str) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE conversations SET title = $2 WHERE id = $1",
                conversation_id,
                title,
            )

    async def set_conversation_title_if_unset(
        self, conversation_id: str, title: str
    ) -> bool:
        """Auto-titling's write: never overwrites a title a person set (by
        hand, via set_conversation_title) or one an earlier turn already
        generated. Returns whether this call was the one that set it - the
        caller uses that to decide whether to push a live update, since two
        titling attempts racing (two turns finishing close together) must
        not both announce a change."""
        async with self._conn() as conn:
            result = await conn.execute(
                "UPDATE conversations SET title = $2 "
                "WHERE id = $1 AND (title IS NULL OR title = '')",
                conversation_id,
                title,
            )
        return result == "UPDATE 1"

    async def set_conversation_archived(
        self, conversation_id: str, *, archived: bool
    ) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE conversations SET archived = $2 WHERE id = $1",
                conversation_id,
                archived,
            )

    @_retry_read
    async def max_conversation_seq(self, conversation_id: str) -> int:
        """The highest seq already durable, or 0. Seeds a Conversation's
        in-process counter after a restart so seq assignment stays monotonic."""
        async with self._conn() as conn:
            value = await conn.fetchval(
                "SELECT max(seq) FROM conversation_events WHERE conversation_id = $1",
                conversation_id,
            )
        return int(value) if value is not None else 0

    async def append_conversation_events(
        self, conversation_id: str, events: list[dict], *, touch: bool = True
    ) -> None:
        """Batch-insert a flush of events. Idempotent on (conversation_id, seq),
        because a flush that fails partway is retried whole by the caller."""
        if not events:
            return
        async with self._conn() as conn, conn.transaction():
            await conn.executemany(
                """
                INSERT INTO conversation_events
                    (conversation_id, seq, turn_id, kind, data, actor)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (conversation_id, seq) DO NOTHING
                """,
                [
                    (
                        conversation_id,
                        e["seq"],
                        e.get("turn_id"),
                        e["kind"],
                        e["data"],
                        e.get("actor"),
                    )
                    for e in events
                ],
            )
            # `touch=False` is the startup sweep closing a turn that died with
            # the last process: bookkeeping, not activity, so it must not lift
            # a months-old conversation to the top of everyone's sidebar.
            if touch:
                await conn.execute(
                    "UPDATE conversations SET updated_at = now() WHERE id = $1",
                    conversation_id,
                )

    @_retry_read
    async def read_edit_events_since_last_message(
        self, conversation_id: str, *, before_seq: int
    ) -> list[dict]:
        """Hand-edit events after this conversation's last `user_message`.

        The narrow read `conversations.unseen_edits` needs when its in-memory
        tail does not reach back that far: a handful of rows by kind, rather
        than replaying a whole conversation of `text_delta` to find them.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                "SELECT seq, kind, data FROM conversation_events "
                "WHERE conversation_id = $1 "
                "AND kind IN ('kb_edit', 'kb_edit_undone') AND seq < $2 "
                "AND seq > coalesce((SELECT max(seq) FROM conversation_events "
                "WHERE conversation_id = $1 AND kind = 'user_message' "
                "AND seq < $2), 0) "
                "ORDER BY seq ASC",
                conversation_id,
                before_seq,
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def read_events_of_kinds(
        self, conversation_id: str, kinds: list[str], *, mentioning: str
    ) -> list[dict]:
        """Events of a few kinds whose payload mentions one id, in order.

        For `conversations.events_of_kinds`: finding one plan and its
        resolution without replaying a whole conversation to do it.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                "SELECT seq, kind, data FROM conversation_events "
                "WHERE conversation_id = $1 AND kind = ANY($2::text[]) "
                "AND position($3 in data) > 0 ORDER BY seq ASC",
                conversation_id,
                kinds,
                mentioning,
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def read_conversation_events(
        self, conversation_id: str, after_seq: int = 0
    ) -> list[dict]:
        async with self._conn() as conn:
            rows = await conn.fetch(
                "SELECT seq, turn_id, kind, data, actor FROM conversation_events "
                "WHERE conversation_id = $1 AND seq > $2 ORDER BY seq ASC",
                conversation_id,
                after_seq,
            )
        return [dict(r) for r in rows]

    async def create_conversation_turn(
        self, turn_id: str, conversation_id: str, actor_email: str, kind: str = "chat"
    ) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "INSERT INTO conversation_turns "
                "(turn_id, conversation_id, actor_email, kind, state) "
                "VALUES ($1, $2, $3, $4, 'running') "
                "ON CONFLICT (turn_id) DO NOTHING",
                turn_id,
                conversation_id,
                actor_email,
                kind,
            )

    @_retry_read
    async def conversation_turn_facts(self, turn_id: str) -> dict | None:
        """What is durable about one conversation turn, or None if none is.

        Everything a Flag or a Revert needs once the in-memory Turn is gone -
        which is every turn from before the last restart, i.e. the last
        deploy: who asked, where, its savepoint and state, the outcome a
        person last labelled it with, and the skills it read. One round trip.
        """
        async with self._conn() as conn:
            row = await conn.fetchrow(
                """
                SELECT t.turn_id, t.conversation_id, t.actor_email, t.savepoint,
                       t.state, t.started_at, c.title, o.outcome,
                       COALESCE(
                           (SELECT array_agg(u.skill ORDER BY u.skill)
                            FROM turn_skill_uses u WHERE u.turn_id = t.turn_id),
                           '{}'
                       ) AS skills
                FROM   conversation_turns t
                JOIN   conversations c ON c.id = t.conversation_id
                LEFT JOIN turn_outcomes o ON o.turn_id = t.turn_id
                WHERE  t.turn_id = $1
                """,
                turn_id,
            )
        return dict(row) if row else None

    @_retry_read
    async def conversation_turns_by_id(self, turn_ids: list[str]) -> list[dict]:
        """Who asked what, for the turns a revert would also undo."""
        if not turn_ids:
            return []
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                SELECT t.turn_id, t.actor_email, t.started_at, c.title,
                       (SELECT e.data FROM conversation_events e
                        WHERE  e.conversation_id = t.conversation_id
                          AND  e.turn_id = t.turn_id
                          AND  e.kind = 'user_message'
                        ORDER  BY e.seq LIMIT 1) AS first_message
                FROM   conversation_turns t
                JOIN   conversations c ON c.id = t.conversation_id
                WHERE  t.turn_id = ANY($1::text[])
                """,
                turn_ids,
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def conversation_turns_without_savepoint(
        self, since: datetime, exclude: str
    ) -> list[dict]:
        """Conversation turns started at or after `since` that took no savepoint.

        A revert to a savepoint older than these undoes them too, and nothing
        in kb.git names them. Same columns as `conversation_turns_by_id`,
        newest first.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                SELECT t.turn_id, t.actor_email, t.started_at, c.title,
                       (SELECT e.data FROM conversation_events e
                        WHERE  e.conversation_id = t.conversation_id
                          AND  e.turn_id = t.turn_id
                          AND  e.kind = 'user_message'
                        ORDER  BY e.seq LIMIT 1) AS first_message
                FROM   conversation_turns t
                JOIN   conversations c ON c.id = t.conversation_id
                WHERE  t.started_at >= $1
                  AND  t.savepoint IS NULL
                  AND  t.turn_id <> $2
                ORDER  BY t.started_at DESC
                """,
                since,
                exclude,
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def related_lookups(self, limit: int) -> list[dict]:
        """The latest `related` events, oldest first, for `GET /api/related`.

        Each row carries `tools`: the `tool_use` events that came after it in
        the same turn and mention `Read`, so the caller can tell which pages
        it offered were then read. The `LIKE` only keeps the array small - a
        turn can hold hundreds of tool calls - and `related.summarise` parses
        each one and makes the real test. The first half reads
        `conversation_events_related_idx` and the second
        `conversation_events_tool_use_idx`, so neither scans a log that is
        mostly text deltas, however long one conversation has run.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                WITH recent AS (
                    SELECT conversation_id, seq, turn_id, data, created_at
                    FROM   conversation_events
                    WHERE  kind = 'related'
                    ORDER  BY created_at DESC, conversation_id, seq DESC
                    LIMIT  $1
                )
                SELECT r.data,
                       r.created_at,
                       ARRAY(SELECT t.data
                             FROM   conversation_events t
                             WHERE  t.conversation_id = r.conversation_id
                               AND  t.turn_id = r.turn_id
                               AND  t.kind = 'tool_use'
                               AND  t.seq > r.seq
                               AND  t.data LIKE '%"Read"%'
                             ORDER  BY t.seq) AS tools
                FROM   recent r
                ORDER  BY r.created_at, r.conversation_id, r.seq
                """,
                limit,
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def read_turn_events(self, conversation_id: str, turn_id: str) -> list[dict]:
        """One turn's events, in order, from the durable log."""
        async with self._conn() as conn:
            rows = await conn.fetch(
                "SELECT seq, kind, data FROM conversation_events "
                "WHERE conversation_id = $1 AND turn_id = $2 ORDER BY seq ASC",
                conversation_id,
                turn_id,
            )
        return [dict(r) for r in rows]

    async def set_conversation_turn_savepoint(
        self, turn_id: str, savepoint: str
    ) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE conversation_turns SET savepoint = $2 WHERE turn_id = $1",
                turn_id,
                savepoint,
            )

    @_retry_read
    async def unfinished_conversation_turns(self) -> list[tuple[str, str]]:
        """(conversation_id, turn_id) for every turn whose event log has a
        start and no `turn_done`/`turn_failed`.

        Read from the events, not from `conversation_turns.state`: the events
        are what a client replays, so they are what has to be closed, and a
        turn that stalled before recording its row has no row to consult.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                SELECT DISTINCT s.conversation_id, s.turn_id
                FROM conversation_events s
                WHERE s.kind = 'user_message' AND s.turn_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM conversation_events e
                      WHERE e.conversation_id = s.conversation_id
                        AND e.turn_id = s.turn_id
                        AND e.kind IN ('turn_done', 'turn_failed')
                  )
                """
            )
        return [(r["conversation_id"], r["turn_id"]) for r in rows]

    @_retry_read
    async def unfinished_queued_messages(self) -> list[tuple[str, str]]:
        """(conversation_id, queue_id) for every `queued` event with no
        `queue_started`, `queue_cancelled` or `queue_dropped` after it.

        `data` is TEXT and only these four kinds are known to hold JSON, so
        the cast sits inside a CASE on the kind: a filter alone does not stop
        the planner evaluating the cast on a `text_delta` row first.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                WITH q AS (
                    SELECT conversation_id, kind,
                           CASE WHEN kind IN ('queued', 'queue_started',
                                              'queue_cancelled', 'queue_dropped')
                                THEN (data::jsonb ->> 'queue_id') END AS queue_id
                    FROM conversation_events
                    WHERE kind IN ('queued', 'queue_started',
                                   'queue_cancelled', 'queue_dropped')
                )
                SELECT DISTINCT s.conversation_id, s.queue_id
                FROM q s
                WHERE s.kind = 'queued' AND s.queue_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM q e
                      WHERE e.conversation_id = s.conversation_id
                        AND e.queue_id = s.queue_id
                        AND e.kind <> 'queued'
                  )
                """
            )
        return [(r["conversation_id"], r["queue_id"]) for r in rows]

    async def finish_conversation_turn(self, turn_id: str, state: str) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE conversation_turns SET state = $2, ended_at = now() "
                "WHERE turn_id = $1",
                turn_id,
                state,
            )

    # --- search over what was said (app/chat_search.py) --------------------

    async def ensure_passage_schema(self) -> None:
        """Create the passage tables. Raises; the caller turns search off."""
        async with self._conn() as conn:
            await conn.execute(PASSAGE_SCHEMA, timeout=SESSION_SCHEMA_TIMEOUT_SECONDS)

    @_retry_read
    async def conversations_to_index(
        self, conversation_id: str | None = None
    ) -> list[tuple[str, int]]:
        """Chats holding events past what has been read, with that mark.

        One chat when named - and then it is returned even with nothing new,
        so the caller need not tell "unknown" from "up to date".
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                SELECT c.id, coalesce(s.indexed_seq, 0) AS indexed_seq
                FROM   conversations c
                LEFT   JOIN conversation_index_state s ON s.conversation_id = c.id
                WHERE  ($1::text IS NOT NULL AND c.id = $1)
                   OR  ($1::text IS NULL AND EXISTS (
                           SELECT 1 FROM conversation_events e
                           WHERE  e.conversation_id = c.id
                             AND  e.seq > coalesce(s.indexed_seq, 0)))
                ORDER  BY c.updated_at ASC
                """,
                conversation_id,
            )
        return [(r["id"], int(r["indexed_seq"])) for r in rows]

    @_retry_read
    async def read_events_for_index(
        self, conversation_id: str, after_seq: int
    ) -> list[dict]:
        """Events past a mark, carrying a payload only where it is text.

        Every event is returned, since which turn it belongs to is what
        tells where a reply breaks and whether its turn has ended. But a
        tool result can be megabytes and none of it is indexed, so only the
        kinds `build_passages` reads bring their `data` along
        (`INDEX_DATA_KINDS`): the three a passage's text comes from, and
        `user_message_read`, whose few uuids say which message was read.
        Without the last, a message sent mid-turn is filed after the whole
        reply - and no test with an in-memory store could see it.
        """
        async with self._conn() as conn:
            rows = await conn.fetch(
                """
                SELECT seq, turn_id, kind, actor, created_at,
                       CASE WHEN kind = ANY($3::text[])
                            THEN data ELSE '' END AS data
                FROM   conversation_events
                WHERE  conversation_id = $1 AND seq > $2
                ORDER  BY seq ASC
                """,
                conversation_id,
                after_seq,
                list(INDEX_DATA_KINDS),
                timeout=SESSION_INDEX_READ_TIMEOUT_SECONDS,
            )
        return [dict(r) for r in rows]

    async def write_passages(
        self, conversation_id: str, passages: list[dict], indexed_seq: int
    ) -> None:
        """Store one pass's passages and move the mark, together.

        One transaction, so a pass that dies leaves the mark where it was
        and the next pass builds the same rows again: the insert ignores a
        row already there and the mark only ever moves forward. No passages
        is a legitimate call: it moves the mark alone.
        """
        async with self._conn() as conn, conn.transaction():
            if passages:
                await self._insert_passages(conn, conversation_id, passages)
            await conn.execute(
                """
                INSERT INTO conversation_index_state (conversation_id, indexed_seq)
                VALUES ($1, $2)
                ON CONFLICT (conversation_id) DO UPDATE
                SET indexed_seq = GREATEST(
                    conversation_index_state.indexed_seq, EXCLUDED.indexed_seq)
                """,
                conversation_id,
                indexed_seq,
            )

    async def write_passage(self, conversation_id: str, passage: dict) -> None:
        """Store one passage and leave the mark alone.

        For `chat_search._store_passages`, which falls back to this when a
        whole pass is refused: one row the database will not take must cost
        that row, not everything said in the chat after it.
        """
        async with self._conn() as conn:
            await self._insert_passages(conn, conversation_id, [passage])

    async def mark_turns_undone(self, turns: list[tuple[str, str]]) -> None:
        """Record `(conversation_id, turn_id)` pairs as rolled back by a
        revert of an earlier turn. Idempotent."""
        if not turns:
            return
        async with self._conn() as conn:
            await conn.executemany(
                """
                INSERT INTO conversation_turns_undone (conversation_id, turn_id)
                VALUES ($1, $2)
                ON CONFLICT (turn_id) DO NOTHING
                """,
                turns,
            )

    @staticmethod
    async def _insert_passages(
        conn: Any, conversation_id: str, passages: list[dict]
    ) -> None:
        await conn.executemany(
            """
            INSERT INTO conversation_passages
                (conversation_id, seq, part, turn_id, role, actor,
                 said_at, content)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (conversation_id, seq, part) DO NOTHING
            """,
            [
                (
                    conversation_id,
                    p["seq"],
                    p["part"],
                    p.get("turn_id"),
                    p["role"],
                    p.get("actor"),
                    p["said_at"],
                    p["content"],
                )
                for p in passages
            ],
        )

    @_retry_read
    async def search_passages(
        self,
        query_text: str,
        *,
        limit: int,
        per_conversation: int,
        after: Any = None,
        before: Any = None,
    ) -> list[dict]:
        """Passages ranked against a query, best first."""
        async with self._conn() as conn:
            rows = await conn.fetch(
                _PASSAGE_SEARCH_SQL,
                query_text,
                limit,
                per_conversation,
                after,
                before,
            )
        return [dict(r) for r in rows]

    @_retry_read
    async def read_passages_around(
        self, conversation_id: str, seq: int, span: int, part: int = 0
    ) -> tuple[dict | None, list[dict]]:
        """A chat's row and the passages either side of `(seq, part)`,
        oldest first."""
        async with self._conn() as conn:
            chat = await conn.fetchrow(
                "SELECT id, title, source, created_at FROM conversations WHERE id = $1",
                conversation_id,
            )
            if chat is None:
                return None, []
            rows = await conn.fetch(
                _PASSAGE_AROUND_SQL, conversation_id, seq, span, part
            )
        return dict(chat), [dict(r) for r in rows]

    @_retry_read
    async def passage_totals(self) -> dict:
        async with self._conn() as conn:
            row = await conn.fetchrow(
                "SELECT count(*) AS passages, "
                "count(DISTINCT conversation_id) AS conversations "
                "FROM conversation_passages"
            )
        return {"passages": int(row["passages"]), "chats": int(row["conversations"])}
