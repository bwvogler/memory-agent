"""Loading a conversation when the store does not answer.

`get_or_load` seeds a conversation's seq counter from the store on first touch.
When that read failed it used to log, start at 0 and cache the object for the
life of the process. Every event appended afterwards then took a seq the store
already held, `ON CONFLICT DO NOTHING` discarded it, and the flush reported
success: a message that showed on screen, was answered, and was gone on reload.

That fallback was unreachable while a dead connection hung forever. Giving the
store's pool a timeout turned the hang into an exception and so into this.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, cast

import asyncpg
import pytest

from app import kb, main, session_store
from app.conversations import (
    Conversation,
    ConversationRegistry,
    ConversationUnavailableError,
)

if TYPE_CHECKING:
    from fastapi import Request

    from app.session_store import PostgresSessionStore


class _FlakyStore:
    """Holds four events. Fails to say so until told to recover."""

    def __init__(self) -> None:
        self.down = True
        self.asked = 0
        self.orphans: list[tuple[str, str]] = []
        self.appended: list[tuple[str, list[dict]]] = []

    async def max_conversation_seq(self, _conversation_id: str) -> int:
        self.asked += 1
        if self.down:
            raise TimeoutError
        return 4

    async def unfinished_conversation_turns(self) -> list[tuple[str, str]]:
        return self.orphans

    async def append_conversation_events(self, conversation_id, events, *, touch=True):
        self.appended.append((conversation_id, events))

    async def finish_conversation_turn(self, turn_id, state) -> None:
        pass


def _registry(store: _FlakyStore) -> ConversationRegistry:
    registry = ConversationRegistry()
    registry.attach_store(cast("PostgresSessionStore", store))
    return registry


def test_a_conversation_is_refused_rather_than_renumbered_from_zero():
    registry = _registry(_FlakyStore())

    with pytest.raises(ConversationUnavailableError):
        asyncio.run(registry.get_or_load("conv-a"))


def test_a_refused_conversation_is_not_cached_and_loads_once_the_store_answers():
    """The cache is what made one bad moment last until the next restart."""
    store = _FlakyStore()
    registry = _registry(store)

    with pytest.raises(ConversationUnavailableError):
        asyncio.run(registry.get_or_load("conv-a"))
    assert registry.get("conv-a") is None

    store.down = False
    conv = asyncio.run(registry.get_or_load("conv-a"))

    assert conv.next_seq == 4
    # The next event lands after the stored ones, not on top of them.
    assert conv.append("user_message", "hi").seq == 5
    assert store.asked == 2


def test_a_conversation_with_no_store_still_starts_at_zero():
    """No store is a supported deployment, and there is nothing to collide with."""
    conv = asyncio.run(ConversationRegistry().get_or_load("conv-a"))

    assert isinstance(conv, Conversation)
    assert conv.next_seq == 0


def test_startup_survives_a_conversation_it_cannot_load():
    """`close_orphaned_turns` runs at boot; a refusal there must not stop it."""
    store = _FlakyStore()
    store.orphans = [("conv-a", "t-dead")]
    registry = _registry(store)

    assert asyncio.run(registry.close_orphaned_turns()) == []
    assert store.appended == []


def test_the_refusal_reaches_the_browser_as_a_503_it_can_show():
    """One handler for every route that loads a conversation.

    The composer prints `detail` as-is, so it has to be a sentence for a
    person, and it has to say nothing was lost: the message is still in the
    box, since the client restores it on any failed send.
    """
    handler = main._conversation_unavailable
    assert main.app.exception_handlers[ConversationUnavailableError] is handler
    response = asyncio.run(
        handler(cast("Request", None), ConversationUnavailableError("conv-a"))
    )

    assert response.status_code == 503
    detail = json.loads(bytes(response.body))["detail"]
    assert "try again" in detail
    assert "conv-a" not in detail  # an id means nothing to the reader


# --- terminate() on a connection asyncpg already closed ----------------------


class _ClosedConnection:
    """What asyncpg hands back once the server has ended the connection."""

    def terminate(self) -> None:
        msg = (
            "cannot call Connection.terminate(): connection has been "
            "released back to the pool"
        )
        raise asyncpg.InterfaceError(msg)


@pytest.mark.parametrize("module", [kb, session_store])
def test_discarding_an_already_closed_connection_does_not_raise(module):
    """It replaced the real error, and a `CancelledError` with it.

    The measured version, against a real server ending a real connection, is
    in the container tier; this pins the guard where a bare `pytest` sees it.
    """
    module._discard(_ClosedConnection())


@pytest.mark.parametrize("module", [kb, session_store])
def test_discarding_does_not_swallow_anything_else(module):
    class Broken:
        def terminate(self) -> None:
            raise RuntimeError

    with pytest.raises(RuntimeError):
        module._discard(Broken())
