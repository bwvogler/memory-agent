-- What does it cost when someone comes back to a chat after its prompt cache
-- has expired? Read-only. Run it against SESSION_DATABASE_URL.
--
-- Turns are grouped by the gap since the previous turn in the same chat. The
-- main conversation's cache lasts 5 minutes on an API key unless a longer TTL
-- is set, so `5-60 min` is what a one-hour TTL could save, and `1-24 h` and
-- `over 24 h` are what only a shorter context could.
--
-- `resend_usd` is the estimate to act on: the previous turn's average context,
-- capped at what this turn wrote to the cache, priced at the difference
-- between writing it and reading it. Three approximations, all of them ours:
--   * the average context of a turn is its input tokens over its model rounds,
--     and `model_rounds` is the CLI's num_turns, which is close to the number
--     of requests and not the same thing;
--   * it includes the system prompt and tools, which a fresh session would
--     also pay for unless another chat had just warmed them;
--   * the prices below are Sonnet 5.5's ($/MTok). Change them with the model.
-- Compare `total_usd`, which is the CLI's own figure.
--
-- Scheduled runs are left out: they start with no `resume`. So is a turn with
-- no recorded usage, but it still counts as the previous turn for the gap; the
-- turn after one has no `resend_usd` (LEAST ignores a NULL, so it is filtered).
--
-- To run it on the deployed machine, which holds the connection string:
--   scripts/fly.sh run python -c 'import asyncio,asyncpg,os,sys
--   async def main():
--       c = await asyncpg.connect(os.environ["SESSION_DATABASE_URL"])
--       async with c.transaction(readonly=True):
--           for r in await c.fetch(sys.argv[1]): print(*map(str, r.values()), sep="\t")
--   asyncio.run(main())' "$(grep -v "^--" scripts/cold-resumes.sql)"
WITH price AS (
    SELECT 2.50::float8 AS cache_write, 0.10::float8 AS cache_read
),
turns AS (
    SELECT t.conversation_id, t.turn_id, t.started_at,
           COALESCE(t.ended_at, o.recorded_at, t.started_at) AS ended_at,
           o.cost_usd, o.cache_write_tokens, o.cache_read_tokens,
           (COALESCE(o.input_tokens, 0) + COALESCE(o.cache_read_tokens, 0)
             + COALESCE(o.cache_write_tokens, 0))::float8
             / NULLIF(o.model_rounds, 0) AS avg_context
    FROM   conversation_turns t
    LEFT   JOIN turn_outcomes o ON o.turn_id = t.turn_id
    WHERE  COALESCE(t.kind, 'chat') <> 'scheduled'
),
gaps AS (
    SELECT turns.*,
           started_at - lag(ended_at) OVER w AS gap,
           lag(avg_context) OVER w           AS prev_context
    FROM   turns
    WINDOW w AS (PARTITION BY conversation_id ORDER BY started_at, turn_id)
),
bucketed AS (
    SELECT gaps.*,
           CASE WHEN gap IS NULL                  THEN '0 first turn'
                WHEN gap < interval '5 minutes'   THEN '1 under 5 min'
                WHEN gap < interval '60 minutes'  THEN '2 5-60 min'
                WHEN gap < interval '24 hours'    THEN '3 1-24 h'
                ELSE                                   '4 over 24 h'
           END AS since_last_turn
    FROM   gaps
    WHERE  cost_usd IS NOT NULL
)
SELECT since_last_turn,
       count(*)                                              AS turns,
       round(sum(cost_usd)::numeric, 2)                      AS total_usd,
       round((percentile_cont(0.5) WITHIN GROUP (ORDER BY cost_usd))::numeric, 3)
                                                             AS median_usd,
       round((percentile_cont(0.5) WITHIN GROUP (ORDER BY prev_context))::numeric)
                                                             AS median_context,
       round((percentile_cont(0.9) WITHIN GROUP (ORDER BY prev_context))::numeric)
                                                             AS p90_context,
       round((percentile_cont(0.5) WITHIN GROUP (ORDER BY cache_write_tokens))::numeric)
                                                             AS median_cache_write,
       CASE WHEN since_last_turn >= '2' THEN
           round(sum(LEAST(prev_context, cache_write_tokens)
                     * (cache_write - cache_read) / 1e6)
                 FILTER (WHERE prev_context IS NOT NULL)::numeric, 2)
       END                                                   AS resend_usd
FROM   bucketed, price
GROUP  BY since_last_turn
ORDER  BY since_last_turn;
