"""Closing the pools at shutdown is bounded and never raises.

After a suspend, a pooled connection is dead and asyncpg's graceful
`Pool.close()` waits on it until its own close timeout raises `TimeoutError`.
In production that escaped the lifespan, skipped `kb.close_pool()` and made
uvicorn log "Application shutdown failed". No database here: the pools are
doubles whose `close()` hangs or raises, which is all the bug needed.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from app import kb, main, pool_close
from app.session_store import PostgresSessionStore

BOUND = 0.2


class _Pool:
    """Stands in for asyncpg.Pool: `close()` hangs, raises, or succeeds."""

    def __init__(self, close: str) -> None:
        self.mode = close
        self.closed = False
        self.terminated = False

    async def close(self) -> None:
        if self.mode == "hang":
            await asyncio.Event().wait()
        if self.mode == "raise":
            raise TimeoutError
        self.closed = True

    def terminate(self) -> None:
        self.terminated = True


@pytest.fixture(autouse=True)
def short_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pool_close, "POOL_CLOSE_TIMEOUT_SECONDS", BOUND)


def _timed(coro: Any) -> float:
    """Run `coro`, failing (rather than hanging the suite) if it is unbounded."""

    async def bounded() -> None:
        async with asyncio.timeout(BOUND + 2.0):
            await coro

    start = time.monotonic()
    asyncio.run(bounded())
    return time.monotonic() - start


@pytest.mark.parametrize("mode", ["hang", "raise"])
def test_session_store_close_terminates_a_pool_that_will_not_close(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = PostgresSessionStore("postgresql://unused")
    pool = _Pool(mode)
    monkeypatch.setattr(store, "_pool", pool)
    elapsed = _timed(store.close())  # must not raise
    assert pool.terminated
    assert store._pool is None
    assert elapsed < BOUND + 1.0


@pytest.mark.parametrize("mode", ["hang", "raise"])
def test_kb_close_pool_terminates_a_pool_that_will_not_close(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = _Pool(mode)
    monkeypatch.setattr(kb, "_kb_pool", pool)
    elapsed = _timed(kb.close_pool())  # must not raise
    assert pool.terminated
    assert kb._kb_pool is None
    assert elapsed < BOUND + 1.0


def test_a_healthy_pool_is_closed_gracefully_not_terminated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = PostgresSessionStore("postgresql://unused")
    pool = _Pool("ok")
    monkeypatch.setattr(store, "_pool", pool)
    asyncio.run(store.close())
    assert pool.closed
    assert not pool.terminated


def test_shutdown_closes_the_kb_pool_when_the_store_close_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The production failure end to end: a dead session pool, then the KB's."""
    store = PostgresSessionStore("postgresql://unused")
    monkeypatch.setattr(store, "_pool", _Pool("raise"))
    kb_pool = _Pool("ok")
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(kb, "_kb_pool", kb_pool)

    async def no_flusher() -> None:
        return None

    monkeypatch.setattr(main.conversations, "stop_flusher", no_flusher)
    asyncio.run(main._shutdown())
    assert kb_pool.closed


def test_shutdown_closes_the_kb_pool_even_if_the_store_close_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Belt and braces: the lifespan does not rely on close() never raising."""

    class Exploding:
        async def close(self) -> None:
            raise RuntimeError

    kb_pool = _Pool("ok")
    monkeypatch.setattr(main, "store", Exploding())
    monkeypatch.setattr(kb, "_kb_pool", kb_pool)

    async def no_flusher() -> None:
        return None

    monkeypatch.setattr(main.conversations, "stop_flusher", no_flusher)
    with pytest.raises(RuntimeError):
        asyncio.run(main._shutdown())
    assert kb_pool.closed
