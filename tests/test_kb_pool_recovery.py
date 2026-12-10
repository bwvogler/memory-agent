"""A pool of dead connections recovers instead of hanging (kb._query).

After a Fly suspend/resume every pooled connection can be dead without knowing
it, and a query on one hangs rather than failing. The tree then showed "Failed
to load" until the machine was restarted. These tests stand in a fake pool for
asyncpg's, so they need no database.
"""

from __future__ import annotations

import asyncio
from typing import Any

import asyncpg
import pytest

from app import kb


class FakePool:
    """Answers `fetch` by hanging (dead), raising, or returning rows."""

    def __init__(self, behaviour: str) -> None:
        self.behaviour = behaviour
        self.terminated = False
        self.calls = 0

    async def fetch(self, _sql: str, *_args: object) -> list[dict[str, str]]:
        self.calls += 1
        if self.behaviour == "hang":
            await asyncio.Event().wait()
        if self.behaviour == "gone":
            msg = "connection was closed in the middle of operation"
            raise asyncpg.ConnectionDoesNotExistError(msg)
        if self.behaviour == "bad_sql":
            msg = "syntax error"
            raise asyncpg.PostgresSyntaxError(msg)
        return [{"path": "index.md"}]

    def terminate(self) -> None:
        self.terminated = True


class Pools(list):
    """Pools handed out so far, plus the behaviours of the ones still to come."""

    def __init__(self) -> None:
        super().__init__()
        self.queue: list[str] = []


@pytest.fixture
def pools(monkeypatch: pytest.MonkeyPatch) -> Pools:
    """Each create_pool call hands out the next fake; the list records them."""
    made = Pools()

    async def create_pool(*_args: Any, **_kwargs: Any) -> FakePool:
        pool = FakePool(made.queue.pop(0) if made.queue else "ok")
        made.append(pool)
        return pool

    monkeypatch.setattr(kb.asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(kb, "_kb_pool", None)
    monkeypatch.setattr(kb, "QUERY_TIMEOUT_SECONDS", 0.05)
    return made


def test_a_hanging_pool_is_discarded_and_the_query_retried(pools):
    pools.queue.extend(["hang", "ok"])

    assert asyncio.run(kb.sql_list_files()) == ["index.md"]

    dead, fresh = pools
    assert dead.terminated, "the dead pool must be terminated, not closed"
    assert not fresh.terminated
    assert kb._kb_pool is fresh


def test_a_closed_connection_is_retried_on_a_fresh_pool(pools):
    pools.queue.extend(["gone", "ok"])

    assert asyncio.run(kb.sql_list_files()) == ["index.md"]
    assert pools[0].terminated


def test_a_query_error_is_not_retried_and_keeps_the_pool(pools):
    pools.queue.append("bad_sql")

    with pytest.raises(asyncpg.PostgresSyntaxError):
        asyncio.run(kb.sql_list_files())

    assert len(pools) == 1
    assert pools[0].calls == 1
    assert not pools[0].terminated


def test_a_healthy_pool_is_reused(pools):
    asyncio.run(kb.sql_list_files())
    asyncio.run(kb.sql_list_files())

    assert len(pools) == 1
    assert pools[0].calls == 2
