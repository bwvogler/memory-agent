"""A chat that was opened and never used leaves nothing behind.

The row used to be written on the "New chat" click, so the picker filled with
empty chats. It is now written by the first thing that happens in the chat,
and it has to come before that thing: events and turns have a foreign key to it.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast

import pytest

from app import auth, main
from app.conversations import ConversationRegistry, conversations
from app.turns import Registry

if TYPE_CHECKING:
    from fastapi import Request

    from app.session_store import PostgresSessionStore

BRIAN = auth.Identity(email="brian@e.com", subject="s")
CONV = "c" * 32


class _Req:
    def __init__(self, body: dict) -> None:
        self.body = body

    async def json(self) -> dict:
        return self.body


class _Store:
    def __init__(self, *, down: bool = False) -> None:
        self.down = down
        self.created: list[tuple[str, str]] = []

    async def create_conversation(self, conversation_id: str, created_by: str) -> None:
        if self.down:
            msg = "connection lost"
            raise ConnectionError(msg)
        self.created.append((conversation_id, created_by))

    async def get_conversation(self, _conversation_id: str) -> None:
        return None

    async def delete_empty_conversations(self) -> int:
        if self.down:
            msg = "connection lost"
            raise ConnectionError(msg)
        return 3


@pytest.fixture
def store(monkeypatch):
    fake = _Store()
    monkeypatch.setattr(main, "store", fake)
    monkeypatch.setattr(main, "registry", Registry())
    monkeypatch.setattr(conversations, "_conversations", {})
    return fake


@pytest.fixture
def saved_at_start(monkeypatch, store):
    """What had been saved by the time each turn started."""
    seen: list[list[tuple[str, str]]] = []

    async def fake_run_turn(_turn, **_kwargs):
        seen.append(list(store.created))

    monkeypatch.setattr(main.agent, "run_turn", fake_run_turn)
    return seen


async def _post(text: str) -> None:
    await main.post_message(CONV, cast("Request", _Req({"message": text})), BRIAN)
    await asyncio.sleep(0)


def test_opening_a_chat_saves_nothing(store):
    response = asyncio.run(main.create_conversation(BRIAN))
    assert response.status_code == 201
    assert store.created == []


def test_the_first_message_saves_the_chat_before_its_turn(store, saved_at_start):
    asyncio.run(_post("hi"))
    assert saved_at_start == [[(CONV, "brian@e.com")]]


def test_a_later_message_does_not_save_it_again(store, saved_at_start):
    async def go():
        await _post("hi")
        await _post("and another thing")

    asyncio.run(go())
    assert len(store.created) == 1


def test_a_first_message_that_cannot_be_saved_starts_nothing(store, saved_at_start):
    store.down = True
    with pytest.raises(ConnectionError):
        asyncio.run(_post("hi"))
    assert saved_at_start == []
    assert main.registry.running() is None
    conv = conversations.get(CONV)
    assert conv is not None
    assert not conv.events


def test_a_hand_edit_beside_an_unused_chat_saves_it(store):
    asyncio.run(main._log_edit(CONV, main.EDIT_KIND, actor="brian@e.com", path="a.md"))
    assert store.created == [(CONV, "brian@e.com")]
    conv = conversations.get(CONV)
    assert conv is not None
    assert [e.kind for e in conv.events] == [main.EDIT_KIND]


@pytest.mark.parametrize(("down", "deleted"), [(False, 3), (True, 0)])
def test_the_startup_sweep_survives_a_store_that_is_down(down, deleted):
    registry = ConversationRegistry()
    registry.attach_store(cast("PostgresSessionStore", _Store(down=down)))
    assert asyncio.run(registry.delete_empty()) == deleted
