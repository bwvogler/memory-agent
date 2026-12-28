"""`kb.exposed_tables`: what /healthz reports as `mount_exposes`.

`[]` is how a deployment knows the restricted mount role worked, so it must
never be reported from a mountpoint that was not mounted yet.
"""

from __future__ import annotations

import pytest

from app import kb


@pytest.fixture
def mount(tmp_path, monkeypatch):
    monkeypatch.setattr(kb, "mount_root", lambda: tmp_path)
    monkeypatch.setattr(kb, "_exposed", None)
    return tmp_path


def _come_up(root, *tables):
    (root / kb.MOUNT_PROBE).mkdir()
    (root / kb.WORKSPACE_NAME).mkdir()
    for name in tables:
        (root / name).mkdir()


def test_an_unmounted_mountpoint_is_not_checked_rather_than_empty(mount):
    assert kb.exposed_tables(refresh=True) is None


def test_a_mount_that_comes_up_after_startup_is_still_listed(mount):
    assert kb.exposed_tables(refresh=True) is None
    _come_up(mount, "kb_chunks")
    assert kb.exposed_tables() == ["kb_chunks"]


def test_a_mount_showing_only_the_wiki_is_empty_and_cached(mount):
    _come_up(mount)
    assert kb.exposed_tables(refresh=True) == []
    (mount / "kb_chunks").mkdir()
    assert kb.exposed_tables() == []
    assert kb.exposed_tables(refresh=True) == ["kb_chunks"]
