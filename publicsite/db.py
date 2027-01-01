"""One small pool per household, and the only SQL this app ever sends.

Every statement here is `SELECT site_api.<function>(...)` with a function
name from a fixed tuple. The role these pools connect as can do nothing
else, which is the control; this module is only the manners.

The pools follow the wiki app's rules for a database that goes quiet: a
bound on every call, a connection that faults or is cancelled is terminated
rather than released, and a pool idle past a wall-clock limit is expired
before use, because asyncpg's own idle timer does not tick while a machine
is suspended.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import asyncpg

from .config import config

log = logging.getLogger(__name__)

# The surface this app was written against (app/sitestore.py API_VERSION).
API_VERSION = 1
FUNCTIONS = ("version", "resolve", "visitor_upsert", "page", "preview", "run")
# Safe to send twice: they change nothing a second send would repeat.
_RETRIED = frozenset({"version", "resolve", "preview", "visitor_upsert"})
POOL_MAX = 3
CONNECT_TIMEOUT_SECONDS = 8.0
CALL_TIMEOUT_SECONDS = 8.0
IDLE_SECONDS = 240.0
_FAULTS = (
    asyncpg.PostgresConnectionError,
    asyncpg.InterfaceError,
    OSError,
    TimeoutError,
)

_pools: dict[str, asyncpg.Pool] = {}
_used: dict[str, float] = {}
_locks: dict[str, asyncio.Lock] = {}


class UnknownHouseholdError(LookupError):
    """No household has that handle here."""


class UnavailableError(RuntimeError):
    """The household's database did not answer."""


async def _pool(handle: str) -> asyncpg.Pool:
    dsn = config.databases.get(handle)
    if dsn is None:
        raise UnknownHouseholdError(handle)
    lock = _locks.setdefault(handle, asyncio.Lock())
    async with lock:
        pool = _pools.get(handle)
        if pool is None:
            pool = await asyncpg.create_pool(
                dsn,
                min_size=0,
                max_size=POOL_MAX,
                command_timeout=CALL_TIMEOUT_SECONDS,
                timeout=CONNECT_TIMEOUT_SECONDS,
                max_inactive_connection_lifetime=IDLE_SECONDS,
            )
            _pools[handle] = pool
        elif time.time() - _used.get(handle, 0.0) > IDLE_SECONDS:
            await pool.expire_connections()
        _used[handle] = time.time()
        return pool


async def _once(handle: str, function: str, args: tuple[Any, ...]) -> Any:
    pool = await _pool(handle)
    marks = ", ".join(f"${i + 1}" for i in range(len(args)))
    conn = await pool.acquire(timeout=CONNECT_TIMEOUT_SECONDS)
    try:
        return await conn.fetchval(
            f"SELECT site_api.{function}({marks})",
            *args,
            timeout=CALL_TIMEOUT_SECONDS,
        )
    except (*_FAULTS, asyncio.CancelledError):
        conn.terminate()
        await pool.expire_connections()
        raise
    except asyncpg.PostgresError:
        # These functions answer a refusal as JSON, so an error from the
        # server is never a visitor's doing: a timeout, a function that is
        # not there yet, a role that was replaced. Start the next call clean.
        await pool.expire_connections()
        raise
    finally:
        await pool.release(conn)


async def call(handle: str, function: str, *args: Any) -> Any:
    """One `site_api` function for one household; its result, JSON decoded.

    Raises UnknownHouseholdError for a handle not configured here and
    UnavailableError when the database did not answer.
    """
    if function not in FUNCTIONS:
        msg = f"not a site_api function: {function}"
        raise ValueError(msg)
    tries = 2 if function in _RETRIED else 1
    for attempt in range(tries):
        try:
            out = await _once(handle, function, args)
        except _FAULTS as exc:
            if attempt + 1 < tries:
                continue
            log.warning("household database did not answer: %s", type(exc).__name__)
            raise UnavailableError(handle) from exc
        except asyncpg.PostgresError as exc:
            # A refusal by the role, or a function that is not there yet.
            log.warning("site_api.%s failed: %s", function, type(exc).__name__)
            raise UnavailableError(handle) from exc
        return (
            json.loads(out) if isinstance(out, str) and function != "version" else out
        )
    raise UnavailableError(handle)


async def versions() -> dict[str, int]:
    """How many households answer with the surface this app expects."""
    counts = {"ready": 0, "mismatched": 0, "unreachable": 0}
    for handle in config.databases:
        try:
            found = await asyncio.wait_for(call(handle, "version"), 4.0)
        except (UnavailableError, TimeoutError):
            counts["unreachable"] += 1
            continue
        counts["ready" if found == API_VERSION else "mismatched"] += 1
    return counts


async def close() -> None:
    for handle, pool in list(_pools.items()):
        try:
            await asyncio.wait_for(pool.close(), 5.0)
        except (TimeoutError, OSError, asyncpg.PostgresError):
            pool.terminate()
        _pools.pop(handle, None)
