"""The session-store pool against connections that have gone silent.

The twin of `tests/test_kb_pool.py`, for the pool that holds conversations
and transcripts. The hazard is the same and the control lives there. What
differs is that this pool *writes*, so three things are pinned here that the
KB pool never had to answer:

- a write that hits a dead connection fails once, promptly, and is not
  retried - a statement that timed out may still have run;
- a transactional write fails in one timeout, and the caller's retry of the
  whole flush then lands every event exactly once;
- cancelling a stuck statement returns at once. With the old pool it never
  did, and releasing the connection instead of terminating it measured more
  than eight seconds.
"""

from __future__ import annotations

import json

import pytest

from .conftest import app_exec
from .test_kb_pool import PROBE_TOOLS

pytestmark = pytest.mark.container

_SESSION_PROBE_BODY = r"""
import uuid

from app import session_store
from app.config import config
from app.session_store import PostgresSessionStore

RESULT = {}
CONV = 'pool-probe-' + uuid.uuid4().hex[:12]


def event(seq):
    return {'seq': seq, 'turn_id': None, 'kind': 'note', 'data': 'x', 'actor': None}


async def main():
    real_dsn = config.session_database_url
    hole, proxied = await blackhole_for(real_dsn)
    store = PostgresSessionStore(proxied)
    await store.start()
    await store.create_conversation(CONV, 'probe@example.com', 'probe')
    await store.append_conversation_events(CONV, [event(1)])

    RESULT['healthy'] = await timed(store.get_conversation(CONV))
    RESULT['healthy'].pop('value', None)

    # A read on a dead pool: one timeout, then the retry answers.
    hole.freeze()
    read = await timed(store.max_conversation_seq(CONV))
    RESULT['read_after_freeze'] = read
    RESULT['next_read'] = await timed(store.max_conversation_seq(CONV))

    # A plain write on a dead pool: fails once, is not retried, heals the pool.
    hole.freeze()
    RESULT['write_after_freeze'] = await timed(
        store.set_conversation_title(CONV, 'never lands')
    )
    RESULT['next_write'] = await timed(store.set_conversation_title(CONV, 'lands'))
    RESULT['title'] = (await store.get_conversation(CONV))['title']

    # A transactional write on a dead pool: one timeout, not two.
    hole.freeze()
    RESULT['tx_after_freeze'] = await timed(
        store.append_conversation_events(CONV, [event(2), event(3)])
    )
    # The caller's own retry of the whole flush, which is idempotent.
    RESULT['tx_retry'] = await timed(
        store.append_conversation_events(CONV, [event(2), event(3)])
    )
    RESULT['seq_after_retry'] = await store.max_conversation_seq(CONV)

    # A long idle gap by the wall clock: replaced before use, no timeout paid.
    hole.freeze()
    store._last_used = time.time() - 3600
    RESULT['write_after_long_idle'] = await timed(
        store.set_conversation_title(CONV, 'after idle')
    )

    # Cancelling a statement stuck on a dead socket has to return.
    hole.freeze()
    task = asyncio.ensure_future(store.max_conversation_seq(CONV))
    await asyncio.sleep(1)
    started = time.monotonic()
    task.cancel()
    done, _ = await asyncio.wait([task], timeout=8)
    RESULT['cancel_returned'] = bool(done)
    RESULT['cancel_seconds'] = time.monotonic() - started
    RESULT['read_after_cancel'] = await timed(store.max_conversation_seq(CONV))

    # The server ends every connection while a statement is in flight. A
    # read is retried; a cancelled one still ends as cancelled.
    async def slow_read():
        async with store._conn() as conn:
            return await conn.fetchval('SELECT 1 FROM pg_sleep(2)')

    retried = session_store._retry_read(slow_read)
    task = asyncio.ensure_future(timed(retried()))
    await asyncio.sleep(0.5)
    RESULT['backends_ended'] = await end_probe_backends(real_dsn)
    RESULT['server_closed_read'] = await task

    task = asyncio.ensure_future(slow_read())
    await asyncio.sleep(0.5)
    await end_probe_backends(real_dsn)
    await asyncio.sleep(0.2)
    task.cancel()
    done, _ = await asyncio.wait([task], timeout=8)
    RESULT['server_closed_write_error'] = (
        type(task.exception()).__name__ if done and not task.cancelled() else None
    )
    RESULT['write_after_server_closed'] = await timed(
        store.set_conversation_title(CONV, 'after idle')
    )

    # An ordinary error inside a transaction still rolls it back.
    try:
        async with store._conn() as conn, conn.transaction():
            await conn.execute(
                'UPDATE conversations SET title = $2 WHERE id = $1', CONV, 'rolled back'
            )
            raise ValueError('abandon')
    except ValueError:
        pass
    RESULT['title_after_rollback'] = (await store.get_conversation(CONV))['title']
    RESULT['sql_error'] = await timed(
        store.create_conversation_turn('t-' + CONV, 'no-such-conversation', 'x')
    )

    RESULT['command_timeout'] = session_store.SESSION_COMMAND_TIMEOUT_SECONDS

    async with store._conn() as conn:
        await conn.execute(
            'DELETE FROM conversation_events WHERE conversation_id = $1', CONV
        )
        await conn.execute('DELETE FROM conversations WHERE id = $1', CONV)
    store._ready().terminate()


asyncio.run(main())
print(json.dumps(RESULT))
"""

SESSION_POOL_PROBE = f"{PROBE_TOOLS}\n{_SESSION_PROBE_BODY}"


@pytest.fixture(scope="module")
def probe(stack):
    out = app_exec("python", "-c", SESSION_POOL_PROBE).stdout
    last = [line for line in out.splitlines() if line.startswith("{")][-1]
    return json.loads(last)


def test_a_read_is_retried_and_answers(probe):
    result = probe["read_after_freeze"]
    limit = probe["command_timeout"]

    assert result["ok"], result
    assert result["value"] == 1
    assert limit <= result["seconds"] < limit + 3, result
    assert probe["next_read"]["seconds"] < 1, probe["next_read"]


def test_a_write_fails_once_promptly_and_is_not_retried(probe):
    """It raises rather than hangs, and the row shows it ran exactly never."""
    result = probe["write_after_freeze"]
    limit = probe["command_timeout"]

    assert not result["ok"], "a write on a dead connection was retried"
    assert result["error"] == "TimeoutError"
    assert limit <= result["seconds"] < limit + 3, result


def test_the_pool_is_healthy_for_the_write_that_follows(probe):
    assert probe["next_write"]["ok"], probe["next_write"]
    assert probe["next_write"]["seconds"] < 1, probe["next_write"]
    assert probe["title"] == "lands"


def test_a_transactional_write_fails_in_one_timeout(probe):
    result = probe["tx_after_freeze"]
    limit = probe["command_timeout"]

    assert not result["ok"]
    assert limit <= result["seconds"] < limit + 3, result


def test_the_callers_retry_of_a_failed_flush_lands_every_event_once(probe):
    assert probe["tx_retry"]["ok"], probe["tx_retry"]
    assert probe["seq_after_retry"] == 3


def test_a_long_idle_gap_replaces_connections_without_a_timeout(probe):
    result = probe["write_after_long_idle"]

    assert result["ok"], result
    assert result["seconds"] < 2, result


def test_cancelling_a_stuck_statement_returns(probe):
    """With no timeout on the pool, the cancel itself never came back."""
    assert probe["cancel_returned"] is True
    assert probe["cancel_seconds"] < 2, probe["cancel_seconds"]
    assert probe["read_after_cancel"]["ok"], probe["read_after_cancel"]
    assert probe["read_after_cancel"]["seconds"] < 2, probe["read_after_cancel"]


def test_an_ordinary_error_still_rolls_the_transaction_back(probe):
    assert probe["title_after_rollback"] == "after idle"


def test_a_sql_error_is_raised_at_once(probe):
    result = probe["sql_error"]

    assert not result["ok"]
    assert result["error"] == "ForeignKeyViolationError"
    assert result["seconds"] < 1, result


def test_a_read_survives_the_server_ending_its_connection(probe):
    """A database restart mid-read. See the twin in tests/test_kb_pool.py."""
    assert probe["backends_ended"] >= 1, "nothing was ended, so nothing shown"
    result = probe["server_closed_read"]

    assert result["ok"], result
    assert result["value"] == 1
    assert result["seconds"] < probe["command_timeout"], result


def test_the_server_ending_a_connection_reports_the_real_error(probe):
    """Not `terminate()`'s complaint about a connection already released.

    Unguarded, the caller saw a bare `InterfaceError` saying the connection
    had been released back to the pool, in place of what actually happened.
    """
    assert probe["server_closed_write_error"] == "ConnectionDoesNotExistError"
    result = probe["write_after_server_closed"]

    assert result["ok"], result
    assert result["seconds"] < 1, result
