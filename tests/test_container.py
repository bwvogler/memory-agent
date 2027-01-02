"""The smoke tier: build the real image and run the real stack.

Every bug this file guards against was silent. `bootstrap/` was missing from
the image, so the seeder found no source directory and returned cleanly.
Postgres 16 has no uuidv7(), so the mount came up healthy and every workspace
write then failed. And app/kb.py deliberately logs-and-continues on bd
failures - a turn that cannot reach its ledger should still answer the user -
which means a broken `bd` is indistinguishable from a working one at runtime.

Nothing here needs an API key: no model calls are made.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
import uuid

import httpx
import pytest

from app import interact, kb

from .conftest import REPO_ROOT, USER_SLUG, app_exec, ledger, ledger_ids
from .test_mcp import CHAT, TURNS

pytestmark = pytest.mark.container

# Kept out of the test body because `python -c` cannot take a compound
# statement after a semicolon, so this one has to be genuinely multi-line.
LEDGER_SCRIPT = """
import asyncio
from app.config import config
from app.session_store import PostgresSessionStore

async def main():
    s = PostgresSessionStore(config.session_database_url)
    await s.start()
    await s.record_turn_outcome('led-1', 'dev@localhost', 'ok', None, ['lint'])
    await s.record_turn_outcome('led-2', 'dev@localhost', 'ok', None, ['lint'])
    await s.mark_turn_outcome('led-2', 'reverted')
    rows = await s.skill_signal_summary()
    hit = [r for r in rows if r['skill'] == 'lint'][0]
    assert hit['turns'] == 2, hit
    assert hit['reverted'] == 1, hit
    # A plain number, recent: what tells a skill nothing reaches from one
    # that works, and what a retirement is refused on.
    import time
    assert abs(time.time() - hit['last_used']) < 3600, hit
    # A reflection or review opening a SKILL.md to judge it is not the skill
    # being used: counted, one look made an unread skill "used today" and
    # refused its retirement for another 30 days.
    for n, kind in enumerate(('reflection', 'review')):
        await s.record_turn_outcome(
            f'led-r{n}', 'r@dev', 'ok', None, ['lint', 'only-judged'], kind=kind)
    rows = {r['skill']: r for r in await s.skill_signal_summary()}
    # Only `last_used`: the counts keep every kind, as turn_totals does.
    assert rows['lint']['turns'] == 4, rows['lint']
    assert abs(time.time() - rows['lint']['last_used']) < 3600, rows['lint']
    assert rows['only-judged']['turns'] == 2, rows
    assert rows['only-judged']['last_used'] is None, rows
    # The daily cap on reviews is this count, and only a real Postgres can
    # say whether the interval arithmetic is right.
    before = await s.reviews_since(86400.0)
    await s.record_turn_outcome('led-3', 'r@dev', 'ok', None, [], kind='review')
    assert await s.reviews_since(86400.0) == before + 1
    assert await s.reviews_since(0.0) == 0
    await s.close()

asyncio.run(main())
"""


OVERLAY_APPEND_SCRIPT = """
import sys
from app import evolve

path = "/mnt/kb/memory/skills/kb-curator/LEARNED.md"
current = open(path).read()
reason = evolve.bounded_overlay_edit(current, current + "\\n- 2026-08-13: a lesson.\\n")
if reason:
    print(reason)
    sys.exit(1)
"""


SEEDED_SKILL_FRONTMATTER_SCRIPT = """
import sys
from pathlib import Path
from app import evolve

path = "/mnt/kb/memory/skills/views/SKILL.md"
current = open(path).read()
fields = evolve._fields(evolve._split_frontmatter(current)[0] or [])
keys = sorted(k for k, _ in fields)
# Sorted, because the store reorders keys on the way in: a skill shipped
# `name` then `description` is stored `description` then `name`. Only the SET
# is load-bearing, and it is the set the guard compares.
if keys != ["description", "name"]:
    print(f"stored frontmatter is {keys}")
    sys.exit(1)

# One word, because the store unfolds the `>` block and a multi-word anchor
# could be re-wrapped across the join. A no-op replace needs no guard of its
# own: the bound refuses an unchanged rewrite, so this still fails.
improved = current.replace("rendering", "layout", 1)
reason = evolve.check_edit(Path(path), current, improved)
if reason:
    print(reason)
    sys.exit(1)
# The stored text is itself a writable skill: what the store did to the
# frontmatter must not be something the wide bound refuses.
reason = evolve.evolvable_skill_edit(None, current, "views")
if reason:
    print(reason)
    sys.exit(1)
"""


SKILL_CHANGE_SCRIPT = """
import asyncio, sys
from pathlib import Path
from app import evolve

class Reflection:
    def __init__(self, id):
        self.id = id
        self.evolved, self.guard_denials, self.guide_gap_filed = [], [], False
        self.skill_before, self.skill_proposed = {}, {}

def fail(why):
    print(why)
    sys.exit(1)

async def write(turn, path, content):
    out = await evolve.write_guard_for(turn)(
        {"tool_name": "Write",
         "tool_input": {"file_path": str(path), "content": content}}, None, None)
    if out:
        fail(f"refused: {out}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)

home = Path("/mnt/kb/memory/skills/ct-probe")
skill, ref = home / "SKILL.md", home / "references" / "detail.md"
sent = (
    "---\\nname: ct-probe\\ndescription: >\\n  Probe skill for the container"
    " tier.\\n---\\n\\n# Probe\\n\\nDo the thing, then check it.\\n"
)
try:
    first = Reflection("ct-create")
    asyncio.run(write(first, skill, sent))
    asyncio.run(write(first, ref, "# Detail\\n\\nThe long part.\\n"))
    stored = skill.read_text()
    # A pause re-checks an edit against what was sent. If the store reshaped
    # the BODY this would call every intact write torn.
    if not evolve.landed_whole(sent, stored):
        fail(f"an intact write reads back as torn: {stored!r}")
    created = evolve.finalise_changes(first, "container", "dev")
    if len(created) != 1 or [f["created"] for f in created[0]["shown"]] != [True, True]:
        fail(f"creating a skill is not one change: {created}")

    second = Reflection("ct-rewrite")
    rewritten = stored.replace("Do the thing, then check it.", "Check, then do it.")
    asyncio.run(write(second, skill, rewritten))
    (rewrote,) = evolve.finalise_changes(second, "container", "dev")
    if rewrote["summary"] != "ct-probe: rewrote its instructions":
        fail(rewrote["summary"])

    # Newest first, or not at all.
    if evolve.undo_change(created[0]["id"])[0] != evolve.UNDO_CONFLICT:
        fail("the older change was undone over the newer one")
    if evolve.undo_change(rewrote["id"])[0] != evolve.UNDO_DONE:
        fail("the rewrite could not be undone")
    # The undo wrote the old text back through the store. If it does not read
    # back as what the first change left, that change is stranded for good.
    status = evolve.undo_change(created[0]["id"])[0]
    if status != evolve.UNDO_DONE:
        fail(f"undoing the creation after undoing the rewrite: {status}")
    if skill.exists() or ref.exists():
        fail("undoing a created skill left its files on the mount")
    if home.exists():
        fail("undoing a created skill left an empty directory in the wiki")

    # Retiring: a move made of writes and removals, and a floor that reads a
    # file's mtime off the mount.
    third = Reflection("ct-retire")
    asyncio.run(write(third, skill, sent))
    asyncio.run(write(third, ref, "# Detail\\n\\nThe long part.\\n"))
    evolve.finalise_changes(third, "container", "dev")
    import time
    age = time.time() - skill.stat().st_mtime
    if not -5 < age < 300:
        fail(f"the mount's mtime for a file just written is {age:.0f}s old")

    async def unread():
        return {}

    async def retire(turn):
        return await evolve.write_guard_for(turn, "dev", unread)(
            {"tool_name": "Write",
             "tool_input": {"file_path": str(skill), "content": "retired: unused"}},
            None, None)

    fourth = Reflection("ct-too-soon")
    said = asyncio.run(retire(fourth))["hookSpecificOutput"]["permissionDecisionReason"]
    if "too soon" not in said:
        fail(f"a skill written a moment ago was not refused retirement: {said}")

    evolve.RETIRE_UNUSED_DAYS = 0
    said = asyncio.run(retire(fourth))["hookSpecificOutput"]["permissionDecisionReason"]
    if not said.startswith("Recorded"):
        fail(f"retirement refused: {said}")
    (gone,) = evolve.finalise_changes(fourth, "container", "dev")
    archive = Path("/mnt/kb/memory") / evolve.RETIRED_DIR / "ct-probe"
    if home.exists() or not (archive / "SKILL.md").exists():
        fail("retiring did not move the skill to the archive")
    if not (archive / "references" / "detail.md").exists():
        fail("retiring left the skill's reference behind")
    if evolve.undo_change(gone["id"])[0] != evolve.UNDO_DONE:
        fail("the retirement could not be undone")
    if not skill.exists() or not ref.exists() or archive.exists():
        fail("undoing a retirement did not put the skill back and clear the archive")
finally:
    import shutil
    shutil.rmtree("/mnt/kb/memory/retired-skills/ct-probe", ignore_errors=True)
    try:
        Path("/mnt/kb/memory/retired-skills").rmdir()
    except OSError:
        pass
    for path in (ref, skill):
        path.unlink(missing_ok=True)
    for path in (ref.parent, home):
        try:
            path.rmdir()
        except OSError:
            pass
"""


def test_a_skill_is_created_rewritten_retired_and_undone_on_the_real_store(stack):
    """What the fast tier assumes about the mount and cannot check.

    A change record compares the file as it reads back, so everything here
    turns on what the store does to a skill between a write and a read: that
    an intact write is not mistaken for a torn one, that an undo's own write
    reads back as the text the earlier record hashed, and that a file - and a
    directory - can be removed through the mount at all. The last had no
    caller before a reflection could create a skill.
    """
    out = app_exec("python", "-c", SKILL_CHANGE_SCRIPT, check=False)

    assert out.returncode == 0, f"{out.stdout}\n{out.stderr}"


def wait_until_idle(stack, timeout: float = 60.0) -> None:
    """Block until no turn is in flight, so a POST can expect 202.

    These tests share one live app, and since img-lsp only one turn runs at a
    time - savepoints are a `git add -A` over the whole workspace, so a second
    turn would savepoint over the first. Every earlier test that starts a real
    turn therefore holds the gate until that turn reaches a terminal state.

    Waiting rather than sleeping is the point: `busy` going false is the app
    asserting that a turn which failed on the placeholder API key still
    finished. A turn that never finishes is never evicted and would wedge every
    later turn, so this timing out is a real failure, not a flake.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not httpx.get(f"{stack}/healthz", timeout=10).json()["busy"]:
            return
        time.sleep(0.5)
    msg = f"a turn was still running after {timeout}s; the gate never released"
    raise AssertionError(msg)


def test_the_durable_store_is_reachable_and_says_so(stack):
    """The ledger is the denominator every signal rate is read against, and a
    store that failed to start is invisible at runtime by design - kb.py
    logs-and-continues so a turn can still answer the user. `transcripts` is
    how that state stops being silent."""
    assert httpx.get(f"{stack}/healthz", timeout=10).json()["transcripts"] == "ready"


def test_stack_is_healthy_and_the_kb_is_mounted(stack):
    health = httpx.get(f"{stack}/healthz", timeout=10).json()

    assert health["ok"] is True
    assert health["kb_mounted"] is True, (
        "TigerFS mounted but the workspace is unusable - check the Postgres "
        "version provides uuidv7()"
    )


def test_the_merged_page_and_its_split_assets_are_in_the_image(stack):
    """The only tier that can catch a missing COPY.

    `docker-compose.override.yml` bind-mounts ./static over the image's copy
    for local dev, so a file that never made it into the image is invisible
    there by construction - and `tests/conftest.py` passes an explicit -f list
    precisely so this tier does not load that override and exercises what the
    image actually contains.
    """
    page = httpx.get(f"{stack}/", timeout=10)
    assert page.status_code == 200
    assert "/static/app.js" in page.text
    assert "/static/view.js" in page.text
    assert "/static/app.css" in page.text
    assert "/static/vendor/marked.min.js" in page.text
    # Neither FileResponse nor StaticFiles sets this by default, and without
    # it a browser's own heuristic freshness window can keep serving a
    # pre-deploy copy of the page indefinitely - the failure mode a real
    # phone hit on a real deploy of this app.
    assert page.headers["cache-control"] == "no-cache"

    app_js = httpx.get(f"{stack}/static/app.js", timeout=10)
    assert app_js.status_code == 200
    assert app_js.headers["cache-control"] == "no-cache"
    assert httpx.get(f"{stack}/static/view.js", timeout=10).status_code == 200
    assert httpx.get(f"{stack}/static/app.css", timeout=10).status_code == 200
    vendor = httpx.get(f"{stack}/static/vendor/marked.min.js", timeout=10)
    assert vendor.status_code == 200

    # /kb and /kb/{path} serve the same merged document rather than a
    # separate page or a redirect, so a copied deep link is the link you land on.
    assert httpx.get(f"{stack}/kb", timeout=10).status_code == 200
    assert httpx.get(f"{stack}/kb/recipes/pasta.md", timeout=10).status_code == 200


def test_healthz_reports_the_outbound_mcp_catalog(stack):
    """Both Google servers present and dark, because this stack has no secrets.

    An outbound server whose credential is unset is dropped from the agent's
    toolset silently, so this field is the only difference between "the tools
    are gone" and "the tools were never configured". Three things are being
    pinned against the real image: that the key survives in the response at
    all, that a server with no credential reports WHICH variable it wants - an
    operator staring at a calendar that does nothing has nothing else to go on -
    and that the nested shape survives serialisation. See docs/decisions/0015.

    `missing` outranks every other state, so a stack with no secrets is also the
    case that proves nothing tried to probe Google on the way to answering.
    """
    health = httpx.get(f"{stack}/healthz", timeout=10).json()

    assert set(health["mcp_catalog"]) == {"calendar", "gmail"}
    for name, entry in health["mcp_catalog"].items():
        assert entry["state"] == "missing", f"{name}: {entry}"
        assert entry["missing"], f"{name}: state is missing but names no variable"
        assert all(v.startswith("MCP_") for v in entry["missing"]), f"{name}: {entry}"
        # Nothing was asked of Google, so nothing may be claimed about it.
        assert "refresh" not in entry, f"{name}: {entry}"


def test_the_outbound_mcp_servers_are_installed_and_pinned(stack):
    """The catalog names bare binaries, so PATH is where the pin has to hold.

    A missing binary is invisible until a turn actually calls a tool, and then
    it surfaces as an SDK subprocess failure rather than as anything naming the
    package. Same reasoning as test_bd_is_installed_and_pinned below.
    """
    assert "2.6.2" in app_exec("google-calendar-mcp", "version").stdout
    assert app_exec("gmail-mcp", "--help").returncode == 0


def test_bd_is_installed_and_pinned(stack):
    """For one more release, and only so the import can `bd export` the old
    volume ledgers (docs/decisions/0024). A drifted bd could migrate them
    forward on first read, which is the one write the import must never do."""
    out = app_exec("bd", "version").stdout

    assert "bd version" in out
    # Read the pin rather than restate it. Unpinned, a newer bd would write a
    # schema the old binary cannot reopen - and a hardcoded literal here is its
    # own drift, since it disagrees with the Dockerfile silently until someone
    # reads both. What matters is that the image ships what the Dockerfile says.
    pin = re.search(
        r"^ENV BEADS_VERSION=(\S+)",
        (REPO_ROOT / "Dockerfile").read_text(),
        re.MULTILINE,
    )
    assert pin, "Dockerfile no longer declares ENV BEADS_VERSION"
    assert pin.group(1) in out, (
        f"bd version drifted from the Dockerfile pin {pin.group(1)}: {out}"
    )


def test_bootstrap_skills_are_seeded_into_the_kb(stack):
    """Regression: bootstrap/ was absent from the image, so this never ran."""
    listing = app_exec("ls", "/mnt/kb/memory/skills/").stdout

    assert "lint" in listing
    assert "ingest" in listing
    assert "views" in listing


def test_a_skills_reference_subdirectory_survives_the_real_mount(stack):
    """`views` is the first skill to ship a references/ directory, so it is the
    first time _seed_tree creates a nested directory ON THE MOUNT rather than in
    tmp_path. A skill naming two references that do not exist looks like an
    agent ignoring an instruction, not like a seeding failure.
    """
    listing = app_exec("ls", "/mnt/kb/memory/skills/views/references/").stdout

    assert "backfilling.md" in listing
    assert "choosing-a-layout.md" in listing


def test_a_seeded_skill_is_still_evolvable_after_the_store_rewrites_it(stack):
    """Only the real store can answer this one, and it answered it differently
    than expected: **the store sorts frontmatter keys.** A skill shipped as
    `name` then `description` is stored `description` then `name`, which is why
    `shipped_source` in tests/test_seed_bootstrap.py writes them in that order -
    a detail that reads as arbitrary until you see this.

    That makes the ORDER in a bootstrap file cosmetic and the key SET the only
    load-bearing part: a third key is what locks a skill out of reflection
    forever. The guard compares the set, never the order, and this asserts
    that end to end against a stored file rather than reasoning about it. The
    fast tier cannot: its double only simulates the folded-block collapse, not
    the sort.
    """
    out = app_exec("python", "-c", SEEDED_SKILL_FRONTMATTER_SCRIPT, check=False)

    assert out.returncode == 0, f"the stored skill cannot be evolved: {out.stdout}"


def test_the_image_skill_overlay_is_seeded_and_can_be_appended_to(stack):
    """kb-curator ships in the image and cannot be edited, so its lessons need
    a file in the KB to land in. Seeding a stub rather than creating it on
    demand: the evolution guard refuses a Write to a path that does not exist,
    and the skill would otherwise read a missing file on every curation turn.

    Then the part only the real store can answer. The overlay's header is
    immutable under the bound, and TigerFS re-serialises markdown rather than
    round-tripping bytes - the same behaviour that once silently disabled
    bootstrap upgrades. If re-serialisation moved the header, the very first
    append reflection attempts would be refused as a body edit, in production,
    for a reason no unit test using tmp_path could ever reproduce.
    """
    overlay = app_exec("cat", "/mnt/kb/memory/skills/kb-curator/LEARNED.md").stdout

    assert "## Learned" in overlay

    out = app_exec("python", "-c", OVERLAY_APPEND_SCRIPT, check=False)
    assert out.returncode == 0, (
        f"appending to the stored overlay was refused: {out.stdout}"
    )


def test_seeded_skills_are_the_ledger_aware_versions(stack):
    """A stale copy in the KB would leave the skills telling the agent to run
    a `bd` that no longer reaches the ledger."""
    lint = app_exec("cat", "/mnt/kb/memory/skills/lint/SKILL.md").stdout

    assert "mcp__tasks__add" in lint
    assert "bd create" not in lint


def test_the_workspace_guide_is_seeded(stack):
    assert "AGENT_GUIDE.md" in app_exec("ls", "/mnt/kb/memory/").stdout


def test_the_ledger_is_tables_beside_the_wiki_not_in_it(tasks_ready):
    """In `public`, never `tigerfs`: the restricted mount role is granted the
    whole `tigerfs` schema, so a table there would be on the mount."""
    out = app_exec(
        "python",
        "-c",
        "import asyncio,os,asyncpg\n"
        "async def main():\n"
        "    c = await asyncpg.connect(os.environ['KB_DATABASE_URL'])\n"
        "    rows = await c.fetch(\"SELECT table_schema||'.'||table_name AS t FROM "
        "information_schema.tables WHERE table_name LIKE 'task%' ORDER BY 1\")\n"
        "    print(sorted(r['t'] for r in rows))\n"
        "asyncio.run(main())",
    ).stdout
    for table in kb.LEDGER_TABLES:
        assert f"public.{table}" in out, out
    assert "tigerfs." not in out, out
    # And no new user gets a bd ledger any more.
    assert (
        ".beads" not in app_exec("ls", "-a", f"/work/{USER_SLUG}", check=False).stdout
    )


def test_the_tasks_tab_reads_a_task_filed_through_the_real_ledger(tasks_ready):
    """`GET /api/tasks` replaced `memory/backlog.md` (docs/decisions/0024).
    A task filed the way the app files one is listed, opens in full with its
    note, and the retired page is not on the mount."""
    task_id = ledger(
        "create_bead",
        "smoke",
        "smoke tasks tab",
        "its description",
        priority=1,
        labels=["smoke-tab"],
    )
    assert task_id
    try:
        assert ledger("note_bead", "smoke", task_id, "a note")
        listed = httpx.get(
            f"{tasks_ready}/api/tasks",
            params={"label": "smoke-tab", "status": "all"},
            timeout=10,
        )
        assert listed.status_code == 200, listed.text
        body = listed.json()
        assert [t["id"] for t in body["tasks"]] == [task_id]
        assert "import" in body["ledger"]
        assert body["shown"] + sum(h["count"] for h in body["hidden"]) == body["total"]

        detail = httpx.get(f"{tasks_ready}/api/tasks/{task_id}", timeout=10).json()
        assert detail["task"]["description"] == "its description"
        assert [n["body"] for n in detail["task"]["notes"]] == ["a note"]
    finally:
        ledger("update_task", task_id, status="closed", reason="smoke cleanup")

    # Nothing writes the page any more, so put one there: the deletion has to
    # work through FUSE on a body TigerFS stored and served back, not just on
    # a plain directory as the fast tier checks it.
    app_exec("python", "-c", RETIRE_BACKLOG_SCRIPT)
    assert "backlog.md" not in app_exec("ls", "/mnt/kb/memory/").stdout


RETIRE_BACKLOG_SCRIPT = """
from pathlib import Path
from app import kb
p = Path('/mnt/kb/memory/backlog.md')
p.write_text('# Backlog\\n\\nGenerated from the bead graph after each turn. '
             'Do not edit by hand -\\nit is overwritten.\\n\\n## Open\\n')
assert p.exists()
assert kb.retire_backlog_page() is True, p.read_text()
"""


def test_the_old_evolution_log_is_imported_then_removed(tasks_ready):
    """`memory/evolution.md` became `public.skill_log` (the Skills-view
    amendment in docs/decisions/0008). Nothing in a fresh stack writes the old
    page, so this puts one on the real mount first: the import has to read a
    body TigerFS stored and served back, insert through the real pool, and
    unlink through FUSE - and a second copy, as a Revert to an old savepoint
    would restore, has to go without its entries being inserted again.

    The same script covers what only the real table can say about the
    import's other rules: an entry is skipped by the unique index on its
    hash, computed from text the store served back, so a page an older image
    wrote after a rollback gives only what it added; an entry names its
    skill; and a change record on the volume becomes a `change` row (and an
    `undo` row) through the real `unnest` insert, in place of its old entry,
    on every later import too."""
    out = app_exec("python", "-c", IMPORT_EVOLUTION_SCRIPT, check=False)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "IMPORT OK" in out.stdout
    assert "evolution.md" not in app_exec("ls", "/mnt/kb/memory/").stdout


def test_the_skills_view_reads_a_change_logged_through_the_real_table(tasks_ready):
    """`GET /api/skills` is what the Skills view draws. A change logged the
    way a reflection logs one is in it, narrows by skill, and reads as rolled
    back once a Revert has marked its savepoint."""
    marker = f"smoke-{uuid.uuid4().hex[:12]}"
    savepoint = f"reflect-{marker}"
    try:
        assert ledger(
            "log_skill_entry",
            "change",
            skill="lint",
            summary=f"lint: {marker}",
            trigger="container tier",
            savepoint=savepoint,
            change_id=marker,
        )
        body = httpx.get(f"{tasks_ready}/api/skills", timeout=10).json()
        assert body["log"] is not None, body
        (row,) = [r for r in body["log"] if r["change_id"] == marker]
        assert (row["kind"], row["skill"], row["state"]) == ("change", "lint", "live")
        # The whole history hides nothing, so it carries no such count.
        assert "log_unattributed" not in body
        # No record on the volume for a row written by hand, so no button.
        assert row["undoable"] is False
        assert body["log_total"] >= 1
        assert any(s["name"] == "lint" for s in body["skills"])

        assert ledger("mark_skill_log_rolled_back", [savepoint]) == 1
        one = httpx.get(
            f"{tasks_ready}/api/skills", params={"skill": "lint"}, timeout=10
        ).json()
        assert {r["skill"] for r in one["log"]} == {"lint"}
        # Counted by the real query: old entries on no skill's page.
        assert isinstance(one["log_unattributed"], int)
        (row,) = [r for r in one["log"] if r["change_id"] == marker]
        assert row["state"] == "rolled_back"
    finally:
        app_exec("python", "-c", DELETE_SKILL_LOG_SCRIPT, marker, check=False)

    page = httpx.get(f"{tasks_ready}/skills/lint", timeout=10)
    assert page.status_code == 200
    assert "/static/skills.js" in page.text


def test_a_skills_files_are_listed_from_the_real_mount(stack):
    """The Skills view is where a skill's files are read (the amendment in
    docs/decisions/0018). The fast tier feeds `evolve.skill_files` a list of
    paths; only this proves the list the store really returns has the shape
    it matches on - a seeded skill's two references, nested one directory
    down, with the paths the wiki's own file route then opens."""
    body = httpx.get(f"{stack}/api/skills", params={"skill": "views"}, timeout=10)
    assert body.status_code == 200, body.text
    page = body.json()
    assert page["files"] is not None, page.get("files_error")
    files = {(f["tier"], f["file"]): f for f in page["files"]}
    assert files["kb", "SKILL.md"]["inline"] == "instructions"
    references = sorted(f for t, f in files if f.startswith("references/"))
    assert references == [
        "references/backfilling.md",
        "references/choosing-a-layout.md",
    ]
    for entry in page["files"]:
        assert entry["editable"] is True
        opened = httpx.get(
            f"{stack}/api/kb/file", params={"path": entry["kb_path"]}, timeout=10
        )
        assert opened.status_code == 200, entry
        assert opened.json()["content"].strip()

    # One file of a skill has its own address, served as the page.
    deep = httpx.get(f"{stack}/skills/views/references/backfilling.md", timeout=10)
    assert deep.status_code == 200
    assert "/static/skills.js" in deep.text


def test_the_built_in_skill_is_read_through_its_own_route(stack):
    """`kb-curator`'s instructions are on the image's disk and in no wiki
    route. Its page is two tiers: those, and the wiki's `LEARNED.md`."""
    page = httpx.get(
        f"{stack}/api/skills", params={"skill": "kb-curator"}, timeout=10
    ).json()
    files = {(f["tier"], f["file"]): f for f in page["files"]}
    assert files["image", "SKILL.md"]["inline"] == "instructions"
    assert files["image", "SKILL.md"]["editable"] is False
    assert files["kb", "LEARNED.md"]["inline"] == "lessons"
    assert files["kb", "LEARNED.md"]["editable"] is True

    source = httpx.get(
        f"{stack}/api/skills/source",
        params={"skill": "kb-curator", "file": "SKILL.md"},
        timeout=10,
    )
    assert source.status_code == 200, source.text
    assert "TigerFS" in source.json()["content"]
    assert not source.json()["content"].startswith("---")
    for entry in page["files"]:
        if entry["tier"] == "image":
            got = httpx.get(
                f"{stack}/api/skills/source",
                params={"skill": "kb-curator", "file": entry["file"]},
                timeout=10,
            )
            assert got.status_code == 200, entry

    def status(skill, file):
        return httpx.get(
            f"{stack}/api/skills/source",
            params={"skill": skill, "file": file},
            timeout=10,
        ).status_code

    assert status("kb-curator", "../../app/config.py") == 400
    assert status("kb-curator", "/etc/passwd") == 400
    assert status("views", "SKILL.md") == 404


def test_the_tree_and_root_index_leave_the_skill_folders_to_the_skills_view(stack):
    """And everything they leave out is listed there: the same completeness
    the fast tier holds, against the paths the real store returns."""
    listing = httpx.get(f"{stack}/api/kb/files", timeout=10).json()
    tree = listing["tree"]["wiki"] + listing["tree"]["outside"]
    assert len(tree) == len(set(tree))
    hidden = sorted(set(listing["files"]) - set(tree))
    assert "AGENT_GUIDE.md" in hidden, "the guide has its own button"
    hidden.remove("AGENT_GUIDE.md")
    assert hidden, "the seeded skills should be in the listing"
    assert all(p.startswith(("skills/", "retired-skills/")) for p in hidden)
    assert not any(p.startswith(("skills/", "retired-skills/")) for p in tree)
    # The seeded wiki is the pane's top level; nothing of it is "outside".
    assert listing["tree"]["wiki"]
    assert all(p.startswith("wiki/") for p in listing["tree"]["wiki"])
    assert not any(p.startswith("wiki/") for p in listing["tree"]["outside"])

    root = httpx.get(f"{stack}/api/kb/dir", params={"path": ""}, timeout=10).json()
    names = {d["name"] for d in root["dirs"]}
    assert "wiki" in names
    assert not names & {"skills", "retired-skills"}

    top = httpx.get(f"{stack}/api/skills", timeout=10).json()
    assert top["loose_files"] is not None, top.get("files_error")
    seen = [f["path"] for f in top["loose_files"]]
    assert "skills/GUIDE.md" in seen
    for name in sorted({s["name"] for s in top["skills"]}):
        page = httpx.get(
            f"{stack}/api/skills", params={"skill": name}, timeout=10
        ).json()
        seen += [f["kb_path"] for f in page["files"] if f["kb_path"]]
    # At least everything hidden when the tree was listed: other tests add
    # and remove skills while this runs, so it is a subset and not equality.
    current = set(httpx.get(f"{stack}/api/kb/files", timeout=10).json()["files"])
    assert set(hidden) & current <= set(seen)


IMPORT_EVOLUTION_SCRIPT = """
import asyncio, uuid
from pathlib import Path
from app import evolve, kb

PAGE = Path('/mnt/kb/memory/evolution.md')
HEADER = ('# Evolution log\\n\\nEvery change the agent has made to its own '
          'skills, newest first. Written by the application, not by the agent. '
          'See docs/decisions/0008.\\n')
NEWER = ('\\n## reflect-smokenew\\n\\nTriggered by: manual\\n\\n'
         '- lint: smoke newer\\n')
OLDER = ('\\n## reflect-smokeold\\n\\nTriggered by: signal kb-1\\n\\n'
         '- lint: smoke older\\n')
ROLLBACK = ('\\n## reflect-smokerollback\\n\\nTriggered by: manual\\n\\n'
            '- ingest: smoke rollback\\n')
TWO = ('\\n## reflect-smoketwo\\n\\nTriggered by: manual\\n\\n'
       '- ingest: smoke two\\n- lint: smoke two\\n')
A, B = uuid.uuid4().hex, uuid.uuid4().hex


def recorded(change_id, reflection):
    return ('\\n## reflect-' + reflection + '\\n\\nTriggered by: manual\\n\\n'
            '- lint: smoke record (`/mnt/kb/memory/skills/lint/SKILL.md`) - '
            'change `' + change_id + '`\\n')


UNDONE = ('\\n## undone: lint (2026-12-26)\\n\\nLaura undid change `' + B
          + '` - lint: smoke record. The skill is back as it was.\\n')


def record(change_id, reflection, **more):
    return {'id': change_id, 'skill': 'lint', 'summary': 'lint: smoke record',
            'reflection_id': reflection, 'trigger': 'manual',
            'saved_at': 1797000000.0, 'files': []} | more


async def ours():
    found = await kb.list_skill_log()
    return [r for r in found['rows'] if r['change_id'] in (A, B)]


async def legacy():
    found = await kb.list_skill_log()
    return [r for r in found['rows'] if r['kind'] == 'legacy']


async def main():
    await kb.ensure_ledger()
    pool = await kb.pool()
    # This test owns the import: start from "never imported".
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM public.skill_log_imports")
        await conn.execute("DELETE FROM public.skill_log WHERE kind = 'legacy'")
    try:
        # A household's own page of that name is not the app's.
        PAGE.write_text('# Evolution\\n\\nHow the garden changed.\\n')
        assert await evolve.import_evolution_log() == 'foreign'
        assert PAGE.exists()
        PAGE.unlink()

        PAGE.write_text(HEADER + NEWER + OLDER)
        assert PAGE.exists()
        status = await evolve.import_evolution_log()
        assert status == 'imported', (status, PAGE.read_text())
        assert not PAGE.exists()
        rows = await legacy()
        summaries = [r['summary'] for r in rows]
        assert summaries == ['reflect-smokenew', 'reflect-smokeold'], rows
        assert rows[0]['trigger'] == 'manual'
        assert rows[1]['savepoint'] == 'reflect-smokeold'
        assert 'smoke older' in rows[1]['body']

        # What a Revert to an old savepoint brings back: deleted, not re-read.
        PAGE.write_text(HEADER + OLDER)
        assert await evolve.import_evolution_log() == 'already'
        assert not PAGE.exists()
        assert len(await legacy()) == 2
        # Each entry names its one skill, so a skill's own page shows it.
        assert {r['skill'] for r in await legacy()} == {'lint'}
        assert await kb.count_unattributed_skill_log() == 0

        # A page an older image wrote after a rollback: the file name has
        # been imported before, and one of its two entries has not.
        PAGE.write_text(HEADER + ROLLBACK + OLDER)
        assert await evolve.import_evolution_log() == 'imported'
        assert not PAGE.exists()
        rows = await legacy()
        assert [r['summary'] for r in rows] == [
            'reflect-smokerollback', 'reflect-smokenew', 'reflect-smokeold'], rows
        assert rows[0]['skill'] == 'ingest'

        # Change records from before the Skills view: one live, one undone.
        assert evolve.save_change(record(A, 'smokea'))
        assert evolve.save_change(
            record(B, 'smokeb', undone_at=1797100000.0, undone_by='Laura'))
        page = (HEADER + UNDONE + recorded(B, 'smokeb') + recorded(A, 'smokea')
                + TWO + OLDER)
        PAGE.write_text(page)
        assert await evolve.import_evolution_log() == 'imported'
        assert not PAGE.exists()
        got = sorted((r['kind'], r['savepoint'], r['by'], r['skill'])
                     for r in await ours())
        assert got == [('change', 'reflect-smokea', None, 'lint'),
                       ('change', 'reflect-smokeb', None, 'lint'),
                       ('undo', None, 'Laura', 'lint')], got
        assert all(r['at'].startswith('2026-12-1') for r in await ours())
        # One change is one row: the entries those records cover are not
        # kept beside them, and the one about two skills names neither.
        summaries = sorted(r['summary'] for r in await legacy())
        assert summaries == ['reflect-smokenew', 'reflect-smokeold',
                             'reflect-smokerollback', 'reflect-smoketwo'], summaries
        assert await kb.count_unattributed_skill_log() == 1
        history = await evolve.skill_history(skill='lint')
        assert history['unattributed'] == 1
        states = sorted((r['kind'], r['state'], r['undoable'], r.get('unlogged'))
                        for r in history['rows'] if r['change_id'] in (A, B))
        assert states == [('change', 'live', True, None),
                          ('change', 'undone', False, None),
                          ('undo', 'undo', False, None)], states
        # A row, so a Revert of that reflection can mark it.
        assert await kb.mark_skill_log_rolled_back(['reflect-smokea']) == 1

        # The same page again once the records have aged off the volume:
        # nothing new, and the covered entries still do not come back.
        for change_id in (A, B):
            (evolve._changes_dir() / (change_id + '.json')).unlink()
        PAGE.write_text(page)
        assert await evolve.import_evolution_log() == 'already'
        assert not PAGE.exists()
        assert len(await legacy()) == 4
        assert len(await ours()) == 3
    finally:
        PAGE.unlink(missing_ok=True)
        for change_id in (A, B):
            (evolve._changes_dir() / (change_id + '.json')).unlink(missing_ok=True)
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM public.skill_log WHERE kind = 'legacy'")
            await conn.execute(
                'DELETE FROM public.skill_log WHERE change_id = ANY($1::text[])',
                [A, B],
            )
        await kb.close_pool()
    print('IMPORT OK')


asyncio.run(main())
"""


DELETE_SKILL_LOG_SCRIPT = """
import asyncio, sys
from app import kb


async def main():
    pool = await kb.pool()
    async with pool.acquire() as conn:
        await conn.execute(
            'DELETE FROM public.skill_log WHERE change_id = $1', sys.argv[1]
        )
    await kb.close_pool()


asyncio.run(main())
"""


PROBE_WRITE_SCRIPT = """
from pathlib import Path
p = Path('/mnt/kb/memory/container-probe')
p.mkdir(parents=True, exist_ok=True)
(p / 'target-check.md').write_text('# probe\\n')
"""


def test_the_path_the_ui_would_open_is_the_path_the_api_accepts(stack):
    """Gates `interact.describe_tool_target` against a real TigerFS table.

    Everything else about the three-pane UI's "follow the agent's write"
    feature is unit-tested against an assumption: that /api/kb/files and
    /api/kb/file are rooted at $KB_MOUNT/memory, not $KB_MOUNT. That is only
    provable against a real mount, and this pins the actual contract so a
    future change to the recursive CTE's root cannot silently reintroduce a
    404 on every file the agent writes. Starts no turn.
    """
    app_exec("python", "-c", PROBE_WRITE_SCRIPT)

    files = httpx.get(f"{stack}/api/kb/files", timeout=10).json()["files"]
    expected_path = "container-probe/target-check.md"
    assert expected_path in files

    content = httpx.get(
        f"{stack}/api/kb/file", params={"path": expected_path}, timeout=10
    ).json()["content"]
    assert content == "# probe\n"

    target = interact.describe_tool_target(
        "Write", {"file_path": f"/mnt/kb/memory/{expected_path}"}
    )
    assert target == {"kind": "kb", "path": expected_path}


# The measurement that gates directory views (docs/decisions/0018). Writes a
# VIEW.md through the real mount, rewrites a neighbour, and reports what the
# backing table actually holds - `headers` as the store re-serialised it, not
# as we wrote it. Everything the feature does with a spec depends on the answer.
VIEW_SPEC_PROBE = """
import asyncio, json
from pathlib import Path
import asyncpg
from app.config import config

SPEC = '''---
view:
  v: 1
  layout: table
  fields: [cuisine, time, serves]
  labels: {time: "Cook time"}
  group_by: cuisine
  counts: true
  coercions: {draft: no, ready: yes, duration: 1:30}
page:
  header: [cuisine, time]
---
How this directory is displayed.
'''

d = Path('/mnt/kb/memory/view-probe')
d.mkdir(parents=True, exist_ok=True)
(d / 'VIEW.md').write_text(SPEC)
(d / 'GUIDE.md').write_text('# view-probe\\n\\nOriginal prose.\\n')

QUERY = '''
WITH RECURSIVE paths AS (
    SELECT id, filetype, filename AS path
    FROM   tigerfs.memory WHERE parent_id IS NULL
    UNION ALL
    SELECT m.id, m.filetype, p.path || '/' || m.filename
    FROM   tigerfs.memory m JOIN paths p ON m.parent_id = p.id
)
SELECT m.title, m.headers, m.body
FROM   paths JOIN tigerfs.memory m ON m.id = paths.id
WHERE  paths.path = $1
'''

async def read(pool, path):
    row = await pool.fetchrow(QUERY, path)
    if row is None:
        return None
    headers = row['headers']
    # asyncpg hands jsonb back as text unless a codec is registered - the
    # production reader has to do this too.
    if isinstance(headers, (str, bytes)):
        headers = json.loads(headers)
    return {'title': row['title'], 'headers': headers, 'body': row['body']}

async def main():
    pool = await asyncpg.create_pool(config.kb_database_url)
    before = await read(pool, 'view-probe/VIEW.md')
    # Rewrite the neighbour the way an agent revising prose would.
    (d / 'GUIDE.md').write_text('# view-probe\\n\\nRewritten prose.\\n')
    after = await read(pool, 'view-probe/VIEW.md')
    print(json.dumps({'before': before, 'after': after}))
    await pool.close()

asyncio.run(main())
"""


@pytest.fixture(scope="session")
def view_spec_probe(stack):
    """Run the VIEW.md round-trip probe once and hand back what it measured."""
    out = app_exec("python", "-c", VIEW_SPEC_PROBE).stdout
    last = [line for line in out.splitlines() if line.startswith("{")][-1]
    return json.loads(last)


def test_a_view_spec_survives_the_store(view_spec_probe):
    """Gates the whole feature: is nested frontmatter readable back intact?

    TigerFS is a markdown workspace - it parses documents and re-serialises
    them, which is why app/agent.py tracks two hashes per bootstrap file and
    why tests/test_seed_bootstrap.py deliberately fakes a store that does not
    round-trip. A view spec is nested and *ordered*: `fields` is a sequence
    whose order is the column order. If the store reorders or flattens it, the
    spec has to move to a VIEW.json parsed with stdlib json instead, and this
    test is what tells us which world we are in.
    """
    spec = view_spec_probe["before"]
    assert spec is not None, "VIEW.md did not read back from the backing table"

    headers = spec["headers"]
    assert "view" in headers, headers
    view = headers["view"]

    assert view["layout"] == "table"
    # The load-bearing assertion. A mapping may be reordered harmlessly; a
    # sequence may not, because this one *is* the column order.
    assert view["fields"] == ["cuisine", "time", "serves"], view["fields"]
    assert view["labels"] == {"time": "Cook time"}
    assert headers["page"]["header"] == ["cuisine", "time"]


def test_rewriting_a_neighbour_does_not_erase_the_spec(view_spec_probe):
    """Why the spec is its own file rather than a key in GUIDE.md.

    The `headers` JSONB column is full-replace on every write: omitting a key
    removes it. A `view:` block living in GUIDE.md's frontmatter would
    therefore be destroyed, silently, by any turn that rewrites that file's
    prose without repeating the block - the same shape of data loss as
    test_appending_to_a_kb_file_still_destroys_it. VIEW.md cannot lose the
    spec that way, because the whole file is the spec.
    """
    assert view_spec_probe["after"] == view_spec_probe["before"]


def test_the_store_speaks_yaml_1_2_and_does_not_coerce(view_spec_probe):
    """Measured, because the answer decided what the reference doc must warn about.

    YAML 1.1 reads `no`/`yes` as booleans and `1:30` as sexagesimal 90, and a
    spec-authoring guide written on that assumption would have told the agent
    to quote values that need no quoting. The store does not do it: all three
    come back as the text that was written, which is YAML 1.2 behaviour. So
    skills/kb-curator/references/directory-views.md documents no coercion
    footguns - and this test is what stops that claim going stale silently if
    a TigerFS upgrade changes dialect.
    """
    coercions = view_spec_probe["before"]["headers"]["view"]["coercions"]

    assert coercions == {"draft": "no", "ready": "yes", "duration": "1:30"}, coercions


DIR_PROBE_SCRIPT = """
from pathlib import Path

root = Path('/mnt/kb/memory/dir-probe')
(root / 'nested').mkdir(parents=True, exist_ok=True)
(root / 'VIEW.md').write_text('''---
view:
  layout: table
  fields: [cuisine]
  sort: [-cuisine]
page:
  header: [cuisine]
---
The recipes view.
''')
(root / 'GUIDE.md').write_text('# dir-probe\\n\\nHow to write one of these.\\n')
(root / 'a.md').write_text('---\\ncuisine: italian\\n---\\n# Ragu\\n\\nSlow.\\n')
(root / 'b.md').write_text('---\\ncuisine: french\\n---\\n# Cassoulet\\n\\nSlower.\\n')
(root / 'nested' / 'c.md').write_text('# Nested\\n')

# A name carrying both LIKE wildcards. The parent_id join makes this a
# non-event; a path-prefix query would need them escaped and would quietly
# match the wrong rows if they were not.
bad = Path('/mnt/kb/memory/bad-spec')
bad.mkdir(parents=True, exist_ok=True)
(bad / 'VIEW.md').write_text('''---
view:
  layout: kanban
  colums: [a]
  fields: [x]
page:
  headers: [x]
---
A spec with three mistakes in it.
''')
(bad / 'p.md').write_text('# Present\\n')

odd = Path('/mnt/kb/memory/dir_probe%odd')
odd.mkdir(parents=True, exist_ok=True)
(odd / 'd.md').write_text('# Only child\\n')
print('written')
"""


FILETYPE_PROBE = """
import asyncio, asyncpg
from app.config import config

async def main():
    pool = await asyncpg.create_pool(config.kb_database_url)
    rows = await pool.fetch('SELECT DISTINCT filetype FROM tigerfs.memory')
    print(sorted(r['filetype'] for r in rows))
    await pool.close()

asyncio.run(main())
"""


@pytest.fixture(scope="session")
def dir_probe(stack):
    app_exec("python", "-c", DIR_PROBE_SCRIPT)
    return stack


def test_the_directory_endpoint_returns_only_direct_children(dir_probe):
    """Entries are this directory's own files - not its subdirectories' files,
    and not the two files that describe the directory rather than sit in it."""
    body = httpx.get(
        f"{dir_probe}/api/kb/dir", params={"path": "dir-probe"}, timeout=10
    ).json()

    entries = [e for g in body["groups"] for e in g["entries"]]
    assert [e["name"] for e in entries] == ["Ragu", "Cassoulet"] or [
        e["title"] for e in entries
    ] == ["Ragu", "Cassoulet"], entries
    assert all("nested" not in e["path"] for e in entries), entries


def test_the_directory_endpoint_reads_the_spec_and_the_guide(dir_probe):
    """Both arrive in the same query as the entries - VIEW.md and GUIDE.md are
    children of the directory like any other file, so neither costs a lookup."""
    body = httpx.get(
        f"{dir_probe}/api/kb/dir", params={"path": "dir-probe"}, timeout=10
    ).json()

    assert body["view"]["layout"] == "table"
    assert body["view"]["fields"] == ["cuisine"]
    assert body["page"]["header"] == ["cuisine"]
    assert body["view_source_path"] == "dir-probe/VIEW.md"
    assert body["warnings"] == []
    assert "How to write one of these." in body["guide"]["content"]


def test_frontmatter_reaches_the_entries_as_structured_fields(dir_probe):
    """The whole reason there is no YAML parser in this app: TigerFS already
    parsed it, and `headers` comes back as data rather than as text."""
    body = httpx.get(
        f"{dir_probe}/api/kb/dir", params={"path": "dir-probe"}, timeout=10
    ).json()

    cuisines = [
        e["fields"].get("cuisine") for g in body["groups"] for e in g["entries"]
    ]
    assert sorted(cuisines) == ["french", "italian"], cuisines


def test_a_directory_name_holding_like_wildcards_returns_only_its_own_children(
    dir_probe,
):
    """`_` and `%` are wildcards to LIKE and nothing at all to a parent_id
    join. This test is what stops someone reintroducing the prefix query."""
    body = httpx.get(
        f"{dir_probe}/api/kb/dir", params={"path": "dir_probe%odd"}, timeout=10
    ).json()

    entries = [e for g in body["groups"] for e in g["entries"]]
    assert len(entries) == 1, entries
    assert entries[0]["path"] == "dir_probe%odd/d.md"


def test_subdirectories_are_listed_so_a_folder_never_reports_itself_empty(
    dir_probe,
):
    """`wiki/` holds one GUIDE.md and its subdirectories. Without `dirs` its
    index rendered "Nothing here yet." over a `recipes/` the reader could see
    in the tree beside it - the same lie as a filter, reached by omission.
    """
    body = httpx.get(
        f"{dir_probe}/api/kb/dir", params={"path": "wiki"}, timeout=10
    ).json()

    names = ["ideas", "questions", "recipes"]
    assert [d["name"] for d in body["dirs"]] == names
    assert [d["path"] for d in body["dirs"]] == [f"wiki/{n}" for n in names]
    assert [e["path"] for g in body["groups"] for e in g["entries"]] == []


def test_a_missing_directory_is_a_404_not_an_empty_index(dir_probe):
    """A typo'd deep link should say so rather than render a convincing,
    entirely empty page."""
    res = httpx.get(
        f"{dir_probe}/api/kb/dir", params={"path": "no-such-directory"}, timeout=10
    )

    assert res.status_code == 404, res.text


def test_the_spec_route_answers_without_reading_the_children(dir_probe):
    """What a *file* view uses for its header chips. Same spec, one row."""
    body = httpx.get(
        f"{dir_probe}/api/kb/spec", params={"path": "dir-probe"}, timeout=10
    ).json()

    assert body["page"]["header"] == ["cuisine"]
    assert body["view_source_path"] == "dir-probe/VIEW.md"


def test_a_directory_with_no_spec_still_renders_the_defaults(dir_probe):
    """`view` is never null: a directory without a VIEW.md gets a usable
    default view, and the absence is reported by view_source_path alone."""
    body = httpx.get(
        f"{dir_probe}/api/kb/dir", params={"path": "dir-probe/nested"}, timeout=10
    ).json()

    assert body["view"]["layout"] == "list"
    assert body["view_source_path"] is None
    assert [e["path"] for g in body["groups"] for e in g["entries"]] == [
        "dir-probe/nested/c.md"
    ]


def test_reading_a_file_returns_its_frontmatter_too(dir_probe):
    """Regression: `fields` is what lets a file opened by DEEP LINK draw the
    header its directory asked for.

    Without it the renderer cannot tell "no value" from "not told", so it
    printed the spec's empty-value labels - "Unfiled", "not timed yet" - over
    data it had simply never been given. Caught in a browser, not by a unit
    test, because both halves looked correct on their own.
    """
    body = httpx.get(
        f"{dir_probe}/api/kb/file", params={"path": "dir-probe/a.md"}, timeout=10
    ).json()

    assert body["fields"]["cuisine"] == "italian"
    assert body["content"].startswith("# Ragu")


def test_a_malformed_spec_warns_and_still_lists_the_entries(dir_probe):
    """The failure mode that matters: a spec is written by an agent and read by
    someone who did not write it, so a mistake has to cost a warning and not
    the page."""
    body = httpx.get(
        f"{dir_probe}/api/kb/dir", params={"path": "bad-spec"}, timeout=10
    ).json()

    joined = " ".join(body["warnings"])
    assert "kanban" in joined, body["warnings"]
    assert "view.colums" in joined, body["warnings"]
    assert "page.headers" in joined, body["warnings"]
    assert body["view"]["layout"] == "list"
    assert [e["path"] for g in body["groups"] for e in g["entries"]] == [
        "bad-spec/p.md"
    ]


def test_the_seeded_recipes_view_renders_through_the_real_store(dir_probe):
    """The bootstrap fixture is the feature's first-boot demo, and it is only
    a demo if nested frontmatter survives seeding into a live workspace."""
    body = httpx.get(
        f"{dir_probe}/api/kb/dir", params={"path": "wiki/recipes"}, timeout=10
    ).json()

    assert body["view"]["layout"] == "table"
    assert body["view"]["fields"] == ["cuisine", "time", "serves"]
    assert [g["key"] for g in body["groups"]] == ["italian", "vegetarian"]
    assert body["warnings"] == []


def test_a_directory_row_is_filetype_directory_not_dir(dir_probe):
    """Pins a value the TigerFS reference gets wrong.

    That reference documents `filetype` as `'dir'` for directories. The live
    table says `'directory'`, and the difference is not cosmetic: a children
    query filtering on the documented value matches nothing, which renders as
    an empty workspace rather than as an error. Measured here so a change on
    either side is a test failure and not a blank wiki.
    """
    out = app_exec("python", "-c", FILETYPE_PROBE).stdout

    assert "directory" in out, out
    assert kb.DIRECTORY_FILETYPE in out, out


def test_the_existing_listing_and_read_survive_the_cte_rewrite(dir_probe):
    """`_PATHS_CTE` lost `body` and gained a depth bound in the same change
    that added the directory queries; these are the two callers it already had."""
    files = httpx.get(f"{dir_probe}/api/kb/files", timeout=10).json()["files"]
    assert "dir-probe/a.md" in files

    content = httpx.get(
        f"{dir_probe}/api/kb/file", params={"path": "dir-probe/nested/c.md"}, timeout=10
    ).json()["content"]
    assert content == "# Nested\n"


APPEND_PROBE = """
from pathlib import Path
p = Path('/mnt/kb/memory/.append-probe.md')
p.write_text('hello world\\n')
with open(p, 'a') as f:
    f.write('appended\\n')
data = p.read_bytes()
p.unlink()
print(repr(data))
assert b'\\x00' in data, 'APPEND IS SAFE NOW - see the test for what to change'
assert b'hello' not in data
"""


def test_appending_to_a_kb_file_still_destroys_it(stack):
    """Pins a live data-loss hazard, and will fail loudly once it is fixed.

    Writing at a non-zero offset on the mount does not preserve what was
    already there: the prior bytes become NULs. This destroyed a user's
    memory/CLAUDE.md - an agent hit a file-tool error, fell back to a shell
    append, and turned 233 bytes of personal notes into 233 zeroes.

    The defence is instructional (the system prompt and the kb-curator
    reference both forbid appending), so this test is what tells us whether
    that instruction is still needed. If it fails, appending has become safe:
    relax the warnings and delete this test.
    """
    out = app_exec("python", "-c", APPEND_PROBE).stdout

    assert "\\x00" in out, out


def test_a_revert_files_a_signal_bead(tasks_ready):
    """Stage 2's core path, exercised without spending a model call.

    Drives signals.on_revert directly with a fabricated turn. The live tier
    covers the real button; this covers the mechanism, which is what breaks.
    """
    before = ledger_ids(label="signal")

    app_exec(
        "python",
        "-c",
        "import asyncio;from app import signals;from app.turns import Turn;"
        "t=Turn(id='sig-smoke', user_email='dev@localhost');"
        "t.prompt='add a page about oolong';t.skills={'kb-curator'};"
        "t.savepoint='turn-sig-smoke';"
        "print(asyncio.run(signals.on_revert(t,'dev_localhost',"
        "' memory/wiki/tea.md | 2 +-')))",
    )

    filed = [t for t in ledger("list_beads", label="signal") if t["id"] not in before]
    assert filed, "a revert filed no signal"
    bead = filed[0]
    try:
        assert "revert" in bead["labels"]
        # Evidence, not work: born deferred, never in the ready list.
        assert bead["status"] == "deferred"
        assert bead["id"] not in ledger_ids(ready=True)
        assert bead["filed_by"] == "dev_localhost"
        # Attribution and context both have to survive into the task.
        assert "kb-curator" in bead["description"]
        assert "oolong" in bead["description"]
        assert "tea.md" in bead["description"]
    finally:
        ledger("update_task", bead["id"], status="closed", reason="smoke cleanup")


def test_repeated_identical_failures_do_not_flood_the_ledger(tasks_ready):
    """A missing allowlist entry would otherwise file one signal every turn."""
    snippet = (
        "import asyncio;from app import signals;from app.turns import Turn;"
        "from app.turns import TurnState;"
        "t=Turn(id='dup-smoke', user_email='dev@localhost');"
        "t.prompt='x';t.permission_denials=['Bash'];"
        "t.state=TurnState.DONE;"
        "asyncio.run(signals.record_turn(t,'dev_localhost'))"
    )
    before = ledger_ids(label="signal")
    app_exec("python", "-c", snippet)
    app_exec("python", "-c", snippet)

    filed = ledger_ids(label="signal") - before
    try:
        assert len(filed) == 1, f"expected one deduped signal, got {len(filed)}"
    finally:
        for task_id in filed:
            ledger("update_task", task_id, status="closed", reason="smoke cleanup")


def test_the_skill_ledger_records_every_turn_not_just_bad_ones(stack):
    """Without the denominator, a per-skill revert count means nothing."""
    app_exec("python", "-c", LEDGER_SCRIPT)

    summary = httpx.get(f"{stack}/api/signals", timeout=10).json()
    assert summary["totals"]["turns"] >= 2
    assert any(s["skill"] == "lint" for s in summary["skills"])


def test_the_shipped_manifest_is_in_the_image(stack):
    """The reconciler reads this path from inside the container.

    A missing COPY is exactly the kind of silence this tier exists for: the
    manifest would be unreadable, reconcile_shipped would close nothing, and
    every log line and health check would look completely normal.
    """
    app_exec(
        "python",
        "-c",
        "from app import kb;assert kb.SHIPPED_MANIFEST.is_file(), kb.SHIPPED_MANIFEST",
    )


def test_a_shipped_bead_is_closed_once_by_the_image_that_shipped_it(tasks_ready):
    """The return path for an idea the agent had about its own image.

    Nothing else closes these tasks: the agent cannot, and no human step runs
    at deploy time. See docs/decisions/0010.
    """
    task_id = ledger("create_bead", "smoke", "smoke shipped task", priority=3)
    script = (
        "import asyncio,json,pathlib;from app import kb;"
        "m=pathlib.Path('/tmp/shipped.jsonl');"
        f"m.write_text(json.dumps({{'id':'{task_id}','summary':'smoke',"
        "'commit':'deadbee'})+chr(10));"
        "kb.SHIPPED_MANIFEST=m\n"
        # One event loop: kb keeps one pool per process, so a second
        # asyncio.run would find it bound to the first loop, now closed, and
        # the import would fail quietly and leave the reconcile waiting.
        "async def go():\n"
        " await kb.ensure_ledger()\n"
        " await kb.import_volume_ledgers()\n"
        " return await kb.reconcile_shipped_all()\n"
        "print(asyncio.run(go()))"
    )
    try:
        first = app_exec("python", "-c", script).stdout
        assert task_id in first, first
        shown = ledger("get_task", task_id)
        assert shown["status"] == "closed"
        assert any("deadbee" in n["body"] for n in shown["notes"])

        # The applied record is what makes a redeploy a no-op rather than a
        # second note - and what stops a reopened task being closed again
        # behind the back of whoever reopened it.
        ledger("update_task", task_id, status="open")
        assert task_id not in app_exec("python", "-c", script).stdout
        assert ledger("get_task", task_id)["status"] == "open"
    finally:
        ledger("update_task", task_id, status="closed", reason="smoke cleanup")


IMPORT_PROBE = "import-probe-user"


def _bd_ledger(slug: str, *titles_and_ids: tuple[str, str]) -> None:
    """A real bd ledger on the volume, as an older image left it."""
    home = f"/work/{slug}"
    app_exec("mkdir", "-p", home)
    app_exec(
        "bd",
        "init",
        "--init-if-missing",
        "--non-interactive",
        "--prefix",
        "kb",
        workdir=home,
    )
    for title, task_id in titles_and_ids:
        app_exec("bd", "create", title, "--id", task_id, "--json", workdir=home)


def test_a_volume_ledger_is_imported_once_with_its_ids(tasks_ready):
    """The migration, against the pinned bd and the real table.

    Ids are the join key with this repository's ledger and the shipped
    manifest, so a changed id is a lost task. A second import must do nothing,
    and a ledger sharing an id with what is already there must stop the import
    rather than pick a winner.
    """
    slug = f"{IMPORT_PROBE}-{int(time.time())}"
    stem = f"kb-ip{int(time.time()) % 100000}"
    blocker, blocked = f"{stem}a", f"{stem}b"
    _bd_ledger(slug, ("probe blocker", blocker), ("probe blocked", blocked))
    home = f"/work/{slug}"
    app_exec("bd", "update", blocker, "--status", "deferred", workdir=home)
    app_exec("bd", "note", blocked, "a note from bd", workdir=home)
    app_exec("bd", "dep", "add", blocked, blocker, workdir=home)
    dup = f"{slug}-dup"
    try:
        # `ledger()` settles the import before every call, as startup does.
        result = ledger("import_volume_ledgers")
        assert result["import"] == "done", result

        first = ledger("get_task", blocker)
        second = ledger("get_task", blocked)
        assert first["status"] == "deferred"
        assert first["filed_by"] == slug
        assert [b["id"] for b in second["blocked_by"]] == [blocker]
        assert any("a note from bd" in n["body"] for n in second["notes"])
        assert blocked not in ledger_ids(ready=True), "its blocker is still open"

        # One-shot: the same ledger is never read twice, so its notes are not
        # copied again by the boots `ledger()` has simulated since.
        assert ledger("import_volume_ledgers")["import"] == "done"
        assert len(ledger("get_task", blocked)["notes"]) == len(second["notes"])

        # A second ledger holding an id the table already has stops everything.
        _bd_ledger(dup, ("a different blocker", blocker), ("innocent", blocker + "z"))
        blocked_result = ledger("import_volume_ledgers")
        assert blocked_result["import"] == "blocked", blocked_result
        assert blocker in blocked_result["detail"]
        assert ledger("get_task", blocker + "z") is None, "nothing may be copied"
    finally:
        app_exec("rm", "-rf", f"/work/{dup}", check=False)
        for task_id in (blocker, blocked):
            ledger("update_task", task_id, status="closed", reason="smoke cleanup")


def test_an_attachment_lands_in_scratch_and_never_in_the_kb(stack):
    """The whole point of the feature, against the real volume and real mount.

    Unit tests cover the filename and size rules as arithmetic. What they
    cannot cover is the thing that actually goes wrong here: a path that looks
    fine in a tmp_path but resolves onto the FUSE mount in the image, turning
    every attachment into a versioned row in the wiki.

    The POST does start a turn, which fails immediately on the placeholder API
    key. That is fine and deliberate - staging happens before the agent is
    spawned, so the file is on disk either way and no model call is made.
    """
    body = base64.b64encode(b"Card,Category\nGarbage,Home\n").decode()
    before = app_exec("ls", "/mnt/kb/memory").stdout

    wait_until_idle(stack)
    conversation_id = httpx.post(f"{stack}/api/conversations", timeout=10).json()[
        "conversation_id"
    ]
    response = httpx.post(
        f"{stack}/api/conversations/{conversation_id}/messages",
        json={
            "message": "what is in this file?",
            "files": [{"name": "deck.csv", "data": body}],
        },
        timeout=30,
    )
    assert response.status_code == 202, response.text
    turn_id = response.json()["turn_id"]

    staged = f"/work/{USER_SLUG}/uploads/{turn_id}/deck.csv"
    assert app_exec("cat", staged).stdout.startswith("Card,Category")

    # The centre pane's other way of reaching this file: the HTTP route, not
    # `docker exec`. Proves the read-only path (`upload_path_for_read`) agrees
    # with the write path on where the file actually landed.
    readback = httpx.get(f"{stack}/api/uploads/{turn_id}/deck.csv", timeout=10)
    assert readback.status_code == 200
    assert readback.text.startswith("Card,Category")
    assert readback.headers["content-disposition"].startswith("inline;")

    # Nothing new in the workspace, and the file is nowhere under it. Scoped to
    # the workspace and NOT to /mnt/kb: the mount root exposes TigerFS's own
    # control surface under .schemas, where an index directory contains itself,
    # and a find rooted there does not terminate.
    assert app_exec("ls", "/mnt/kb/memory").stdout == before
    found = app_exec(
        "find", "/mnt/kb/memory", "-name", "deck.csv", check=False
    ).stdout.strip()
    assert not found, f"an attachment reached the knowledge base: {found}"


def test_an_oversized_attachment_is_refused_before_a_turn_starts(stack):
    """413 from the real route, with no turn left behind streaming forever."""
    oversized = base64.b64encode(b"x" * (11 * 1024 * 1024)).decode()
    conversation_id = httpx.post(f"{stack}/api/conversations", timeout=10).json()[
        "conversation_id"
    ]

    response = httpx.post(
        f"{stack}/api/conversations/{conversation_id}/messages",
        json={"message": "too big", "files": [{"name": "huge.bin", "data": oversized}]},
        timeout=60,
    )

    assert response.status_code == 413, response.status_code
    assert "huge.bin" in response.json()["detail"]


def test_ready_work_excludes_blocked_tasks(tasks_ready):
    """Sequencing must live in edges: `ready` is what a fresh session reads."""
    blocker_id = ledger("create_bead", "smoke", "smoke blocker")
    blocked_id = ledger(
        "create_bead", "smoke", "smoke blocked", blocked_by=[blocker_id]
    )

    try:
        ready = ledger_ids(ready=True)
        assert blocker_id in ready
        assert blocked_id not in ready, "a blocked task must not be offered as ready"

        # Closing the blocker releases it.
        ledger("update_task", blocker_id, status="closed", reason="smoke test")
        assert blocked_id in ledger_ids(ready=True)
    finally:
        for task_id in (blocked_id, blocker_id):
            ledger("update_task", task_id, status="closed", reason="smoke cleanup")


def test_the_laptop_routes_reach_the_table(tasks_ready):
    """`python -m app.tasks` is how scripts/beads-pull.sh reads image ideas and
    how a laptop session files wiki work where the household agent sees it."""
    filed = app_exec(
        "python",
        "-m",
        "app.tasks",
        "add",
        "--title",
        "smoke cli",
        "--label",
        "image",
        "--status",
        "deferred",
        workdir="/srv",
    ).stdout.strip()
    try:
        assert ledger("get_task", filed)["status"] == "deferred"
        exported = app_exec(
            "python", "-m", "app.tasks", "export", "--label", "image", workdir="/srv"
        ).stdout
        rows = [
            json.loads(line) for line in exported.splitlines() if line.startswith("{")
        ]
        assert filed in {r["id"] for r in rows}
    finally:
        ledger("update_task", filed, status="closed", reason="smoke cleanup")


def test_a_second_turn_is_queued_not_started_by_the_real_stack(stack):
    """The img-lsp regression, end to end: two tabs used to both START a turn.

    Only the real stack proves this. A unit test can hold Registry.begin to the
    rule, but the rule is worthless if the route reaches it after a stray await
    or a later refactor puts an unguarded constructor back - and both of those
    look completely fine in isolation. Here a second POST arrives while a real
    turn is genuinely in flight in a real process.

    What it protects is the revert button. Savepoints are a `git add -A` over
    one shared workspace, so overlapping turns sweep each other's half-written
    files into the wrong savepoint and reverting either rolls back both.

    A message for the SAME conversation is deliberately not this case any
    more - see docs/decisions/0017's turn-taking-by-injection. A DIFFERENT
    conversation's message is no longer refused either: it is queued
    (app/outbox.py), which still never starts a second turn while one runs.
    """
    wait_until_idle(stack)
    conv_a = httpx.post(f"{stack}/api/conversations", timeout=10).json()[
        "conversation_id"
    ]
    conv_b = httpx.post(f"{stack}/api/conversations", timeout=10).json()[
        "conversation_id"
    ]

    first = httpx.post(
        f"{stack}/api/conversations/{conv_a}/messages",
        json={"message": "hello"},
        timeout=30,
    )
    assert first.status_code == 202, first.text
    turn_id = first.json()["turn_id"]

    # A different conversation is queued behind it, not started beside it.
    second = httpx.post(
        f"{stack}/api/conversations/{conv_b}/messages",
        json={"message": "also hello"},
        timeout=30,
    )
    assert second.status_code == 202, second.text
    queued = second.json()
    assert queued["queued"] is True, queued
    assert "turn_id" not in queued, queued

    # The SAME conversation, in contrast, is injected into the running turn
    # rather than refused - the whole point of docs/decisions/0017.
    injected = httpx.post(
        f"{stack}/api/conversations/{conv_a}/messages",
        json={"message": "and one more thing"},
        timeout=30,
    )
    assert injected.status_code == 202, injected.text
    payload = injected.json()
    assert payload["turn_id"] == turn_id, payload
    assert payload["injected"] is True, payload
    assert isinstance(payload["seq"], int) and payload["seq"] > 0, payload

    # And the queue is not a wedge: it drains on its own, and `busy` (which
    # counts it, so a deploy waits) clears once it has.
    wait_until_idle(stack)
    health = httpx.get(f"{stack}/healthz", timeout=10).json()
    assert health["busy"] is False, health
    assert health["queued"] == 0, health


# --- the interaction surface, against the real image -------------------------


def test_the_answer_and_permission_routes_reject_what_they_should(stack):
    """Both let a caller unblock a RUNNING agent, so the refusals matter.

    Unit tests cover `Turn.resolve` as arithmetic. What only the real stack
    covers is that these routes exist at all, are wired to the auth dependency,
    and answer 404/409 rather than 500 - a 500 here would mean an unhandled
    InvalidStateError on an ordinary double click.
    """
    for path, body in (
        ("answer", {"request_id": "nope", "answers": []}),
        ("permission", {"request_id": "nope", "decision": "deny"}),
    ):
        missing = httpx.post(
            f"{stack}/api/turns/deadbeef/{path}", json=body, timeout=10
        )
        assert missing.status_code == 404, (path, missing.text)

    # A real turn, so the 409 path is reached rather than the 404 one. The turn
    # fails immediately on the placeholder API key, which is all this needs.
    wait_until_idle(stack)
    conversation_id = httpx.post(f"{stack}/api/conversations", timeout=10).json()[
        "conversation_id"
    ]
    started = httpx.post(
        f"{stack}/api/conversations/{conversation_id}/messages",
        json={"message": "hello"},
        timeout=30,
    )
    assert started.status_code == 202, started.text
    turn_id = started.json()["turn_id"]

    stale = httpx.post(
        f"{stack}/api/turns/{turn_id}/answer",
        json={"request_id": "never-asked", "answers": ["yes"]},
        timeout=10,
    )
    assert stale.status_code == 409, stale.text

    malformed = httpx.post(
        f"{stack}/api/turns/{turn_id}/permission",
        json={"request_id": "x", "decision": "maybe"},
        timeout=10,
    )
    assert malformed.status_code == 400, malformed.text


def test_the_machine_surface_answers_a_real_mcp_handshake(stack):
    """A real client conversation against the real image, over real HTTP.

    This is the only tier where the app's own lifespan runs, and the lifespan is
    what starts the streamable-HTTP session manager. A mounted sub-app's lifespan
    is never run for it, so if that wiring were dropped every request here would
    500 with "Task group is not initialized" - the happy path failing, from code
    that imports and mounts perfectly. The unit tier has to enter the manager by
    hand; only this proves production does it.

    It also covers two things a mount breaks quietly: FastMCP serving at
    /mcp/mcp (a 404 at the published URL) and its localhost-only Host header
    check (a 421 to every real caller).
    """
    health = httpx.get(f"{stack}/healthz", timeout=10).json()
    assert health["mcp"] is True, "the dev stack bypasses auth, so it reports on"

    assert _mcp_tools_at(f"{stack}/mcp/") == TURNS
    # The second server, under the first one's prefix: mounted in the wrong
    # order, or with its session manager never entered, this is a 404 or a 500.
    assert _mcp_tools_at(f"{stack}/mcp/chat/") == CHAT
    # The address a person pastes into a connector has no trailing slash.
    bare = httpx.post(f"{stack}/mcp/chat", json={}, timeout=30, follow_redirects=False)
    assert bare.status_code == 307, bare.text
    assert bare.headers["location"].endswith("/mcp/chat/")


def _mcp_tools_at(url: str) -> set[str]:
    """Open a session at `url` and list its tools."""
    headers = {"Accept": "application/json, text/event-stream"}
    opened = httpx.post(
        url,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "container-probe", "version": "1"},
            },
        },
        timeout=30,
    )
    assert opened.status_code == 200, opened.text
    session = opened.headers.get("mcp-session-id")
    assert session, f"no session id, so the manager never started: {opened.text}"

    headers["mcp-session-id"] = session
    httpx.post(
        url,
        headers=headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        timeout=30,
    )
    listed = httpx.post(
        url,
        headers=headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        timeout=30,
    )
    assert listed.status_code == 200, listed.text
    return _mcp_tools(listed.text)


def _mcp_tools(body: str) -> set[str]:
    """Tool names out of a streamable-HTTP response, which is an SSE stream."""
    for line in body.splitlines():
        if line.startswith("data: "):
            payload = json.loads(line[len("data: ") :])
            return {t["name"] for t in payload["result"]["tools"]}
    raise AssertionError(f"no data frame in the response: {body[:300]}")


# Hybrid search (docs/decisions/0020). One probe, several measurements, same
# reasoning as VIEW_SPEC_PROBE: round trips against the real container are
# slow, so one process measures everything and pytest asserts on the pieces.
#
# The embedder here is fake - a deterministic, offline, stdlib-only character-
# trigram bag hashed into 1024 buckets and L2-normalised - monkeypatched onto
# app.search's own `embed` reference before search.start() runs, the same
# technique tests/test_agent_options.py uses on agent.config. It gives real
# cosine STRUCTURE (texts sharing trigrams score closer), which is enough to
# exercise the dense CTE, the HNSW index and the $1::vector round trip for
# real - but it is essentially lexical, so it cannot honestly stand in for
# "dense finds a paraphrase with no shared words". That claim rests on the
# live tier (tests/test_live_turn.py) and is documented as such in
# docs/decisions/0020's Note on verification.
SEARCH_PROBE = """
import asyncio, hashlib, json, math
from pathlib import Path
from app import search, kb
from app import embed as embed_module

DIM = embed_module.DIMENSIONS

def _fake_vector(text):
    buckets = [0.0] * DIM
    t = text.lower()
    for i in range(len(t) - 2):
        tri = t[i:i + 3]
        h = int(hashlib.blake2b(tri.encode('utf-8'), digest_size=8).hexdigest(), 16)
        buckets[h % DIM] += 1.0
    norm = math.sqrt(sum(b * b for b in buckets)) or 1.0
    return [b / norm for b in buckets]

async def _fake_embed_documents(texts):
    return [_fake_vector(t) for t in texts]

async def _fake_embed_query(text):
    return _fake_vector(text)

embed_module.enabled = lambda: True
embed_module.embed_documents = _fake_embed_documents
embed_module.embed_query = _fake_embed_query

RESULT = {}

# This stack is shared across the whole test file's session, and the seeded
# bootstrap wiki already has a REAL wiki/recipes/ragu.md that genuinely
# contains the word "soffritto" - a first cut of this probe used exactly that
# word as its marker and got a false failure from it. Nonsense tokens below
# are chosen specifically so they cannot collide with any real content, and
# path checks compare the FULL expected path rather than a bare filename
# substring, so a same-named fixture elsewhere in the tree cannot be mistaken
# for this probe's own files either.
A_PATH = 'search-probe/zzqx-alpha.md'
B_PATH = 'search-probe/zzqx-bravo.md'
C_PATH = 'search-probe/zzqx-charlie.md'

async def main():
    await search.start()
    RESULT['state_after_start'] = search._state

    root = Path('/mnt/kb/memory/search-probe')
    root.mkdir(parents=True, exist_ok=True)
    # Every literal ends with an explicit trailing newline - CLAUDE.md's own
    # rule for KB writes ("the store adds a missing trailing newline"), and
    # skipping it here is exactly what produced a false failure once already:
    # a write with no trailing newline round-trips through read_text() one
    # byte shorter than what a byte-identical SECOND write actually stores,
    # which made a genuinely no-op rewrite look like a real content change.
    ALPHA_CONTENT = (
        '---\\ntitle: Alpha\\n---\\n# Method\\n\\n'
        + ('The zzqxalphamarker word appears only in this probe file. ' * 10)
        + '\\n'
    )
    (root / 'zzqx-alpha.md').write_text(ALPHA_CONTENT)
    (root / 'zzqx-bravo.md').write_text(
        '---\\ntitle: Bravo\\n---\\n# Notes\\n\\n'
        + ('The zzqxbravomarker word appears only in this probe file. ' * 10)
        + '\\n'
    )
    (root / 'zzqx-charlie.md').write_text(
        '---\\ntitle: Charlie\\n---\\n# Section\\n\\n'
        + ('The zzqxcharliemarker word appears only in this probe file. ' * 10)
        + '\\n'
    )

    first_pass = await search.reindex()
    RESULT['first_pass_indexed'] = first_pass

    pool = await kb.pool()
    RESULT['chunk_count_after_first_pass'] = await pool.fetchval(
        'SELECT count(*) FROM kb_chunks'
    )

    hits = await search.search('zzqxalphamarker', limit=10)
    RESULT['old_content_findable_after_first_pass'] = any(
        h.path == A_PATH for h in hits
    )

    second_pass = await search.reindex()
    RESULT['second_pass_indexed'] = second_pass

    # No-op rewrite: identical content, so this file's own text should never
    # be handed to the embedder again - only the touch path (UPDATE
    # source_modified_at) should run for it. A raw call COUNT is not a safe
    # signal here: an earlier test's real turn can leave a detached
    # search.reindex() task (app/agent.py's spawn(), never awaited) still
    # landing writes to OTHER files while this probe runs, which would
    # legitimately need a real embed call of their own. So the check is
    # scoped to whether THIS file's unique marker appears in anything
    # embedded during this window, not whether the embedder ran at all.
    embedded_texts = []
    async def _recording_embed_documents(texts):
        embedded_texts.extend(texts)
        return await _fake_embed_documents(texts)
    embed_module.embed_documents = _recording_embed_documents

    # The exact same literal, not a read_text() round trip - see the note by
    # ALPHA_CONTENT above on why a round trip is not safe to assume identical.
    (root / 'zzqx-alpha.md').write_text(ALPHA_CONTENT)
    noop_pass = await search.reindex()
    RESULT['noop_rewrite_indexed'] = noop_pass
    RESULT['noop_rewrite_reembedded_alpha'] = any(
        'zzqxalphamarker' in t for t in embedded_texts
    )
    embed_module.embed_documents = _fake_embed_documents

    # Staleness by construction: rewrite the content, and BEFORE reindexing,
    # confirm the old text is no longer returned - the liveness join, not a
    # background job, is what makes this true.
    (root / 'zzqx-alpha.md').write_text(
        '---\\ntitle: Alpha\\n---\\n# Method\\n\\n'
        + ('An entirely rewritten zzqxalpharewritten passage instead. ' * 10)
        + '\\n'
    )
    hits_before_reindex = await search.search('zzqxalphamarker', limit=10)
    RESULT['stale_result_invisible_before_reindex'] = not any(
        h.path == A_PATH for h in hits_before_reindex
    )
    await search.reindex()
    hits_after_reindex = await search.search('zzqxalpharewritten', limit=10)
    RESULT['new_content_findable_after_reindex'] = any(
        h.path == A_PATH for h in hits_after_reindex
    )

    # Deletion: the liveness join drops a deleted file's chunks immediately,
    # with no reindex pass needed at all.
    (root / 'zzqx-charlie.md').unlink()
    hits_after_delete = await search.search('zzqxcharliemarker', limit=10)
    RESULT['deleted_file_absent_before_reindex'] = not any(
        h.path == C_PATH for h in hits_after_delete
    )

    # RRF keeps a one-sided hit: an INNER JOIN regression would make every
    # returned hit both-sided, since it would only keep rows both CTEs agree
    # on. dense_raw ranks the WHOLE table regardless of query relevance, so a
    # broad-enough query should surface at least one dense-only or
    # lexical-only hit if the FULL OUTER JOIN is really doing its job.
    fused_hits = await search.search('zzqxbravomarker', limit=10)
    RESULT['not_every_hit_is_two_sided'] = any(
        h.dense_rank is None or h.lexical_rank is None for h in fused_hits
    )

    # score must be a real float, not asyncpg's Decimal for a bare SQL
    # numeric literal - found for real when json.dumps() silently
    # stringified a Decimal instead of raising, and `score > 0` broke one
    # HTTP round trip downstream in app/main.py's /api/kb/search route.
    RESULT['score_is_a_real_float'] = all(
        isinstance(h.score, float) for h in fused_hits
    )
    json.dumps([h.score for h in fused_hits])  # raises if any score is unserialisable
    RESULT['score_survives_json_round_trip'] = True

    # A whole message rather than a query (app/related.py). The fusion query
    # ANDs its words, so a sentence that merely CONTAINS the marker matches
    # nothing lexically - that is the control - while candidates() ORs them.
    sentence = 'I was wondering what we wrote about zzqxbravomarker last spring'
    as_query = await search.search(sentence, limit=10)
    RESULT['a_sentence_as_a_query_matches_lexically'] = any(
        h.path == B_PATH and h.lexical_rank is not None for h in as_query
    )
    found = await search.candidates(sentence)
    bravo = [c for c in found if c.path == B_PATH and c.lexical_rank is not None]
    RESULT['candidates_match_any_word'] = bool(bravo)
    RESULT['candidate_counts_its_words'] = bool(bravo) and (
        1 <= bravo[0].matched < bravo[0].terms
    )
    RESULT['candidates_carry_a_distance'] = any(
        isinstance(c.distance, float) for c in found
    )
    # Nothing a message contains may reach the tsquery cast as syntax, and a
    # message of stopwords builds no query at all: both must answer, not raise.
    hostile = await search.candidates(
        "zzqxbravomarker'); DROP TABLE kb_chunks; -- & | ! <-> (a) \\\\ :*"
    )
    RESULT['hostile_message_still_answers'] = any(c.path == B_PATH for c in hostile)
    RESULT['stopwords_alone_do_not_raise'] = isinstance(
        await search.candidates('the of and a to'), list
    )
    RESULT['chunks_survive_a_hostile_message'] = await pool.fetchval(
        'SELECT count(*) FROM kb_chunks'
    ) > 0

    # The lexical-only statement is a different one, and is what a deployment
    # with no embedding key runs for every message.
    search._state = 'lexical'
    lexical_only = await search.candidates(sentence)
    RESULT['lexical_candidates_find_the_page'] = any(
        c.path == B_PATH and c.dense_rank is None and c.distance is None
        for c in lexical_only
    )
    # Leaving a path out is its own clause in both statements. Asked while
    # the state is still lexical, then again below for the hybrid one.
    without_bravo = '^search-probe/zzqx-bravo'
    RESULT['lexical_leaves_out_what_it_is_told_to'] = not any(
        c.path == B_PATH
        for c in await search.candidates(sentence, never=without_bravo)
    )
    search._state = 'hybrid'
    RESULT['hybrid_leaves_out_what_it_is_told_to'] = not any(
        c.path == B_PATH
        for c in await search.candidates(sentence, never=without_bravo)
    )

    # The pattern app/related.py really sends is matched by Postgres here and
    # by Python there. A message in the wiki's own vocabulary is nearest the
    # seeded skills: the control is that they rank when nothing is left out.
    import re
    from app import related
    never = re.compile(related.NEVER_OFFERED)
    wiki_talk = 'how should a new source be ingested into the wiki as a page'
    unfiltered = await search.candidates(wiki_talk)
    filtered = await search.candidates(wiki_talk, never=related.NEVER_OFFERED)
    RESULT['skills_hold_ranks_when_nothing_is_left_out'] = any(
        never.search(c.path) for c in unfiltered
    )
    RESULT['never_offered_paths_hold_no_rank'] = not any(
        never.search(c.path) for c in filtered
    )
    RESULT['an_ordinary_page_is_still_found'] = any(
        c.path == B_PATH
        for c in await search.candidates(sentence, never=related.NEVER_OFFERED)
    )

    # The dense half must be exact over what can be offered. A filter beside
    # an index scan is applied to the rows the index already chose, so with
    # the index forced and one row asked of it, that version ranked at most
    # one chunk. The same statement, the same arguments, two planner settings.
    args = (
        embed_module.to_pgvector(_fake_vector(wiki_talk)), wiki_talk,
        search.CANDIDATES_PER_SIDE, search.RRF_K, 200, related.NEVER_OFFERED,
    )
    async with pool.acquire() as conn:
        plain = await conn.fetch(search._CANDIDATES_HYBRID_SQL, *args)
        await conn.execute('SET enable_seqscan = off; SET hnsw.ef_search = 1')
        try:
            forced = await conn.fetch(search._CANDIDATES_HYBRID_SQL, *args)
        finally:
            await conn.execute('RESET enable_seqscan; RESET hnsw.ef_search')
    def _dense(rows):
        return sorted(r['path'] for r in rows if r['dense_rank'] is not None)
    RESULT['dense_rows_ranked'] = len(_dense(plain))
    RESULT['dense_half_is_the_same_with_the_index_forced'] = (
        _dense(plain) == _dense(forced)
    )

    # The guide lookup reads the live table, so it needs no reindex pass.
    (root / 'GUIDE.md').write_text('# Probe guide\\n\\nHow one is laid out.\\n')
    page = related.Page(B_PATH, '', 'both', bravo[0])
    RESULT['guides_found'] = await related._guides_for([page], frozenset())

    await pool.close()

asyncio.run(main())
print(json.dumps(RESULT))
"""


@pytest.fixture(scope="session")
def search_probe(stack):
    """Run the hybrid-search probe once and hand back what it measured."""
    out = app_exec("python", "-c", SEARCH_PROBE).stdout
    last = [line for line in out.splitlines() if line.startswith("{")][-1]
    return json.loads(last)


def test_pgvector_is_available(search_probe):
    """Catches docker-compose.yml being reverted to plain postgres/postgres.

    Without pgvector, search.start()'s dense half fails soft and this
    silently degrades to lexical-only - which is a CORRECT deployment
    outcome in production (no VOYAGE_API_KEY) but a broken one here, where
    the probe forces the key on. This is the one test that would catch it.
    """
    assert search_probe["state_after_start"] == "hybrid"


def test_the_index_is_stale_by_construction(search_probe):
    """The central claim of docs/decisions/0020: a rewritten file's old
    content is invisible before the next reindex pass, not merely eventually
    corrected - because the fusion query's liveness join fails the instant
    modified_at moves, with no background job in between."""
    assert search_probe["old_content_findable_after_first_pass"] is True
    assert search_probe["stale_result_invisible_before_reindex"] is True
    assert search_probe["new_content_findable_after_reindex"] is True


def test_a_deleted_file_leaves_no_result_before_any_reindex(search_probe):
    assert search_probe["deleted_file_absent_before_reindex"] is True


def test_rrf_keeps_a_one_sided_hit(search_probe):
    """An inner join regression would make every hit two-sided; this fails
    if that ever happens - see the FULL OUTER JOIN note in app/search.py."""
    assert search_probe["not_every_hit_is_two_sided"] is True


def test_score_is_a_real_float_not_a_decimal(search_probe):
    """A bare `1.0` in the RRF SQL is Postgres `numeric`, which asyncpg
    decodes as Decimal - and Hit.score's `float` annotation does not enforce
    anything at runtime. Caught for real when a Decimal reached
    /api/kb/search's JSON response, where it silently stringified instead of
    raising, breaking `score > 0` one HTTP round trip downstream."""
    assert search_probe["score_is_a_real_float"] is True
    assert search_probe["score_survives_json_round_trip"] is True


def test_a_whole_message_finds_a_page_a_query_made_of_it_would_not(search_probe):
    """app/related.py searches for what a person typed. As a query that
    sentence ANDs every word and matches nothing; `candidates` ORs them.
    The first assertion is the control - without it this proves nothing."""
    assert search_probe["a_sentence_as_a_query_matches_lexically"] is False
    assert search_probe["candidates_match_any_word"] is True
    assert search_probe["candidate_counts_its_words"] is True
    assert search_probe["candidates_carry_a_distance"] is True


def test_a_message_cannot_reach_the_text_search_cast_as_syntax(search_probe):
    """The message's lexemes are joined into a tsquery by string. Only
    alphanumeric ones are kept, and this is the tier that can prove it."""
    assert search_probe["hostile_message_still_answers"] is True
    assert search_probe["stopwords_alone_do_not_raise"] is True
    assert search_probe["chunks_survive_a_hostile_message"] is True


def test_candidates_work_with_no_embedding_key(search_probe):
    assert search_probe["lexical_candidates_find_the_page"] is True


def test_files_that_are_never_offered_are_left_out_before_anything_is_ranked(
    search_probe,
):
    """The rule downstream is "in each half's top ten", so a skill file that
    is filtered out afterwards has already taken a rank from a real page."""
    assert search_probe["lexical_leaves_out_what_it_is_told_to"] is True
    assert search_probe["hybrid_leaves_out_what_it_is_told_to"] is True
    assert search_probe["skills_hold_ranks_when_nothing_is_left_out"] is True
    assert search_probe["never_offered_paths_hold_no_rank"] is True
    assert search_probe["an_ordinary_page_is_still_found"] is True


def test_the_dense_half_ranks_every_chunk_that_can_be_offered(search_probe):
    """An approximate index returns its nearest few and filters afterwards,
    so files that are never offered used up the rows a real page needed."""
    assert search_probe["dense_rows_ranked"] > 1
    assert search_probe["dense_half_is_the_same_with_the_index_forced"] is True


def test_a_page_brings_its_folders_guide(search_probe):
    assert search_probe["guides_found"] == ["search-probe/GUIDE.md"]


def test_a_message_is_told_which_pages_the_wiki_already_holds(stack):
    """app/related.py through the real app, not a probe beside it: a message
    whose words are a seeded recipe's leaves a `related` event naming that
    page and its folder's guide.

    The turn fails at once on the placeholder key, and that is the point of
    doing it here - the lookup runs before any model call, so the event is in
    the log either way. It covers what no fake does: `_launch` asking for it,
    the statement a deployment with no embedding key runs, and the guide
    lookup, against the real store.
    """
    ragu = "wiki/recipes/ragu.md"
    # The boot backfill is detached; wait until the page is findable at all.
    deadline = time.time() + 60
    while time.time() < deadline:
        found = httpx.get(
            f"{stack}/api/kb/search", params={"q": "soffritto"}, timeout=10
        ).json()
        if any(hit["path"] == ragu for hit in found["hits"]):
            break
        time.sleep(1)
    else:
        pytest.fail("the seeded ragu page was never indexed")

    wait_until_idle(stack)
    conversation_id = httpx.post(f"{stack}/api/conversations", timeout=10).json()[
        "conversation_id"
    ]
    response = httpx.post(
        f"{stack}/api/conversations/{conversation_id}/messages",
        json={"message": "brown the pancetta then the mince and add the soffritto"},
        timeout=30,
    )
    assert response.status_code == 202, response.text
    turn_id = response.json()["turn_id"]
    wait_until_idle(stack)

    turn = httpx.get(f"{stack}/api/turns/{turn_id}", timeout=10).json()
    related = [json.loads(e["data"]) for e in turn["events"] if e["kind"] == "related"]
    assert len(related) == 1, [e["kind"] for e in turn["events"]]
    (event,) = related
    assert ragu in [page["path"] for page in event["pages"]], event
    assert "wiki/recipes/GUIDE.md" in event["guides"], event
    if not os.environ.get("VOYAGE_API_KEY"):
        assert event["mode"] == "lexical"


def test_reindex_is_idempotent(search_probe):
    assert search_probe["second_pass_indexed"] == 0


def test_a_noop_rewrite_costs_no_embedding_call(search_probe):
    """The single biggest cost saver in app/search.py's reindex: a rewrite
    with byte-identical content only bumps a timestamp, no Voyage call."""
    assert search_probe["noop_rewrite_indexed"] >= 1
    assert search_probe["noop_rewrite_reembedded_alpha"] is False


def test_healthz_reports_search(stack):
    """Not folded into `ok`: see the comment beside it in app/main.py."""
    health = httpx.get(f"{stack}/healthz", timeout=10).json()

    assert "search" in health
    assert health["search"]["state"] in ("lexical", "hybrid", "unavailable")
    # docker-compose.yml leaves VOYAGE_API_KEY unset by default, so the
    # --container tier alone should be lexical-only. But under --live,
    # tests/conftest.py's `stack` fixture loads the real .env for the WHOLE
    # session - the same file VOYAGE_API_KEY lives in - so this stack
    # legitimately goes hybrid too. Assert the plain --container case
    # specifically, rather than assuming this file's own state.
    if not os.environ.get("VOYAGE_API_KEY"):
        assert health["search"]["state"] == "lexical"


# --- the cost ledger and the decision log (docs/decisions/0022) -------------
#
# Both are SQL the fast tier never executes: an aggregate with an ordered-set
# median, a JSONB round trip, and a count that reads two tables. A typo in any
# of them is invisible until someone opens the route in production.

COST_AND_DECISION_SCRIPT = """
import asyncio
import json
import uuid
from app.config import config
from app.session_store import PostgresSessionStore

async def main():
    s = PostgresSessionStore(config.session_database_url)
    await s.start()
    # Starting twice must be harmless: the ALTERs run on every boot.
    await s.close()
    s = PostgresSessionStore(config.session_database_url)
    await s.start()

    await s.record_turn_outcome(
        'cost-1', 'dev@localhost', 'ok', None, [], kind='chat',
        usage={'input_tokens': 10, 'output_tokens': 20, 'cache_read_tokens': 300,
               'cache_write_tokens': 40, 'cost_usd': 0.02, 'model_rounds': 3})
    await s.record_turn_outcome(
        'cost-2', 'dev@localhost', 'ok', None, [], kind='chat',
        usage={'cost_usd': 0.06, 'model_rounds': 5})
    # A turn that ended before the CLI reported a result has no figure.
    await s.record_turn_outcome('cost-3', 'dev@localhost', 'error', None, [],
                                kind='chat', usage={})
    chat = [r for r in await s.cost_summary() if r['kind'] == 'chat'][0]
    assert chat['turns'] >= 3 and chat['costed'] >= 2, chat
    assert chat['cost_usd'] >= 0.08 - 1e-9, chat
    assert isinstance(chat['median_cost_usd'], float), chat
    assert chat['cache_read_tokens'] >= 300, chat

    # The per-model split round-trips, and a subagent's model is its own row.
    split = {'main-model': {'input_tokens': 5, 'output_tokens': 7,
                            'cache_read_tokens': 100, 'cache_write_tokens': 9,
                            'cost_usd': 0.05},
             'small-model': {'input_tokens': 2, 'output_tokens': 3,
                             'cache_read_tokens': None, 'cache_write_tokens': None,
                             'cost_usd': 0.01}}
    await s.record_turn_outcome('cost-4', 'dev@localhost', 'ok', None, [],
                                kind='chat', usage={'cost_usd': 0.06, 'models': split})
    by_model = {r['model']: r for r in await s.cost_by_model() if r['kind'] == 'chat'}
    assert by_model['small-model']['turns'] >= 1, by_model
    assert by_model['small-model']['cost_usd'] >= 0.01 - 1e-9, by_model
    assert by_model['main-model']['cache_read_tokens'] >= 100, by_model

    # The effort the CLI reported is a third way to divide the same money, and
    # a turn that reported none is its own row rather than a level.
    await s.record_turn_outcome('cost-5', 'dev@localhost', 'ok', None, [],
                                kind='chat', usage={'cost_usd': 0.02},
                                effort='medium')
    by_effort = {r['effort']: r for r in await s.cost_by_effort()
                 if r['kind'] == 'chat'}
    assert by_effort['medium']['turns'] >= 1, by_effort
    assert by_effort['medium']['cost_usd'] >= 0.02 - 1e-9, by_effort
    assert by_effort['not reported']['turns'] >= 3, by_effort

    await s.record_side_call('title', 'title-model', 57, 6)
    await s.record_side_call('title', 'title-model', None, None)
    titles = [r for r in await s.side_call_summary() if r['model'] == 'title-model'][0]
    assert titles['calls'] >= 2 and titles['input_tokens'] >= 57, titles

    # Search reads settled before the label knew about the trim (img-mx6).
    # Six candidates; Jev's fourth scored 0.1, its third 0.7.
    cands = [{'path': f'wiki/{n}.md', 'heading': '', 'rrf_rank': i + 1,
              'relevance': p}
             for i, (n, p) in enumerate(zip('abcdef', [.9, .8, .7, .1, .05, .05]))]
    ids = {k: uuid.uuid4().hex for k in ('trimmed', 'shown', 'top3', 'aside', 'new')}
    for d in ids.values():
        await s.record_decision(d, 'search', None, 'jev-1.14.0', 10, 'rrf',
                                'rrf', acted=False,
                                detail={'candidates': cands, 'omitted': 3})
    await s.set_decision_outcome(ids['trimmed'], {
        'result': 'tie', 'read': 'wiki/d.md', 'rrf_rank': 4, 'jev_rank': 4})
    await s.set_decision_outcome(ids['shown'], {
        'result': 'jev_better', 'read': 'wiki/c.md', 'rrf_rank': 4, 'jev_rank': 3})
    await s.set_decision_outcome(ids['aside'], {
        'result': 'set_aside', 'read': 'wiki/e.md', 'rrf_rank': 1, 'jev_rank': 5})
    await s.set_decision_outcome(ids['new'], {
        'result': 'tie', 'read': 'wiki/d.md', 'rrf_rank': 4, 'jev_rank': 4,
        'jev_shows': True})
    assert await s.mark_trimmed_search_reads(3, 0.3) == 1
    assert await s.mark_trimmed_search_reads(3, 0.3) == 0   # once only
    async with s._conn() as conn:
        raw = {k: await conn.fetchval(
            'SELECT outcome FROM jev_decisions WHERE id = $1', d)
            for k, d in ids.items()}
    got = {k: json.loads(v) if v else None for k, v in raw.items()}
    assert got['trimmed']['result'] == 'set_aside', got
    assert got['trimmed']['relabelled_from'] == 'tie', got
    assert got['trimmed']['jev_shows'] is False, got
    assert got['shown'] == {'result': 'jev_better', 'read': 'wiki/c.md',
                            'rrf_rank': 4, 'jev_rank': 3, 'jev_shows': True}, got
    assert got['aside']['result'] == 'set_aside', got
    assert 'relabelled_from' not in got['aside'], got
    # Already set aside: its read may have been past `limit`, which old rows
    # do not record, so whether Jev would show it is unknown.
    assert got['aside']['jev_shows'] is None, got
    assert got['top3'] is None, got                         # never settled
    assert got['new'] == {'result': 'tie', 'read': 'wiki/d.md', 'rrf_rank': 4,
                          'jev_rank': 4, 'jev_shows': True}, got

    # Skips are counted since the last reflection turn, so one has to exist
    # first and the skips have to come after it.
    await s.record_turn_outcome('refl-1', 'reflection@dev', 'ok', None, [],
                                kind='reflection', usage={})
    before = await s.reflect_skips_since_reflection()
    # Fresh ids, so a second run against the same database is not a
    # primary-key error that reads like a broken query.
    skip, shadow = uuid.uuid4().hex, uuid.uuid4().hex
    await s.record_decision(skip, 'reflect', 'cost-3', 'jev-1.14.0', 120,
                            'reflect', 'skip', acted=True,
                            detail={'instruction_fixable': 0.1, 'filed': ['kb-1']})
    await s.record_decision(shadow, 'reflect', 'cost-3', 'jev-1.14.0', 130,
                            'reflect', 'skip', acted=False, detail={})
    assert await s.reflect_skips_since_reflection() == before + 1

    await s.set_decision_outcome(shadow, {'result': 'unchanged'})
    rows = await s.decision_summary()
    settled = [r for r in rows if r['purpose'] == 'reflect'
               and r['result'] == 'unchanged'][0]
    assert settled['decisions'] >= 1 and settled['agreed'] == 0, settled
    unknown = [r for r in rows if r['purpose'] == 'reflect'
               and r['result'] == 'unknown'][0]
    assert unknown['acted'] >= 1 and unknown['input_tokens'] >= 120, unknown

    # A reflection running resets the count - that is the backstop's clock.
    await s.record_turn_outcome('refl-2', 'reflection@dev', 'ok', None, [],
                                kind='reflection', usage={})
    assert await s.reflect_skips_since_reflection() == 0

    # --- a turn's own cost, out of its session's running total ------------
    # The CLI's cost is a total for the session, which later turns resume. A
    # row holds the difference from the session's row before it, and keeps
    # the total beside it for the next one.
    from app import signals
    tag = uuid.uuid4().hex[:8]
    sess = 'sess-' + tag
    async def record(turn_id, total, models):
        usage = {'cost_usd': total, 'models': models, 'session_id': sess}
        own = signals.per_turn(usage, await s.session_baseline(sess, turn_id))
        await s.record_turn_outcome(turn_id, 'dev@localhost', 'ok', None, [],
                                    kind='chat', usage=own)
    m = lambda cost, out: {'main': {'input_tokens': 1, 'output_tokens': out,
        'cache_read_tokens': 0, 'cache_write_tokens': 0, 'cost_usd': cost}}
    assert await s.session_baseline(sess, 'a-' + tag) is None
    await record('a-' + tag, 0.10, m(0.10, 10))
    await record('b-' + tag, 0.25, m(0.25, 30))
    # Recording a turn again measures it from the turn before, not itself.
    await record('b-' + tag, 0.25, m(0.25, 30))
    row = await s._pool.fetchrow(
        "SELECT cost_usd, session_cost_usd, model_usage::text AS mu "
        "FROM turn_outcomes WHERE turn_id = $1", 'b-' + tag)
    assert abs(row['cost_usd'] - 0.15) < 1e-9, dict(row)
    assert abs(row['session_cost_usd'] - 0.25) < 1e-9, dict(row)
    assert json.loads(row['mu'])['main']['output_tokens'] == 20, dict(row)

    # Rows from before the session columns hold the TOTAL in cost_usd. The
    # repair re-measures a conversation's turns from each other, in order,
    # leaves a turn outside any conversation as it is, and runs once.
    conv = 'conv-' + tag
    await s.create_conversation(conv, 'dev@localhost')
    await s.set_conversation_session(conv, 'live-' + tag)
    old = [('o1-' + tag, 0.20, 5), ('o2-' + tag, 0.50, 9), ('o3-' + tag, 0.90, 12),
           # The session started over: a total below the one before it.
           ('o4-' + tag, 0.30, 4)]
    for i, (turn_id, total, out) in enumerate(old):
        await s.create_conversation_turn(turn_id, conv, 'dev@localhost')
        await s._pool.execute(
            "UPDATE conversation_turns "
            "SET started_at = now() + $2 * interval '1 second' "
            "WHERE turn_id = $1", turn_id, i)
        await s._pool.execute(
            "INSERT INTO turn_outcomes (turn_id, user_email, outcome, kind, "
            "cost_usd, model_usage) VALUES ($1, 'dev@localhost', 'ok', 'chat', "
            "$2, $3::jsonb)", turn_id, total, json.dumps(m(total, out)))
    await s._pool.execute(
        "INSERT INTO turn_outcomes (turn_id, user_email, outcome, kind, cost_usd) "
        "VALUES ($1, 'reflection@dev', 'ok', 'reflection', 0.40)", 'solo-' + tag)
    assert await s.repair_session_costs() >= 5
    fixed = {r['turn_id']: r for r in await s._pool.fetch(
        "SELECT turn_id, cost_usd, session_cost_usd, session_id, "
        "model_usage::text AS mu FROM turn_outcomes WHERE turn_id LIKE $1",
        '%-' + tag)}
    costs = [round(fixed[t]['cost_usd'], 6) for t, _, _ in old]
    assert costs == [0.20, 0.30, 0.40, 0.30], costs
    assert [fixed[t]['session_cost_usd'] for t, _, _ in old] == [0.20, 0.50, 0.90, 0.30]
    assert json.loads(fixed['o3-' + tag]['mu'])['main']['output_tokens'] == 3
    assert fixed['o1-' + tag]['session_id'] == 'live-' + tag
    assert fixed['solo-' + tag]['cost_usd'] == 0.40
    assert fixed['solo-' + tag]['session_cost_usd'] == 0.40
    assert await s.repair_session_costs() == 0
    # The next live turn of that conversation is measured from its last row.
    base = await s.session_baseline('live-' + tag, 'next-' + tag)
    assert base['cost_usd'] == 0.30, base

    async def old_rows(conv_id, rows):
        # Old-style rows: the session TOTAL in cost_usd, no session columns.
        for i, (turn_id, total, kind) in enumerate(rows):
            await s.create_conversation_turn(turn_id, conv_id, 'dev@localhost', kind)
            await s._pool.execute(
                "UPDATE conversation_turns "
                "SET started_at = now() + $2 * interval '1 second' "
                "WHERE turn_id = $1", turn_id, 100 + i)
            await s._pool.execute(
                "INSERT INTO turn_outcomes (turn_id, user_email, outcome, kind, "
                "cost_usd) VALUES ($1, 'dev@localhost', 'ok', $2, $3)",
                turn_id, kind, total)

    async def costs_of(ids):
        got = {r['turn_id']: r['cost_usd'] for r in await s._pool.fetch(
            "SELECT turn_id, cost_usd FROM turn_outcomes "
            "WHERE turn_id = ANY($1::text[])", ids)}
        return [round(got[i], 6) for i in ids]

    # An older image wrote two more totals after the repair (a rollback, then
    # this image again). They are measured from the repaired row before
    # them, not as if the session had just begun.
    late = ['o5-' + tag, 'o6-' + tag]
    await old_rows(conv, [(late[0], 0.60, 'chat'), (late[1], 0.90, 'chat')])
    assert await s.repair_session_costs() == 2
    assert await costs_of(late) == [0.30, 0.30], await costs_of(late)

    # A limit cuts a conversation in two; the second run carries on from the
    # first, and the answer is the one an unlimited run gives.
    cut = 'cut-' + tag
    await s.create_conversation(cut, 'dev@localhost')
    ids = [f'c{n}-{tag}' for n in range(4)]
    await old_rows(cut, list(zip(ids, [0.20, 0.50, 0.90, 1.00], ['chat'] * 4)))
    assert await s.repair_session_costs(limit=3) == 3
    assert await s.repair_session_costs(limit=3) == 1
    assert await costs_of(ids) == [0.20, 0.30, 0.40, 0.10], await costs_of(ids)

    # A scheduled run starts a session of its own, and the chat's next turn
    # resumes that one.
    sch = 'sch-' + tag
    await s.create_conversation(sch, 'dev@localhost')
    ids = [f's{n}-{tag}' for n in range(4)]
    await old_rows(sch, list(zip(
        ids, [0.10, 0.15, 0.40, 0.45], ['chat', 'chat', 'scheduled', 'chat'])))
    assert await s.repair_session_costs() == 4
    assert await costs_of(ids) == [0.10, 0.05, 0.40, 0.05], await costs_of(ids)

    # The repair has not run (it failed at boot) and a live turn arrives on a
    # session no row names. It is measured from the conversation's last
    # unrepaired total, and a scheduled run from nothing.
    raw = 'raw-' + tag
    await s.create_conversation(raw, 'dev@localhost')
    await old_rows(raw, [('r0-' + tag, 0.20, 'chat'), ('r1-' + tag, 0.50, 'chat')])
    await s.create_conversation_turn('r2-' + tag, raw, 'dev@localhost')
    await s.create_conversation_turn('r3-' + tag, raw, 'dev@localhost', 'scheduled')
    base = await s.session_baseline('unseen-' + tag, 'r2-' + tag)
    assert base == {'cost_usd': 0.50, 'models': None}, base
    assert await s.session_baseline('unseen-' + tag, 'r3-' + tag) is None
    assert await s.session_baseline('unseen-' + tag, 'nowhere-' + tag) is None
    # A stopped turn in between left a row with no figures: it is passed over.
    await s.create_conversation_turn('r4-' + tag, raw, 'dev@localhost')
    await s._pool.execute(
        "UPDATE conversation_turns SET started_at = now() + interval '150 seconds' "
        "WHERE turn_id = $1", 'r4-' + tag)
    await s.record_turn_outcome('r4-' + tag, 'dev@localhost', 'stopped', None, [])
    base = await s.session_baseline('unseen-' + tag, 'r2-' + tag)
    assert base == {'cost_usd': 0.50, 'models': None}, base
    # A scheduled run that left no figures (stopped, cut off) still began a
    # new session: the chat turn after it is not measured from the old one.
    await s.create_conversation_turn('r5-' + tag, raw, 'dev@localhost', 'scheduled')
    await s._pool.execute(
        "UPDATE conversation_turns SET started_at = now() + interval '160 seconds' "
        "WHERE turn_id = $1", 'r5-' + tag)
    await s.record_turn_outcome(
        'r5-' + tag, 'dev@localhost', 'stopped', None, [], kind='scheduled')
    # It failed in setup and began no session: the old one carries on.
    base = await s.session_baseline('unseen-' + tag, 'r2-' + tag)
    assert base == {'cost_usd': 0.50, 'models': None}, base
    # It got as far as a session of its own: nothing before it counts.
    await s._pool.execute(
        "INSERT INTO conversation_events (conversation_id, seq, turn_id, kind, data) "
        "VALUES ($1, 900001, $2, 'session', 'fresh')", raw, 'r5-' + tag)
    assert await s.session_baseline('unseen-' + tag, 'r2-' + tag) is None
    assert await s.repair_session_costs() == 2

    # After a rollback: this image recorded a turn on the session (total
    # 0.10), an older image then wrote two totals with no session columns,
    # and the repair has not run. The newest total wins over the row that
    # names the session, which is stale.
    back = 'back-' + tag
    await s.create_conversation(back, 'dev@localhost')
    await s.set_conversation_session(back, 'stale-' + tag)
    await s.create_conversation_turn('b0-' + tag, back, 'dev@localhost')
    await s.record_turn_outcome(
        'b0-' + tag, 'dev@localhost', 'ok', None, [], kind='chat',
        usage={'cost_usd': 0.10, 'session_cost_usd': 0.10,
               'session_id': 'stale-' + tag})
    await old_rows(back, [('b1-' + tag, 0.30, 'chat'), ('b2-' + tag, 0.50, 'chat')])
    await s.create_conversation_turn('b3-' + tag, back, 'dev@localhost')
    await s._pool.execute(
        "UPDATE conversation_turns SET started_at = now() + interval '200 seconds' "
        "WHERE turn_id = $1", 'b3-' + tag)
    base = await s.session_baseline('stale-' + tag, 'b3-' + tag)
    assert base == {'cost_usd': 0.50, 'models': None}, base
    # Once repaired, the session's own latest row answers, with the same total.
    assert await s.repair_session_costs() == 2
    assert await costs_of(['b1-' + tag, 'b2-' + tag]) == [0.20, 0.20]
    base = await s.session_baseline('stale-' + tag, 'b3-' + tag)
    assert base['cost_usd'] == 0.50, base

    # --- the Costs view's one query (app/costview.py does the arithmetic) ---
    from datetime import UTC, datetime, timedelta
    from app import costview
    cv = 'cv-' + uuid.uuid4().hex
    who = 'a@example.test'
    await s.create_conversation(cv, who, 'Cost view')
    base = datetime.now(UTC) - timedelta(hours=3)
    async with s._pool.acquire() as c:
        # Three turns: the third starts over two hours after the second ended.
        for n, start in enumerate([0, 15, 150]):
            await c.execute(
                "INSERT INTO conversation_turns (turn_id, conversation_id, "
                "actor_email, state, started_at, ended_at, kind) "
                "VALUES ($1, $2, $3, 'done', $4, $5, 'chat')",
                f'{cv}-{n}', cv, who,
                base + timedelta(minutes=start),
                base + timedelta(minutes=start + 5),
            )
    split = {'m-main': {'cost_usd': 0.02, 'output_tokens': 100}}
    for n in range(3):
        await s.record_turn_outcome(
            f'{cv}-{n}', who, 'ok', None,
            ['kb-curator', 'ingest'] if n == 1 else [],
            kind='chat',
            usage={
                'input_tokens': 5, 'output_tokens': 100,
                'cache_read_tokens': 9000 if n else 0,
                'cache_write_tokens': 400, 'cache_write_1h_tokens': 300,
                'cost_usd': 0.02, 'model_rounds': 2, 'models': split,
            },
        )
    now = datetime.now(UTC)
    day = timedelta(days=1)
    rows = await s.cost_rows(now - day, now + day, 10_000)
    mine = {r['turn_id']: r for r in rows if r['conversation_id'] == cv}
    assert len(mine) == 3, mine.keys()
    first, second, third = (mine[f'{cv}-{n}'] for n in range(3))
    assert first['prev_ended_at'] is None and first['title'] == 'Cost view'
    assert second['prev_ended_at'] == first['ended_at'], second
    assert second['skills'] == ['ingest', 'kb-curator'], second['skills']
    assert second['person'] == who
    assert third['models'] == split, third['models']
    assert third['cache_write_1h_tokens'] == 300
    stamps = [r['recorded_at'] for r in rows]
    assert stamps == sorted(stamps, reverse=True)
    # A turn recorded outside a conversation is a row too, with no clock.
    assert any(
        r['conversation_id'] is None and r['started_at'] is None for r in rows
    )
    # The range is honoured, and one more row than the limit comes back so
    # the caller can say the range was cut short.
    assert await s.cost_rows(now + timedelta(hours=1), now + day, 10) == []
    assert len(await s.cost_rows(None, now + day, 2)) == 3
    view = costview.build(
        rows, costview.normalise({'range': '7d', 'group': 'conversation'}, now)
    )
    cold = next(c for c in view['checks'] if c['id'] == 'cold_resumes')
    assert f'{cv}-2' in [t['turn_id'] for t in cold['turns']], cold
    assert any(
        b['key'] == cv and b['label'] == 'Cost view' and b['turns'] == 3
        for b in view['breakdown']
    )
    await s.close()

asyncio.run(main())
"""


def test_the_cost_ledger_and_decision_log_work_against_real_postgres(stack):
    app_exec("python", "-c", COST_AND_DECISION_SCRIPT)

    costs = httpx.get(f"{stack}/api/costs", timeout=10).json()
    assert any(w["kind"] == "chat" and w["costed"] >= 2 for w in costs["weeks"])
    assert any(m["model"] == "small-model" for m in costs["models"])
    assert any(e["effort"] == "medium" for e in costs["effort"])
    assert any(c["purpose"] == "title" for c in costs["side_calls"])

    # The Costs view over the same rows, through the real route: the query
    # string is read, a value the view does not offer falls back, and the
    # page that draws it is served with its script.
    view = httpx.get(
        f"{stack}/api/costs/explore",
        params={"range": "7d", "group": "nonsense", "kind": "chat"},
        timeout=10,
    ).json()
    assert view["params"]["group"] == "kind"
    assert view["params"]["filters"] == {"kind": ["chat"]}
    assert 0 < view["shown"] < view["total"]
    assert view["summary"]["turns"] == view["shown"]
    assert [g["key"] for g in view["series"]["groups"]] == ["chat"]
    assert len(view["series"]["buckets"]) == 7
    assert len(view["checks"]) == 9
    assert any(c["purpose"] == "title" for c in view["side_calls"])
    assert isinstance(view["decisions"], list)
    page = httpx.get(f"{stack}/costs", timeout=10)
    assert page.status_code == 200
    assert "/static/costs.js?v=" in page.text

    decisions = httpx.get(f"{stack}/api/decisions", timeout=10).json()
    assert any(row["purpose"] == "reflect" for row in decisions["decisions"])
    assert decisions["input_tokens"] >= 250
    assert decisions["estimated_cost_usd"] > 0


# --- what the related-pages lookups did (GET /api/related) -------------------
#
# One statement the fast tier never executes: the latest `related` events,
# each with the Reads that came after it in the same turn. "After" and "same
# turn" are both in the SQL, and getting either wrong still returns rows.

RELATED_SUMMARY_SCRIPT = """
import asyncio
import json
import uuid
from app import interact, kb, related
from app.config import config
from app.session_store import PostgresSessionStore

def read(path, tool_id):
    tool_input = {'file_path': str(kb.workspace_root() / path)}
    return interact.json_event(
        id=tool_id, name='Read',
        detail=interact.describe_tool_input('Read', tool_input),
        target={}, agent='')

def offered(turn, path, distance, ms):
    return json.dumps({
        'turn_id': turn, 'status': 'ok', 'ms': ms, 'fallback': False,
        'mode': 'hybrid', 'guides': [], 'passed_over': [],
        'pages': [{'path': path, 'why': 'near', 'distance': distance}]})

async def main():
    s = PostgresSessionStore(config.session_database_url)
    await s.start()
    conv, other = uuid.uuid4().hex, uuid.uuid4().hex
    t1, t2, t3 = (uuid.uuid4().hex for _ in range(3))
    await s.create_conversation(conv, 'dev@localhost')
    await s.create_conversation(other, 'dev@localhost')
    a, b, c = 'wiki/rel/a.md', 'wiki/rel/b.md', 'wiki/rel/c.md'
    events = [
        # Read BEFORE the page was offered: not a read of the offer.
        (t1, 'tool_use', read(a, 'x1')),
        (t1, 'related', offered(t1, a, 0.41, 310)),
        (t1, 'tool_use', interact.json_event(
            id='x2', name='Grep', detail='Read me', target={}, agent='')),
        (t1, 'text', 'I will Read "Read" it'),
        # Offered in one turn, read in the next: not counted, by design.
        (t2, 'related', offered(t2, b, 0.52, 480)),
        (t3, 'tool_use', read(b, 'x3')),
        (t3, 'related', offered(t3, c, 0.58, 900)),
        (t3, 'tool_use', read(c, 'x4')),
        (t3, 'related', json.dumps({
            'turn_id': t3, 'status': 'timeout', 'ms': 2001,
            'pages': [], 'guides': [], 'passed_over': []})),
    ]
    await s.append_conversation_events(conv, [
        {'seq': i, 'turn_id': turn, 'kind': kind, 'data': data}
        for i, (turn, kind, data) in enumerate(events, start=1)])
    # The same turn id and a later seq, in ANOTHER conversation.
    await s.append_conversation_events(other, [
        {'seq': 99, 'turn_id': t1, 'kind': 'tool_use', 'data': read(a, 'x5')}])

    rows = await s.related_lookups(4)
    assert len(rows) == 4, rows
    mine = [(json.loads(r['data']), r['tools']) for r in rows]
    by_path = {e['pages'][0]['path']: tools for e, tools in mine if e['pages']}
    assert by_path[a] == [], by_path       # before it, a Grep, another chat
    assert by_path[b] == [], by_path       # a later turn
    assert [json.loads(t)['id'] for t in by_path[c]] == ['x4'], by_path
    assert [e['status'] for e, _ in mine] == ['ok', 'ok', 'ok', 'timeout'], mine
    assert rows[0]['created_at'] is not None

    out = related.summarise(rows)
    assert out['outcomes'] == {'ok': 3, 'timeout': 1, 'error': 0}, out
    assert out['ms'] == {'n': 3, 'median': 480, 'p90': 900, 'max': 900}, out
    near = out['offered']['by_why']['near']
    assert (near['pages'], near['read']) == (3, 1), near
    assert near['read_distance']['max'] == 0.58, near

    # The limit keeps the LATEST lookups, not the first ones.
    newest = [json.loads(r['data']) for r in await s.related_lookups(1)]
    assert [e['status'] for e in newest] == ['timeout'], newest
    await s.close()

asyncio.run(main())
"""


def test_the_related_pages_summary_works_against_real_postgres(stack):
    app_exec("python", "-c", RELATED_SUMMARY_SCRIPT)

    out = httpx.get(f"{stack}/api/related", timeout=10).json()
    assert out["settings"]["timeout_ms"] == 2000
    assert out["limit"] >= out["lookups"] >= 4
    assert out["outcomes"]["timeout"] >= 1
    assert out["ms"]["n"] >= 3
    assert out["offered"]["by_why"]["near"]["read"] >= 1


def test_healthz_reports_the_decision_model_as_off_without_a_key(stack):
    """conftest blanks TYPESAFE_API_KEY for this stack in every tier, so `off`
    is the only correct answer here - and `off` means no request is ever made.
    Not folded into `ok`: see the comment beside it in app/main.py."""
    health = httpx.get(f"{stack}/healthz", timeout=10).json()

    assert health["decisions"] == {
        "state": "off",
        "model": None,
        "asking": [],
        "enforcing": [],
        "last_call": None,
    }


EDIT_PROBE_SCRIPT = """
from pathlib import Path

root = Path('/mnt/kb/memory/edit-probe')
root.mkdir(parents=True, exist_ok=True)
(root / 'page.md').write_text(
    '---\\ntitle: Ragu\\ncuisine: italian\\nholder: [brian, laura]\\n---\\n'
    '# Ragu\\n\\nSlow.\\n'
)
print('written')
"""


def test_a_hand_edit_keeps_the_frontmatter_on_the_real_store(stack):
    """The one thing the fast tier cannot show about `kb.write_kb_body`.

    `headers` is full-replace on every write, and the store re-renders
    frontmatter on the way out (sorted keys, `title` in its own column). A
    body edit hands back the block exactly as the mount served it, and this
    asserts the store agrees that is the same fields - against a real mount,
    because the fast tier's double is an ordinary directory that would keep
    any bytes at all. Then the undo, through the same write.
    """
    app_exec("python", "-c", EDIT_PROBE_SCRIPT)
    path = "edit-probe/page.md"

    def fields():
        res = httpx.get(f"{stack}/api/kb/file", params={"path": path}, timeout=10)
        return res.json()

    before = fields()
    source = httpx.get(f"{stack}/api/kb/source", params={"path": path}, timeout=10)
    assert source.status_code == 200, source.text
    assert "cuisine" not in source.json()["body"], "frontmatter reached the editor"

    saved = httpx.put(
        f"{stack}/api/kb/file",
        json={
            "path": path,
            "body": source.json()["body"].replace("Slow.", "Slower."),
            "base_sha": source.json()["sha"],
        },
        timeout=20,
    )
    assert saved.status_code == 200, saved.text

    after = fields()
    assert "Slower." in after["content"]
    assert after["fields"] == before["fields"]
    assert after["fields"]["holder"] == ["brian", "laura"]

    stale = httpx.put(
        f"{stack}/api/kb/file",
        json={"path": path, "body": "mine\n", "base_sha": source.json()["sha"]},
        timeout=20,
    )
    assert stale.status_code == 409

    undone = httpx.post(
        f"{stack}/api/kb/edits/{saved.json()['edit_id']}/undo", json={}, timeout=20
    )
    assert undone.status_code == 200, undone.text
    restored = fields()
    assert "Slow." in restored["content"]
    assert "Slower." not in restored["content"]
    assert restored["fields"] == before["fields"]


RESTART_REBUILD_SCRIPT = """
import asyncio
import json
import uuid

from app import main
from app.config import config
from app.conversations import conversations
from app.session_store import PostgresSessionStore

ids = {k: uuid.uuid4().hex for k in ('conv', 'old', 'later', 'bare')}
print('IDS=' + json.dumps(ids))


def msg(text, turn_id):
    return json.dumps({'text': text, 'turn_id': turn_id})


def ev(seq, turn_id, kind, data):
    return {'seq': seq, 'turn_id': turn_id, 'kind': kind, 'data': data,
            'actor': 'dev@localhost'}


async def main_():
    s = PostgresSessionStore(config.session_database_url)
    await s.start()
    conv, old, later, bare = ids['conv'], ids['old'], ids['later'], ids['bare']
    await s.create_conversation(conv, 'dev@localhost', 'Recipes')
    for turn in (old, later):
        await s.create_conversation_turn(turn, conv, 'dev@localhost')
    await s.set_conversation_turn_savepoint(old, 'turn-' + old)
    await s.append_conversation_events(conv, [
        ev(1, old, 'user_message', msg('where is the soup', old)),
        ev(2, old, 'text_delta', 'It is in '),
        ev(3, old, 'text_delta', 'wiki/soup.md'),
        ev(4, old, 'text', 'It is in wiki/soup.md'),
        ev(5, old, 'agent_text', 'subagent words'),
        ev(6, None, 'signal', json.dumps({'turn_id': old, 'beads': ['kb-1']})),
        ev(7, later, 'user_message', msg('and the bread?', later)),
    ])
    await s.record_turn_outcome(old, 'dev@localhost', 'ok', None,
                                ['kb-curator', 'ingest'], kind='chat', usage={})
    await s.mark_turn_outcome(old, 'flagged')

    # The three queries, as the store answers them.
    facts = await s.conversation_turn_facts(old)
    assert facts['conversation_id'] == conv, facts
    assert facts['title'] == 'Recipes', facts
    assert facts['savepoint'] == 'turn-' + old, facts
    assert facts['outcome'] == 'flagged', facts
    assert facts['skills'] == ['ingest', 'kb-curator'], facts
    assert facts['state'] == 'running', facts
    # A turn with no outcome row and no skills still reads back, with [].
    await s.create_conversation_turn(bare, conv, 'dev@localhost')
    facts = await s.conversation_turn_facts(bare)
    assert facts['skills'] == [] and facts['outcome'] is None, facts
    assert await s.conversation_turn_facts('no-such-turn') is None

    rows = {r['turn_id']: r for r in await s.conversation_turns_by_id([later, old])}
    assert set(rows) == {later, old}, rows
    assert json.loads(rows[later]['first_message'])['text'] == 'and the bread?', rows
    assert rows[old]['title'] == 'Recipes' and rows[old]['started_at'], rows
    assert await s.conversation_turns_by_id([]) == []

    # What a revert to `old` undoes that kb.git cannot name: turns since it
    # with no savepoint (the amendment in docs/decisions/0003).
    gap = await s.conversation_turns_without_savepoint(rows[old]['started_at'], old)
    gap_rows = {r['turn_id']: r for r in gap}
    assert old not in gap_rows and {later, bare} <= set(gap_rows), gap
    assert json.loads(gap_rows[later]['first_message'])['text'] == 'and the bread?'
    assert gap_rows[later]['title'] == 'Recipes', gap

    events = await s.read_turn_events(conv, old)
    assert [e['seq'] for e in events] == [1, 2, 3, 4, 5], events

    # And the path a restart takes: nothing in the registry, all from Postgres.
    conversations.attach_store(s)
    turn = await main._load_turn(old)
    assert turn is not None and main.registry.get(old) is None
    assert turn.prompt == 'where is the soup', turn.prompt
    assert turn.savepoint == 'turn-' + old and turn.human_label == 'flagged'
    assert await main._reply_text(turn) == 'It is in wiki/soup.md'
    described = await main._describe_savepoints(['turn-' + later, 'reflect-x'])
    assert described[0]['text'] == 'and the bread?', described
    assert described[0]['conversation'] == 'Recipes', described
    assert described[1]['kind'] == 'reflection', described
    await s.close()

asyncio.run(main_())
"""


def test_flag_and_revert_rebuild_a_turn_from_real_postgres(stack):
    """The restart path's SQL, run for real: the fast tier only fakes it.

    Rows are written from a separate process, so the serving app has never
    held these turns in memory - which is exactly what a deploy leaves.
    """
    out = app_exec("python", "-c", RESTART_REBUILD_SCRIPT)
    line = next(x for x in out.stdout.splitlines() if x.startswith("IDS="))
    ids = json.loads(line.removeprefix("IDS="))

    # Through the running server: it rebuilds the turn from Postgres, finds a
    # savepoint git has never seen, and refuses rather than resetting anything.
    response = httpx.post(f"{stack}/api/turns/{ids['old']}/revert", json={}, timeout=30)
    assert response.status_code == 409, response.text
    assert "no longer in the history" in response.json()["detail"]
    missing = httpx.post(f"{stack}/api/turns/no-such-turn/revert", json={}, timeout=30)
    assert missing.status_code == 404, missing.text


EMPTY_SWEEP_SCRIPT = """
import asyncio
import uuid

from app.config import config
from app.session_store import PostgresSessionStore


async def main_():
    s = PostgresSessionStore(config.session_database_url)
    await s.start()
    ids = {k: uuid.uuid4().hex for k in ('empty', 'event', 'turn', 'session', 'title')}
    for key, conv in ids.items():
        await s.create_conversation(
            conv, 'dev@localhost', 'Soup' if key == 'title' else None)
    await s.append_conversation_events(
        ids['event'], [{'seq': 1, 'kind': 'kb_edit', 'data': '{}'}])
    await s.create_conversation_turn(uuid.uuid4().hex, ids['turn'], 'dev@localhost')
    await s.set_conversation_session(ids['session'], 'some-session')
    deleted = await s.delete_empty_conversations()
    assert deleted >= 1, deleted
    left = {k for k, conv in ids.items() if await s.get_conversation(conv)}
    assert left == {'event', 'turn', 'session', 'title'}, left
    assert await s.delete_empty_conversations() == 0

    # Which chats the page may open by itself: not one a run spoke in last.
    async def unattended(conv):
        rows = await s.list_conversations()
        return next(r['unattended'] for r in rows if r['id'] == conv)

    conv = ids['title']
    seen = [await unattended(conv)]
    await s.set_conversation_news(conv)  # a note about a skipped run, no turn
    seen.append(await unattended(conv))
    await s.create_conversation_turn('r-' + conv, conv, 'dev@localhost', 'scheduled')
    seen.append(await unattended(conv))
    await s.create_conversation_turn('p-' + conv, conv, 'dev@localhost', 'chat')
    seen.append(await unattended(conv))
    assert seen == [False, True, True, False], seen
    await s.close()

asyncio.run(main_())
"""


def test_only_conversations_holding_nothing_are_swept(stack):
    app_exec("python", "-c", EMPTY_SWEEP_SCRIPT)


def test_a_chat_is_listed_once_something_is_said_in_it(stack):
    def listed() -> set[str]:
        body = httpx.get(f"{stack}/api/conversations", timeout=10).json()
        return {c["id"] for c in body["conversations"]}

    wait_until_idle(stack)
    conversation_id = httpx.post(f"{stack}/api/conversations", timeout=10).json()[
        "conversation_id"
    ]
    assert conversation_id not in listed()
    response = httpx.post(
        f"{stack}/api/conversations/{conversation_id}/messages",
        json={"message": "hello"},
        timeout=30,
    )
    assert response.status_code == 202, response.text
    assert conversation_id in listed()
    wait_until_idle(stack)


# --- search over what was said in chat (docs/decisions/0029) -----------------
#
# The fast tier covers how a chat becomes passages. These are the parts only
# Postgres can answer: that the generated column and the OR query are accepted
# at all, that a word streamed in two pieces is found, and what ranks first.

CHAT_SEARCH_SCRIPT = """
import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

from app import chat_search
from app.config import config
from app.session_store import PostgresSessionStore

# Letters only: a hex id tokenises as a number, which the stemmer treats
# differently from the words a person types.
TOK = 'zq' + ''.join(chr(ord('a') + int(c, 16)) for c in uuid.uuid4().hex[:10])
ids = {k: uuid.uuid4().hex
       for k in ('long', 'other', 'gone', 't1', 't2', 't3', 't4', 't5')}


def msg(text):
    return json.dumps({'text': text})


def turn(seq, turn_id, question, *pieces, done=True):
    events = [{'seq': seq, 'turn_id': turn_id, 'kind': 'user_message',
               'data': msg(question), 'actor': 'dev@localhost'}]
    for piece in pieces:
        events.append({'seq': seq + len(events), 'turn_id': turn_id,
                       'kind': 'text_delta', 'data': piece})
    if done:
        events.append({'seq': seq + len(events), 'turn_id': turn_id,
                       'kind': 'turn_done', 'data': '{}'})
    return events


async def main_():
    s = PostgresSessionStore(config.session_database_url)
    await s.start()
    await chat_search.start(s)
    await chat_search.start(s)  # the schema is safe to create twice
    assert chat_search.status()['state'] == 'ready', chat_search.status()

    long, other, gone = ids['long'], ids['other'], ids['gone']
    await s.create_conversation(long, 'dev@localhost', 'Boiler service')
    await s.create_conversation(other, 'dev@localhost', 'Dinner')
    await s.create_conversation(gone, 'dev@localhost', 'Deleted')

    # The token is streamed in two pieces, so no event row holds it whole.
    first = turn(1, ids['t1'], 'when is the boiler due',
                 'The ' + TOK[:5], TOK[5:] + ' boiler is due in March.')
    filler = turn(len(first) + 1, ids['t2'], TOK + ' again',
                  TOK + ' once. ', TOK + ' twice.')
    filler += turn(len(first) + len(filler) + 1, ids['t5'], TOK + ' a third time',
                   TOK + ' and a fourth.')
    await s.append_conversation_events(long, first + filler)
    await s.append_conversation_events(
        other, turn(1, ids['t3'], 'what is for dinner',
                    TOK + ' stew, with dumplings and carrots and leeks, and '
                    'bread from the bakery on the corner if it is still open.'))
    await s.append_conversation_events(
        gone, turn(1, ids['t4'], TOK + ' in a chat that goes away', 'Noted.'))
    await s.record_turn_outcome(ids['t1'], 'dev@localhost', 'ok', None, [],
                                kind='chat', usage={})
    await s.mark_turn_outcome(ids['t1'], 'flagged')

    written = sum([await chat_search.index(c) for c in (long, other, gone)])
    assert written == 10, written
    assert await chat_search.index(long) == 0

    # 1. A word that arrived as two deltas is found, in the agent's reply.
    hits = await chat_search.search(TOK, limit=20)
    mine = [h for h in hits if h.conversation_id in (long, other, gone)]
    assert len(mine) == 7, [(h.title, h.seq, h.snippet) for h in mine]
    reply = next(h for h in mine if h.conversation_id == long and h.seq == 2)
    assert reply.role == 'agent', reply
    assert '**' + TOK + '**' in reply.snippet, reply.snippet
    assert reply.outcome == 'flagged', reply
    assert reply.title == 'Boiler service', reply

    # 2. Every term is optional, and a passage holding all of them is first.
    hits = await chat_search.search(TOK + ' boiler march', limit=20)
    assert hits[0].conversation_id == long and hits[0].seq == 2, hits[0]
    assert hits[0].has_all, hits[0]
    assert any(not h.has_all for h in hits), hits
    hits = await chat_search.search(TOK + ' dishwasher', limit=20)
    assert len([h for h in hits if TOK in h.snippet.replace('**', '')]) == 7, hits

    # 3. One chat's fourth match waits behind another chat's first - here
    #    the other chat's only match is its weakest, a long passage that
    #    names the word once, so on score alone it would come last.
    hits = await chat_search.search(TOK, limit=20)
    order = [h.conversation_id for h in hits if h.conversation_id in (long, other)]
    assert order.count(long) == 5 and order.count(other) == 1, order
    assert other in order[:4] and order[4:] == [long, long], order

    # 4. Dates bound it, and a query of nothing but stopwords finds nothing.
    tomorrow = datetime.now(tz=UTC) + timedelta(days=1)
    assert await chat_search.search(TOK, after=tomorrow) == []
    assert len(await chat_search.search(TOK, before=tomorrow, limit=20)) == 7
    assert await chat_search.search('what did we') == []
    assert await chat_search.search('') == []

    # 5. A turn still running is not indexed; once it ends, it is, whole.
    open_turn = uuid.uuid4().hex
    tail = len(first) + len(filler) + 1
    await s.append_conversation_events(
        long, turn(tail, open_turn, 'and the radiators', TOK + 'x half', done=False))
    assert await chat_search.index(long) == 0
    assert (await s.conversations_to_index(long))[0][1] == tail - 1
    await s.append_conversation_events(long, [
        {'seq': tail + 2, 'turn_id': open_turn, 'kind': 'text_delta',
         'data': ' an answer.'},
        {'seq': tail + 3, 'turn_id': open_turn, 'kind': 'turn_done', 'data': '{}'},
    ])
    assert await chat_search.index(long) == 2
    chat, around = await s.read_passages_around(long, tail + 1, 2)
    assert chat['title'] == 'Boiler service', chat
    assert [r['seq'] for r in around] == sorted(r['seq'] for r in around), around
    assert around[-1]['content'] == TOK + 'x half an answer.', around
    assert around[-2]['content'] == 'and the radiators', around
    assert len(around) == 3, around
    text = await chat_search.read(long, tail + 1, 2)
    assert 'the passage you asked for' in text, text

    # 6. The mark only moves forward, and a deleted chat takes its passages.
    mark = (await s.conversations_to_index(long))[0][1]
    await s.write_passages(long, [], 1)
    assert (await s.conversations_to_index(long))[0][1] == mark
    async with s._conn() as conn:
        await conn.execute('DELETE FROM conversations WHERE id = $1', gone)
    hits = await chat_search.search(TOK, limit=20)
    assert gone not in {h.conversation_id for h in hits}, hits
    assert (await s.read_passages_around(gone, 1, 2)) == (None, [])
    await s.close()

asyncio.run(main_())
"""


def test_what_was_said_in_chat_is_found_on_the_real_store(stack):
    app_exec("python", "-c", CHAT_SEARCH_SCRIPT)


CHAT_SEARCH_EDGES_SCRIPT = """
import asyncio
import json
import re
import uuid

import asyncpg

from app import chat_search
from app.config import config
from app.session_store import PostgresSessionStore

TOK = 'zq' + ''.join(chr(ord('a') + int(c, 16)) for c in uuid.uuid4().hex[:10])
ids = {k: uuid.uuid4().hex for k in ('chat', 'odd', 'long', 'swept', 'stood')}


def event(seq, turn_id, kind, data, actor=None):
    return {'seq': seq, 'turn_id': turn_id, 'kind': kind, 'data': data,
            'actor': actor}


async def main_():
    s = PostgresSessionStore(config.session_database_url)
    await s.start()
    await chat_search.start(s)
    assert chat_search.status()['state'] == 'ready', chat_search.status()
    chat, odd = ids['chat'], ids['odd']
    await s.create_conversation(chat, 'dev@localhost', 'Long answers')
    await s.create_conversation(odd, 'dev@localhost', 'Odd characters')

    # 1. A reply cut into ten pieces, the word in the eighth. Search gives
    #    the piece's address, and read returns the pieces around THAT one.
    paragraphs = [('paragraph %d ' % n) + 'filler words ' * 105 for n in range(10)]
    paragraphs[7] += TOK
    await s.append_conversation_events(chat, [
        event(1, ids['long'], 'user_message',
              json.dumps({'text': 'tell me everything'}), 'dev@localhost'),
        event(2, ids['long'], 'text_delta', '\\n\\n'.join(paragraphs)),
        event(3, ids['long'], 'turn_done', '{}'),
    ])
    assert await chat_search.index(chat) == 11
    (hit,) = [h for h in await chat_search.search(TOK) if h.conversation_id == chat]
    assert (hit.seq, hit.part) == (2, 7), hit
    _, rows = await s.read_passages_around(chat, 2, 3, 7)
    assert [(r['seq'], r['part']) for r in rows] == [(2, n) for n in range(4, 10)], rows
    assert {r['last_part'] for r in rows} == {9}, rows
    text = await chat_search.read(chat, hit.seq, 3, hit.part)
    assert text.count('the passage you asked for') == 1, text
    marked = next(l for l in text.splitlines() if 'you asked for' in l)
    assert marked.startswith('[at=2 part=7]'), marked
    assert 'Earlier: at=2 part=3.' in text, text

    #    And every piece is reachable by following "Later" from the start.
    seen, addr = set(), (1, 0)
    for _ in range(12):
        text = await chat_search.read(chat, addr[0], 3, addr[1])
        seen |= {int(m) for m in re.findall(r'\\[at=2 part=(\\d+)\\]', text)}
        seen |= {0} if '[at=2]' in text else set()
        later = re.search(r'Later: at=(\\d+)(?: part=(\\d+))?\\.', text)
        addr = (int(later.group(1)), int(later.group(2) or 0))
        if addr[0] > 2:
            break
    assert seen == set(range(10)), seen

    # 2. What Postgres will not hold. It does refuse it - which is why a
    #    passage is cleaned before it is written...
    row = {'seq': 50, 'part': 0, 'turn_id': None, 'role': 'person',
           'actor': 'dev@localhost', 'said_at': rows[0]['said_at'],
           'content': 'a nul \\x00 here'}
    try:
        await s.write_passages(chat, [row], 50)
    except asyncpg.DataError:
        pass
    else:
        raise AssertionError('Postgres took a NUL in a text value')
    assert (await s.conversations_to_index(chat))[0][1] == 3

    #    ...so a message holding one, as the log stores it, is indexed.
    await s.append_conversation_events(odd, [
        event(1, ids['stood'], 'user_message',
              json.dumps({'text': TOK + 'odd \\x00 and \\ud83d pasted'}),
              'dev@localhost'),
        event(2, ids['stood'], 'text_delta', 'Noted.'),
        event(3, ids['stood'], 'turn_done', '{}'),
    ])
    assert await chat_search.index(odd) == 2
    assert (await s.conversations_to_index(odd))[0][1] == 3
    (found,) = await chat_search.search(TOK + 'odd')
    assert found.conversation_id == odd, found

    #    ...and if something still gets through, it costs one row and the
    #    mark moves on, where it used to hold the chat's mark for good.
    good = dict(row, seq=51, content=TOK + 'kept')
    surrogate = dict(row, seq=52, content='half a pair \\ud83d')
    assert await chat_search._store_passages(s, chat, [row, good, surrogate], 52) == 1
    assert (await s.conversations_to_index(chat))[0][1] == 52
    assert [h.seq for h in await chat_search.search(TOK + 'kept')] == [51]

    # 3. A turn that a revert of an earlier one took with it says so, in
    #    search and in read; one that stood does not. Recorded twice is once.
    await s.append_conversation_events(chat, [
        event(60, ids['swept'], 'user_message',
              json.dumps({'text': 'add it'}), 'dev@localhost'),
        event(61, ids['swept'], 'text_delta', 'Added ' + TOK + 'swept to the page.'),
        event(62, ids['swept'], 'turn_done', '{}'),
    ])
    assert await chat_search.index(chat) == 2
    for _ in range(2):
        await chat_search.note_undone([(chat, ids['swept']), (None, 'no-chat')])
    (swept,) = await chat_search.search(TOK + 'swept')
    assert swept.undone and swept.outcome is None, swept
    assert not found.undone and not hit.undone
    text = await chat_search.read(chat, 61, 1)
    assert text.count('rolled back with it') == 2, text  # the ask and the reply
    assert 'rolled back with it' in chat_search.render_results([swept], TOK)

    # 4. A message sent mid-turn is filed where the agent read it. The read
    #    marker's payload has to survive the query that drops most payloads.
    mid = uuid.uuid4().hex
    await s.append_conversation_events(chat, [
        event(70, mid, 'user_message',
              json.dumps({'text': 'plan the weekend'}), 'dev@localhost'),
        event(71, mid, 'text_delta', 'Saturday '),
        event(72, mid, 'user_message',
              json.dumps({'text': TOK + 'lunch', 'message_uuid': 'u1'}),
              'dev@localhost'),
        event(73, mid, 'text_delta', 'looks free.'),
        event(74, mid, 'user_message_read',
              json.dumps({'turn_id': mid, 'message_uuids': ['u1']})),
        event(75, mid, 'text_delta', 'Then Saturday it is.'),
        event(76, mid, 'turn_done', '{}'),
    ])
    assert await chat_search.index(chat) == 4
    _, rows = await s.read_passages_around(chat, 70, 4)
    assert [(r['seq'], r['content']) for r in rows if r['seq'] >= 70] == [
        (70, 'plan the weekend'),
        (71, 'Saturday looks free.'),
        (74, TOK + 'lunch'),
        (75, 'Then Saturday it is.'),
    ], rows

    async with s._conn() as conn:
        await conn.execute(
            'DELETE FROM conversations WHERE id = ANY($1::text[])', [chat, odd])
        left = await conn.fetchval(
            'SELECT count(*) FROM conversation_turns_undone WHERE turn_id = $1',
            ids['swept'])
    assert left == 0, left
    await s.close()

asyncio.run(main_())
"""


def test_long_messages_bad_bytes_and_swept_turns_on_the_real_store(stack):
    """Three things a review found that only a real Postgres can settle:
    tuple bounds over a split message, what it refuses to store, and the
    join that says a turn was rolled back."""
    app_exec("python", "-c", CHAT_SEARCH_EDGES_SCRIPT)


CHAT_SEARCH_LOOKUP_SCRIPT = """
import asyncio
import sys

from app import chat_search
from app.config import config
from app.session_store import PostgresSessionStore


async def main_():
    s = PostgresSessionStore(config.session_database_url)
    await s.start()
    await chat_search.start(s)
    hits = await chat_search.search(sys.argv[1], limit=20)
    print('FOUND=' + ','.join(h.conversation_id for h in hits))
    await s.close()

asyncio.run(main_())
"""


def test_the_running_app_indexes_a_chat_when_its_turn_ends(stack):
    """The wiring, not the query: nothing here calls `index` itself."""
    health = httpx.get(f"{stack}/healthz", timeout=10).json()
    assert health["chat_search"]["state"] == "ready", health["chat_search"]
    wait_until_idle(stack)
    word = "zq" + "".join(chr(ord("a") + int(c, 16)) for c in uuid.uuid4().hex[:10])
    conversation_id = httpx.post(f"{stack}/api/conversations", timeout=10).json()[
        "conversation_id"
    ]
    response = httpx.post(
        f"{stack}/api/conversations/{conversation_id}/messages",
        json={"message": f"remember the word {word}"},
        timeout=30,
    )
    assert response.status_code == 202, response.text
    wait_until_idle(stack)

    found = ""
    deadline = time.time() + 30
    while time.time() < deadline:
        out = app_exec("python", "-c", CHAT_SEARCH_LOOKUP_SCRIPT, word).stdout
        found = out.split("FOUND=", 1)[1].strip()
        if found:
            break
        time.sleep(1)
    assert found == conversation_id, found


RETIRE_PROBE = """
from app import agent, kb
root = kb.workspace_root()
old, guide = root / "CLAUDE.md", root / "AGENT_GUIDE.md"
before = guide.read_text()
print("seeded", old.exists(), "## Notes" in before)
notes = (
    "# Memory\\n\\nBins go out on *Tuesday*.\\n* star bullet\\n- dash   spaced\\n"
    "    1. nested\\n\\n| a | b |\\n|---|---|\\n| 1 | 2 |\\n\\n## App\\n\\nLast line"
)
old.write_text(notes)
try:
    agent.retire_memory_file()
    after = guide.read_text()
    print("moved", not old.exists(), "Bins go out" in after, "Last line" in after)
    print("kept", after.startswith(before.rstrip()))
finally:
    guide.write_text(before)
    old.unlink(missing_ok=True)
"""


def test_the_retired_memory_file_moves_into_the_guide_on_the_real_store(stack):
    """The delete waits on a read-back, and the store re-serialises markdown."""
    out = app_exec("python", "-c", RETIRE_PROBE).stdout

    assert "seeded False True" in out, out
    assert "moved True True True" in out, out
    assert "kept True" in out, out


# --- schedules (docs/decisions/0030) -----------------------------------------

SCHEDULE_SQL = r"""
import asyncio, json, os, uuid
from datetime import UTC, datetime, timedelta

import asyncpg

# A database of its own: the running app reads these tables too, and would
# start whatever this makes due.
OWNER = os.environ["KB_DATABASE_URL"]
PROBE = "schedule_probe"
base, _, query = OWNER.partition("?")
os.environ["KB_DATABASE_URL"] = (
    base.rpartition("/")[0] + "/" + PROBE + ("?" + query if query else "")
)

from app import kb, schedule


async def admin(sql):
    conn = await asyncpg.connect(OWNER)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


async def due_later(row):
    fresh = await kb.get_schedule(row["id"])
    return fresh["next_run_at"] > datetime.now(UTC)


async def add(name, **more):
    return await kb.create_schedule(
        name=name, prompt="p", created_by="dev@localhost",
        spec={"every": "daily", "at": "19:00", "timezone": "Europe/Zurich"},
        next_run_at=datetime.now(UTC) + timedelta(days=1),
        conversation_id="f" * 32, limit=more.get("limit", 20),
    )


async def claim(row, due, cap=1000):
    return await kb.claim_schedule(
        row["id"], due, datetime.now(UTC) + timedelta(days=1),
        run_id=uuid.uuid4().hex, turn_id="t", max_per_day=cap,
    )


async def make_due(row):
    due = datetime.now(UTC) - timedelta(minutes=5)
    await kb.update_schedule(row["id"], next_run_at=due)
    return due


async def main():
    out = {}
    row = await add("probe")
    out["spec"] = row["spec"]
    out["full"] = await add("one too many", limit=1)

    # Two claims of one occurrence, on two connections: one wins.
    due = await make_due(row)
    first, second = await asyncio.gather(claim(row, due), claim(row, due))
    out["winners"] = sum(r is not None for r in (first, second))
    run = first or second

    # A restart: made due again, once.
    out["rearmed"] = await kb.rearm_interrupted_runs() == [row["id"]]
    again = await kb.get_schedule(row["id"])
    out["due_again"] = again["next_run_at"] <= datetime.now(UTC)
    retry = await claim(row, again["next_run_at"])
    out["chats"] = [await kb.is_schedule_chat(c) for c in ("f" * 32, "e" * 32)]
    out["is_retry"] = retry["retry"]
    await kb.rearm_interrupted_runs()
    out["not_twice"] = await due_later(row)
    # Closed already, so a late finish changes nothing.
    out["late_finish"] = await kb.finish_schedule_run(
        run["run_id"], "failed", None, max_failures=1
    )

    # Three failures in a row pause it; a good run in between would not have.
    paused = []
    for state in ("failed", "failed", "done", "failed", "failed", "failed"):
        due = await make_due(row)
        run = await claim(row, due)
        paused.append(
            await kb.finish_schedule_run(run["run_id"], state, "e", max_failures=3)
        )
    out["paused"] = paused
    row = await kb.get_schedule(row["id"])
    out["reason"] = row["paused_reason"]
    out["claim_paused"] = await claim(row, row["next_run_at"])
    row = await schedule.set_enabled(row["id"], on=True)
    out["resumed"] = [row["enabled"], row["paused_reason"], row["failures"]]

    # Over the cap: recorded, moved on, not counted.
    due = await make_due(row)
    skipped = await claim(row, due, cap=1)
    out["skipped"] = skipped["state"]
    out["moved_on"] = await due_later(row)

    # Deleting it does not hand back what it spent.
    row2 = await add("second")
    out["deleted"] = await kb.delete_schedule(row["id"])
    due = await make_due(row2)
    out["cap_after_delete"] = (await claim(row2, due, cap=1))["state"]
    await kb.delete_schedule(row2["id"])

    conn_rows = await kb.list_schedules()
    out["left"] = [r["name"] for r in conn_rows]
    return out


async def run():
    await admin(f"DROP DATABASE IF EXISTS {PROBE}")
    await admin(f"CREATE DATABASE {PROBE}")
    try:
        assert await kb.ensure_schedules()
        assert await kb.ensure_schedules()  # again, as every restart does
        print(json.dumps(await main(), default=str))
    finally:
        await admin(f"DROP DATABASE {PROBE} WITH (FORCE)")


asyncio.run(run())
"""


def test_a_schedule_is_claimed_once_and_paused_on_the_real_tables(stack):
    out = json.loads(app_exec("python", "-c", SCHEDULE_SQL).stdout.splitlines()[-1])

    assert out["spec"]["timezone"] == "Europe/Zurich"
    assert out["full"] is None
    assert out["winners"] == 1
    assert out["rearmed"]
    assert out["due_again"]
    assert out["is_retry"]
    assert out["chats"] == [True, False]
    assert out["not_twice"]
    assert out["late_finish"] is False
    assert out["paused"] == [False, False, False, False, False, True]
    assert out["reason"] == "3 failed runs in a row"
    assert out["claim_paused"] is None
    assert out["resumed"] == [True, None, 0]
    assert out["skipped"] == "skipped"
    assert out["moved_on"]
    assert out["deleted"]
    assert out["cap_after_delete"] == "skipped"
    assert out["left"] == []


def test_a_due_schedule_runs_through_the_app_and_marks_its_chat(stack):
    """The whole path except a model: the placeholder key makes the run fail,
    which is a run all the same, and a failure is always news."""
    wait_until_idle(stack)
    body = httpx.get(f"{stack}/healthz").json()["schedules"]
    assert body["state"] == "ready"

    made = json.loads(
        app_exec(
            "python",
            "-c",
            "import asyncio, json\n"
            "from app import schedule\n"
            "row = asyncio.run(schedule.create('dev@localhost', {\n"
            "    'name': 'Smoke run', 'prompt': 'Say hello.', 'every': 'daily',\n"
            "    'at': '03:00', 'timezone': 'Europe/Zurich'}))\n"
            "print(json.dumps([row['id'], row['conversation_id']]))\n",
        ).stdout.splitlines()[-1]
    )
    schedule_id, conversation_id = made
    try:
        assert httpx.post(f"{stack}/api/schedules/{schedule_id}/run").status_code == 202
        deadline = time.time() + 90
        runs: list[dict] = []
        while time.time() < deadline:
            runs = httpx.get(f"{stack}/api/schedules/{schedule_id}").json()["runs"]
            if runs and runs[0]["state"] != "started":
                break
            time.sleep(1)
        assert [r["state"] for r in runs] == ["failed"]

        listed = httpx.get(f"{stack}/api/conversations").json()["conversations"]
        (chat,) = [c for c in listed if c["id"] == conversation_id]
        assert chat["title"] == "Scheduled: Smoke run"
        assert chat["news_at"]
        assert chat["unattended"]

        paused = httpx.post(
            f"{stack}/api/schedules/{schedule_id}", json={"enabled": False}
        )
        assert paused.json()["enabled"] is False
        assert httpx.post(f"{stack}/api/schedules/{schedule_id}/run").status_code == 409
    finally:
        assert httpx.delete(f"{stack}/api/schedules/{schedule_id}").status_code == 200
    assert httpx.get(f"{stack}/api/schedules/{schedule_id}").status_code == 404
    wait_until_idle(stack)
