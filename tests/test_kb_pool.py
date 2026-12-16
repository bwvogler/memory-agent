"""The KB connection pool against connections that have gone silent.

A browser got Cloudflare's HTTP 524 from `/api/kb/dir`: the app accepted the
request and said nothing for 100 seconds, on a query that takes milliseconds.
The pool had no timeout, and a pooled connection can die without this process
hearing - the host suspends the machine with its sockets open, the database
closes its end, and the first query after resume writes into a socket nothing
will answer.

This probe makes that happen for real rather than with a mock, because the
behaviour that matters lives in asyncpg and the kernel: a TCP proxy sits
between the pool and Postgres, and "freezing" it makes every existing
connection swallow bytes while staying open. New connections work. One
process measures everything, for the reason `SEARCH_PROBE` does.

The first measurement is the control: an ordinary pool, as this code used to
build it, is still waiting after eight seconds. Without that the rest would
pass against a proxy that had frozen nothing.
"""

from __future__ import annotations

import json

import pytest

from .conftest import app_exec

pytestmark = pytest.mark.container

# The proxy and the stopwatch, shared with tests/test_session_pool.py.
PROBE_TOOLS = r"""
import asyncio, json, os, time
from urllib.parse import urlsplit, urlunsplit

import asyncpg

PROBE_APP = f'pool-probe-{os.getpid()}'

class Blackhole:
    def __init__(self, host, port):
        self.upstream = (host, port)
        self.generation = 0

    async def start(self):
        self.server = await asyncio.start_server(self._handle, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]

    def freeze(self):
        self.generation += 1

    async def _handle(self, reader, writer):
        born = self.generation
        up_reader, up_writer = await asyncio.open_connection(*self.upstream)

        async def pump(src, dst):
            try:
                while data := await src.read(65536):
                    if born == self.generation:
                        dst.write(data)
                        await dst.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            # A close is passed on unless frozen: a frozen connection stays
            # silent AND open, and one the server ended has to look ended.
            if born == self.generation:
                dst.close()

        await asyncio.gather(pump(reader, up_writer), pump(up_reader, writer))


async def timed(coro):
    started = time.monotonic()
    try:
        value = await coro
        return {'ok': True, 'value': value, 'seconds': time.monotonic() - started}
    except Exception as exc:
        return {
            'ok': False,
            'error': type(exc).__name__,
            'seconds': time.monotonic() - started,
        }



def proxied_dsn(dsn, hole):
    real = urlsplit(dsn)
    auth = real.netloc.rsplit('@', 1)[0] + '@' if '@' in real.netloc else ''
    # sslmode=disable: the proxy is on loopback, and the handshake is not what
    # is being measured.
    # application_name: lets a probe end exactly its own backends.
    query = 'sslmode=disable&application_name=' + PROBE_APP
    return urlunsplit(
        (real.scheme, f'{auth}127.0.0.1:{hole.port}', real.path, query, '')
    )


async def blackhole_for(dsn):
    real = urlsplit(dsn)
    hole = Blackhole(real.hostname, real.port or 5432)
    await hole.start()
    return hole, proxied_dsn(dsn, hole)


async def end_probe_backends(dsn):
    # What a database restart or failover looks like from the client: the
    # server ends the connection, mid-statement if one is running. Sent over
    # a direct connection, and only at this probe's own backends.
    direct = await asyncpg.connect(dsn, timeout=15)
    try:
        return await direct.fetchval(
            'SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity '
            'WHERE application_name = $1', PROBE_APP
        )
    finally:
        await direct.close()
"""

# Runs inside the app container, or anywhere `app` imports and
# KB_DATABASE_URL points at a Postgres.
_KB_PROBE_BODY = r"""
from app import kb
from app.config import config

RESULT = {}
SLOW_SECONDS = 7.0


async def one():
    row = await kb._read('fetchrow', 'SELECT 1 AS one')
    return row['one']


async def main():
    real_dsn = config.kb_database_url
    hole, proxied = await blackhole_for(real_dsn)

    # Control: the pool as it used to be built. Not cancelled, because
    # cancelling a query stuck on a dead socket hangs too - that is half the
    # finding - so the task is simply left behind.
    naive = await asyncpg.create_pool(proxied, min_size=1, max_size=1)
    await naive.fetchval('SELECT 1')
    hole.freeze()
    stuck = asyncio.ensure_future(naive.fetchval('SELECT 1'))
    done, _ = await asyncio.wait([stuck], timeout=8)
    RESULT['naive_pool_still_waiting'] = not done

    object.__setattr__(config, 'kb_database_url', proxied)
    kb._kb_pool = None

    RESULT['healthy'] = await timed(one())
    RESULT['pool_size'] = (await kb._pool()).get_size()

    # Every pooled connection goes silent at once.
    hole.freeze()
    RESULT['after_freeze'] = await timed(one())
    RESULT['next_read'] = await timed(one())

    # A machine that slept: the wall clock says the pool has been idle for a
    # long time, so its connections are replaced before use, not after a
    # timeout.
    hole.freeze()
    kb._kb_pool_last_used = time.time() - 3600
    RESULT['after_long_idle'] = await timed(one())

    # A SQL error is the query's fault, not the connection's.
    RESULT['sql_error'] = await timed(kb._read('fetchrow', 'SELECT 1/0'))

    # The real listing, through the same path the failing page used.
    hole.freeze()
    listing = await timed(kb.sql_list_children(''))
    listing.pop('value', None)
    RESULT['listing_after_freeze'] = listing

    # Cancelling a read stuck on a dead socket has to return promptly.
    hole.freeze()
    task = asyncio.ensure_future(one())
    await asyncio.sleep(1)
    started = time.monotonic()
    task.cancel()
    done, _ = await asyncio.wait([task], timeout=8)
    RESULT['cancel_returned'] = bool(done)
    RESULT['cancel_seconds'] = time.monotonic() - started
    RESULT['read_after_cancel'] = await timed(one())

    # The server ends every connection while a read is in flight. asyncpg
    # closes the connection itself here, so terminate() on it raises - which
    # used to replace the real error and skip the retry.
    task = asyncio.ensure_future(
        timed(kb._read('fetchval', 'SELECT 1 FROM pg_sleep(2)'))
    )
    await asyncio.sleep(0.5)
    RESULT['backends_ended'] = await end_probe_backends(real_dsn)
    RESULT['server_closed'] = await task
    RESULT['read_after_server_closed'] = await timed(one())

    # A read that is slow, not dead: longer than the first limit.
    RESULT['slow_read'] = await timed(
        kb._read('fetchval', 'SELECT 1 FROM pg_sleep($1)', SLOW_SECONDS)
    )
    RESULT['slow_seconds'] = SLOW_SECONDS

    # app/search.py's path for writes. A dead connection costs the statement's
    # own limit and nothing more, and the next caller gets a fresh one.
    async def through_connection(limit):
        async with kb.connection() as conn:
            return await conn.fetchval('SELECT 1', timeout=limit)

    hole.freeze()
    RESULT['connection_after_freeze'] = await timed(through_connection(3))
    RESULT['connection_next'] = await timed(through_connection(3))

    hole.freeze()
    task = asyncio.ensure_future(through_connection(None))
    await asyncio.sleep(1)
    started = time.monotonic()
    task.cancel()
    done, _ = await asyncio.wait([task], timeout=8)
    RESULT['connection_cancel_returned'] = bool(done)
    RESULT['connection_cancel_seconds'] = time.monotonic() - started
    (await kb._pool()).terminate()
    kb._kb_pool = None
    RESULT['connection_after_cancel'] = await timed(through_connection(3))

    RESULT['read_timeout'] = kb.KB_READ_TIMEOUT_SECONDS
    naive.terminate()
    (await kb._pool()).terminate()


asyncio.run(main())
print(json.dumps(RESULT))
"""

KB_POOL_PROBE = f"{PROBE_TOOLS}\n{_KB_PROBE_BODY}"


@pytest.fixture(scope="module")
def pool_probe(stack):
    out = app_exec("python", "-c", KB_POOL_PROBE).stdout
    last = [line for line in out.splitlines() if line.startswith("{")][-1]
    return json.loads(last)


def test_the_proxy_really_reproduces_the_hang(pool_probe):
    """The control. A pool with no timeout is still waiting, with no error."""
    assert pool_probe["naive_pool_still_waiting"] is True


def test_a_read_survives_every_connection_going_silent(pool_probe):
    """One timeout, then an answer from a fresh connection - not two.

    Releasing a timed-out connection waits on the same dead socket for a
    second timeout, which is why `_read` terminates it instead. The upper
    bound here is what catches that: it would read as ten seconds, not five.
    """
    assert pool_probe["pool_size"] > 1, "one connection would prove little"
    result = pool_probe["after_freeze"]
    read_timeout = pool_probe["read_timeout"]

    assert result["ok"], result
    assert result["value"] == 1
    assert read_timeout <= result["seconds"] < read_timeout + 3, result


def test_the_pool_is_healthy_again_straight_away(pool_probe):
    """The other stale connections were retired with the first, not one each."""
    result = pool_probe["next_read"]

    assert result["ok"], result
    assert result["seconds"] < 1, result


def test_a_long_idle_gap_replaces_connections_without_a_timeout(pool_probe):
    """After a suspend the reader should not pay five seconds to find out."""
    result = pool_probe["after_long_idle"]

    assert result["ok"], result
    assert result["seconds"] < 2, result


def test_a_sql_error_is_raised_at_once_and_not_retried(pool_probe):
    result = pool_probe["sql_error"]

    assert not result["ok"]
    assert result["error"] == "DivisionByZeroError"
    assert result["seconds"] < 1, result


def test_the_directory_listing_itself_recovers(pool_probe):
    """The query behind the page that failed, end to end."""
    result = pool_probe["listing_after_freeze"]
    read_timeout = pool_probe["read_timeout"]

    assert result["ok"], result
    assert result["seconds"] < read_timeout + 3, result


def test_cancelling_a_stuck_read_returns_at_once(pool_probe):
    """Releasing the connection instead waited out the 15s acquire budget."""
    assert pool_probe["cancel_returned"] is True
    assert pool_probe["cancel_seconds"] < 2, pool_probe["cancel_seconds"]
    assert pool_probe["read_after_cancel"]["ok"], pool_probe["read_after_cancel"]


def test_a_read_survives_the_server_ending_its_connection(pool_probe):
    """A database restart mid-read: retried on a fresh connection.

    asyncpg closes the connection itself in this case, and `terminate()` on
    a closed one raises, which used to replace the real error and skip the
    retry. No timeout is involved, so this is fast - the bound is what tells
    a retry from a read that waited out its limit.
    """
    assert pool_probe["backends_ended"] >= 1, "nothing was ended, so nothing shown"
    result = pool_probe["server_closed"]

    assert result["ok"], result
    assert result["value"] == 1
    assert result["seconds"] < pool_probe["read_timeout"], result
    assert pool_probe["read_after_server_closed"]["ok"]
    assert pool_probe["read_after_server_closed"]["seconds"] < 1


def test_a_read_that_is_slow_rather_than_dead_still_answers(pool_probe):
    """The first limit assumes dead; the retry gives a slow query room.

    Both tries ran under the short limit once, so a healthy read slower than
    it failed twice and was logged as a dead connection.
    """
    result = pool_probe["slow_read"]
    slow = pool_probe["slow_seconds"]

    assert slow > pool_probe["read_timeout"], "not slow enough to show anything"
    assert result["ok"], result
    assert result["value"] == 1
    assert result["seconds"] < pool_probe["read_timeout"] + slow + 3, result


def test_search_s_connection_costs_one_limit_on_a_dead_socket(pool_probe):
    """`kb.connection()`, which app/search.py writes through.

    Through a bare `pool.acquire()` the release reset the connection first and
    waited out the pool's 30s limit on the same socket, on top of the
    statement's own. Not retried, because the body may write.
    """
    result = pool_probe["connection_after_freeze"]

    assert not result["ok"]
    assert result["error"] == "TimeoutError"
    assert result["seconds"] < 6, result
    assert pool_probe["connection_next"]["ok"], pool_probe["connection_next"]
    assert pool_probe["connection_next"]["seconds"] < 1


def test_cancelling_through_search_s_connection_returns_at_once(pool_probe):
    assert pool_probe["connection_cancel_returned"] is True
    assert pool_probe["connection_cancel_seconds"] < 2
    assert pool_probe["connection_after_cancel"]["ok"]
