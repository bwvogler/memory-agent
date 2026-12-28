"""The volume, not the environment, decides a new ledger's bead prefix.

A prefix is fixed when bd creates a ledger, so `BEADS_PREFIX` can only ever
decide a household's first one. If it changes afterwards - a registry edit, or
a hand `fly deploy` that drops `--env` and falls back to `kb` - a new user's
ledger must still match everyone else's, or ids drift and collide across
households (docs/decisions/0023). These run against a fake `bd`, so they need
no binary.
"""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from app import kb


@pytest.fixture
def volume(tmp_path, monkeypatch):
    """A work dir, a configured prefix of `ab`, and a fake bd.

    `prefixes` maps a user slug to what `bd config get issue_prefix` prints
    there; None makes that call fail. Every bd call is recorded in `calls`.
    """
    monkeypatch.setattr(
        kb,
        "config",
        dataclasses.replace(kb.config, work_dir=str(tmp_path), beads_prefix="ab"),
    )
    monkeypatch.setattr(kb, "_ledger_prefixes", None)
    prefixes: dict[str, str | None] = {}
    calls: list[tuple[str, ...]] = []

    async def fake_run(*argv, cwd=None, env=None, timeout=None):  # noqa: ASYNC109
        calls.append(argv)
        if argv[:3] == ("bd", "config", "get"):
            assert cwd is not None
            value = prefixes.get(cwd.name)
            return (0, f"{value}\n", "") if value else (1, "", "no database")
        return 0, "", ""

    monkeypatch.setattr(kb, "_run", fake_run)

    def ledger(slug, prefix):
        (tmp_path / slug / ".beads").mkdir(parents=True)
        prefixes[slug] = prefix

    return ledger, calls


def _refresh():
    return asyncio.run(kb.refresh_ledger_prefixes())


def _init_prefix(calls):
    (argv,) = [a for a in calls if a[:2] == ("bd", "init")]
    return argv[argv.index("--prefix") + 1]


def test_before_startup_has_read_the_volume_nothing_is_claimed(volume):
    assert kb.ledger_prefixes() is None
    assert kb.effective_beads_prefix() == "ab"


def test_an_empty_volume_takes_the_configured_prefix(volume):
    assert _refresh() == []
    assert kb.effective_beads_prefix() == "ab"


def test_a_new_ledger_follows_the_volume_not_a_changed_environment(volume):
    ledger, calls = volume
    ledger("alice", "kb")
    ledger("bob", "kb")
    assert _refresh() == ["kb"]
    assert kb.ledger_prefixes() == ["kb"]
    assert asyncio.run(kb.ensure_beads("carol"))
    assert _init_prefix(calls) == "kb"


def test_one_unreadable_ledger_makes_the_answer_unknown_not_partial(volume):
    ledger, _ = volume
    ledger("alice", "kb")
    ledger("bob", None)
    assert _refresh() is None
    assert kb.effective_beads_prefix() == "ab"


def test_ledgers_that_already_disagree_are_reported_and_not_picked_between(volume):
    ledger, _ = volume
    ledger("alice", "kb")
    ledger("bob", "ab")
    assert _refresh() == ["ab", "kb"]
    assert kb.effective_beads_prefix() == "ab"


def test_a_directory_without_a_ledger_is_not_read(volume, tmp_path):
    ledger, calls = volume
    (tmp_path / "kb.git").mkdir()
    ledger("alice", "kb")
    _refresh()
    assert [a for a in calls if a[:2] == ("bd", "config")] == [
        ("bd", "config", "get", "issue_prefix")
    ]
