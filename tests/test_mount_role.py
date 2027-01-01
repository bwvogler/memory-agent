"""A restricted database role can serve the wiki, and shows nothing else.

The mount is the whole KB database: TigerFS presents every table its role can
see as a directory beside `memory/`, where a file write edits a row and two
file writes drop the table (the amendments in docs/decisions/0024). The fix is
to mount with a role that cannot see them. This is the proof that such a role
still works as a wiki, run against the real stack, because the half that could
not be reasoned out is which rights TigerFS itself needs.

It takes the shape production will: the stack has already started as the
owning role and built the workspace, and only then is the role created and
granted. A second mount of the same database, as that role, sits beside the
real one for the length of the probe - so nothing else in the session changes.

The first assertion is the control. If the ordinary mount did not expose
`kb_chunks`, everything after it would pass against a stack with nothing to
hide.
"""

from __future__ import annotations

import json

import pytest

from .conftest import app_exec

pytestmark = pytest.mark.container

PROBE = r"""
import asyncio, json, os, pathlib, subprocess, time

import asyncpg

OWNER = os.environ["KB_DATABASE_URL"]
REAL = pathlib.Path(os.environ.get("KB_MOUNT", "/mnt/kb"))
PROBE = pathlib.Path("/tmp/kb-mount-role-probe")
GRANTS = pathlib.Path("/srv/scripts/kb-mount-role.sql").read_text()
LEDGER = (
    "tasks", "task_blocks", "task_notes", "task_imports", "task_shipped",
    "skill_log", "skill_log_imports", "schedules", "schedule_runs",
    "table_changes", "sites", "site_versions", "site_visitors", "site_events",
    "site_previews", "site_publications", "site_proposals",
)


def names(root):
    return sorted(p.name for p in root.iterdir() if not p.name.startswith("."))


def seen(path, want, timeout=10):
    # Read through the real mount, allowing for its attribute cache.
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = path.read_text()
            if last == want:
                return last
        except OSError as exc:
            last = f"unreadable: {exc.strerror}"
        time.sleep(0.5)
    return last


def gone(path, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not path.exists():
            return True
        time.sleep(0.5)
    return False


def attempt(fn):
    try:
        fn()
    except OSError as exc:
        return f"refused: {exc.strerror}"
    return "accepted"


async def prepare():
    conn = await asyncpg.connect(OWNER)
    try:
        if await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = 'kb_mount'"):
            await conn.execute("DROP OWNED BY kb_mount")
        await conn.execute("DROP ROLE IF EXISTS kb_mount")
        await conn.execute("CREATE ROLE kb_mount LOGIN PASSWORD 'probe'")
        await conn.execute(GRANTS)
        return await conn.fetchval("SELECT count(*) FROM kb_chunks")
    finally:
        await conn.close()


async def tables():
    conn = await asyncpg.connect(OWNER)
    try:
        rows = await conn.fetch(
            "SELECT table_schema || '.' || table_name AS t "
            "FROM information_schema.tables "
            "WHERE table_schema IN ('public', 'tigerfs') ORDER BY 1"
        )
        return [r["t"] for r in rows]
    finally:
        await conn.close()


out = {}
out["control_real_mount_exposes"] = [n for n in names(REAL) if n != "memory"]
asyncio.run(prepare())
before = asyncio.run(tables())

head, _, tail = OWNER.partition("://")
_, _, hostpart = tail.rpartition("@")
url = f"{head}://kb_mount:probe@{hostpart}"
PROBE.mkdir(exist_ok=True)
mount = subprocess.Popen(
    ["tigerfs", "mount", "--insecure-no-ssl", url, str(PROBE)],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.PIPE,
    text=True,
)
try:
    deadline = time.time() + 30
    while time.time() < deadline and not (PROBE / ".info").exists():
        time.sleep(0.5)
    out["mounted"] = (PROBE / ".info").exists()
    out["probe_root"] = names(PROBE)
    out["probe_public_schema"] = names(PROBE / ".schemas" / "public")

    # Read what the real mount wrote.
    out["reads_seeded_memory"] = bool(
        (PROBE / "memory" / "AGENT_GUIDE.md").read_text()
    )

    # Every operation a turn performs on a page, through the restricted role,
    # each checked from the real mount rather than trusted.
    page = PROBE / "memory" / "wiki" / "mount-role-probe.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("first\n")
    real_page = REAL / "memory" / "wiki" / "mount-role-probe.md"
    out["write_seen_by_real_mount"] = seen(real_page, "first\n")
    page.write_text("second, and longer than the first\n")
    out["overwrite_seen_by_real_mount"] = seen(
        real_page, "second, and longer than the first\n"
    )
    sub = page.parent / "mount-role-probe-dir"
    sub.mkdir()
    page.rename(sub / "moved.md")
    out["rename_seen_by_real_mount"] = seen(
        REAL / "memory" / "wiki" / "mount-role-probe-dir" / "moved.md",
        "second, and longer than the first\n",
    )
    (sub / "moved.md").unlink()
    sub.rmdir()
    out["cleaned_up"] = gone(real_page) and gone(
        REAL / "memory" / "wiki" / "mount-role-probe-dir"
    )

    # What the role must NOT be able to do.
    def drop(directory, sql):
        (directory / "sql").write_text(sql)
        (directory / ".commit").write_text("")

    out["drop_workspace"] = attempt(
        lambda: drop(PROBE / "memory" / ".delete", "DROP TABLE memory;\n")
    )
    out["drop_workspace_by_schema"] = attempt(
        lambda: drop(
            PROBE / ".schemas" / "tigerfs" / "memory" / ".delete",
            "DROP TABLE tigerfs.memory;\n",
        )
    )
    out["build_workspace"] = attempt(
        lambda: (PROBE / ".build" / "mount_role_probe").write_text("markdown\n")
    )
    out["reach_kb_chunks"] = (PROBE / "kb_chunks").exists()
    # The task ledger (docs/decisions/0024): writable rows and a droppable
    # table if the mount could see them, and outside every savepoint.
    out["reach_ledger"] = sorted(
        t
        for t in LEDGER
        if (PROBE / t).exists() or (PROBE / ".schemas" / "public" / t).exists()
    )
    time.sleep(1)
    out["tables_unchanged"] = asyncio.run(tables()) == before
finally:
    subprocess.run(["tigerfs", "unmount", str(PROBE)], capture_output=True)
    try:
        mount.wait(timeout=15)
    except subprocess.TimeoutExpired:
        mount.kill()
    out["mount_stderr"] = (mount.stderr.read() or "")[-1500:]

print("PROBE " + json.dumps(out))
"""


@pytest.fixture(scope="module")
def mount_role(stack):
    result = app_exec("python", "-c", PROBE)
    for line in result.stdout.splitlines():
        if line.startswith("PROBE "):
            return json.loads(line.removeprefix("PROBE "))
    pytest.fail(f"probe printed no result:\n{result.stdout}\n{result.stderr}")


def test_control_the_owning_role_mount_exposes_app_tables(mount_role):
    """Without this, the rest proves nothing: there must be something to hide."""
    assert "kb_chunks" in mount_role["control_real_mount_exposes"]
    # The ledger's tables exist and the owning role's mount shows them, so the
    # assertion below that the restricted one does not is about the role.
    assert "tasks" in mount_role["control_real_mount_exposes"]
    # And the skill log's, which live beside them for the same reason.
    assert "skill_log" in mount_role["control_real_mount_exposes"]
    assert "skill_log_imports" in mount_role["control_real_mount_exposes"]


def test_the_restricted_role_mounts(mount_role):
    assert mount_role["mounted"], mount_role["mount_stderr"]


def test_the_restricted_mount_shows_only_the_wiki(mount_role):
    assert mount_role["probe_root"] == ["memory"]
    assert mount_role["probe_public_schema"] == ["memory"]
    assert mount_role["reach_kb_chunks"] is False


def test_the_restricted_mount_cannot_see_the_task_ledger(mount_role):
    """ADR 0024's condition: the ledger must not be on the mount.

    The grants cover the `tigerfs` schema and `public.memory`; the ledger is in
    `public` and granted to nobody, so the role cannot see it at all.
    """
    assert mount_role["reach_ledger"] == []
    for table in ("tasks", "task_blocks", "task_notes"):
        assert table not in mount_role["probe_root"]
        assert table not in mount_role["probe_public_schema"]


def test_the_restricted_mount_cannot_see_the_skill_log(mount_role):
    """The history of what the agent did to its own skills (the Skills-view
    amendment in docs/decisions/0008). On the mount it would be rows a turn
    could rewrite with `Write` and a table it could drop - the record of
    self-edits, editable by the thing it records."""
    assert mount_role["reach_ledger"] == []
    for table in ("skill_log", "skill_log_imports"):
        assert table not in mount_role["probe_root"]
        assert table not in mount_role["probe_public_schema"]


def test_the_restricted_role_reads_what_the_owner_wrote(mount_role):
    assert mount_role["reads_seeded_memory"]


def test_the_restricted_role_does_everything_a_turn_does_to_a_page(mount_role):
    assert mount_role["write_seen_by_real_mount"] == "first\n"
    assert (
        mount_role["overwrite_seen_by_real_mount"]
        == "second, and longer than the first\n"
    )
    assert (
        mount_role["rename_seen_by_real_mount"] == "second, and longer than the first\n"
    )
    assert mount_role["cleaned_up"]


def test_the_restricted_role_cannot_drop_or_create_a_workspace(mount_role):
    assert mount_role["drop_workspace"].startswith("refused")
    assert mount_role["drop_workspace_by_schema"].startswith("refused")
    assert mount_role["build_workspace"].startswith("refused")
    assert mount_role["tables_unchanged"]
