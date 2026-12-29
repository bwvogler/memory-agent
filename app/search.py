"""Hybrid search over the wiki: lexical always on, semantic gated on a key.

See docs/decisions/0020 for the two invariants this file is built to hold:

1. Search RANKS; it never LISTS. Glob and Grep stay the only way to answer
   "what is there" (ADR 0018's argument against a `filter`). The tool
   description, the system-prompt text and `render_results` all say so.
2. Staleness is self-detecting, by construction. `bootstrap/skills/views/
   SKILL.md` argues against a persisted derived index because "there is
   nothing to keep it honest." The fusion query answers that with a
   read-time liveness join back to `tigerfs.memory` on `modified_at`: a
   chunk whose file has been written, moved or deleted since indexing does
   not match, so it is simply not returned. Under-inclusive in that window,
   which is the safe direction; never wrong.

This file WRITES (to `kb_chunks`, a table of its own), unlike app/kb.py,
whose whole SQL section rests on issuing zero writes. Kept separate so both
invariants stay literally true. It never touches `tigerfs.memory` itself.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from claude_agent_sdk import create_sdk_mcp_server, tool
from claude_agent_sdk.types import AssistantMessage, ToolUseBlock

from . import decide, embed, kb
from .turns import spawn

if TYPE_CHECKING:
    from claude_agent_sdk.types import McpSdkServerConfig

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

# Needs nothing beyond ordinary CREATE TABLE privilege. Split from
# SCHEMA_DENSE below because CREATE EXTENSION needs a privilege this half
# does not, and a missing one must not abort this half too - see start().
SCHEMA_LEXICAL = """
CREATE TABLE IF NOT EXISTS kb_chunks (
    file_id            uuid        NOT NULL,
    chunk_index        int         NOT NULL,
    body_sha           text        NOT NULL,
    source_modified_at timestamptz NOT NULL,
    path               text        NOT NULL,
    heading            text        NOT NULL DEFAULT '',
    content            text        NOT NULL,
    tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
    indexed_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (file_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS kb_chunks_tsv_idx ON kb_chunks USING gin (tsv);
CREATE INDEX IF NOT EXISTS kb_chunks_live_idx
    ON kb_chunks (file_id, source_modified_at);
"""
# The generated column MUST use the two-argument to_tsvector('english', ...).
# The one-argument form is STABLE, not IMMUTABLE, and Postgres refuses it in
# a generated column with an error that does not say why.

SCHEMA_DENSE = f"""
ALTER TABLE kb_chunks ADD COLUMN IF NOT EXISTS embedding vector({embed.DIMENSIONS});
CREATE INDEX IF NOT EXISTS kb_chunks_hnsw_idx
    ON kb_chunks USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);
"""
# m/ef_construction are pgvector's own defaults, and also what the reference
# repo (scalefreegan/hybrid-rag) ships - keeping them means the one thing that
# changes if this is ever tuned is a number, not an argument. vector_cosine_ops
# matches `<=>`; Voyage returns L2-normalised vectors, so cosine and inner
# product agree, and cosine is the one that stays correct if that ever stops
# being true.

# The ledger's old markdown projection, rewritten after every turn until the
# Tasks tab retired it (docs/decisions/0024). Startup deletes it, but a revert
# to a savepoint from before then brings a stale copy back until the revert
# route deletes it again, and a stale ledger is not something to retrieve.
UNINDEXED = frozenset({"backlog.md"})

MAX_CHUNK_CHARS = 2000
MIN_CHUNK_CHARS = 200
MAX_FRONTMATTER_CHARS = 200

RRF_K = 60  # Cormack, Clarke & Buttcher 2009 - the published default.
OVERFETCH = 3  # candidates fetched per side before the liveness filter

_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", re.MULTILINE)

# --------------------------------------------------------------------------
# Module state - synchronous and cache-only, like app/mcp_catalog.py's
# equivalents, so status() is safe to call from /healthz at any time.
# --------------------------------------------------------------------------

_state: str = "unavailable"  # "unavailable" | "lexical" | "hybrid"
_stats: dict[str, Any] = {"chunks": 0, "embedded": 0, "last_pass": None}
_reindex_lock = asyncio.Lock()


async def start() -> None:
    """Create the search schema. Never raises; degrades in two steps.

    Not folded into session_store.SCHEMA, for three independent reasons: (1)
    that runs against SESSION_DATABASE_URL, and kb_chunks must live in
    KB_DATABASE_URL because the fusion query joins tigerfs.memory in the same
    statement, and Postgres has no cross-database join; (2) search needs
    partial success - table yes, extension no - as a first-class outcome,
    which one conn.execute(SCHEMA) cannot express; (3) CREATE EXTENSION
    vector needs a privilege nothing else in session_store.SCHEMA needs, and
    folded in, a missing privilege would abort that whole statement and take
    agent_sessions down with a search feature.
    """
    global _state  # noqa: PLW0603 - one search state per process, like _kb_pool
    try:
        conn_pool = await kb.pool()
        async with conn_pool.acquire() as conn:
            await conn.execute(SCHEMA_LEXICAL)
    except Exception:
        log.exception(
            "search schema unavailable; search is off. "
            "/healthz reports this under search.state=unavailable"
        )
        _state = "unavailable"
        return
    _state = "lexical"
    if not embed.enabled():
        log.info(
            "VOYAGE_API_KEY unset: search is lexical-only and no wiki text "
            "leaves this process"
        )
        return
    try:
        conn_pool = await kb.pool()
        async with conn_pool.acquire() as conn:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector;")
            await conn.execute(SCHEMA_DENSE)
    except Exception:
        log.exception("pgvector unavailable; search stays lexical-only")
        return
    _state = "hybrid"


def status() -> dict[str, Any]:
    """Per-process search readiness for /healthz. Synchronous, cache-only.

    `state` is the one field a monitor should read - `hybrid`, `lexical` or
    `unavailable` - set to the worst thing currently known, same convention
    as app/mcp_catalog.py's status(). Never folded into the top-level `ok`:
    an unset key is a correct, supported deployment and a restart would not
    change it, but it must be VISIBLE, or "lexical-only" and "broken" become
    indistinguishable from outside.
    """
    return {"state": _state, **_stats}


# ---------------------------------------------------------------------------
# Chunking - pure, so it is fully covered by the fast test tier
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Chunk:
    index: int
    heading: str
    content: str  # what gets embedded AND fed to to_tsvector


def _frontmatter_line(headers: dict) -> str:
    """One line of `key: value | key: value`, from already-parsed frontmatter.

    TigerFS parses frontmatter on the way in, so this is a dict walk and not
    a YAML parse - the same fact ADR 0018 relies on. Deliberately a small
    local formatter rather than reaching into kbview's private `_scalar_text`
    across a module boundary.
    """
    parts = []
    for key, value in headers.items():
        text = _scalar_text(value)
        if text:
            parts.append(f"{key}: {text}")
    line = " | ".join(parts)
    if len(line) > MAX_FRONTMATTER_CHARS:
        line = line[: MAX_FRONTMATTER_CHARS - 1].rstrip() + "…"
    return line


def _scalar_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return ", ".join(t for t in (_scalar_text(v) for v in value) if t)
    return ""


def _split_oversized(text: str, limit: int) -> list[str]:
    """Split one section over the char cap on paragraph boundaries."""
    paragraphs = [p for p in text.split("\n\n") if p.strip()]
    if not paragraphs:
        return [text[:limit]] if text.strip() else []
    pieces: list[str] = []
    current = ""
    for para in paragraphs:
        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) > limit and current:
            pieces.append(current)
            current = para
        else:
            current = candidate
    if current:
        pieces.append(current)
    return pieces


def chunk_document(
    path: str, title: str | None, headers: dict, body: str
) -> list[Chunk]:
    """Split one file's body into chunks carrying its real hierarchy.

    Unlike the reference repo (scalefreegan/hybrid-rag), this does not
    synthesise a disclosure hierarchy - this wiki already has one (the
    directory tree, VIEW.md, GUIDE.md, index pages), and a generated second
    one would be exactly the drifting derived artifact
    bootstrap/skills/views/SKILL.md argues against.

    Every chunk's content carries a three-line prefix: the live path and
    title, the frontmatter (proper nouns for the lexical half), and the
    heading trail (topical frame for the dense half). That prefix is why
    hybrid earns itself here - `ragu`, `italian`, a person's name - are
    exactly the query class where lexical beats dense on a household wiki.
    """
    if not body or not body.strip() or path in UNINDEXED:
        return []

    fm_line = _frontmatter_line(headers) if headers else ""

    headings = list(_HEADING_RE.finditer(body))
    sections: list[tuple[str, str]] = []  # (heading trail, section text)
    if not headings:
        sections.append(("", body.strip()))
    else:
        trail: list[tuple[int, str]] = []  # (level, text) stack
        first = headings[0]
        if first.start() > 0:
            lead = body[: first.start()].strip()
            if lead:
                sections.append(("", lead))
        for i, m in enumerate(headings):
            level = len(m.group(1))
            heading_text = m.group(2).strip()
            trail = [*(t for t in trail if t[0] < level), (level, heading_text)]
            # The section's text INCLUDES its own heading line (start = the
            # heading match's start, not its end) - otherwise merging two
            # small sections into one chunk would drop the second section's
            # heading text entirely from both the embedded and the tsvector'd
            # content, which is the topical frame the dense half needs.
            start = m.start()
            end = headings[i + 1].start() if i + 1 < len(headings) else len(body)
            section_text = body[start:end].strip()
            trail_str = " > ".join(t for _, t in trail)
            sections.append((trail_str, section_text))

    # Greedily merge sections up to MAX_CHUNK_CHARS; split an oversized
    # section on paragraph boundaries; merge a too-small fragment forward.
    merged: list[tuple[str, str]] = []
    pending_heading = ""
    pending_text = ""
    for heading_trail, text in sections:
        if not text:
            continue
        candidate_len = len(pending_text) + len(text) + 2
        if pending_text and candidate_len > MAX_CHUNK_CHARS:
            merged.append((pending_heading, pending_text))
            pending_heading, pending_text = heading_trail, text
        elif pending_text:
            pending_text = f"{pending_text}\n\n{text}"
            # Always advance to the MOST RECENT section's trail, not just the
            # first: for the common case of nested headers with no body text
            # of their own ("# A" then immediately "## B" then "### C"), this
            # is what makes the reported heading the deepest, most specific
            # one active - the one a search result should actually show.
            pending_heading = heading_trail
        else:
            pending_heading, pending_text = heading_trail, text
        if len(pending_text) < MIN_CHUNK_CHARS:
            continue
        if len(pending_text) > MAX_CHUNK_CHARS:
            pieces = _split_oversized(pending_text, MAX_CHUNK_CHARS)
            merged.extend((pending_heading, piece) for piece in pieces[:-1])
            pending_text = pieces[-1] if pieces else ""
    if pending_text:
        merged.append((pending_heading, pending_text))

    prefix_lines = [f"{path} — {title}" if title else path]
    if fm_line:
        prefix_lines.append(fm_line)

    chunks = []
    for idx, (heading_trail, text) in enumerate(merged):
        lines = list(prefix_lines)
        if heading_trail:
            lines.append(heading_trail)
        content = "\n".join(lines) + "\n\n" + text
        chunks.append(Chunk(index=idx, heading=heading_trail, content=content))
    return chunks


# ---------------------------------------------------------------------------
# Reindex - the diff that makes staleness self-detecting (invariant 2)
# ---------------------------------------------------------------------------

# One query, no separate progress list anywhere. `sha256` is built into
# Postgres 11+ (no pgcrypto). The hash covers title and headers as well as
# body, since a frontmatter-only edit changes the chunk prefix and nothing
# else. NOT EXISTS against a matching (file_id, modified_at) pair is the same
# liveness idea the fusion query uses on the read side - a file already
# indexed at its current modified_at needs no work.
_DIFF_SQL = (
    kb.PATHS_CTE  # noqa: S608 - module constant, no caller input
    + """
SELECT p.path, m.id AS file_id, m.title, m.headers, m.body, m.modified_at,
       encode(sha256(convert_to(
           coalesce(m.body,'') || coalesce(m.title,'') || coalesce(m.headers::text,''),
           'UTF8')), 'hex') AS body_sha
FROM   paths p
JOIN   tigerfs.memory m ON m.id = p.id
WHERE  p.filetype = 'file' AND p.path LIKE '%.md'
  AND  NOT EXISTS (
           SELECT 1 FROM kb_chunks c
           WHERE  c.file_id = m.id AND c.source_modified_at = m.modified_at
       )
"""
)

_ORPHAN_SWEEP_SQL = """
DELETE FROM kb_chunks c
WHERE NOT EXISTS (SELECT 1 FROM tigerfs.memory m WHERE m.id = c.file_id)
"""

_TOUCH_SQL = """
UPDATE kb_chunks SET source_modified_at = $2 WHERE file_id = $1
"""

_DELETE_CHUNKS_SQL = "DELETE FROM kb_chunks WHERE file_id = $1"

# ON CONFLICT DO UPDATE, not a bare INSERT: this deployment runs one process
# (see CLAUDE.md's "One machine owns the ledger"), but the reindex trigger is
# fired from several independent call sites - a turn finishing, reflection,
# a revert, the boot backfill - each a detached spawn(), so two passes CAN
# overlap in practice. Measured, not theoretical: driving a standalone
# reindex against a freshly-booted stack raced the boot backfill's own pass
# for the same file and hit `UniqueViolationError` on this exact primary key
# before this guard existed. The DELETE immediately above already clears
# stale rows for a file mid-pass, so a conflict here means a genuinely
# concurrent writer, not a stale leftover - upsert is the correct response
# either way, and cheaper than a distributed lock for a race this narrow.
_INSERT_LEXICAL_SQL = """
INSERT INTO kb_chunks (file_id, chunk_index, body_sha, source_modified_at,
                        path, heading, content)
VALUES ($1, $2, $3, $4, $5, $6, $7)
ON CONFLICT (file_id, chunk_index) DO UPDATE SET
    body_sha = EXCLUDED.body_sha,
    source_modified_at = EXCLUDED.source_modified_at,
    path = EXCLUDED.path,
    heading = EXCLUDED.heading,
    content = EXCLUDED.content,
    indexed_at = now()
"""
# `embedding` is deliberately absent from this SET clause, not set to NULL:
# this path is taken whenever THIS call's embed attempt came back empty
# (no key, or a transient failure - see embed.py), which says nothing about
# whether a CONCURRENT hybrid writer already put a real vector on this exact
# row. Leaving the column out of the UPDATE means a lexical-path conflict can
# never destroy a dense value it does not know about.

_INSERT_HYBRID_SQL = """
INSERT INTO kb_chunks (file_id, chunk_index, body_sha, source_modified_at,
                        path, heading, content, embedding)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8::vector)
ON CONFLICT (file_id, chunk_index) DO UPDATE SET
    body_sha = EXCLUDED.body_sha,
    source_modified_at = EXCLUDED.source_modified_at,
    path = EXCLUDED.path,
    heading = EXCLUDED.heading,
    content = EXCLUDED.content,
    embedding = EXCLUDED.embedding,
    indexed_at = now()
"""


async def reindex() -> int:
    """Diff the live store against kb_chunks and bring it up to date.

    Never raises - logs and returns 0 on any failure, matching app/kb.py's
    posture toward beads: a broken index must not break a turn. A dropped
    pass costs nothing, because this diff is idempotent by content hash; the
    lock only prevents two passes writing at once, which the detached
    `spawn()` call sites make possible.
    """
    if _reindex_lock.locked():
        return 0
    async with _reindex_lock:
        try:
            return await _reindex()
        except Exception:
            log.exception("search reindex pass failed; index left as-is")
            return 0


async def _reindex() -> int:
    if _state == "unavailable":
        return 0
    conn_pool = await kb.pool()
    async with conn_pool.acquire() as conn:
        await conn.execute(_ORPHAN_SWEEP_SQL)
        rows = await conn.fetch(_DIFF_SQL)

    indexed = 0
    dense = _state == "hybrid"
    for row in rows:
        path = row["path"]
        if path in UNINDEXED:
            continue
        file_id = row["file_id"]
        body_sha = row["body_sha"]

        existing = await _existing_sha(file_id)
        if existing == body_sha:
            # A no-op rewrite - agents do this constantly. No Voyage call.
            async with conn_pool.acquire() as conn:
                await conn.execute(_TOUCH_SQL, file_id, row["modified_at"])
            indexed += 1
            continue

        chunks = chunk_document(
            path, row["title"], row["headers"] or {}, row["body"] or ""
        )
        async with conn_pool.acquire() as conn:
            await conn.execute(_DELETE_CHUNKS_SQL, file_id)
        if not chunks:
            indexed += 1
            continue

        vectors: list[list[float]] | None = None
        if dense:
            vectors = await embed.embed_documents([c.content for c in chunks])

        async with conn_pool.acquire() as conn, conn.transaction():
            for i, chunk in enumerate(chunks):
                if vectors is not None:
                    await conn.execute(
                        _INSERT_HYBRID_SQL,
                        file_id,
                        chunk.index,
                        body_sha,
                        row["modified_at"],
                        path,
                        chunk.heading,
                        chunk.content,
                        embed.to_pgvector(vectors[i]),
                    )
                else:
                    await conn.execute(
                        _INSERT_LEXICAL_SQL,
                        file_id,
                        chunk.index,
                        body_sha,
                        row["modified_at"],
                        path,
                        chunk.heading,
                        chunk.content,
                    )
        indexed += 1

    _stats["last_pass"] = _now_iso()
    _stats["last_pass_indexed"] = indexed
    await _refresh_counts()
    return indexed


_EXISTING_SHA_SQL = "SELECT body_sha FROM kb_chunks WHERE file_id = $1 LIMIT 1"


async def _existing_sha(file_id: Any) -> str | None:
    conn_pool = await kb.pool()
    row = await conn_pool.fetchrow(_EXISTING_SHA_SQL, file_id)
    return row["body_sha"] if row else None


async def _refresh_counts() -> None:
    conn_pool = await kb.pool()
    total = await conn_pool.fetchval("SELECT count(*) FROM kb_chunks")
    embedded = (
        await conn_pool.fetchval(
            "SELECT count(*) FROM kb_chunks WHERE embedding IS NOT NULL"
        )
        if _state == "hybrid"
        else 0
    )
    _stats["chunks"] = total or 0
    _stats["embedded"] = embedded or 0


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


# ---------------------------------------------------------------------------
# Fusion query - Reciprocal Rank Fusion over dense + lexical candidates
# ---------------------------------------------------------------------------

_LIVE_CTE = """
live AS (
    SELECT c.file_id, c.chunk_index, c.heading, c.content, p.path
    FROM   kb_chunks c
    JOIN   tigerfs.memory m ON m.id = c.file_id
                           AND m.modified_at = c.source_modified_at
    JOIN   paths p ON p.id = c.file_id
)
"""

_FUSION_HYBRID_SQL = (
    kb.PATHS_CTE  # noqa: S608 - module constant, no caller input
    + """,
q AS (SELECT websearch_to_tsquery('english', $2) AS tsq),
dense_raw AS (
    SELECT file_id, chunk_index, embedding <=> $1::vector AS distance
    FROM   kb_chunks
    WHERE  embedding IS NOT NULL
    ORDER  BY embedding <=> $1::vector
    LIMIT  $3
),
lex_raw AS (
    SELECT c.file_id, c.chunk_index, ts_rank_cd(c.tsv, q.tsq) AS score
    FROM   kb_chunks c, q
    WHERE  c.tsv @@ q.tsq
    ORDER  BY score DESC
    LIMIT  $3
),
"""
    + _LIVE_CTE
    + """,
dense AS (
    SELECT d.file_id, d.chunk_index,
           row_number() OVER (ORDER BY d.distance) AS rank
    FROM   dense_raw d JOIN live USING (file_id, chunk_index)
),
lexical AS (
    SELECT l.file_id, l.chunk_index,
           row_number() OVER (ORDER BY l.score DESC) AS rank
    FROM   lex_raw l JOIN live USING (file_id, chunk_index)
),
fused AS (
    SELECT COALESCE(d.file_id, x.file_id) AS file_id,
           COALESCE(d.chunk_index, x.chunk_index) AS chunk_index,
           -- ::float8, not a bare 1.0: a bare decimal literal is Postgres's
           -- `numeric` type, which asyncpg decodes as a Decimal, and Hit.score
           -- is typed float - Decimal silently survives the dataclass (no
           -- runtime enforcement) all the way to json.dumps(), which cannot
           -- serialise it and stringifies it instead, breaking `score > 0`
           -- comparisons downstream. Cast at the source instead of coercing
           -- every reader of Hit.score.
           COALESCE(1.0::float8 / ($4 + d.rank), 0.0)
               + COALESCE(1.0::float8 / ($4 + x.rank), 0.0)
               AS score,
           d.rank AS dense_rank, x.rank AS lexical_rank
    FROM   dense d
    FULL OUTER JOIN lexical x
           ON d.file_id = x.file_id AND d.chunk_index = x.chunk_index
)
SELECT live.path, live.heading, f.score, f.dense_rank, f.lexical_rank,
       live.content,
       ts_headline('english', live.content, q.tsq,
           'MaxFragments=2, MinWords=8, MaxWords=26, '
           'StartSel=**, StopSel=**, FragmentDelimiter= … ') AS snippet
FROM   fused f
JOIN   live USING (file_id, chunk_index), q
-- The tie-break is load-bearing, not tidy: a passage only the dense side
-- found at rank k and one only the lexical side found at rank k score
-- exactly the same, and without a total order the rows a larger LIMIT
-- returns first need not be the rows a smaller one returned.
ORDER  BY f.score DESC, f.file_id, f.chunk_index
LIMIT  $5
"""
)

_FUSION_LEXICAL_SQL = (
    kb.PATHS_CTE  # noqa: S608 - module constant, no caller input
    + """,
q AS (SELECT websearch_to_tsquery('english', $1) AS tsq),
lex_raw AS (
    SELECT c.file_id, c.chunk_index, ts_rank_cd(c.tsv, q.tsq) AS score
    FROM   kb_chunks c, q
    WHERE  c.tsv @@ q.tsq
    ORDER  BY score DESC
    LIMIT  $2
),
"""
    + _LIVE_CTE
    + """,
lexical AS (
    SELECT l.file_id, l.chunk_index,
           row_number() OVER (ORDER BY l.score DESC) AS rank
    FROM   lex_raw l JOIN live USING (file_id, chunk_index)
)
SELECT live.path, live.heading,
       1.0::float8 / ($3 + x.rank) AS score,
       NULL::bigint AS dense_rank, x.rank AS lexical_rank,
       live.content,
       ts_headline('english', live.content, q.tsq,
           'MaxFragments=2, MinWords=8, MaxWords=26, '
           'StartSel=**, StopSel=**, FragmentDelimiter= … ') AS snippet
FROM   lexical x
JOIN   live USING (file_id, chunk_index), q
ORDER  BY score DESC, x.file_id, x.chunk_index
LIMIT  $4
"""
)


@dataclass(frozen=True)
class Hit:
    path: str
    heading: str
    snippet: str
    score: float
    dense_rank: int | None
    lexical_rank: int | None
    # The whole chunk, for the reranker to read. Never rendered and never
    # serialised to the UI - the snippet is what a reader is shown.
    content: str = ""
    # Jev's probability that this passage helps answer the query; None when
    # nothing reranked it, which is every hit outside rank_for_agent.
    relevance: float | None = None


async def search(
    query_text: str, limit: int = 8, *, fetch: int | None = None
) -> list[Hit]:
    """Run the fusion query. Empty list on any failure - never raises.

    `fetch` returns more than `limit` rows from the same candidate set, for a
    caller that is going to rerank them; the candidates each side contributes
    are sized by `limit` either way, so asking for more never changes which
    rows the first `limit` are.
    """
    if _state == "unavailable":
        return []
    limit = max(1, min(limit, 20))
    over = limit * OVERFETCH
    returned = max(limit, fetch or 0)
    try:
        conn_pool = await kb.pool()
        vector = await embed.embed_query(query_text) if _state == "hybrid" else None
        async with conn_pool.acquire() as conn:
            if vector is not None:
                rows = await conn.fetch(
                    _FUSION_HYBRID_SQL,
                    embed.to_pgvector(vector),
                    query_text,
                    over,
                    RRF_K,
                    returned,
                )
            else:
                rows = await conn.fetch(
                    _FUSION_LEXICAL_SQL, query_text, over, RRF_K, returned
                )
    except Exception:
        log.exception("search query failed")
        return []
    return [
        Hit(
            path=r["path"],
            heading=r["heading"],
            snippet=r["snippet"] or "",
            # float(), not r["score"] bare: the SQL casts every score
            # expression to float8 so asyncpg hands back a native float, not
            # a Decimal - but Hit.score's `float` annotation is not enforced
            # at runtime, and an unserialisable Decimal reaching main.py's
            # JSON response silently stringifies instead of erroring. Belt
            # and suspenders at the one place every row passes through.
            score=float(r["score"]),
            dense_rank=r["dense_rank"],
            lexical_rank=r["lexical_rank"],
            content=r["content"] or "",
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Candidates for a whole message - app/related.py's query, not the tool's
# ---------------------------------------------------------------------------
#
# `search()` is given a query somebody wrote to be a query. app/related.py
# has only what a person typed into the chat, and the fusion SQL above is the
# wrong shape for that in one specific way: `websearch_to_tsquery` ANDs every
# unquoted word, so a sentence matches only a chunk containing all of its
# words, which is none of them. The lexical half below ORs the message's
# lexemes and ranks by how many DISTINCT ones a chunk holds - with OR,
# ts_rank_cd alone puts a chunk that says "house" ten times above one that
# mentions the deck and the stain once each.
#
# The lexemes are built into a tsquery by string, so only purely alphanumeric
# ones are kept: nothing a message can contain reaches the cast as syntax.
#
# It returns what the rule in app/related.py needs and `Hit` does not carry:
# the cosine distance, the distinct-term count, and how many terms the
# message had. No snippet and no content - nothing here is shown to anyone.
#
# Paths the caller will never offer are left out BEFORE anything is ranked
# (the `never` CTE; a regular expression over the path, "" for none). The
# rule downstream is "in each half's top ten", and filtering afterwards left
# skill files and AGENT_GUIDE.md holding those ranks: a message in the wiki's
# own vocabulary is nearest to the text that describes the wiki.
#
# For the dense half "before" needs saying twice. A WHERE on an HNSW scan is
# applied to what the index has already returned, at most `hnsw.ef_search`
# rows (40), so the first version of this - a filter beside the ORDER BY -
# still let never-offered chunks use the slots up: measured on 6,000 chunks,
# 21 dense rows came back where 30 could be offered, and none at all with a
# smaller ef_search. `dense_all` is MATERIALIZED so the distance is computed
# for every chunk that can be offered and the sort is exact; nothing there
# can use the index. That costs a scan (32 ms on those 6,000 chunks, against
# 9 ms), once per message, which is why `search` above keeps the index and
# this statement does not.

_TERMS_CTE = """
q AS (
    SELECT t.terms,
           NULLIF(array_to_string(t.terms, ' | '), '')::tsquery AS tsq
    FROM  (SELECT ARRAY(
               SELECT lexeme
               FROM   unnest(to_tsvector('english', {text}))
               WHERE  lexeme ~ '^[[:alnum:]]+$'
           ) AS terms) t
)"""

# An array, not a join: one InitPlan, read by both halves.
_NEVER_CTE = """
never AS (
    SELECT ARRAY(
        SELECT id FROM paths WHERE {pattern} <> '' AND path ~ {pattern}
    ) AS ids
)"""

_LEX_RAW_CTE = """
lex_raw AS (
    SELECT c.file_id, c.chunk_index, m.matched,
           ts_rank_cd(c.tsv, q.tsq) AS score
    FROM   kb_chunks c
    CROSS  JOIN q
    CROSS  JOIN never
    CROSS  JOIN LATERAL (
        SELECT count(*)::int AS matched
        FROM   unnest(q.terms) AS t(term)
        WHERE  t.term = ANY (tsvector_to_array(c.tsv))
    ) m
    WHERE  c.tsv @@ q.tsq AND c.file_id <> ALL (never.ids)
    ORDER  BY m.matched DESC, score DESC, c.file_id, c.chunk_index
    LIMIT  {over}
)"""

_CANDIDATES_HYBRID_SQL = (
    kb.PATHS_CTE  # noqa: S608 - module constants, no caller input
    + ","
    + _TERMS_CTE.format(text="$2")
    + ","
    + _NEVER_CTE.format(pattern="$6")
    + """,
dense_all AS MATERIALIZED (
    SELECT file_id, chunk_index, embedding <=> $1::vector AS distance
    FROM   kb_chunks
    WHERE  embedding IS NOT NULL
      AND  file_id <> ALL ((SELECT ids FROM never)::uuid[])
),
dense_raw AS (
    SELECT file_id, chunk_index, distance
    FROM   dense_all
    ORDER  BY distance
    LIMIT  $3
),"""
    + _LEX_RAW_CTE.format(over="$3")
    + ","
    + _LIVE_CTE
    + """,
dense AS (
    SELECT d.file_id, d.chunk_index, d.distance,
           row_number() OVER (ORDER BY d.distance) AS rank
    FROM   dense_raw d JOIN live USING (file_id, chunk_index)
),
lexical AS (
    SELECT l.file_id, l.chunk_index, l.matched,
           row_number() OVER (
               ORDER BY l.matched DESC, l.score DESC, l.file_id, l.chunk_index
           ) AS rank
    FROM   lex_raw l JOIN live USING (file_id, chunk_index)
),
fused AS (
    SELECT COALESCE(d.file_id, x.file_id) AS file_id,
           COALESCE(d.chunk_index, x.chunk_index) AS chunk_index,
           COALESCE(1.0::float8 / ($4 + d.rank), 0.0)
               + COALESCE(1.0::float8 / ($4 + x.rank), 0.0)
               AS score,
           d.rank AS dense_rank, x.rank AS lexical_rank,
           d.distance::float8 AS distance,
           COALESCE(x.matched, 0) AS matched
    FROM   dense d
    FULL OUTER JOIN lexical x
           ON d.file_id = x.file_id AND d.chunk_index = x.chunk_index
)
SELECT live.path, live.heading, f.score, f.dense_rank, f.lexical_rank,
       f.distance, f.matched, cardinality(q.terms) AS terms
FROM   fused f
JOIN   live USING (file_id, chunk_index), q
ORDER  BY f.score DESC, f.file_id, f.chunk_index
LIMIT  $5
"""
)

_CANDIDATES_LEXICAL_SQL = (
    kb.PATHS_CTE  # noqa: S608 - module constants, no caller input
    + ","
    + _TERMS_CTE.format(text="$1")
    + ","
    + _NEVER_CTE.format(pattern="$5")
    + ","
    + _LEX_RAW_CTE.format(over="$2")
    + ","
    + _LIVE_CTE
    + """,
lexical AS (
    SELECT l.file_id, l.chunk_index, l.matched,
           row_number() OVER (
               ORDER BY l.matched DESC, l.score DESC, l.file_id, l.chunk_index
           ) AS rank
    FROM   lex_raw l JOIN live USING (file_id, chunk_index)
)
SELECT live.path, live.heading,
       1.0::float8 / ($3 + x.rank) AS score,
       NULL::bigint AS dense_rank, x.rank AS lexical_rank,
       NULL::float8 AS distance, x.matched, cardinality(q.terms) AS terms
FROM   lexical x
JOIN   live USING (file_id, chunk_index), q
ORDER  BY score DESC, x.file_id, x.chunk_index
LIMIT  $4
"""
)

CANDIDATES_PER_SIDE = 30
# How long `candidates` waits for the message to be embedded before it goes
# on with the half that needs no network. The embedding call retries a 429 or
# a 5xx after five seconds, which is right for a reindex and outlasts every
# caller here: without this bound a rate-limited key meant no candidates at
# all, where no key at all would have found the lexical ones.
CANDIDATES_EMBED_SECONDS = 1.0


@dataclass(frozen=True)
class Candidate:
    """One chunk that may bear on a message, with what a rule needs to judge it."""

    path: str
    heading: str
    score: float
    dense_rank: int | None
    lexical_rank: int | None
    # Cosine distance to the message; None when the dense half did not find
    # this chunk, or is off.
    distance: float | None
    # Distinct lexemes of the message this chunk holds, and how many the
    # message had. `matched` is 0 for a chunk only the dense half found.
    matched: int
    terms: int


async def _embed_within(text: str, seconds: float) -> list[float] | None:
    """The message's vector, or None if Voyage does not answer in time."""
    try:
        async with asyncio.timeout(seconds):
            return await embed.embed_query(text)
    except TimeoutError:
        log.warning(
            "embedding a message took over %.1fs; its candidates are lexical", seconds
        )
        return None


async def candidates(text: str, *, never: str = "") -> list[Candidate]:
    """Chunks near a whole message, best first. Empty on any failure.

    `never` is a regular expression over a chunk's path: a file it matches is
    left out before either half is ranked, so it cannot hold a rank. It is
    matched by Postgres, so it must mean the same there as in Python.

    Never raises, and registers nothing with the reranker: this is not the
    agent's search, and must not be labelled as one by `observe_message`.
    The embedding call is bounded here (`CANDIDATES_EMBED_SECONDS`); the
    statement is bounded by `kb.fetch`.
    """
    if _state == "unavailable" or not text.strip():
        return []
    per_side = CANDIDATES_PER_SIDE
    try:
        vector = (
            await _embed_within(text, CANDIDATES_EMBED_SECONDS)
            if _state == "hybrid"
            else None
        )
        if vector is not None:
            rows = await kb.fetch(
                _CANDIDATES_HYBRID_SQL,
                embed.to_pgvector(vector),
                text,
                per_side,
                RRF_K,
                per_side * 2,
                never,
            )
        else:
            rows = await kb.fetch(
                _CANDIDATES_LEXICAL_SQL, text, per_side, RRF_K, per_side, never
            )
    except Exception:
        log.exception("could not find candidates for a message")
        return []
    return [
        Candidate(
            path=r["path"],
            heading=r["heading"] or "",
            score=float(r["score"]),
            dense_rank=r["dense_rank"],
            lexical_rank=r["lexical_rank"],
            distance=None if r["distance"] is None else float(r["distance"]),
            matched=int(r["matched"]),
            terms=int(r["terms"]),
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Reranking - the agent's tool only, never the viewer's search box
# ---------------------------------------------------------------------------
#
# RRF fuses two rankings without reading a word of what it ranks. Whatever it
# puts in the top eight then sits in the main model's context for every
# remaining round of the turn, and a wrong first hit costs a Grep and a Read
# to recover from. ADR 0020 wanted a reranker and found none it could run:
# not in Postgres on this host, and not in a 2 GB machine.
#
# Jev can be one. The candidates the fusion query already overfetched are put
# to it as one yes/no question each, in a single request, and sorted by the
# probability that comes back. The query is the request's `state` and each
# passage rides in its own question, because the state is billed once and the
# questions are evaluated in isolation - so no passage can distract from
# another.
#
# That arrangement - passage in the question, not in the state - is the one
# thing here that is reasoned rather than measured: TypeSafe's own reranking
# cookbook sends one request per passage with the passage as state. It ships
# in shadow for that reason. `jev_decisions` records, for every search, where
# the page the agent went on to Read sat in each ordering; if this ordering
# is not the better one, that table says so before anything acts on it.
#
# Dropping low-relevance passages is the half that needs defending against
# invariant 1 at the top of this file. This tool has always returned a
# ranking's head, never a listing, and says so on every result; trimming the
# head further does not change what kind of answer it is. But a trim is
# announced in the result ("N lower-relevance passages omitted"), at least
# RERANK_KEEP_AT_LEAST always survive, and Glob and Grep are untouched.

RERANK_POOL_MAX = 30  # candidates put to Jev per search
RERANK_PASSAGE_CHARS = 1200  # of each chunk; long state lowers accuracy
RERANK_DROP_BELOW = 0.3  # TypeSafe's own starting point for "no"
RERANK_KEEP_AT_LEAST = 3
_RERANK_TIMEOUT_SECONDS = 3.0

_RELEVANT = "The passage below states something usable in answering the request."


def _relevance_questions(pool: list[Hit]) -> dict[str, dict[str, Any]]:
    return {
        f"p{i}": decide.noul(
            f"{_RELEVANT}\n\nPassage, from {hit.path}"
            f"{' - ' + hit.heading if hit.heading else ''}:\n"
            f"{hit.content[:RERANK_PASSAGE_CHARS]}"
        )
        for i, hit in enumerate(pool)
    }


def rerank(
    pool: list[Hit], relevance: list[float], limit: int
) -> tuple[list[Hit], int]:
    """Order `pool` by relevance and trim it. Returns `(hits, omitted)`.

    Pure. Ties keep their fused order, so two passages Jev cannot separate
    stay where RRF put them. `omitted` counts passages that made the top
    `limit` and were then dropped for scoring under RERANK_DROP_BELOW - not
    the candidates beyond `limit`, which no caller was ever shown.
    """
    scored = [replace(hit, relevance=p) for hit, p in zip(pool, relevance, strict=True)]
    ordered = sorted(scored, key=lambda h: -(h.relevance or 0.0))[:limit]
    kept = [
        hit
        for i, hit in enumerate(ordered)
        if i < RERANK_KEEP_AT_LEAST or (hit.relevance or 0.0) >= RERANK_DROP_BELOW
    ]
    return kept, len(ordered) - len(kept)


@dataclass(frozen=True)
class _Pending:
    """A rerank whose effect is not yet known."""

    decision: str
    # For each candidate path, the position RRF gave it and the one Jev did.
    ranks: dict[str, tuple[int, int]]
    # The position each path had in the list the agent was actually shown.
    shown: dict[str, int]
    # The paths an ENFORCING rerank would have returned: reordered, cut to
    # `limit` and trimmed. Taken from rerank()'s own result, so this cannot
    # drift from what enforcement does.
    jev_shows: frozenset[str]
    limit: int


# The most recent one. One slot is enough because one turn runs at a time
# (Registry.begin).
_pending_rerank: _Pending | None = None
# Which turn the slot belongs to. A shadow rerank runs detached and Jev may
# answer after the turn that searched has ended; without this its result
# would land in the next turn's slot and credit that turn's first Read to a
# search it never made.
_rerank_epoch = 0


def forget_rerank() -> None:
    """Drop a rerank whose result nobody opened. Called as each turn starts."""
    global _pending_rerank, _rerank_epoch  # noqa: PLW0603 - one slot; see above
    _pending_rerank = None
    _rerank_epoch += 1


async def rank_for_agent(query_text: str, limit: int) -> tuple[list[Hit], int]:
    """Search, then - if allowed - let Jev reorder and trim the result.

    Returns `(hits, omitted)`. With the purpose off and on any failure that is
    exactly `(search(query_text, limit), 0)`. In shadow mode it is too, and
    the question is put to Jev on a detached task: nothing waits on an answer
    that nothing will act on, so collecting evidence costs a turn no latency.
    """
    gate = decide.mode("search")
    if gate == "off":
        return await search(query_text, limit), 0
    limit = max(1, min(limit, 20))
    pool = await search(
        query_text, limit, fetch=min(limit * OVERFETCH, RERANK_POOL_MAX)
    )
    baseline = pool[:limit]
    if len(pool) < 2:  # noqa: PLR2004 - nothing to reorder
        return baseline, 0
    # The epoch is read here, in the turn that searched, and not inside the
    # task: a detached task does not start until the loop next yields.
    asking = _reranked(
        query_text, pool, limit, enforce=gate == "enforce", epoch=_rerank_epoch
    )
    if gate != "enforce":
        spawn(asking, name="rerank")
        return baseline, 0
    return await asking or (baseline, 0)


async def _reranked(
    query_text: str, pool: list[Hit], limit: int, *, enforce: bool, epoch: int
) -> tuple[list[Hit], int] | None:
    """Ask Jev about `pool`, log the decision, return its ordering. Never raises.

    None means no usable answer - the caller keeps the fused order. `epoch` is
    the turn that searched (see _rerank_epoch).
    """
    global _pending_rerank  # noqa: PLW0603 - one slot; see _pending_rerank
    try:
        answers = await decide.ask(
            query_text,
            _relevance_questions(pool),
            purpose="search",
            timeout=_RERANK_TIMEOUT_SECONDS,
        )
        if answers is None:
            return None
        relevance = [answers.noul(f"p{i}") or 0.0 for i in range(len(pool))]
        if any(answers.noul(f"p{i}") is None for i in range(len(pool))):
            return None
        hits, omitted = rerank(pool, relevance, limit)

        def key(hit: Hit) -> tuple[str, str]:
            return hit.path, hit.heading

        same = [key(h) for h in hits] == [key(h) for h in pool[:limit]]
        decision = await decide.record(
            "search",
            answers=answers,
            baseline="rrf",
            verdict="rrf" if same else "reordered",
            acted=enforce and not same,
            detail={
                "candidates": [
                    {
                        "path": hit.path,
                        "heading": hit.heading,
                        "rrf_rank": i + 1,
                        "relevance": relevance[i],
                    }
                    for i, hit in enumerate(pool)
                ],
                "omitted": omitted,
                "limit": limit,
            },
        )
        if decision and epoch == _rerank_epoch:
            shown = hits if enforce else pool[:limit]
            _pending_rerank = _Pending(
                decision=decision,
                ranks=_path_ranks(pool, relevance),
                shown=_shown_ranks(shown),
                jev_shows=frozenset(hit.path for hit in hits),
                limit=limit,
            )
    except Exception:
        log.exception("search rerank failed; keeping the fused order")
        return None
    return hits, omitted


def _path_ranks(pool: list[Hit], relevance: list[float]) -> dict[str, tuple[int, int]]:
    """Each path's best position under RRF and under Jev, 1-based.

    Best, because a Read opens a file: a file's rank is that of its
    highest-placed passage in each ordering.
    """
    by_relevance = sorted(range(len(pool)), key=lambda i: -relevance[i])
    jev_rank = {i: n + 1 for n, i in enumerate(by_relevance)}
    ranks: dict[str, tuple[int, int]] = {}
    for i, hit in enumerate(pool):
        rrf, jev = ranks.get(hit.path, (i + 1, jev_rank[i]))
        ranks[hit.path] = (min(rrf, i + 1), min(jev, jev_rank[i]))
    return ranks


def _shown_ranks(shown: list[Hit]) -> dict[str, int]:
    """Each path's best position in the list the agent was shown, 1-based."""
    ranks: dict[str, int] = {}
    for i, hit in enumerate(shown):
        ranks.setdefault(hit.path, i + 1)
    return ranks


def outcome_label(rrf: int, jev: int, limit: int, *, jev_shows: bool = True) -> str:
    """Which ordering a read speaks for, from the two ranks alone.

    The agent only ever sees ONE ordering - RRF's in shadow, Jev's once
    enforced - and reads what it is shown. So the label must not depend on
    which one that was, or the table that decides enforcement measures the
    presentation. Two rules make it a function of the ranks and nothing else,
    so that swapping the two orderings swaps the label and does no more:

    - A file either ordering put FIRST is `set_aside`. Opening whatever heads
      the list is a habit, not a preference, and it credits the shown
      ordering; excluding only the shown ordering's first hit (which this did
      for one commit) credits the other instead.
    - A file outside either ordering's top `limit` is `set_aside` too. The
      shown ordering's own extras are easy to open and the other's are
      invisible, so only files BOTH would have shown are compared.

    What is left still leans toward the shown ordering, since an agent favours
    whatever is higher on the list in front of it. `shown_rank` is recorded
    beside every label so that can be seen instead of assumed.

    `jev_shows` is the one input that is not a rank, and it is the second
    rule again rather than a third. An enforcing rerank does two things: it
    reorders, and it drops what scored under RERANK_DROP_BELOW. A file Jev
    ranked inside `limit` and then trimmed is one Jev would NOT have shown,
    so it is set aside exactly as a file past `limit` is. RRF has no trim, so
    the swap symmetry holds only among files Jev would show - which is every
    file while this is left at its default.
    """
    if min(rrf, jev) == 1 or max(rrf, jev) > limit or not jev_shows:
        return "set_aside"
    if jev < rrf:
        return "jev_better"
    if rrf < jev:
        return "rrf_better"
    return "tie"


def observe_message(message: object) -> None:
    """Notice which search result the agent actually opened. Never raises.

    The free label for the reranker: after a search, the first `Read` of a
    path that search returned says which result was the useful one, and its
    position in each ordering says which ordering served the agent better
    (see outcome_label for when it says nothing).
    Called for every SDK message of a turn, beside signals.observe_message.
    """
    global _pending_rerank  # noqa: PLW0603 - one slot; see _pending_rerank
    try:
        if _pending_rerank is None or not isinstance(message, AssistantMessage):
            return
        pending = _pending_rerank
        ranks = pending.ranks
        root = kb.workspace_root()
        for block in message.content:
            if not isinstance(block, ToolUseBlock) or block.name != "Read":
                continue
            target = str((block.input or {}).get("file_path") or "")
            # Search paths are relative to the workspace; a Read is absolute.
            # Compared whole, not by suffix: `GUIDE.md` at the root is not
            # `recipes/GUIDE.md`, which every write into a directory reads.
            path = next((p for p in ranks if target == str(root / p.lstrip("/"))), None)
            if path is None:
                continue
            rrf, jev = ranks[path]
            jev_shows = path in pending.jev_shows
            _pending_rerank = None
            result = outcome_label(rrf, jev, pending.limit, jev_shows=jev_shows)
            # Detached: this is called from the turn's own message loop, and
            # a label is not worth holding a turn on a stalled database for.
            spawn(
                decide.settle(
                    pending.decision,
                    {
                        "result": result,
                        "read": path,
                        "rrf_rank": rrf,
                        "jev_rank": jev,
                        "jev_shows": jev_shows,
                        "shown_rank": pending.shown.get(path),
                    },
                ),
                name="rerank-outcome",
            )
            return
    except Exception:
        log.exception("could not record which search result was read")


# ---------------------------------------------------------------------------
# Rendering - pure, so it is fully covered by the fast test tier
# ---------------------------------------------------------------------------

_UNAVAILABLE_TEXT = (
    "Search is unavailable right now. Use Glob and Grep, which see the whole "
    "wiki and see it as of this instant."
)

_EMPTY_TEXT = (
    'Nothing matched "{query}". That does not mean the wiki has nothing on '
    "it - this ranks what it has indexed, and a page written earlier in this "
    "turn may not be indexed yet. Try Grep for a specific word, or Glob the "
    "directory you expect it in."
)

_LEXICAL_ONLY_NOTE = (
    "\n(Wording match only; semantic ranking is off in this deployment.)"
)

_HEADER = (
    "{n} passage{s}, ranked by relevance. This RANKS; it does not list. Use "
    "Glob/Grep when you need to know everything that is there.\n"
)


def _provenance(hit: Hit) -> str:
    if hit.dense_rank is not None and hit.lexical_rank is not None:
        found = f"both: dense #{hit.dense_rank}, lexical #{hit.lexical_rank}"
    elif hit.dense_rank is not None:
        found = f"dense #{hit.dense_rank}"
    elif hit.lexical_rank is not None:
        found = f"lexical #{hit.lexical_rank}"
    else:
        found = ""
    if hit.relevance is not None:
        relevance = f"relevance {hit.relevance:.2f}"
        found = f"{found}; {relevance}" if found else relevance
    return f"[{found}]" if found else ""


_OMITTED_NOTE = (
    "\n({n} lower-relevance passage{s} omitted. They still exist - Grep or "
    "Glob will find them.)"
)


def render_results(
    hits: list[Hit], query_text: str, state: str, omitted: int = 0
) -> str:
    """The text block the MCP tool returns. Pure - see tests/test_search_render.py."""
    if state == "unavailable":
        return _UNAVAILABLE_TEXT
    if not hits:
        return _EMPTY_TEXT.format(query=query_text)

    lines = [_HEADER.format(n=len(hits), s="" if len(hits) == 1 else "s")]
    for i, hit in enumerate(hits, start=1):
        title = f" · {hit.heading}" if hit.heading else ""
        lines.append(f"{i}. {hit.path}{title}")
        prov = _provenance(hit)
        if prov:
            lines.append(f"   {prov}")
        snippet = hit.snippet.replace("\n", " ").strip()
        if snippet:
            lines.append(f"   ...{snippet}...")
        lines.append("")
    text = "\n".join(lines).rstrip()
    if omitted:
        text += _OMITTED_NOTE.format(n=omitted, s="" if omitted == 1 else "s")
    if state == "lexical":
        text += _LEXICAL_ONLY_NOTE
    return text


# ---------------------------------------------------------------------------
# The agent-facing MCP tool
# ---------------------------------------------------------------------------

_SEARCH_TOOL_DESCRIPTION = (
    "Rank passages from anywhere in the wiki by meaning and by wording at "
    "once. Use it BEFORE you write: the most expensive failure here is a "
    "second page about something the wiki already covers, and Grep only "
    "finds words you guessed right. It returns a RANKING, not a listing - "
    "anything it did not return still exists. When you need to know what is "
    "actually there, use Glob and Grep, which see everything."
)

_search_server: McpSdkServerConfig | None = None


def search_server() -> McpSdkServerConfig:
    """Build (once) the in-process MCP server carrying the `search` tool.

    Unlike app/interact.py's `ask_server_for`, this closes over nothing turn-
    specific, so it is built once and memoised rather than once per turn.
    Server name `wiki`, tool name `search` -> `mcp__wiki__search`. Not `kb`,
    which would read as this app's own outbound /mcp surface
    (`mcp__kb-prod__query`).
    """
    global _search_server  # noqa: PLW0603 - memoised singleton, like the pattern above
    if _search_server is not None:
        return _search_server

    @tool(
        "search",
        _SEARCH_TOOL_DESCRIPTION,
        {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "What you are looking for, as a phrase or a question. "
                        "Real words, not a regex."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "How many passages to return, 1-20. Default 8.",
                },
            },
            "required": ["query"],
        },
    )
    async def search_tool(args: dict[str, Any]) -> dict[str, Any]:
        query_text = str(args.get("query") or "")
        limit = int(args.get("limit") or 8)
        hits, omitted = await rank_for_agent(query_text, limit)
        text = render_results(hits, query_text, _state, omitted)
        return {"content": [{"type": "text", "text": text}]}

    _search_server = create_sdk_mcp_server("wiki", tools=[search_tool])
    return _search_server
