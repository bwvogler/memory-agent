"""CLAUDE.md moves into AGENT_GUIDE.md once, and never loses a note doing it."""

from pathlib import Path

import pytest

from app import agent

STUB = "# Memory\n\nThis is the agent knowledge base. Add notes here.\n"
NOTES = "# Memory\n\n- Bins go out on Tuesday.\n\n## App\n\n- Address: https://x.test\n"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    root.mkdir()
    monkeypatch.setattr(agent.kb, "workspace_root", lambda: root)
    monkeypatch.setattr(agent.kb, "is_mounted", lambda: True)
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


def test_the_old_file_stays_if_the_guide_did_not_keep_the_notes(ws, monkeypatch):
    (ws / "CLAUDE.md").write_text(NOTES)
    real = Path.write_text
    monkeypatch.setattr(
        Path, "write_text", lambda self, text, **k: real(self, text[:20], **k)
    )
    agent.retire_memory_file()
    assert (ws / "CLAUDE.md").read_text() == NOTES


def test_the_old_file_stays_if_there_is_no_guide(ws):
    (ws / "CLAUDE.md").write_text(NOTES)
    (ws / "AGENT_GUIDE.md").unlink()
    agent.retire_memory_file()
    assert (ws / "CLAUDE.md").read_text() == NOTES


def test_the_prompt_says_where_a_remembered_fact_goes(ws):
    prompt = agent._system_prompt_append()
    assert "`AGENT_GUIDE.md` is also your memory" in prompt
    assert "CLAUDE.md" not in prompt
