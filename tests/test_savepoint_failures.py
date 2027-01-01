"""A savepoint that fails says so, at the time, and /healthz says so too.

What these pin happened in production: a crash left the commit object HEAD
named as a zero-byte file, every savepoint after it failed on "object file
... is empty", and for four months the only symptom was a Revert answering
"this turn has no savepoint to revert to". The failure was logged and
swallowed by design (a turn that cannot be checkpointed should still answer),
and swallowed turned out to mean silent. See the amendment in
docs/decisions/0003.

The repository here is a real one in tmp_path, corrupted the way production's
was: the HEAD commit's object file truncated to zero bytes.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import subprocess
from typing import TYPE_CHECKING

import pytest

from app import agent, kb
from app.conversations import conversations
from app.turns import Registry, TurnState

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def fresh_health(monkeypatch):
    monkeypatch.setattr(
        kb,
        "_savepoints",
        {
            "state": "unknown",
            "consecutive_failures": 0,
            "last_ok_at": None,
            "last_failed_at": None,
            "last_error": None,
            "reason": None,
        },
    )
    monkeypatch.setattr(kb, "_failed", [])


def _git(gitdir: Path, *args: str) -> str:
    return subprocess.run(
        ["git", f"--git-dir={gitdir}", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    """kb.git as entrypoint.sh makes it, over a workspace in tmp_path."""
    mount = tmp_path / "mnt"
    workspace = mount / kb.WORKSPACE_NAME
    workspace.mkdir(parents=True)
    (workspace / "page.md").write_text("one\n")
    gitdir = tmp_path / "kb.git"
    subprocess.run(["git", "init", "-q", "--bare", str(gitdir)], check=True)
    _git(gitdir, "config", "core.bare", "false")
    _git(gitdir, "config", "user.email", "agent@memory-agent")
    _git(gitdir, "config", "user.name", "Memory Agent")
    monkeypatch.setattr(kb, "GIT_DIR", str(gitdir))
    mounted = dataclasses.replace(kb.config, kb_mount=str(mount))
    monkeypatch.setattr(kb, "config", mounted)
    return gitdir


def _corrupt_head(gitdir: Path) -> Path:
    """What the crash left: HEAD names a commit whose object file is empty."""
    sha = _git(gitdir, "rev-parse", "HEAD")
    obj = gitdir / "objects" / sha[:2] / sha[2:]
    obj.chmod(0o644)
    obj.write_bytes(b"")
    return obj


def _savepoint(name: str) -> bool:
    return asyncio.run(kb.create_savepoint(name))


# --- /healthz's view: kb.savepoint_health ------------------------------------


def test_the_production_failure_is_reproduced_and_counted(repo):
    assert _savepoint("turn-a")
    assert _savepoint("turn-b")
    health = kb.savepoint_health()
    assert health["state"] == "ok"
    assert health["consecutive_failures"] == 0
    assert health["last_ok_at"]

    _corrupt_head(repo)
    assert not _savepoint("turn-c")
    assert not _savepoint("turn-d")

    health = kb.savepoint_health()
    assert health["state"] == "failing"
    assert health["consecutive_failures"] == 2
    assert health["last_ok_at"]  # still says when it last worked
    assert "is empty" in health["last_error"]
    assert len(health["last_error"]) <= kb.SAVEPOINT_ERROR_CHARS
    assert health["reason"] == "the wiki's revert history on the server is damaged"
    assert kb.failed_savepoints_since(0) == ["turn-d", "turn-c"]


def test_a_long_outage_keeps_the_first_reflection_failure(monkeypatch):
    # Chat turns fail far more often than reflections; the one record a
    # reflection's failure has must not be pushed out by them.
    monkeypatch.setattr(kb, "_failed", [])
    kb._savepoint_failed("reflect-first", 1, "error: object file x is empty")
    for i in range(1000):
        kb._savepoint_failed(f"turn-{i}", 1, "error: object file x is empty")
    assert "reflect-first" in kb.failed_savepoints_since(0)


def test_a_repaired_repository_reports_ok_again(repo):
    """The hand repair production got: master back to the parent, the empty
    file deleted. The next savepoint succeeds and the count resets."""
    _savepoint("turn-a")
    _savepoint("turn-b")
    parent = _git(repo, "rev-parse", "HEAD~1")
    obj = _corrupt_head(repo)
    _savepoint("turn-c")
    assert kb.savepoint_health()["state"] == "failing"

    obj.unlink()
    _git(repo, "update-ref", "refs/heads/master", parent)
    assert _savepoint("turn-e")
    health = kb.savepoint_health()
    assert (health["state"], health["consecutive_failures"]) == ("ok", 0)


def test_a_failed_add_fails_the_savepoint_instead_of_committing(monkeypatch):
    """A commit after a failed `add` records an index that is not the
    workspace, and reverting to it would put files back to older versions."""
    calls: list[tuple[str, ...]] = []

    async def fake_run(*argv, **_kwargs):
        calls.append(argv)
        if "add" in argv:
            return 128, "", "error: read error while indexing page.md"
        return 0, "", ""

    monkeypatch.setattr(kb, "_run", fake_run)
    assert asyncio.run(kb.create_savepoint("turn-x")) is False
    assert [c for c in calls if "commit" in c] == []
    assert kb.savepoint_health()["state"] == "failing"


def test_the_reason_is_plain_words_never_git_output():
    for rc, err in [
        (128, "error: object file /work/kb.git/objects/43/14 is empty"),
        (kb.TIMED_OUT, "git timed out after 120s"),
        (128, "fatal: Unable to create '/work/kb.git/index.lock': File exists."),
        (1, "fatal: something nobody anticipated"),
    ]:
        reason = kb._plain_reason(rc, err)
        assert "/work" not in reason
        assert "fatal" not in reason
        assert reason.startswith("the wiki's revert history") or "timed out" in reason


# --- at startup: kb.check_savepoint_head --------------------------------------


def test_startup_finds_a_head_it_cannot_read(repo, caplog):
    _savepoint("turn-a")
    _corrupt_head(repo)
    with caplog.at_level(logging.ERROR, logger=kb.log.name):
        health = asyncio.run(kb.check_savepoint_head())
    assert health["state"] == "broken"
    assert "kb.git is unusable" in caplog.text
    # One more failure is not news that it got better.
    _savepoint("turn-b")
    assert kb.savepoint_health()["state"] == "broken"
    assert kb.savepoint_health()["consecutive_failures"] == 1


def test_startup_on_a_healthy_repository_vouches_for_nothing_yet(repo, caplog):
    _savepoint("turn-a")
    kb._savepoints["state"] = "unknown"
    with caplog.at_level(logging.ERROR, logger=kb.log.name):
        health = asyncio.run(kb.check_savepoint_head())
    assert health["state"] == "unknown"
    assert "unusable" not in caplog.text


def test_control_a_lock_left_behind_fails_every_savepoint(repo):
    """Or the test below would pass for a lock git ignores."""
    _savepoint("turn-a")
    (repo / "index.lock").write_text("")
    assert _savepoint("turn-b") is False
    assert "index.lock" in kb.savepoint_health()["last_error"]
    assert _savepoint("turn-c") is False


def test_startup_removes_a_lock_an_earlier_process_left(repo, caplog):
    """Issue 137: a git cut off by a restart leaves it, and nothing else clears it."""
    _savepoint("turn-a")
    lock = repo / "index.lock"
    lock.write_text("")
    with caplog.at_level(logging.WARNING, logger=kb.log.name):
        health = asyncio.run(kb.check_savepoint_head())
    assert not lock.exists()
    assert "index.lock" in caplog.text
    assert health["state"] != "broken"
    assert _savepoint("turn-b") is True
    assert kb.savepoint_health()["state"] == "ok"


def test_startup_with_no_lock_says_nothing_about_one(repo, caplog):
    _savepoint("turn-a")
    with caplog.at_level(logging.WARNING, logger=kb.log.name):
        asyncio.run(kb.check_savepoint_head())
    assert "index.lock" not in caplog.text


def test_a_repository_with_no_commits_yet_is_not_broken(repo):
    assert asyncio.run(kb.check_savepoint_head())["state"] == "unknown"


def test_a_missing_repository_is_broken(tmp_path, monkeypatch):
    monkeypatch.setattr(kb, "GIT_DIR", str(tmp_path / "nowhere.git"))
    assert asyncio.run(kb.check_savepoint_head())["state"] == "broken"


def test_healthz_reports_it_without_failing_ok(repo, monkeypatch):
    from app import main  # noqa: PLC0415 - heavy, and only this test needs it

    monkeypatch.setattr(main.kb, "is_mounted", lambda: True)
    _savepoint("turn-a")
    _corrupt_head(repo)
    _savepoint("turn-b")
    response = asyncio.run(main.healthz())
    body = json.loads(bytes(response.body))
    assert body["ok"] is True
    assert response.status_code == 200
    assert body["savepoints"]["state"] == "failing"
    assert body["savepoints"]["consecutive_failures"] == 1


# --- the conversation is told -------------------------------------------------


@pytest.fixture
def quiet_turn(monkeypatch):
    """Everything in a turn but its savepoint, stubbed out."""

    async def ok(*_args, **_kwargs):
        return True

    async def empty(*_args, **_kwargs):
        return ""

    async def no_signals(*_args, **_kwargs):
        return []

    async def no_messages(**_kwargs):
        return
        yield

    async def nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(agent.signals, "record_turn", no_signals)
    monkeypatch.setattr(agent.search, "reindex", nothing)
    monkeypatch.setattr(agent, "_options", lambda *_a, **_k: None)
    monkeypatch.setattr(agent, "query", no_messages)


def _run_conversation_turn(conversation_id: str):
    reg = Registry()
    turn = reg.begin(user_email="a@e.com", conversation_id=conversation_id)

    async def go():
        await conversations.get_or_load(conversation_id)
        await agent.run_turn(turn, prompt="hi", user_slug="a")

    asyncio.run(asyncio.wait_for(go(), timeout=20))
    conv = conversations.get(conversation_id)
    assert conv is not None
    return turn, [e for e in conv.events if e.turn_id == turn.id]


def test_a_failed_savepoint_is_said_under_the_turn_and_the_turn_runs_on(
    repo, quiet_turn
):
    _savepoint("turn-a")
    _corrupt_head(repo)

    turn, events = _run_conversation_turn("conv-sp-fail")

    assert turn.state is TurnState.DONE  # answered exactly as before
    assert turn.savepoint is None
    (said,) = [e for e in events if e.kind == "savepoint_failed"]
    payload = json.loads(said.data)
    assert payload["turn_id"] == turn.id
    assert payload["reason"] == "the wiki's revert history on the server is damaged"
    assert "object" not in said.data  # no raw git output in the chat
    kinds = [e.kind for e in events]
    assert kinds.index("savepoint_failed") < kinds.index("turn_done")


def test_a_savepoint_that_works_says_nothing(repo, quiet_turn):
    turn, events = _run_conversation_turn("conv-sp-ok")
    assert turn.savepoint == f"turn-{turn.id}"
    assert "savepoint_failed" not in [e.kind for e in events]
