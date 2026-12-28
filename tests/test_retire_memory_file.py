"""CLAUDE.md moves into AGENT_GUIDE.md once, and never loses a note doing it."""

import asyncio
from pathlib import Path

import pytest

from app import agent
from app.turns import Turn

STUB = "# Memory\n\nThis is the agent knowledge base. Add notes here.\n"
NOTES = "# Memory\n\n- Bins go out on Tuesday.\n\n## App\n\n- Address: https://x.test\n"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    root.mkdir()
    monkeypatch.setattr(agent.kb, "workspace_root", lambda: root)
    monkeypatch.setattr(agent.kb, "is_mounted", lambda: True)
    monkeypatch.setattr(agent, "_unmoved_notes", set())
    (root / "AGENT_GUIDE.md").write_text("# Guide\n\nOurs.\n")
    return root


def test_notes_move_and_the_old_file_goes(ws):
    (ws / "CLAUDE.md").write_text(NOTES)
    agent.retire_memory_file()
    guide = (ws / "AGENT_GUIDE.md").read_text()
    assert guide.startswith("# Guide\n\nOurs.\n")
    assert "- Bins go out on Tuesday." in guide
    assert "- Address: https://x.test" in guide
    assert not (ws / "CLAUDE.md").exists()


def test_an_untouched_stub_is_not_copied(ws):
    (ws / "CLAUDE.md").write_text(STUB)
    agent.retire_memory_file()
    assert (ws / "AGENT_GUIDE.md").read_text() == "# Guide\n\nOurs.\n"
    assert not (ws / "CLAUDE.md").exists()


def test_a_retry_after_a_failed_delete_does_not_copy_twice(ws, monkeypatch):
    (ws / "CLAUDE.md").write_text(NOTES)

    def refuse(self, *_a, **_k):
        raise OSError("busy")

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", refuse)
        agent.retire_memory_file()
    assert (ws / "CLAUDE.md").exists()
    agent.retire_memory_file()
    assert (ws / "AGENT_GUIDE.md").read_text().count("Bins go out") == 1
    assert not (ws / "CLAUDE.md").exists()


def _break_note_writes(monkeypatch, *, raises):
    """Cut short any write that carries the notes; leave other writes alone."""
    real = Path.write_text
    attempts = []

    def write(self, text, **k):
        if "carried over" not in text:
            return real(self, text, **k)
        attempts.append(self)
        real(self, text[:5], **k)
        if raises:
            raise OSError("mount went away")
        return 5

    monkeypatch.setattr(Path, "write_text", write)
    return attempts


@pytest.mark.parametrize("raises", [True, False])
def test_a_failed_move_leaves_both_files_as_they_were(ws, monkeypatch, raises):
    (ws / "CLAUDE.md").write_text(NOTES)
    attempts = _break_note_writes(monkeypatch, raises=raises)
    agent.retire_memory_file()
    agent.retire_memory_file()
    assert (ws / "CLAUDE.md").read_text() == NOTES
    assert (ws / "AGENT_GUIDE.md").read_text() == "# Guide\n\nOurs.\n"
    assert len(attempts) == 1  # not once per turn


def test_a_file_that_comes_back_is_moved_before_the_next_savepoint(ws, monkeypatch):
    """A revert, or a skill that still names it, can put CLAUDE.md back."""
    (ws / "CLAUDE.md").write_text(NOTES)
    seen = {}

    async def savepoint(_name):
        seen["old"] = (ws / "CLAUDE.md").exists()
        seen["guide"] = (ws / "AGENT_GUIDE.md").read_text()
        raise RuntimeError("far enough")

    monkeypatch.setattr(agent.kb, "create_savepoint", savepoint)
    turn = Turn(id="t1", user_email="a@example.com")
    asyncio.run(agent.run_turn(turn, "hello", "a", None))
    assert seen["old"] is False
    assert "Bins go out on Tuesday." in seen["guide"]


def test_the_old_file_stays_if_there_is_no_guide(ws):
    (ws / "CLAUDE.md").write_text(NOTES)
    (ws / "AGENT_GUIDE.md").unlink()
    agent.retire_memory_file()
    assert (ws / "CLAUDE.md").read_text() == NOTES


def test_the_prompt_says_where_a_remembered_fact_goes(ws):
    prompt = agent._system_prompt_append()
    assert "`AGENT_GUIDE.md` is also your memory" in prompt
    assert "CLAUDE.md" not in prompt
