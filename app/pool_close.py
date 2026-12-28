"""Closing an asyncpg pool at shutdown without waiting on a dead socket.

Both pools here (app/kb.py's and app/session_store.py's) are closed from the
lifespan's shutdown. asyncpg's `Pool.close()` is graceful: it sends each
connection a Terminate message and waits for the socket to close. After the
host has been suspended, a pooled connection is dead - the database closed its
end, ours still looks open - so that wait runs into asyncpg's own close
timeout and raises `TimeoutError`. Raised out of the lifespan, it skipped
closing the other pool and made uvicorn report "Application shutdown failed"
on every shutdown after a long idle, which hides a real crash among them.

So the graceful close gets a short bound, and anything other than a clean
close falls back to `terminate()`, which closes the sockets without waiting
on them. Nothing is lost by that: the caller has already drained its writes.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncpg

log = logging.getLogger(__name__)

# How long a shutdown waits for a pool to close gracefully before terminating
# it. A healthy pool closes in milliseconds; a dead one never does.
POOL_CLOSE_TIMEOUT_SECONDS = 3.0


async def close_pool(pool: asyncpg.Pool, name: str) -> None:
    """Close `pool` within the bound, terminating it if that fails. Never raises."""
    try:
        async with asyncio.timeout(POOL_CLOSE_TIMEOUT_SECONDS):
            await pool.close()
    except Exception as exc:  # noqa: BLE001 - shutdown must not raise, whatever it was
        log.warning(
            "%s pool did not close cleanly (%s); terminating it",
            name,
            type(exc).__name__,
        )
        try:
            pool.terminate()
        except Exception:
            log.exception("terminating the %s pool failed", name)
