"""The skill log where it meets what was there before the Skills view.

The table, the import order and the view's rules are in `test_skill_log.py`.
These are the four places a review found the move going wrong at the seam with
data from before it:

- an imported entry had no skill, so a skill's own page said the agent had
  never changed a skill whose whole history was in the old page;
- every change record already on the volume had its log line in the old page
  and no row, so each was drawn as a failed log write, beside its own entry;
- a reflection that timed out while its log write waited had its records
  saved a second time;
- the import was once per file name, so a page an older image wrote after a
  rollback was deleted unread.
"""

from __future__ import annotations

import asyncio
import json
import types
from typing import Any

import pytest

from app import agent, evolve, kb, main
from app.turns import Registry

HEADER = (
    "# Evolution log\n\n"
    "Every change the agent has made to its own skills, newest first. "
    "Written by the application, not by the agent. See "
    "docs/decisions/0008.\n"
)
LINT_ID = "a" * 32
TRIPS_ID = "b" * 32
UNDO_TAIL = (
    "\nTo undo one change: its Undo button in the chat. That restores only "
    "that skill and marks the proposal rejected so it is not proposed again. "
    "Rolling back to savepoint `reflect-x` undoes them too.\n"
)


def change_entry(savepoint: str, *lines: str, trigger: str = "manual") -> str:
    return (
        f"\n## {savepoint}\n\nTriggered by: {trigger}\n\n"
        + "\n".join(lines)
        + "\n"
        + UNDO_TAIL
    )


def change_line(skill: str, change_id: str | None = None) -> str:
    line = f"- {skill}: rewrote description (`/mnt/kb/memory/skills/{skill}/SKILL.md`)"
    return line + (f" - change `{change_id}`" if change_id else "")


def undo_entry(skill: str, change_id: str, by: str = "Brian") -> str:
    return (
        f"\n## undone: {skill} (2026-12-26)\n\n"
        f"{by} undid change `{change_id}` - {skill}: rewrote description. The "
        "skill is back as it was before that change, and the proposal is "
        "marked rejected.\n"
    )


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A temp mount and a temp volume, never /mnt/kb or /work."""
    work = tmp_path / "work"
    work.mkdir()
    fake = types.SimpleNamespace(
        work_dir=str(work), kb_mount=str(tmp_path / "mnt"), max_edit_bytes=10_000
    )
    monkeypatch.setattr(kb, "config", fake)
    monkeypatch.setattr(evolve, "config", fake)
    root = tmp_path / "mnt" / "memory"
    (root / "skills" / "lint").mkdir(parents=True)
    return root


def record_on_volume(change_id: str, skill: str = "lint", **more: Any) -> dict:
    """A change record as the release before the Skills view saved one."""
    record = {
        "id": change_id,
        "skill": skill,
        "summary": f"{skill}: rewrote description",
        "reflection_id": f"r-{skill}",
        "trigger": "signal kb-1",
        "user_slug": "brian",
        "saved_at": 1_797_000_000.0,
        "origins": [],
        "files": [],
    } | more
    assert evolve.save_change(record)
    return record


def write_page(root, *entries: str) -> None:
    (root / "evolution.md").write_text(HEADER + "".join(entries), encoding="utf-8")


def run_import() -> str:
    return asyncio.run(evolve.import_evolution_log())


def history(**kwargs: Any) -> dict[str, Any]:
    found = asyncio.run(evolve.skill_history(**kwargs))
    assert found is not None
    return found


def parsed(*entries: str) -> list[dict[str, Any]]:
    found = evolve.parse_evolution_log(HEADER + "".join(entries))
    assert found is not None
    return found


# --- 1. an imported entry knows which skill it is about -----------------------------


def test_an_old_entry_about_one_skill_is_on_that_skills_page(workspace):
    """The page for a skill is a filter on `skill`. An imported entry without
    one left the page saying the agent had never changed the skill."""
    write_page(
        workspace,
        undo_entry("trips", TRIPS_ID),
        change_entry("reflect-bbb", change_line("lint")),
        change_entry("reflect-aaa", "- ingest: appended 2 line(s) under ## Learned"),
    )
    assert run_import() == evolve.IMPORT_DONE

    (row,) = history(skill="ingest")["rows"]
    assert (row["kind"], row["summary"]) == ("legacy", "reflect-aaa")
    assert [r["summary"] for r in history(skill="lint")["rows"]] == ["reflect-bbb"]
    (undo,) = history(skill="trips")["rows"]
    assert undo["summary"] == "undone: trips (2026-12-26)"
    assert history(skill="ingest")["unattributed"] == 0


def test_an_entry_about_two_skills_names_neither_and_is_counted(workspace):
    """Naming one of two would put the entry on one page and hide it from the
    other. It stays in the whole history, and each skill's page is told that
    such entries exist."""
    write_page(
        workspace,
        change_entry("reflect-two", change_line("lint"), change_line("ingest")),
        change_entry("reflect-one", change_line("lint")),
    )
    run_import()
    assert [
        e["skill"]
        for e in parsed(
            change_entry("reflect-two", change_line("lint"), change_line("ingest")),
            change_entry("reflect-none", "Nothing in the old format at all."),
        )
    ] == [None, None]

    ingest = history(skill="ingest")
    assert ingest["rows"] == []
    assert ingest["unattributed"] == 1
    assert "unattributed" not in history()


def test_a_skills_page_is_told_about_entries_it_cannot_show(workspace, monkeypatch):
    """What the view needs to not say "The agent has not changed this skill."
    over an empty list: the count, or null when it could not be counted."""
    monkeypatch.setattr(main, "store", None)
    monkeypatch.setattr(main.agent.kb, "is_mounted", lambda: True)
    monkeypatch.setattr(main.agent, "skill_inventory", list)
    write_page(
        workspace,
        change_entry("reflect-two", change_line("lint"), change_line("ingest")),
    )
    run_import()

    one = asyncio.run(main.skills_overview(skill="ingest"))
    assert (one["log"], one["log_unattributed"]) == ([], 1)
    # The whole history shows every entry, so there is nothing to warn about.
    assert "log_unattributed" not in asyncio.run(main.skills_overview())

    async def unknown():
        return None

    monkeypatch.setattr(kb, "count_unattributed_skill_log", unknown)
    one = asyncio.run(main.skills_overview(skill="ingest"))
    assert (one["log"], one["log_unattributed"]) == ([], None)


def test_the_count_of_unattributed_entries_is_none_when_unreadable(
    monkeypatch, skill_log
):
    asked = []

    async def read(method, sql, *args):
        asked.append((method, " ".join(sql.split())))
        return 4

    monkeypatch.setattr(kb, "_read", read)
    count = skill_log.real["count_unattributed_skill_log"]
    assert asyncio.run(count()) == 4
    assert asked == [
        (
            "fetchval",
            "SELECT count(*) FROM public.skill_log "
            "WHERE kind = 'legacy' AND skill IS NULL",
        )
    ]

    async def dead(*_a, **_k):
        raise OSError("connection reset")

    monkeypatch.setattr(kb, "_read", dead)
    assert asyncio.run(count()) is None


# --- 2. a record from before the Skills view is a change, not a failed write -------


def test_a_record_from_before_is_one_change_row_not_a_recovered_one(
    workspace, skill_log
):
    """Its log line was in the old page. Without a row it was drawn as "in
    effect (recovered from its undo record)" beside its own imported entry."""
    record = record_on_volume(LINT_ID)
    write_page(
        workspace,
        change_entry("reflect-r-lint", change_line("lint", LINT_ID)),
        change_entry("reflect-old", change_line("ingest")),
    )
    assert run_import() == evolve.IMPORT_DONE

    rows = history()["rows"]
    assert [(r["kind"], r["summary"]) for r in rows] == [
        ("change", "lint: rewrote description"),
        ("legacy", "reflect-old"),
    ]
    change = rows[0]
    assert change["change_id"] == record["id"]
    assert (change["state"], change["undoable"]) == ("live", True)
    assert "unlogged" not in change
    assert change["savepoint"] == "reflect-r-lint"
    assert change["trigger"] == "signal kb-1"
    assert change["at"].startswith("2026-12-1")  # when it was saved, not now


def test_a_revert_marks_a_record_from_before(workspace):
    """A recovered row was not in the table, so reverting its reflection left
    it reading "in effect" with a button that could only answer 409."""
    record_on_volume(LINT_ID)
    write_page(workspace, change_entry("reflect-r-lint", change_line("lint", LINT_ID)))
    run_import()

    assert asyncio.run(kb.mark_skill_log_rolled_back(["reflect-r-lint"])) == 1
    (row,) = history()["rows"]
    assert (row["state"], row["undoable"]) == ("rolled_back", False)


def test_a_record_undone_before_keeps_that_and_who(workspace, skill_log):
    """And keeps it once the record ages off the volume, which is why the
    undo is a row and not only a field read from the record."""
    record_on_volume(LINT_ID, undone_at=1_797_100_000.0, undone_by="Laura")
    write_page(
        workspace,
        undo_entry("lint", LINT_ID, by="Laura"),
        change_entry("reflect-r-lint", change_line("lint", LINT_ID)),
    )
    run_import()

    undo, change = history()["rows"]
    assert (undo["kind"], undo["by"], undo["change_id"]) == ("undo", "Laura", LINT_ID)
    assert (change["state"], change["undone_by"]) == ("undone", "Laura")
    assert change["undoable"] is False
    assert not [r for r in skill_log.rows if r["kind"] == "legacy"]

    (evolve._changes_dir() / f"{LINT_ID}.json").unlink()
    _undo, change = history()["rows"]
    assert (change["state"], change["undone_by"]) == ("undone", "Laura")


def test_an_entry_with_a_line_no_record_covers_is_kept(workspace, skill_log):
    """Dropping it would lose the only word about the second skill."""
    record_on_volume(LINT_ID)
    write_page(
        workspace,
        change_entry(
            "reflect-r-lint", change_line("lint", LINT_ID), change_line("ingest")
        ),
        change_entry("reflect-gone", change_line("trips", TRIPS_ID)),
    )
    run_import()
    kinds = sorted((r["kind"], r["summary"]) for r in skill_log.rows)
    assert kinds == [
        ("change", "lint: rewrote description"),
        # An id with no record on the volume has no row to stand in for it.
        ("legacy", "reflect-gone"),
        ("legacy", "reflect-r-lint"),
    ]


def test_the_backfill_is_the_same_on_every_boot_and_for_a_restored_page(
    workspace, skill_log
):
    """A Revert brings the page back long after: the record may have aged off
    the volume by then, and the entry it covered must still not come back as
    a second row for the same change."""
    record_on_volume(LINT_ID)
    page = (
        change_entry("reflect-r-lint", change_line("lint", LINT_ID)),
        change_entry("reflect-old", change_line("ingest")),
    )
    write_page(workspace, *page)
    run_import()
    before = [dict(r) for r in skill_log.rows]
    assert len(before) == 2

    write_page(workspace, *page)
    assert run_import() == evolve.IMPORT_ALREADY
    assert skill_log.rows == before

    (evolve._changes_dir() / f"{LINT_ID}.json").unlink()
    write_page(workspace, *page)
    assert run_import() == evolve.IMPORT_ALREADY
    assert skill_log.rows == before
    assert not (workspace / "evolution.md").exists()


def test_a_record_with_no_usable_id_or_date_is_not_a_reason_to_fail():
    rows = evolve.record_rows(
        [
            {"id": "../../etc/passwd", "skill": "lint"},
            {"id": LINT_ID, "skill": "lint", "saved_at": "yesterday"},
        ]
    )
    (row,) = rows
    assert (row["change_id"], row["savepoint"], row["kind"]) == (
        LINT_ID,
        None,
        "change",
    )


# --- 3. a timeout during the log write does not save the records twice -------------


def test_a_failure_while_the_log_write_waits_keeps_the_records_it_has(
    workspace, skill_log, monkeypatch
):
    """`finalise_changes` had already run when the timeout fired inside
    `log_changes`. Running it again saved a second record with a new id: one
    change, listed twice, each with its own Undo."""
    turn = Registry().begin(user_email="reflection@a", interactive=False)
    turn.reflection = True
    turn.skill_before = {"/kb/skills/lint/SKILL.md": "before"}
    turn.evolved = [evolve.Change("lint", "/kb/skills/lint/SKILL.md", True, 0)]
    saved = {"id": LINT_ID, "skill": "lint", "summary": "lint: rewrote description"}
    turn.skill_changes = [saved]
    again = []

    def finalise(*args, **_kwargs):
        again.append(args)
        return [{**saved, "id": TRIPS_ID}]

    async def verify(_turn):
        return list(turn.evolved), True

    monkeypatch.setattr(evolve, "finalise_changes", finalise)
    monkeypatch.setattr(agent, "_verify_reflection_edits", verify)

    asyncio.run(agent._salvage_reflection_edits(turn, "a", "manual", logged=False))

    assert again == []
    assert turn.skill_changes == [saved]
    (row,) = skill_log.rows
    assert (row["kind"], row["change_id"]) == ("change", LINT_ID)
    assert row["savepoint"] == f"reflect-{turn.id}"
    # The first try at the row may have landed; a second is not a second row.
    asyncio.run(agent._salvage_reflection_edits(turn, "a", "manual", logged=False))
    assert len(skill_log.rows) == 1


def test_a_retirement_whose_log_write_timed_out_still_gets_its_row(
    workspace, skill_log, monkeypatch
):
    """A retirement saves its record with `skill_before` still empty."""
    turn = Registry().begin(user_email="reflection@a", interactive=False)
    turn.reflection = True
    turn.skill_before = {}
    turn.evolved = [evolve.Change("lint", "/kb/skills/lint/SKILL.md", True, 0)]
    saved = {"id": LINT_ID, "skill": "lint", "summary": "lint: retired"}
    turn.skill_changes = [saved]

    def finalise(*_args, **_kwargs):
        raise AssertionError("the record is already saved")

    monkeypatch.setattr(evolve, "finalise_changes", finalise)

    asyncio.run(agent._salvage_reflection_edits(turn, "a", "manual", logged=False))

    (row,) = skill_log.rows
    assert (row["kind"], row["change_id"]) == ("change", LINT_ID)
    assert row["savepoint"] == f"reflect-{turn.id}"


def test_a_failure_before_any_record_still_saves_them_once(
    workspace, skill_log, monkeypatch
):
    """The guard must not turn the ordinary salvage off."""
    turn = Registry().begin(user_email="reflection@a", interactive=False)
    turn.reflection = True
    turn.skill_before = {"/kb/skills/lint/SKILL.md": "before"}
    turn.evolved = [evolve.Change("lint", "/kb/skills/lint/SKILL.md", True, 0)]
    saved = {"id": LINT_ID, "skill": "lint", "summary": "lint: rewrote description"}
    calls = []

    def finalise(*args, **_kwargs):
        calls.append(args)
        return [saved]

    async def verify(_turn):
        return list(turn.evolved), True

    monkeypatch.setattr(evolve, "finalise_changes", finalise)
    monkeypatch.setattr(agent, "_verify_reflection_edits", verify)
    asyncio.run(agent._salvage_reflection_edits(turn, "a", "manual", logged=False))
    assert len(calls) == 1
    assert [r["change_id"] for r in skill_log.rows] == [LINT_ID]


# --- 4. the import is per entry, not per file ----------------------------------------


def test_a_page_written_after_a_rollback_gives_the_entries_it_added(
    workspace, skill_log
):
    """This release imports and deletes; the image is rolled back; a
    reflection on the old image writes a fresh page; this release deploys
    again. "evolution.md was imported once" used to delete that page unread."""
    write_page(workspace, change_entry("reflect-first", change_line("lint")))
    assert run_import() == evolve.IMPORT_DONE

    write_page(
        workspace,
        undo_entry("ingest", TRIPS_ID),
        change_entry("reflect-during-rollback", change_line("ingest")),
    )
    assert run_import() == evolve.IMPORT_DONE

    assert not (workspace / "evolution.md").exists()
    assert sorted(r["summary"] for r in skill_log.rows) == [
        "reflect-during-rollback",
        "reflect-first",
        "undone: ingest (2026-12-26)",
    ]
    # Newer than what was imported before, so above it in the old entries.
    assert [r["summary"] for r in history()["rows"]][-1] == "reflect-first"
    assert skill_log.imports == {"evolution.md": 3}


def test_a_page_that_grew_gives_only_what_is_new(workspace, skill_log):
    """The old image prepends to whatever page it finds - here, one a Revert
    restored - so old and new entries arrive in one file."""
    first = change_entry("reflect-first", change_line("lint"))
    write_page(workspace, first)
    run_import()
    write_page(workspace, change_entry("reflect-new", change_line("lint")), first)
    assert run_import() == evolve.IMPORT_DONE
    assert sorted(r["summary"] for r in skill_log.rows) == [
        "reflect-first",
        "reflect-new",
    ]


def test_an_entrys_hash_is_its_own_text_wherever_it_sits():
    one = change_entry("reflect-first", change_line("lint"))
    other = change_entry("reflect-other", change_line("lint"))
    (alone,) = parsed(one)
    _other, below = parsed(other, one)
    assert alone["sha"] == below["sha"]
    assert len({e["sha"] for e in parsed(other, one)}) == 2
    # The store may reflow blank lines and trailing spaces on the way back.
    (reflowed,) = parsed(one.replace("\n\n", "\n\n\n").replace("manual", "manual  "))
    assert reflowed["sha"] == alone["sha"]


def test_two_identical_entries_are_two_rows_and_still_only_two(workspace, skill_log):
    same = "\n## reflect-same\n\nTriggered by: manual\n\n- lint: appended\n"
    write_page(workspace, same, same)
    run_import()
    assert len(skill_log.rows) == 2
    write_page(workspace, same, same)
    assert run_import() == evolve.IMPORT_ALREADY
    write_page(workspace, same)
    assert run_import() == evolve.IMPORT_ALREADY
    assert len(skill_log.rows) == 2


def test_the_change_records_are_read_from_the_volume_for_the_import(
    workspace, monkeypatch
):
    """The wiring: what `import_evolution_log` hands the table."""
    record_on_volume(LINT_ID)
    (evolve._changes_dir() / "not-a-record.json").write_text("{", encoding="utf-8")
    write_page(workspace, change_entry("reflect-r-lint", change_line("lint", LINT_ID)))
    got = {}

    async def importing(source, entries, records=None):
        got.update(source=source, entries=entries, records=records)
        return kb.SKILL_LOG_IMPORTED

    monkeypatch.setattr(kb, "import_skill_log", importing)
    run_import()
    (entry,) = got["entries"]
    assert entry["covered_by"] == ("change", [LINT_ID])
    assert entry["skill"] == "lint"
    (row,) = got["records"]
    assert json.loads(json.dumps(row, default=str))["change_id"] == LINT_ID
