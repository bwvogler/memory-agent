"""A wiki mount that stops answering must not take the whole app with it.

Production, 30 December 2026: the host woke the suspended machine for a
scheduled run, and from the moment the run started /healthz timed out for
about sixteen minutes. Every database connection had died while the machine
slept. The app's own pools notice that in seconds (tests/test_kb_pool.py);
TigerFS does not, so the first file operation on the mount waited on a dead
socket until the kernel gave up on it. That operation was a `Path.exists()`
in `agent.retire_memory_file`, called on the event loop, so nothing else in
the process ran either: no health check, no other person's page, and no
turn timeout to end it.

This test makes the connections go silent the way a suspend does - every
backend that exists is stopped, and a new connection still works - then
sends a message and asks whether the app keeps answering while that turn
waits on the mount. Container tier: it needs the real mount.
"""

from __future__ import annotations

import threading
import time

import httpx
import pytest

from .conftest import compose
from .test_container import wait_until_idle

pytestmark = pytest.mark.container

BACKENDS = (
    "SELECT pid FROM pg_stat_activity "
    "WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()"
)


def _psql(sql: str) -> list[str]:
    out = compose(
        "exec", "-T", "db", "psql", "-U", "postgres", "-d", "kb", "-Atc", sql
    ).stdout
    return [line for line in out.split() if line.strip()]


def _signal(sig: str, pids: list[str]) -> None:
    # One that has exited since is not an error.
    compose(
        "exec", "-T", "-u", "root", "db", "sh", "-c",
        "for p in " + " ".join(pids) + f"; do kill -{sig} $p 2>/dev/null; done; true",
    )  # fmt: skip


def test_the_app_keeps_answering_while_a_turn_waits_on_a_silent_mount(stack):
    conversation = httpx.post(f"{stack}/api/conversations", timeout=10).json()
    cid = conversation["conversation_id"]

    # The control: with live connections the same message starts a turn at once.
    r = httpx.post(
        f"{stack}/api/conversations/{cid}/messages",
        json={"message": "hello"},
        timeout=10,
    )
    assert r.status_code == 202, r.text
    wait_until_idle(stack)

    # Past TigerFS's one-second attribute cache, as any sleep would be.
    time.sleep(3)
    silent = _psql(BACKENDS)
    assert silent, "no connections to silence; the stack is not what this test expects"
    _signal("STOP", silent)
    try:
        posted: dict = {}

        def post() -> None:
            try:
                before = time.monotonic()
                posted["status"] = httpx.post(
                    f"{stack}/api/conversations/{cid}/messages",
                    # With a page open beside the chat: whether it still
                    # exists is asked of the mount before the message is
                    # accepted, and must not hold the message up.
                    json={
                        "message": "hello again",
                        "context": {"path": "AGENT_GUIDE.md"},
                    },
                    timeout=60,
                ).status_code
                posted["took"] = time.monotonic() - before
            except httpx.HTTPError as exc:
                posted["status"] = repr(exc)

        sender = threading.Thread(target=post, daemon=True)
        sender.start()

        # Twenty-five seconds is past the app's own pool timeouts (ten at most)
        # and inside TigerFS's thirty-second query timeout, so a turn that
        # reached the mount is still waiting on it throughout.
        unanswered = []
        started = time.monotonic()
        while (elapsed := time.monotonic() - started) < 25:
            try:
                httpx.get(f"{stack}/healthz", timeout=3)
            except httpx.HTTPError:
                unanswered.append(round(elapsed))
            time.sleep(1)
        sender.join(timeout=60)
    finally:
        _signal("CONT", silent)

    assert posted.get("status") == 202, posted
    # Ten for the session store's own dead connection, two for the page.
    assert posted["took"] < 20, posted
    assert not unanswered, (
        f"/healthz did not answer at {unanswered}s after the connections went "
        "silent: something read the mount on the event loop"
    )
    wait_until_idle(stack, timeout=120)
