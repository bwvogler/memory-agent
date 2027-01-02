"""Knowledge-base helpers: mount health, savepoints, undo.

TigerFS provides the filesystem (FUSE → Postgres). Savepoints/undo are
implemented with a git repo stored on the local Fly volume so they work
without TimescaleDB, which is unavailable on Neon and Cloud SQL.

Git repo:   $WORK_DIR/kb.git   (Fly persistent volume, fast local disk)
Work tree:  $KB_MOUNT/memory   (TigerFS workspace)

All git commands use --git-dir and --work-tree so no .git file or
directory appears inside the knowledge-base workspace.

Also home to the work ledger: tables in the KB database (`public.tasks` and
friends), invisible to the role TigerFS mounts with, so never on the mount and
never inside a savepoint. It replaced one `bd` graph per user on the volume,
which is now only ever read, once, by the import. See docs/decisions/0024.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import functools
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import asyncpg

from . import kbview, pool_close
from .config import config

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping

log = logging.getLogger(__name__)

WORKSPACE_NAME = "memory"

# .info is mount-level metadata present at the root of any live TigerFS mount.
MOUNT_PROBE = ".info"

GIT_DIR = str(Path(config.work_dir) / "kb.git")

# ext4 and most filesystems cap a single name at 255 bytes. Truncating here
# turns a pathological name into a working upload rather than an ENAMETOOLONG
# the user sees as "attachments are broken".
MAX_UPLOAD_NAME_LENGTH = 200


def _git_args() -> list[str]:
    return ["git", f"--git-dir={GIT_DIR}", f"--work-tree={workspace_root()}"]


def mount_root() -> Path:
    return Path(config.kb_mount)


def workspace_root() -> Path:
    """Root of the primary knowledge-base workspace."""
    return mount_root() / WORKSPACE_NAME


def is_mounted() -> bool:
    """True if the KB mount looks live.

    A missing knowledge base just makes the agent quietly less useful, with no
    error anywhere. So we assert the mount up front rather than discovering it
    later from confused answers. See docs/decisions/0004.
    """
    root = mount_root()
    try:
        if not root.is_dir():
            return False
        # .info is the mount-level metadata directory that TigerFS synthesises
        # at the root of every live mount. An empty dir = unmounted mountpoint.
        return (root / MOUNT_PROBE).exists()
    except OSError:
        return False


# What the mounting role can see at the mount root besides the wiki. None
# until checked. See exposed_tables().
_exposed: list[str] | None = None


def exposed_tables(*, refresh: bool = False) -> list[str] | None:
    """Name the database tables the mount shows beside the workspace.

    TigerFS presents every table its role can see as a directory at the mount
    root, and a file write there edits, inserts, deletes or drops (measured on
    0.7.0; the amendment in docs/decisions/0024). `kb_chunks` is one. The fix
    is a mount role that cannot see them - KB_MOUNT_DATABASE_URL - and this is
    how a deployment tells whether it has that: an empty list means the mount
    shows only the wiki.

    Read once at startup and cached, because it is one directory listing
    against the database and /healthz is polled. `None` means not checked or
    the listing failed, which is not the same as "nothing exposed".
    """
    global _exposed  # noqa: PLW0603 - a startup-time cache, like the pools
    if _exposed is not None and not refresh:
        return _exposed
    if not is_mounted():
        # An unmounted mountpoint is an empty directory, and caching `[]` from
        # it would report "only the wiki" for the life of the process once the
        # mount came up. Not checked yet, so the next call looks again.
        _exposed = None
        return None
    try:
        names = sorted(
            entry.name
            for entry in mount_root().iterdir()
            if not entry.name.startswith(".") and entry.name != WORKSPACE_NAME
        )
    except OSError:
        return _exposed
    _exposed = names
    if names:
        log.warning(
            "the KB mount exposes database tables beside the workspace (%s); "
            "file writes can change or drop them. Mount with a role that "
            "cannot see them: set KB_MOUNT_DATABASE_URL.",
            ", ".join(names),
        )
    return _exposed


def probe_control_surface() -> dict[str, bool]:
    """Report mount and savepoint health."""
    found: dict[str, bool] = {}
    try:
        found[MOUNT_PROBE] = (mount_root() / MOUNT_PROBE).exists()
    except OSError:
        found[MOUNT_PROBE] = False
    found["git_savepoints"] = _git_dir_exists()
    return found


# How long /healthz waits for the mount to say it is there.
MOUNT_PROBE_SECONDS = 2.0

# The probe has a thread of its own. On the shared pool (five threads on this
# machine) a few requests waiting on the same mount would leave it queued, and
# a probe that never ran would say nothing about the mount at all.
_mount_probe_thread = ThreadPoolExecutor(1, thread_name_prefix="mount-probe")
_mount_probe: Future[MountHealth] | None = None


def tcp_retries2() -> int | None:
    """The kernel's resend limit for an unanswered connection, for /healthz.

    `entrypoint.sh` lowers it so a database connection that died while the
    machine was suspended is given up on in seconds and not sixteen minutes.
    Reported because a host may refuse that write, and the only other sign
    is a scheduled run that waits out its whole timeout.
    """
    try:
        return int(Path("/proc/sys/net/ipv4/tcp_retries2").read_text().strip())
    except (OSError, ValueError):
        return None


def _git_dir_exists() -> bool:
    return Path(GIT_DIR).is_dir()


@dataclass(frozen=True)
class MountHealth:
    """What /healthz says about the mount."""

    mounted: bool
    control_surface: dict[str, bool]
    exposes: list[str] | None


async def mount_health(wait: float | None = None) -> MountHealth:
    """Everything /healthz asks of the mount, off the event loop and bounded.

    Each is a file operation on the FUSE mount, and one of those waits for as
    long as TigerFS does. /healthz is what the host's check, the deploy and
    the hourly timer all call, so it must answer whatever the mount is doing:
    a mount that has not answered within `wait` is reported as not live, which
    is what it is. Requests share the probe already in flight, each waiting
    its own `wait`, so a silent mount costs one thread and not one a request,
    and two requests at once on a live one both hear that it is live.
    """
    global _mount_probe  # noqa: PLW0603 - the one probe in flight, shared

    def probe() -> MountHealth:
        return MountHealth(is_mounted(), probe_control_surface(), exposed_tables())

    if _mount_probe is None or _mount_probe.done():
        _mount_probe = _mount_probe_thread.submit(probe)
    wait = MOUNT_PROBE_SECONDS if wait is None else wait
    try:
        # Shielded, so a request giving up before the thread has picked the
        # probe up does not cancel it for the others. Once it is running
        # nothing can cancel it.
        shared = asyncio.shield(asyncio.wrap_future(_mount_probe))
        return await asyncio.wait_for(shared, wait)
    except TimeoutError:
        log.warning("the KB mount did not answer a probe within %.1fs", wait)
        # The volume and a cached list: neither can wait on the mount.
        return MountHealth(
            mounted=False,
            control_surface={MOUNT_PROBE: False, "git_savepoints": _git_dir_exists()},
            exposes=_exposed,
        )


# Every git and bd call here is bookkeeping that normally takes well under a
# second. Without a bound, one that hangs - `git add -A` stalled on the FUSE
# mount, `bd` waiting on a Dolt lock - hangs the turn that awaited it, and a
# turn that never finishes wedges every later turn behind Registry.begin while
# its conversation queues messages nobody reads. Generous on purpose: this is a
# backstop against "forever", not a performance budget.
SUBPROCESS_TIMEOUT_SECONDS = 120.0

# What _run reports for a command it had to kill, by analogy with timeout(1).
TIMED_OUT = 124

# How long to wait for a killed process to exit. Bounded, because a process
# blocked inside a FUSE request the daemon never answers is in uninterruptible
# sleep: SIGKILL is pending but cannot land, and an unbounded wait would hang
# _run in exactly the case its timeout exists for.
REAP_SECONDS = 5.0

# A reset over the FUSE mount rewrites every file the turn touched, and killing
# one partway leaves the wiki half-reverted - a worse outcome than waiting. So
# a revert gets a much longer bound than the bookkeeping calls do.
RESET_TIMEOUT_SECONDS = 900.0

# Held so a reaper scheduled from a cancelled caller is not garbage-collected
# mid-flight - the same reason turns.spawn exists, without importing it here.
_reapers: set[asyncio.Task] = set()


async def _run(
    *argv: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = SUBPROCESS_TIMEOUT_SECONDS,  # noqa: ASYNC109 - the bound IS the feature
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(cwd) if cwd else None,
        env=env,
    )
    try:
        async with asyncio.timeout(timeout):
            out, err = await proc.communicate()
    except TimeoutError:
        _kill(proc)
        await _reap(proc, argv)
        log.warning("%s timed out after %.0fs and was killed", argv[0], timeout)
        return TIMED_OUT, "", f"{argv[0]} timed out after {timeout:.0f}s"
    except asyncio.CancelledError:
        # A stopped turn must not leave its git or bd behind: the orphan keeps
        # holding .git/index.lock or the Dolt lock, and the NEXT turn then
        # hangs on the same call. The caller is being cancelled and must not
        # wait, so the reaping - and the lock cleanup a killed git needs -
        # happens in the background.
        _kill(proc)
        reaper = asyncio.create_task(_reap(proc, argv))
        _reapers.add(reaper)
        reaper.add_done_callback(_reapers.discard)
        raise
    return (
        proc.returncode or 0,
        out.decode(errors="replace"),
        err.decode(errors="replace"),
    )


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()


async def _reap(proc: asyncio.subprocess.Process, argv: tuple[str, ...]) -> None:
    """Wait (boundedly) for a killed process, then clean up after a git.

    SIGKILL cannot be trapped, so a killed `git add`, `commit` or `reset`
    leaves kb.git/index.lock behind, and every later savepoint and revert then
    fails on "index.lock: File exists" - quietly, since savepoints log and
    continue. The lock is ours to remove: turns run one at a time, and the git
    that held it has been killed. Removed even if the process has not exited
    yet: the kill is pending, so it dies the moment its stuck syscall returns,
    before it can write anything more.
    """
    try:
        async with asyncio.timeout(REAP_SECONDS):
            await proc.wait()
    except TimeoutError:
        log.warning("%s did not exit %.0fs after SIGKILL", argv[0], REAP_SECONDS)
    if argv and argv[0] == "git":
        _clear_index_lock()


# What a savepoint failure tells /healthz and the chat. In memory, like every
# other health verdict here: it describes this process, and a restart that
# fixed nothing will rediscover the fault on its first savepoint - or sooner,
# at check_savepoint_head().
#
# It exists because a failure was silent for four months. A crash left the
# commit object HEAD named as a zero-byte file, every later commit failed on
# "object file ... is empty", and the only symptom anywhere was a Revert
# answering "this turn has no savepoint" (the amendment in
# docs/decisions/0003).
SAVEPOINT_ERROR_CHARS = 200

_savepoints: dict[str, Any] = {
    "state": "unknown",
    "consecutive_failures": 0,
    "last_ok_at": None,
    "last_failed_at": None,
    "last_error": None,
    "reason": None,
}
# (name, unix time) of every failure this process saw, newest last. The durable
# record of an unsavepointed turn is conversation_turns.savepoint IS NULL; this
# is the only record a reflection or /mcp turn's failure has, so a revert can
# name it. Deliberately uncapped: a cap shared with chat turns dropped exactly
# the entries nothing else records, during a long outage - the case it is for.
# One short tuple per failed turn, and a restart empties it.
_failed: list[tuple[str, float]] = []


def savepoint_health() -> dict[str, Any]:
    """The /healthz `savepoints` block: state ok|failing|broken|unknown.

    `unknown` until this process has tried a savepoint, so a fresh deploy
    says so rather than vouching for a repository nothing has written to.
    """
    out = dict(_savepoints)
    for key in ("last_ok_at", "last_failed_at"):
        if out[key] is not None:
            out[key] = datetime.fromtimestamp(out[key], UTC).isoformat()
    return out


def _plain_reason(rc: int, err: str) -> str:
    """Why a savepoint failed, in words for the chat - never raw git output."""
    if rc == TIMED_OUT:
        return "saving the wiki's revert history timed out"
    lowered = err.lower()
    if any(s in lowered for s in ("is empty", "corrupt", "bad object", "missing")):
        return "the wiki's revert history on the server is damaged"
    if "index.lock" in lowered:
        return "the wiki's revert history was locked by an earlier step"
    return "the wiki's revert history could not be written"


def _first_line(err: str) -> str:
    line = next((ln.strip() for ln in err.splitlines() if ln.strip()), "")
    return line[:SAVEPOINT_ERROR_CHARS]


def _savepoint_ok() -> None:
    _savepoints.update(
        state="ok", consecutive_failures=0, last_ok_at=time.time(), reason=None
    )


def _savepoint_failed(name: str, rc: int, err: str) -> None:
    now = time.time()
    _savepoints.update(
        # A HEAD found unreadable at startup stays `broken` until a savepoint
        # succeeds: one more failure is not news that it has got better.
        state="broken" if _savepoints["state"] == "broken" else "failing",
        consecutive_failures=_savepoints["consecutive_failures"] + 1,
        last_failed_at=now,
        last_error=_first_line(err) or f"git exited {rc}",
        reason=_plain_reason(rc, err),
    )
    _failed.append((name, now))


def failed_savepoints_since(since: float) -> list[str]:
    """Savepoints this process failed to take at or after `since`, newest first."""
    return [name for name, at in reversed(_failed) if at >= since]


def forget_failed_savepoint(name: str) -> None:
    """Drop a failure from that list, for a caller whose turn then wrote nothing.

    A deployed turn runs without its savepoint, so a revert has to name it.
    A write from a chat held elsewhere is refused instead
    (app/outside_writes.py), and listing it would ask someone to confirm
    undoing a turn that changed nothing. `/healthz` still counts the failure.
    """
    _failed[:] = [(n, at) for n, at in _failed if n != name]


async def check_savepoint_head() -> dict[str, Any]:
    """At startup: does kb.git's HEAD name a commit git can actually read?

    `git rev-parse` alone would say yes in the production failure - the ref
    file was fine, the object it named was zero bytes - so this asks for the
    object itself. A repository with no commits yet is not broken; it stays
    `unknown` until its first savepoint.

    First it removes a lock an earlier process left. A git that was running
    when the machine was stopped - a deploy, a suspend - leaves
    `index.lock` on the volume, `_reap` only clears one after a git this
    process killed, and every later savepoint and revert then failed on
    "File exists" until someone deleted it by hand. Nothing can hold it now:
    there is one machine, and this runs before the first request.
    """
    git = ["git", f"--git-dir={GIT_DIR}"]
    if not await asyncio.to_thread(Path(GIT_DIR).is_dir):
        _mark_broken(f"{GIT_DIR} does not exist")
        return savepoint_health()
    if await asyncio.to_thread(_clear_stale_index_lock):
        log.warning(
            "removed %s/index.lock, left by a git an earlier process did not "
            "finish; savepoints would have failed on it",
            GIT_DIR,
        )
    try:
        rc, _, _ = await _run(*git, "rev-parse", "-q", "--verify", "HEAD")
        if rc != 0:
            # Unborn HEAD: `git init --bare` and nothing committed yet.
            return savepoint_health()
        rc, _, err = await _run(*git, "cat-file", "-e", "HEAD^{commit}")
    except OSError as exc:  # no git binary: every savepoint fails the same way
        _mark_broken(str(exc))
        return savepoint_health()
    if rc != 0:
        _mark_broken(_first_line(err) or "HEAD does not resolve to a commit")
    return savepoint_health()


def _mark_broken(error: str) -> None:
    _savepoints.update(
        state="broken",
        last_error=error[:SAVEPOINT_ERROR_CHARS],
        reason="the wiki's revert history on the server is damaged",
    )
    log.error(
        "kb.git is unusable (%s): every savepoint will fail and no turn can be "
        "reverted until it is repaired by hand",
        error,
    )


async def create_savepoint(name: str) -> bool:
    """Commit the current KB state as a named savepoint.

    Failure is logged and swallowed: a turn that cannot be checkpointed should
    still run, it just will not be revertible. The alternative - refusing to
    answer because bookkeeping failed - is worse. Swallowed is not silent,
    though: every outcome is recorded for /healthz (`savepoint_health`), and
    the caller tells the conversation.

    A failed `git add` fails the savepoint, as a timeout always did. It used to
    be ignored and the commit made anyway, which records an index that is not
    the workspace: reverting to it would put the files `add` could not read
    back to some older version, and call that the state before the turn.
    """
    rc, _, err = await _run(*_git_args(), "add", "-A")
    if rc != 0:
        # On a timeout _run has killed that git and cleared its lock.
        log.warning("savepoint %s skipped, git add failed: %s", name, err)
        _savepoint_failed(name, rc, err)
        return False
    rc, _, err = await _run(
        *_git_args(), "commit", "-m", f"savepoint:{name}", "--allow-empty"
    )
    if rc != 0:
        log.warning("savepoint commit failed: %s", err)
        _savepoint_failed(name, rc, err)
        return False
    log.info("created savepoint %s", name)
    _savepoint_ok()
    return True


def _clear_index_lock() -> None:
    Path(GIT_DIR, "index.lock").unlink(missing_ok=True)


def _clear_stale_index_lock() -> bool:
    """Remove the lock, saying whether there was one. Never raises."""
    lock = Path(GIT_DIR, "index.lock")
    try:
        lock.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        log.exception("could not remove %s", lock)
        return False
    return True


async def _savepoint_sha(name: str) -> str | None:
    _, out, _ = await _run(*_git_args(), "log", "--format=%H %s")
    for line in out.splitlines():
        sha, _, subject = line.partition(" ")
        if subject == f"savepoint:{name}":
            return sha
    return None


async def savepoints_after(name: str) -> list[str] | None:
    """Savepoints taken after `name`, newest first; None if `name` is gone.

    Reverting to a savepoint is `git reset --hard`, and savepoints cover the
    whole workspace, so it undoes every turn that started afterwards too -
    anyone's. This is the list a person has to see before that happens.

    Read from HEAD's history, which is what a reset actually moves: a turn
    already rolled back by an earlier revert is not in it, and neither is the
    savepoint itself once something reverted past it (hence None, not []).
    """
    rc, out, _ = await _run(*_git_args(), "log", "--format=%s")
    if rc != 0:
        return None
    later: list[str] = []
    for subject in out.splitlines():
        if not subject.startswith("savepoint:"):
            continue
        found = subject.removeprefix("savepoint:")
        if found == name:
            return later
        later.append(found)
    return None


async def diff_since_savepoint(name: str) -> str:
    """Summarise what changed since a savepoint, as `git diff --stat`.

    Call this BEFORE undoing: afterwards the working tree matches the
    savepoint and the diff is empty. It exists so a revert can record what was
    actually rolled back rather than just that something was.

    Everything is staged first, for the reason `undo_to_savepoint` stages it:
    git does not list a file it was never told about, so the pages the newest
    turn created were deleted by the reset and missing from this summary of
    it. If the staging fails the diff is what it was before.
    """
    target = await _savepoint_sha(name)
    if not target:
        return ""
    rc, _, err = await _run(*_git_args(), "add", "-A")
    if rc != 0:
        log.warning("could not stage the workspace before a diff: %s", err)
    rc, out, _ = await _run(*_git_args(), "diff", "--stat", target)
    return out.strip() if rc == 0 else ""


async def file_at_savepoint(name: str, path: Path) -> str | None:
    """A workspace file's content as of a savepoint, or None if unknown.

    For checking a paused reflection's edits against what the file held
    before it started (agent._verify_reflection_edits).
    """
    target = await _savepoint_sha(name)
    if not target:
        return None
    try:
        rel = path.relative_to(workspace_root())
    except ValueError:
        return None
    rc, out, _ = await _run(*_git_args(), "show", f"{target}:{rel.as_posix()}")
    return out if rc == 0 else None


async def undo_to_savepoint(name: str) -> bool:
    """Roll the knowledge base back to a named savepoint via git reset.

    Everything is staged first, and that is what makes the reset take a page
    created since the savepoint: `reset --hard` removes a file the index
    knows and the target does not, and leaves one git has never been told
    about. Without it, reverting the newest turn put back every page it
    changed and kept every page it made - measured on the real stack, where
    the page a reverted turn wrote was still in the tree. A turn further back
    did not show it, because a later savepoint had staged its pages. If the
    staging fails the reset still runs, and does what it did before.
    """
    target = await _savepoint_sha(name)
    if not target:
        log.warning("savepoint %s not found in git history", name)
        return False
    rc, _, err = await _run(*_git_args(), "add", "-A")
    if rc != 0:
        log.warning(
            "could not stage the workspace before reverting to %s, so pages "
            "created since then will be left in place: %s",
            name,
            err,
        )
    rc2, _, err = await _run(
        *_git_args(), "reset", "--hard", target, timeout=RESET_TIMEOUT_SECONDS
    )
    if rc2 == TIMED_OUT:
        log.error(
            "git reset to savepoint %s was killed partway: the knowledge base may "
            "be only partly reverted, and reverting again will finish the job",
            name,
        )
        return False
    if rc2 != 0:
        log.warning("git reset failed: %s", err)
        return False
    log.info("undid to savepoint %s", name)
    return True


async def recent_log(limit: int = 50) -> list[str]:
    """Return recent savepoint log entries, newest first."""
    rc, out, _ = await _run(
        *_git_args(), "log", f"--max-count={limit}", "--format=%ai %s"
    )
    if rc != 0:
        return []
    return out.strip().splitlines()


def scratch_dir_for(user_slug: str, *, create: bool = True) -> Path:
    """Per-user scratch space on LOCAL disk, never inside the KB mount.

    If the agent's cwd is the mount, every temp file it writes becomes a
    versioned row in the knowledge base. See docs/decisions/0003.

    `create=False` for a read: a GET must never create a directory on the
    volume just by naming one that does not exist yet.
    """
    path = Path(config.work_dir) / user_slug
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def uploads_dir_for(user_slug: str, turn_id: str, *, create: bool = True) -> Path:
    """Where a turn's attachments land: inside that user's scratch, per turn.

    Scratch and not the KB, for the reason in docs/decisions/0003 - a file
    written under the mount becomes a versioned row in the wiki, and an
    attachment is raw input, not knowledge. Per turn rather than a flat
    directory so two uploads of the same filename cannot silently overwrite
    each other, and so a turn's inputs stay legible next to the bead a revert
    files about it.

    `create=False` for a read: once turn_id reaches here from a URL rather
    than from a turn this process just started, a GET must not be able to
    `mkdir` on the volume for a directory that was never written to.
    """
    path = scratch_dir_for(user_slug, create=create) / "uploads" / turn_id
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def safe_upload_name(name: str) -> str | None:
    """Reduce a client-supplied filename to a single safe path component.

    The client controls this string completely, so it is treated as hostile:
    `../../.beads/issues.jsonl` would otherwise let an upload overwrite the
    ledger, and an absolute path would escape scratch entirely. Everything up
    to the last separator is discarded rather than rejected, because browsers
    legitimately send bare names and the occasional full path.

    Returns None when nothing usable survives, which the caller reports as a
    400 - guessing a name for a file the user cannot then refer to is worse
    than refusing it.
    """
    # Both separators, since the name may come from a Windows client.
    base = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    # NUL would truncate the path at the syscall boundary; the rest are
    # ordinary control characters that have no business in a filename.
    base = "".join(c for c in base if c.isprintable())
    if base in {"", ".", ".."}:
        return None
    return base[:MAX_UPLOAD_NAME_LENGTH]


def resolve_upload_path(user_slug: str, turn_id: str, name: str) -> Path | None:
    """Absolute path for one attachment, or None if the name is unusable.

    Belt and braces: `safe_upload_name` already removed every separator, so
    the containment check below cannot fail today. It stays because it is the
    invariant that actually matters - the same posture as
    `assert_scratch_outside_kb`, which also guards a condition that is true by
    construction until the day someone changes the construction.
    """
    base = safe_upload_name(name)
    if base is None:
        return None
    directory = uploads_dir_for(user_slug, turn_id)
    candidate = (directory / base).resolve()
    if not candidate.is_relative_to(directory.resolve()):
        log.warning("rejected upload name escaping scratch: %r", name)
        return None
    return candidate


def upload_path_for_read(user_slug: str, turn_id: str, name: str) -> Path | None:
    """Read-only twin of `resolve_upload_path`: same containment, no mkdir.

    `turn_id` here comes from a URL, not from a turn this process just
    started - so unlike the write path, a caller can name a directory that
    was never created. Without `create=False` threaded all the way down, a
    single GET for a bogus id would `mkdir(parents=True)` on the volume.
    """
    base = safe_upload_name(name)
    if base is None:
        return None
    directory = uploads_dir_for(user_slug, turn_id, create=False)
    candidate = (directory / base).resolve()
    if not candidate.is_relative_to(directory.resolve()):
        log.warning("rejected upload read escaping scratch: %r", name)
        return None
    return candidate


def assert_scratch_outside_kb() -> None:
    """Fail fast on a misconfiguration that silently pollutes the KB."""
    work = os.path.realpath(config.work_dir)
    kb = os.path.realpath(config.kb_mount)
    if work == kb or work.startswith(kb.rstrip("/") + "/"):
        raise RuntimeError(
            f"WORK_DIR ({config.work_dir}) is inside KB_MOUNT ({config.kb_mount}). "
            "Agent scratch files would be written into the knowledge base as "
            "versioned rows. Point WORK_DIR at local disk."
        )


def resolve_kb_path(rel_path: str) -> Path | None:
    """Resolve a client-supplied, workspace-relative path, or None if unsafe.

    Same containment posture as `resolve_upload_path`: an absolute path or a
    `../` would otherwise let a request reach outside `memory/`.
    """
    if not rel_path or rel_path.startswith("/"):
        return None
    root = workspace_root().resolve()
    candidate = (root / rel_path).resolve()
    if not candidate.is_relative_to(root):
        log.warning("rejected kb path escaping workspace: %r", rel_path)
        return None
    return candidate


def _resolve_absolute_kb_path(abs_path: str) -> Path | None:
    """Like `resolve_kb_path`, but for a client-supplied ABSOLUTE path.

    A tool call's `file_path` is always absolute (the system prompt requires
    it), so the relative-join `resolve_kb_path` does would just reject it.
    Same containment posture: resolve first, then check containment, never
    trust the string.
    """
    if not abs_path:
        return None
    candidate = Path(abs_path)
    if not candidate.is_absolute():
        return None
    root = workspace_root().resolve()
    candidate = candidate.resolve()
    if not candidate.is_relative_to(root):
        log.warning("rejected fchmod-recovery path escaping workspace: %r", abs_path)
        return None
    return candidate


# Held by this app's own writes to a page for as long as each takes: a
# person's, and the redo of an agent's write that failed. Each reads the file,
# changes it and writes the whole of it back, and each runs in a thread, so
# without this two ticks made close together read the same text and the second
# puts the first box back. Reentrant: an undo writes through an edit.
_page_writes = threading.RLock()


def _one_page_write_at_a_time[**P, T](write: Callable[P, T]) -> Callable[P, T]:
    @functools.wraps(write)
    def locked(*args: P.args, **kwargs: P.kwargs) -> T:
        with _page_writes:
            return write(*args, **kwargs)

    return locked


@_one_page_write_at_a_time
def write_kb_file_safely(abs_path: str, content: str) -> Path | None:
    """Write `content` to `abs_path` without the fchmod TigerFS ENOENTs on.

    Recovery path for a Write that failed with TigerFS's known
    Create()-then-fchmod bug (ADR 0007's amendment, timescale/tigerfs#74).
    `Path.write_text` never calls fchmod, so this reconstructs exactly what
    Write intended without going near the broken code path - and TigerFS's
    `OpsNode.Create` hard-codes a new file's mode to 0644 regardless of what
    the caller asks for, so the fchmod call that failed was never actually
    setting anything here.

    Creates missing parent directories, matching what Write itself would do -
    a `mkdir` on a directory that already exists is a no-op, so this changes
    nothing for the common case where the original Create already proved the
    parent exists.

    Returns the resolved path on success, or None if `abs_path` is not
    actually inside the KB workspace.
    """
    target = _resolve_absolute_kb_path(abs_path)
    if target is None:
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


@_one_page_write_at_a_time
def apply_kb_edit_safely(
    abs_path: str, old_string: str, new_string: str, *, replace_all: bool = False
) -> Path | None:
    """Reconstruct a failed Edit's effect directly, no fchmod involved.

    Same recovery path as `write_kb_file_safely`, for Edit instead of Write.
    Mirrors the Edit tool's own contract: `old_string` must appear exactly
    once unless `replace_all` is set, so an ambiguous or absent match is
    refused (returns None) rather than guessed at - the system prompt's
    shell-redirect fallback is what should still reach a human for that
    residual case.
    """
    target = _resolve_absolute_kb_path(abs_path)
    if target is None or not target.is_file():
        return None
    current = target.read_text(encoding="utf-8")
    count = current.count(old_string)
    if count == 0 or (not replace_all and count > 1):
        return None
    new_content = current.replace(old_string, new_string, -1 if replace_all else 1)
    target.write_text(new_content, encoding="utf-8")
    return target


# 0-3 leading spaces, same as CommonMark's fence rule.
_FENCE_RE = re.compile(r"^ {0,3}(```+|~~~+)")
_CHECKBOX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s\[(?P<mark>[ xX])\]")


@_one_page_write_at_a_time
def toggle_checkbox(rel_path: str, index: int, *, checked: bool) -> str | None:
    """Flip the Nth GFM task-list checkbox in a KB file, in document order.

    A full read-modify-write of the whole file - the mount has no
    read-modify-write for a shell *append* (see `app/guards.py`), but a full
    rewrite is exactly how every other KB write already happens. This one
    deliberately skips the turn/savepoint machinery: a tick is a mechanical
    one-line edit, not something worth a savepoint, a bead, or a busy-turn
    refusal, so it is also not revertable from the UI and never shows up in
    `kb log`.

    A line inside a fenced code block is skipped, so a literal "- [ ]" in an
    example snippet cannot shift the count out from under the index the
    browser computed by counting rendered `<input type=checkbox>` elements -
    marked never turns fenced content into a real checkbox either, so the two
    counts agree.

    Returns the new file content, or None if the path is unsafe, the file
    does not exist, or `index` names a checkbox that is not there.
    """
    target = resolve_kb_path(rel_path)
    if target is None or not target.is_file():
        return None
    lines = target.read_text(encoding="utf-8").splitlines(keepends=True)
    in_fence = False
    seen = 0
    for i, line in enumerate(lines):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _CHECKBOX_RE.match(line)
        if not match:
            continue
        if seen == index:
            start, end = match.span("mark")
            lines[i] = line[:start] + ("x" if checked else " ") + line[end:]
            new_content = "".join(lines)
            target.write_text(new_content, encoding="utf-8")
            return new_content
        seen += 1
    return None


# ---------------------------------------------------------------------------
# hand edits - a person rewriting a page's body from the centre pane.
# See docs/decisions/0026.
# ---------------------------------------------------------------------------

# A leading `---` block, returned verbatim. `(?:.*?\n)?` rather than `.*?\n`
# so an empty block (`---\n---\n`) still matches.
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\n(?:.*?\n)?---[ \t]*(?:\n|\Z)", re.DOTALL)

EDIT_SAVED = "saved"
EDIT_UNCHANGED = "unchanged"
EDIT_CONFLICT = "conflict"
EDIT_NOT_FOUND = "not_found"
EDIT_REFUSED = "refused"

MAX_DIFF_CHARS = 20_000
# How many undo records are kept on the volume. An edit older than this can
# still be undone by hand; it just loses its button.
MAX_EDIT_UNDOS = 200
_EDIT_ID = re.compile(r"\A[0-9a-f]{32}\Z")


@dataclass(frozen=True)
class EditResult:
    """What `write_kb_body` did. `before`/`after` are bodies, set when saved."""

    status: str
    before: str = ""
    after: str = ""
    reason: str = ""


def split_frontmatter(text: str) -> tuple[str, str]:
    """Split a file into its frontmatter block, verbatim, and its body.

    The block is never parsed: the store's `headers` column is full-replace on
    every write, so the only safe thing to do with frontmatter this code is
    not editing is to hand back exactly the bytes it read.
    """
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return "", text
    return match.group(0), text[match.end() :]


def body_sha(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def edit_refusal(rel_path: str) -> str | None:
    """Why this path may not be edited by hand, or None if it may."""
    # No page is app-written any more: `backlog.md` went with the Tasks view
    # (docs/decisions/0024) and `evolution.md` with the Skills view (0008).
    if rel_path.rsplit("/", 1)[-1] == "VIEW.md":
        return "VIEW.md is all frontmatter; ask the agent to change a view"
    return None


def read_kb_source(rel_path: str) -> dict[str, str] | None:
    """A file's body and its hash, read from the MOUNT rather than by SQL.

    The editor starts from this text and a save is compared against this hash,
    so both must come from the same reader as the write itself - the SQL
    `body` column is the same content but is not promised to be the same
    bytes, and a one-newline difference would make every save a conflict.
    """
    target = resolve_kb_path(rel_path)
    if target is None or not target.is_file():
        return None
    try:
        _, body = split_frontmatter(target.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        return None
    return {"body": body, "sha": body_sha(body)}


@_one_page_write_at_a_time
def write_kb_body(rel_path: str, new_body: str, base_sha: str) -> EditResult:
    """Replace a KB file's body, keeping its frontmatter block byte for byte.

    A full read-modify-write, like `toggle_checkbox` and like the agent's own
    Edit tool - never an append. It takes no savepoint and opens no turn, so
    it works while the agent is working; `base_sha` is what stands in for
    both. It is the hash of the body the caller started from, and a file whose
    body has moved on since (the agent wrote it, or someone else did) is a
    conflict rather than an overwrite.
    """
    refusal = edit_refusal(rel_path)
    if refusal:
        return EditResult(EDIT_REFUSED, reason=refusal)
    target = resolve_kb_path(rel_path)
    if target is None or not target.is_file():
        return EditResult(EDIT_NOT_FOUND)
    if len(new_body.encode("utf-8")) > config.max_edit_bytes:
        return EditResult(EDIT_REFUSED, reason="that page is too large to save here")
    try:
        block, before = split_frontmatter(target.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        return EditResult(EDIT_REFUSED, reason="that file is not text")
    if body_sha(before) != base_sha:
        return EditResult(EDIT_CONFLICT)
    if new_body == before:
        return EditResult(EDIT_UNCHANGED)
    if not block and _FRONTMATTER_RE.match(new_body):
        # The store would parse it as frontmatter: a body-only editor must not
        # be a way to set fields, least of all by accident with a `---` rule.
        return EditResult(
            EDIT_REFUSED,
            reason="a page cannot start with a --- block here; "
            "ask the agent to change its fields",
        )
    target.write_text(block + new_body, encoding="utf-8")
    return EditResult(EDIT_SAVED, before=before, after=new_body)


def body_diff(before: str, after: str, rel_path: str) -> dict[str, Any]:
    """A unified diff of two bodies, bounded, with its line counts."""
    lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=rel_path,
            tofile=rel_path,
            lineterm="",
            n=2,
        )
    )
    changes = lines[2:]
    added = sum(1 for line in changes if line.startswith("+"))
    removed = sum(1 for line in changes if line.startswith("-"))
    text = "\n".join(changes)
    truncated = len(text) > MAX_DIFF_CHARS
    if truncated:
        text = text[:MAX_DIFF_CHARS].rsplit("\n", 1)[0]
    return {"diff": text, "added": added, "removed": removed, "truncated": truncated}


def _edits_dir() -> Path:
    # On the volume, never in the KB: an undo record is bookkeeping, and a
    # file under the mount would become a versioned wiki page.
    return Path(config.work_dir) / ".edits"


def save_edit_undo(
    edit_id: str, rel_path: str, before: str, after: str, actor: str = ""
) -> bool:
    """Keep the body an edit replaced, so that one edit can be undone.

    Not a savepoint, on purpose. Savepoints are a `git add -A` over the whole
    workspace, so one taken while the agent is mid-turn would capture its
    half-written files and reverting to it would roll them back too.
    Logged and swallowed on failure: the edit is already saved, and an edit
    with no undo button is better than a save reported as failed.
    """
    try:
        directory = _edits_dir()
        directory.mkdir(parents=True, exist_ok=True)
        record = {
            "path": rel_path,
            "before": before,
            "after_sha": body_sha(after),
            "actor": actor,
            "saved_at": time.time(),
        }
        (directory / f"{edit_id}.json").write_text(json.dumps(record), encoding="utf-8")
        records = sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime)
        for stale in records[:-MAX_EDIT_UNDOS]:
            stale.unlink(missing_ok=True)
    except OSError:
        log.exception("could not keep an undo record for edit %s", edit_id)
        return False
    return True


def load_edit_undo(edit_id: str) -> dict[str, Any] | None:
    """The record `save_edit_undo` wrote, or None. `edit_id` comes from a URL."""
    if not _EDIT_ID.match(edit_id):
        return None
    try:
        record = json.loads(
            (_edits_dir() / f"{edit_id}.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    return record


@_one_page_write_at_a_time
def undo_kb_edit(edit_id: str) -> tuple[EditResult, str]:
    """Put back the body one edit replaced, if the page has not moved since.

    Returns the result and the path. A page changed again after the edit is a
    conflict: writing the old body over it would silently discard whatever
    came later, and there is no merge here.
    """
    record = load_edit_undo(edit_id)
    if record is None:
        return EditResult(EDIT_NOT_FOUND), ""
    path = str(record.get("path") or "")
    result = write_kb_body(
        path, str(record.get("before") or ""), str(record.get("after_sha") or "")
    )
    if result.status == EDIT_SAVED:
        # So `edits_since` stops naming it: a revert can no longer take away
        # an edit that is already gone.
        record["undone_at"] = time.time()
        try:
            (_edits_dir() / f"{edit_id}.json").write_text(
                json.dumps(record), encoding="utf-8"
            )
        except OSError:
            log.exception("could not mark hand edit %s undone", edit_id)
    return result, path


def edits_since(started_at: float) -> list[dict[str, str]]:
    """Hand edits saved after `started_at` and not undone, oldest first.

    What a revert of a turn that started then would also roll back: the
    savepoint is workspace-wide, and a hand edit takes no savepoint of its own
    (see `save_edit_undo`). Read from the undo records rather than from any one
    conversation's log, because an edit is logged beside whichever
    conversation its editor had open, and the revert takes it either way.
    """
    found: list[tuple[float, dict[str, str]]] = []
    try:
        records = list(_edits_dir().glob("*.json"))
    except OSError:
        return []
    for path in records:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            saved_at = float(record.get("saved_at") or path.stat().st_mtime)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if saved_at < started_at or record.get("undone_at"):
            continue
        found.append(
            (
                saved_at,
                {
                    "path": str(record.get("path") or ""),
                    "actor": str(record.get("actor") or ""),
                },
            )
        )
    found.sort(key=lambda pair: pair[0])
    return [edit for _, edit in found]


# ---------------------------------------------------------------------------
# The work ledger: tables in the KB database. See docs/decisions/0024.
# ---------------------------------------------------------------------------
#
# It used to be `bd`, one embedded Dolt database per user on the volume,
# reached through a subprocess. It is now tables beside `kb_chunks`, one graph
# per household, reached through `_pool()` and, for the agent, through the
# in-process `tasks` MCP server in app/tasks.py.
#
# The function names below are the ones the bd versions had, on purpose:
# signals, evolve and the reconcile call them, and what they mean - file a
# thing, list them, note one, re-prioritise one - did not change. `user_slug`
# is now who filed it, not which graph to look in.
#
# **The tables must stay invisible to the mount.** TigerFS shows every table
# its role can see as a writable, droppable directory, and production mounts as
# a role granted the `tigerfs` schema and `public.memory` only
# (scripts/kb-mount-role.sql). So these live in `public`, are named with the
# schema so a search_path can never put them in `tigerfs`, and are granted to
# nobody. tests/test_mount_role.py asserts the restricted mount cannot see them.

BACKLOG_FILE = "backlog.md"

TASK_STATUSES = ("open", "in_progress", "deferred", "closed")
_STATUS_ORDER = ["in_progress", "open", "deferred", "closed"]
MOST_URGENT_PRIORITY = 0
LEAST_URGENT_PRIORITY = 4

LEDGER_TABLES = ("tasks", "task_blocks", "task_notes", "task_imports", "task_shipped")
# The history of what the agent did to its own skills, which was
# `memory/evolution.md` until the Skills view (the amendment in
# docs/decisions/0008). Beside the task ledger for the task ledger's reasons.
SKILL_LOG_TABLES = ("skill_log", "skill_log_imports")
SKILL_LOG_KINDS = ("change", "undo", "legacy")
# How many rows one read returns. Above twice evolve.MAX_CHANGE_RECORDS, so
# every change that still has an undo record is inside the newest page.
SKILL_LOG_LIMIT = 500
MAX_SKILL_LOG_SUMMARY_CHARS = 500
MAX_SKILL_LOG_BODY_CHARS = 20_000

_STATUS_LIST = ", ".join(f"'{s}'" for s in TASK_STATUSES)

_LEDGER_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS public.tasks (
    id           text PRIMARY KEY,
    title        text NOT NULL,
    body         text NOT NULL DEFAULT '',
    status       text NOT NULL DEFAULT 'open' CHECK (status IN ({_STATUS_LIST})),
    priority     smallint NOT NULL DEFAULT 2 CHECK (priority BETWEEN 0 AND 4),
    issue_type   text NOT NULL DEFAULT 'task',
    labels       text[] NOT NULL DEFAULT '{{}}',
    filed_by     text,
    close_reason text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    closed_at    timestamptz
);
CREATE INDEX IF NOT EXISTS tasks_status_idx ON public.tasks (status);
CREATE INDEX IF NOT EXISTS tasks_labels_idx ON public.tasks USING gin (labels);
-- `blocker` has no foreign key on purpose: a bd ledger could carry an edge to
-- an id it never held (another prefix, an external reference), and such an
-- edge blocks nothing, exactly as it did in bd.
CREATE TABLE IF NOT EXISTS public.task_blocks (
    blocker    text NOT NULL,
    blocked    text NOT NULL REFERENCES public.tasks (id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (blocker, blocked),
    CHECK (blocker <> blocked)
);
CREATE INDEX IF NOT EXISTS task_blocks_blocked_idx ON public.task_blocks (blocked);
CREATE TABLE IF NOT EXISTS public.task_notes (
    id         bigserial PRIMARY KEY,
    task_id    text NOT NULL REFERENCES public.tasks (id) ON DELETE CASCADE,
    body       text NOT NULL,
    author     text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS task_notes_task_idx ON public.task_notes (task_id);
-- One row per volume ledger already copied in, which is what makes the import
-- one-shot: a source listed here is never read again.
CREATE TABLE IF NOT EXISTS public.task_imports (
    source      text PRIMARY KEY,
    tasks       integer NOT NULL,
    imported_at timestamptz NOT NULL DEFAULT now()
);
-- docs/shipped-beads.jsonl entries already applied. Was a file per ledger
-- (.shipped-beads.json); one graph needs one record.
CREATE TABLE IF NOT EXISTS public.task_shipped (
    id         text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);
-- What the agent did to its own skills: one row per skill a reflection
-- changed (`change`), one per change a person undid (`undo`), and one per
-- entry of the old memory/evolution.md (`legacy`, its text in `body`).
-- `savepoint` is the reflection's, so a Revert can mark what it rolled back.
CREATE TABLE IF NOT EXISTS public.skill_log (
    id             bigserial PRIMARY KEY,
    at             timestamptz NOT NULL DEFAULT now(),
    kind           text NOT NULL CHECK (kind IN ('change', 'undo', 'legacy')),
    skill          text,
    summary        text NOT NULL DEFAULT '',
    "trigger"      text,
    savepoint      text,
    change_id      text,
    "by"           text,
    body           text,
    rolled_back_at timestamptz,
    entry_sha      text
);
-- A table an earlier build of this release created has no such column.
ALTER TABLE public.skill_log ADD COLUMN IF NOT EXISTS entry_sha text;
-- One `change` row and one `undo` row per change record at most, so a write
-- repeated after a pause or a second click adds nothing. NULLs stay distinct.
CREATE UNIQUE INDEX IF NOT EXISTS skill_log_change_kind_idx
    ON public.skill_log (change_id, kind);
-- One `legacy` row per entry of the old file, by a hash of its text: the
-- import decides entry by entry, so a copy of the file that comes back (a
-- Revert, or an older image that wrote more of it) adds only what is new.
CREATE UNIQUE INDEX IF NOT EXISTS skill_log_entry_sha_idx
    ON public.skill_log (entry_sha);
CREATE INDEX IF NOT EXISTS skill_log_skill_idx ON public.skill_log (skill);
CREATE INDEX IF NOT EXISTS skill_log_savepoint_idx ON public.skill_log (savepoint);
-- That the old file has been read, and how many rows it gave in all. A
-- record of the import, not its gate: `entry_sha` is what keeps an entry from
-- being inserted twice.
CREATE TABLE IF NOT EXISTS public.skill_log_imports (
    source      text PRIMARY KEY,
    entries     integer NOT NULL,
    imported_at timestamptz NOT NULL DEFAULT now()
);
"""

# What runs on a timer (docs/decisions/0030, app/schedule.py), and each run of
# it. In `public` beside the ledger and granted to nobody, for the ledger's
# reason: a table the mount role can see is a writable, droppable directory.
SCHEDULE_TABLES = ("schedules", "schedule_runs")
_SCHEDULE_SCHEMA = """
CREATE TABLE IF NOT EXISTS public.schedules (
    id              text PRIMARY KEY,
    name            text NOT NULL,
    prompt          text NOT NULL,
    spec            jsonb NOT NULL,
    created_by      text NOT NULL,
    conversation_id text NOT NULL,
    enabled         boolean NOT NULL DEFAULT true,
    -- NULL once a one-time schedule has run: nothing is ever due again.
    next_run_at     timestamptz,
    -- Set when a restart cut a run off, so the run that follows says so and
    -- a second cut is not repeated again.
    retrying        boolean NOT NULL DEFAULT false,
    failures        integer NOT NULL DEFAULT 0,
    paused_reason   text,
    created_at      timestamptz NOT NULL DEFAULT now()
);
-- `schedule_id` outlives its schedule as NULL, so deleting one does not hand
-- back the runs it has already spent from the daily cap.
CREATE TABLE IF NOT EXISTS public.schedule_runs (
    id          text PRIMARY KEY,
    schedule_id text REFERENCES public.schedules (id) ON DELETE SET NULL,
    due_at      timestamptz NOT NULL,
    state       text NOT NULL CHECK (state IN
        ('started', 'done', 'quiet', 'failed', 'stopped', 'interrupted', 'skipped')),
    retry       boolean NOT NULL DEFAULT false,
    turn_id     text,
    error       text,
    started_at  timestamptz NOT NULL DEFAULT now(),
    ended_at    timestamptz
);
CREATE INDEX IF NOT EXISTS schedule_runs_schedule_idx
    ON public.schedule_runs (schedule_id, started_at DESC);
CREATE INDEX IF NOT EXISTS schedule_runs_started_idx
    ON public.schedule_runs (started_at);
"""

# A filing is a write, and writes are never retried (a write that timed out may
# have run, and a duplicate signal is not harmless). Wider than a read's budget:
# a hosted database may be waking from its own suspend.
LEDGER_WRITE_TIMEOUT_SECONDS = 10.0

# What /healthz reports. `state` is the tables: `ready`, `unavailable` (the
# schema could not be created) or `unknown` (not tried yet). `import` is the
# one-shot copy of the volume ledgers: `done`, `none` (there were none),
# `blocked` (two ledgers share an id - nothing was copied, a person decides),
# `failed` (bd or the database errored - retried at the next boot) or `unknown`.
_ledger_state: dict[str, Any] = {"state": "unknown", "import": "unknown"}

# The prefixes the ledger's ids actually use, read at startup by
# refresh_ledger_prefixes(). None until then (or if it could not run). The
# ledger, not the environment, decides a new task's prefix: an environment that
# changed - a registry edit, or a hand `fly deploy` that left BEADS_PREFIX out
# and fell back to `kb` - would otherwise start new tasks on a different prefix
# from everything already filed (docs/decisions/0023).
_ledger_prefixes: list[str] | None = None


def ledger_status() -> dict[str, Any]:
    """The ledger's health, for /healthz. Never touches the database."""
    return dict(_ledger_state)


def import_settled() -> bool:
    """Whether every volume ledger has been copied in (or there were none).

    The shipped reconcile waits on this, because "not in the table" only
    means "never existed" once nothing is still waiting to arrive. The
    backlog projection used to wait too; it is gone (docs/decisions/0024),
    and the Tasks tab says itself when the import is unsettled.
    """
    return _ledger_state.get("import") in {"done", "none"}


async def ensure_ledger() -> bool:
    """Create the ledger tables if absent. Idempotent; never raises."""
    try:
        pool = await _pool()
        async with pool.acquire(timeout=KB_CONNECT_TIMEOUT_SECONDS) as conn:
            await conn.execute(_LEDGER_SCHEMA, timeout=KB_COMMAND_TIMEOUT_SECONDS)
    except Exception:  # a ledger that cannot start must not stop the boot
        log.exception("could not create the task ledger tables")
        _ledger_state["state"] = "unavailable"
        return False
    _ledger_state["state"] = "ready"
    return True


@contextlib.asynccontextmanager
async def _ledger_conn() -> AsyncIterator[asyncpg.Connection]:
    """One connection for one ledger write, in a transaction.

    The same posture as `_read`, minus the retry: a connection that faults or
    is cancelled is terminated rather than released, since releasing waits on
    the dead socket, and the rest of the pool is marked stale.
    """
    pool = await _pool()
    conn = await pool.acquire(timeout=KB_CONNECT_TIMEOUT_SECONDS)
    try:
        async with conn.transaction():
            yield conn
    except (*_CONNECTION_FAULTS, asyncio.CancelledError):
        conn.terminate()
        await pool.expire_connections()
        raise
    finally:
        await pool.release(conn)


# For a module that keeps its own tables in this database and its SQL beside
# its logic (app/sitestore.py), rather than adding to this file.
ledger_conn = _ledger_conn


_ID_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"
# Three characters reads like the ids already cited everywhere (`kb-3sv`); a
# clash tries again, a little longer each time.
_ID_LENGTHS = (3, 3, 3, 4, 4, 5, 6, 8)
# While a volume ledger is still waiting to be imported, a fresh id is checked
# against the table only, and bd's ids are mostly three characters: one taken
# here would turn a blocked import into a conflict no volume edit can clear.
# Longer ids make that clash negligible until the import settles.
_UNSETTLED_ID_LENGTHS = (8, 8, 10)


def _random_suffix(length: int) -> str:
    return "".join(secrets.choice(_ID_ALPHABET) for _ in range(length))


def _clamp_priority(value: Any) -> int:
    try:
        priority = int(value)
    except (TypeError, ValueError):
        priority = 2
    return min(max(priority, MOST_URGENT_PRIORITY), LEAST_URGENT_PRIORITY)


def _task_row(record: Any) -> dict[str, Any]:
    """A table row as the dict shape bd's JSON had, so callers did not move."""
    row = dict(record)
    row["description"] = row.pop("body", "") or ""
    row["labels"] = list(row.get("labels") or [])
    for key in ("created_at", "updated_at", "closed_at"):
        value = row.get(key)
        if isinstance(value, datetime):
            row[key] = value.isoformat()
    return row


_ADD_EDGE_SQL = (
    "INSERT INTO public.task_blocks (blocker, blocked) VALUES ($1, $2) "
    "ON CONFLICT DO NOTHING"
)


async def create_bead(
    user_slug: str,
    title: str,
    description: str = "",
    priority: int = 2,
    labels: tuple[str, ...] = (),
    status: str | None = None,
    issue_type: str = "task",
    blocked_by: tuple[str, ...] = (),
) -> str | None:
    """File one task and return its id, or None if the ledger was unreachable.

    One INSERT, status included. With bd this was two calls - `bd create
    --status` did not exist on the pinned line - which left a signal bead
    `open`, and so in `ready`, for the moment between them. A row is born with
    its status now.
    """
    status = status or "open"
    if status not in TASK_STATUSES:
        log.warning("not filing %r with unknown status %r", title, status)
        return None
    prefix = effective_beads_prefix()
    task_id = None
    try:
        async with _ledger_conn() as conn:
            lengths = _ID_LENGTHS if import_settled() else _UNSETTLED_ID_LENGTHS
            for length in lengths:
                task_id = await conn.fetchval(
                    "INSERT INTO public.tasks (id, title, body, status, priority, "
                    " issue_type, labels, filed_by, closed_at) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, "
                    " CASE WHEN $4 = 'closed' THEN now() END) "
                    "ON CONFLICT (id) DO NOTHING RETURNING id",
                    f"{prefix}-{_random_suffix(length)}",
                    title,
                    description,
                    status,
                    _clamp_priority(priority),
                    issue_type,
                    list(labels),
                    user_slug,
                    timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
                )
                if task_id:
                    break
            else:
                log.warning("no free task id after %d tries", len(lengths))
                return None
            for blocker in blocked_by:
                if blocker and blocker != task_id:
                    await conn.execute(
                        _ADD_EDGE_SQL,
                        blocker,
                        task_id,
                        timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
                    )
    except Exception:  # every caller is written to survive an unreachable ledger
        log.exception("could not file %r for %s", title, user_slug)
        return None
    return str(task_id)


_TASK_COLUMNS = """
SELECT t.id, t.title, t.body, t.status, t.priority, t.issue_type, t.labels,
       t.filed_by, t.close_reason, t.created_at, t.updated_at, t.closed_at,
       (SELECT count(*) FROM public.task_blocks b
          JOIN public.tasks o ON o.id = b.blocker AND o.status <> 'closed'
         WHERE b.blocked = t.id)::int AS dependency_count
  FROM public.tasks t
"""

_LIST_TASKS_SQL = (
    _TASK_COLUMNS
    + """
 WHERE ($1::text IS NULL OR $1 = ANY (t.labels))
   AND ($2::text IS NULL OR t.status = $2)
   AND ($3::bool OR t.status <> 'closed')
 ORDER BY t.priority, t.created_at
"""
)

_ONE_TASK_SQL = _TASK_COLUMNS + " WHERE t.id = $1"


async def list_beads(
    user_slug: str | None = None,
    label: str | None = None,
    *,
    status: str | None = None,
    include_closed: bool = False,
    ready: bool = False,
) -> list[dict] | None:
    """Tasks as dicts, closed ones left out unless asked for (as `bd list` did).

    Returns None - not [] - when the ledger could not be reached. The
    distinction matters: the Tasks tab draws this, and an empty list from a
    transient failure would read as "nothing to do" (`main.tasks_list`
    answers 503 instead).

    `ready` is the one query ADR 0024 promised: open, with no open blocker.
    `deferred` is not ready, which is what keeps signal evidence out of it.
    `user_slug` is accepted and ignored: there is one graph per household.
    """
    del user_slug
    try:
        rows = await _read(
            "fetch",
            _LIST_TASKS_SQL,
            label,
            status,
            include_closed or status == "closed",
        )
    except Exception:
        log.exception("could not list tasks")
        return None
    tasks = [_task_row(r) for r in rows]
    if ready:
        tasks = [
            t for t in tasks if t["status"] == "open" and not t["dependency_count"]
        ]
    return tasks


async def notes_by_task(task_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Every note on these tasks, oldest first, keyed by task id. Raises on a fault."""
    rows = await _read(
        "fetch",
        "SELECT task_id, body, author, created_at FROM public.task_notes "
        "WHERE task_id = ANY($1::text[]) ORDER BY id",
        list(task_ids),
    )
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["task_id"], []).append(
            {
                "body": r["body"],
                "author": r["author"],
                "at": r["created_at"].isoformat(),
            }
        )
    return out


async def get_task(task_id: str) -> dict[str, Any] | None:
    """One task with its notes and both directions of blocking, or None.

    Raises on a database fault, unlike the filing functions: a caller asking
    about one id needs to tell "no such task" from "could not look".
    """
    row = await _read("fetchrow", _ONE_TASK_SQL, task_id)
    if row is None:
        return None
    task = _task_row(row)
    notes = await _read(
        "fetch",
        "SELECT body, author, created_at FROM public.task_notes "
        "WHERE task_id = $1 ORDER BY id",
        task_id,
    )
    task["notes"] = [
        {"body": n["body"], "author": n["author"], "at": n["created_at"].isoformat()}
        for n in notes
    ]
    edges = await _read(
        "fetch",
        "SELECT b.blocker, b.blocked, o.status AS blocker_status "
        "FROM public.task_blocks b LEFT JOIN public.tasks o ON o.id = b.blocker "
        "WHERE b.blocked = $1 OR b.blocker = $1 ORDER BY b.created_at",
        task_id,
    )
    task["blocked_by"] = [
        {"id": e["blocker"], "status": e["blocker_status"]}
        for e in edges
        if e["blocked"] == task_id
    ]
    task["blocks"] = [e["blocked"] for e in edges if e["blocker"] == task_id]
    return task


async def task_summaries(task_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Title and status for each of these ids that exists. Raises on a fault.

    For the Tasks tab's detail view, which links a task's blockers and what it
    blocks by title. An id with no row - an edge to another prefix, which
    blocks nothing (see `task_blocks`) - is simply absent.
    """
    if not task_ids:
        return {}
    rows = await _read(
        "fetch",
        "SELECT id, title, status FROM public.tasks WHERE id = ANY($1::text[])",
        list(task_ids),
    )
    return {r["id"]: {"title": r["title"], "status": r["status"]} for r in rows}


async def update_task(
    task_id: str,
    *,
    status: str | None = None,
    priority: int | None = None,
    title: str | None = None,
    description: str | None = None,
    reason: str | None = None,
    blocked_by: tuple[str, ...] = (),
    unblocked_by: tuple[str, ...] = (),
    add_labels: tuple[str, ...] = (),
) -> bool | None:
    """Change one task. True if it exists, False if not, None if unreachable.

    `add_labels` only ever adds: it is how a laptop rescues an idea filed
    without the `image` label (`python -m app.tasks update --add-label`).

    Closing does not check blockers. bd refused to close a blocked bead, which
    is what made the shipped reconcile need several passes; whether something
    is done is a judgement about that thing, and the edge stays as a record.
    """
    if status is not None and status not in TASK_STATUSES:
        msg = f"unknown status {status!r}"
        raise ValueError(msg)
    try:
        async with _ledger_conn() as conn:
            found = await conn.fetchval(
                "UPDATE public.tasks SET "
                " status = coalesce($2, status),"
                " priority = coalesce($3, priority),"
                " title = coalesce($4, title),"
                " body = coalesce($5, body),"
                " labels = CASE WHEN cardinality($7::text[]) = 0 THEN labels"
                "   ELSE labels || ARRAY(SELECT l FROM unnest($7::text[]) AS l"
                "     WHERE NOT l = ANY (labels)) END,"
                " close_reason = CASE WHEN $2 = 'closed'"
                "   THEN coalesce($6, close_reason)"
                "   WHEN $2 IS NULL THEN close_reason END,"
                " closed_at = CASE WHEN $2 = 'closed'"
                "   THEN coalesce(closed_at, now())"
                "   WHEN $2 IS NULL THEN closed_at END,"
                " updated_at = now() "
                "WHERE id = $1 RETURNING id",
                task_id,
                status,
                None if priority is None else _clamp_priority(priority),
                title,
                description,
                reason,
                [label for label in dict.fromkeys(add_labels) if label],
                timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
            )
            if not found:
                return False
            for blocker in blocked_by:
                if blocker and blocker != task_id:
                    await conn.execute(
                        _ADD_EDGE_SQL,
                        blocker,
                        task_id,
                        timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
                    )
            for blocker in unblocked_by:
                await conn.execute(
                    "DELETE FROM public.task_blocks "
                    "WHERE blocker = $1 AND blocked = $2",
                    blocker,
                    task_id,
                    timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
                )
    except Exception:
        log.exception("could not update task %s", task_id)
        return None
    return True


async def note_bead(user_slug: str, bead_id: str, text: str) -> bool:
    """Append a note to an existing task. Never raises."""
    try:
        async with _ledger_conn() as conn:
            found = await conn.fetchval(
                "UPDATE public.tasks SET updated_at = now() WHERE id = $1 RETURNING id",
                bead_id,
                timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
            )
            if not found:
                log.warning("no task %s to note for %s", bead_id, user_slug)
                return False
            await conn.execute(
                "INSERT INTO public.task_notes (task_id, body, author) "
                "VALUES ($1, $2, $3)",
                bead_id,
                text,
                user_slug,
                timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
            )
    except Exception:
        log.exception("could not note task %s for %s", bead_id, user_slug)
        return False
    return True


async def set_priority(user_slug: str, bead_id: str, priority: int) -> bool:
    """Raise or lower a task's priority. Never raises."""
    del user_slug
    return bool(await update_task(bead_id, priority=priority))


async def refresh_ledger_prefixes() -> list[str] | None:
    """Read the prefixes the ledger's ids use, and remember the set.

    Startup only, after the import, so the answer covers the ids that came
    across from the volume. `[]` is an empty ledger; None an unreadable one.
    """
    global _ledger_prefixes  # noqa: PLW0603 - a startup snapshot, read by healthz
    try:
        rows = await _read(
            "fetch",
            "SELECT DISTINCT split_part(id, '-', 1) AS prefix "
            "FROM public.tasks ORDER BY 1",
        )
    except Exception:
        log.exception("could not read the ledger's prefixes")
        _ledger_prefixes = None
        return None
    _ledger_prefixes = [r["prefix"] for r in rows]
    if _ledger_prefixes and _ledger_prefixes != [config.beads_prefix]:
        log.warning(
            "BEADS_PREFIX is %r but the ledger's ids use %s; new tasks will "
            "follow the ledger",
            config.beads_prefix,
            _ledger_prefixes,
        )
    return _ledger_prefixes


def ledger_prefixes() -> list[str] | None:
    """The startup snapshot, for /healthz: `null` means not read."""
    return _ledger_prefixes


def effective_beads_prefix() -> str:
    """The prefix a NEW task gets: the ledger's, when it has exactly one.

    Two or more means ids have already drifted; nothing here can repair that,
    so the configured value is used and /healthz shows the disagreement.
    """
    if _ledger_prefixes is not None and len(_ledger_prefixes) == 1:
        return _ledger_prefixes[0]
    return config.beads_prefix


# --- schedules (docs/decisions/0030) ------------------------------------------
#
# Only the SQL: app/schedule.py decides what a schedule may say and when it is
# due. Every function here raises on a database fault, unlike the ledger's: a
# caller has to tell "nothing is due" from "could not look".

_SCHEDULE_SELECT = """
SELECT s.id, s.name, s.prompt, s.spec, s.created_by, s.conversation_id,
       s.enabled, s.next_run_at, s.failures, s.paused_reason, s.created_at,
       r.state AS last_state, r.started_at AS last_started_at
FROM public.schedules s
LEFT JOIN LATERAL (
    SELECT state, started_at FROM public.schedule_runs
    WHERE schedule_id = s.id ORDER BY started_at DESC LIMIT 1
) r ON true
"""
# What `update_schedule` may set; anything else is a programming error.
_SCHEDULE_COLUMNS = frozenset(
    {"name", "prompt", "spec", "enabled", "next_run_at", "failures"}
)
# Taken while counting against a limit, so two writers cannot both be the last
# one allowed. Any constant no other lock in this database uses.
_SCHEDULE_LOCK = 0x5C4ED


def _schedule_row(record: Any) -> dict[str, Any]:
    row = dict(record)
    if isinstance(row.get("spec"), str):  # asyncpg hands jsonb over as text
        row["spec"] = json.loads(row["spec"])
    return row


async def ensure_schedules() -> bool:
    """Create the schedule tables if absent. Idempotent; never raises."""
    try:
        async with _ledger_conn() as conn:
            await conn.execute(_SCHEDULE_SCHEMA, timeout=KB_COMMAND_TIMEOUT_SECONDS)
    except Exception:  # an app with no scheduler still answers
        log.exception("could not create the schedule tables")
        return False
    return True


async def list_schedules() -> list[dict[str, Any]]:
    rows = await _read("fetch", _SCHEDULE_SELECT + "ORDER BY s.created_at, s.id")
    return [_schedule_row(r) for r in rows]


async def get_schedule(schedule_id: str) -> dict[str, Any] | None:
    row = await _read("fetchrow", _SCHEDULE_SELECT + "WHERE s.id = $1", schedule_id)
    return _schedule_row(row) if row else None


async def is_schedule_chat(conversation_id: str) -> bool:
    """Whether a schedule that still exists reports into this chat."""
    return bool(
        await _read(
            "fetchval",
            "SELECT EXISTS (SELECT 1 FROM public.schedules WHERE conversation_id = $1)",
            conversation_id,
        )
    )


async def list_schedule_runs(schedule_id: str, limit: int = 20) -> list[dict[str, Any]]:
    rows = await _read(
        "fetch",
        "SELECT id, due_at, state, retry, turn_id, error, started_at, ended_at "
        "FROM public.schedule_runs WHERE schedule_id = $1 "
        "ORDER BY started_at DESC, id LIMIT $2",
        schedule_id,
        limit,
    )
    return [dict(r) for r in rows]


async def schedule_summary() -> dict[str, Any]:
    """How many there are, when the next is due, and when one last started."""
    row = await _read(
        "fetchrow",
        "SELECT (SELECT count(*) FROM public.schedules) AS count, "
        "(SELECT min(next_run_at) FROM public.schedules WHERE enabled) "
        "AS next_run_at, "
        "(SELECT max(started_at) FROM public.schedule_runs "
        " WHERE state <> 'skipped') AS last_run",
    )
    return dict(row)


async def next_due_schedule() -> dict[str, Any] | None:
    row = await _read(
        "fetchrow",
        _SCHEDULE_SELECT + "WHERE s.enabled AND s.next_run_at <= now() "
        "ORDER BY s.next_run_at, s.id LIMIT 1",
    )
    return _schedule_row(row) if row else None


async def create_schedule(
    *,
    name: str,
    prompt: str,
    spec: Mapping[str, Any],
    next_run_at: datetime,
    created_by: str,
    conversation_id: str,
    limit: int,
) -> dict[str, Any] | None:
    """Insert one schedule, or return None if there are `limit` already."""
    schedule_id = f"sch-{secrets.token_hex(4)}"
    async with _ledger_conn() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock($1)", _SCHEDULE_LOCK)
        if await conn.fetchval("SELECT count(*) FROM public.schedules") >= limit:
            return None
        await conn.execute(
            "INSERT INTO public.schedules (id, name, prompt, spec, next_run_at, "
            "created_by, conversation_id) VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7)",
            schedule_id,
            name,
            prompt,
            json.dumps(spec),
            next_run_at,
            created_by,
            conversation_id,
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )
    return await get_schedule(schedule_id)


async def update_schedule(schedule_id: str, **changes: Any) -> dict[str, Any] | None:
    """Set the given columns; None if there is no such schedule."""
    if unknown := set(changes) - _SCHEDULE_COLUMNS:
        msg = f"not a schedule column: {sorted(unknown)}"
        raise ValueError(msg)
    if "spec" in changes:
        changes["spec"] = json.dumps(changes["spec"])
    sets = [
        f"{column} = ${n}" + ("::jsonb" if column == "spec" else "")
        for n, column in enumerate(changes, start=2)
    ]
    if changes.get("enabled"):
        sets.append("paused_reason = NULL")
    async with _ledger_conn() as conn:
        done = await conn.execute(
            f"UPDATE public.schedules SET {', '.join(sets)} WHERE id = $1",  # noqa: S608 - names from _SCHEDULE_COLUMNS
            schedule_id,
            *changes.values(),
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )
    return await get_schedule(schedule_id) if done.endswith(" 1") else None


async def delete_schedule(schedule_id: str) -> bool:
    async with _ledger_conn() as conn:
        done = await conn.execute(
            "DELETE FROM public.schedules WHERE id = $1",
            schedule_id,
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )
    return done.endswith(" 1")


async def claim_schedule(
    schedule_id: str,
    due_at: datetime,
    next_run_at: datetime | None,
    *,
    run_id: str,
    turn_id: str,
    max_per_day: int,
) -> dict[str, Any] | None:
    """Move a due schedule on and record the run, or None if someone else did.

    One transaction, conditional on `next_run_at` still being the occurrence
    the caller saw, which is what makes an occurrence run once. Over the cap
    the run is recorded as `skipped` and the schedule still moves on.
    """
    async with _ledger_conn() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock($1)", _SCHEDULE_LOCK)
        # The old `retrying` is wanted and RETURNING gives the new one.
        held = await conn.fetchrow(
            "SELECT retrying FROM public.schedules "
            "WHERE id = $1 AND enabled AND next_run_at = $2 FOR UPDATE",
            schedule_id,
            due_at,
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )
        if held is None:
            return None
        await conn.execute(
            "UPDATE public.schedules SET next_run_at = $2, retrying = false "
            "WHERE id = $1",
            schedule_id,
            next_run_at,
        )
        spent = await conn.fetchval(
            "SELECT count(*) FROM public.schedule_runs "
            "WHERE state <> 'skipped' AND started_at > now() - interval '24 hours'"
        )
        state = "started" if spent < max_per_day else "skipped"
        await conn.execute(
            "INSERT INTO public.schedule_runs "
            "(id, schedule_id, due_at, state, retry, turn_id, ended_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, CASE WHEN $4 = 'skipped' THEN now() END)",
            run_id,
            schedule_id,
            due_at,
            state,
            held["retrying"],
            turn_id if state == "started" else None,
        )
    return {
        "run_id": run_id,
        "state": state,
        "due_at": due_at,
        "retry": held["retrying"],
    }


async def finish_schedule_run(
    run_id: str, state: str, error: str | None, *, max_failures: int
) -> bool:
    """Record how a run ended; True if that paused its schedule.

    Only touches a run still `started`, so calling it twice changes nothing.
    """
    async with _ledger_conn() as conn:
        schedule_id = await conn.fetchval(
            "UPDATE public.schedule_runs SET state = $2, error = $3, ended_at = now() "
            "WHERE id = $1 AND state = 'started' RETURNING schedule_id",
            run_id,
            state,
            (error or "")[:500] or None,
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )
        if schedule_id is None:
            return False
        if state in ("done", "quiet"):
            await conn.execute(
                "UPDATE public.schedules SET failures = 0 WHERE id = $1", schedule_id
            )
        if state != "failed":
            return False
        failures = await conn.fetchval(
            "UPDATE public.schedules SET failures = failures + 1 "
            "WHERE id = $1 RETURNING failures",
            schedule_id,
        )
        if failures < max_failures:
            return False
        done = await conn.execute(
            "UPDATE public.schedules SET enabled = false, paused_reason = $2 "
            "WHERE id = $1 AND enabled",
            schedule_id,
            f"{failures} failed runs in a row",
        )
        return done.endswith(" 1")


async def rearm_interrupted_runs() -> list[str]:
    """Close runs a restart cut off and make each due again - once.

    Call at startup only, when nothing can be running. A run that was itself
    the second try is closed and left: something about it may be what ends the
    process.
    """
    async with _ledger_conn() as conn:
        rows = await conn.fetch(
            "UPDATE public.schedule_runs SET state = 'interrupted', ended_at = now() "
            "WHERE state = 'started' RETURNING schedule_id, retry",
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )
        again = [r["schedule_id"] for r in rows if r["schedule_id"] and not r["retry"]]
        await conn.execute(
            "UPDATE public.schedules SET next_run_at = now(), retrying = true "
            "WHERE id = ANY($1::text[]) AND enabled",
            again,
        )
    return [r["schedule_id"] for r in rows if r["schedule_id"]]


# --- household tables: the record of changes (docs/decisions/0032) ------------
#
# The tables themselves are in the `household` schema and belong to another
# role (app/tablestore.py); this pool never reads or writes them. What lives
# here, in `public` and granted to nobody like the ledger, is who changed
# them and what Undo needs: the agent's role could rewrite a log it owned.
# Every function raises on a database fault, as the schedules' do.

TABLE_CHANGE_TABLES = ("table_changes",)
# `run` is SQL the agent ran, with a copy of every table taken first; `cell`,
# `add` and `delete` are one row changed by hand in the Tables view; `undo`
# is a `run` put back, itself a change so that it can be undone in turn.
TABLE_CHANGE_KINDS = ("run", "cell", "add", "delete", "undo")
_TABLES_SCHEMA = """
CREATE TABLE IF NOT EXISTS public.table_changes (
    id              bigserial PRIMARY KEY,
    kind            text NOT NULL CHECK (kind IN
        ('run', 'cell', 'add', 'delete', 'undo')),
    -- `pending` until the change's own transaction has committed on the other
    -- connection. One left pending by a crash is settled at the next start.
    state           text NOT NULL DEFAULT 'pending' CHECK (state IN
        ('pending', 'done')),
    summary         text NOT NULL DEFAULT '',
    sql             text NOT NULL DEFAULT '',
    actor           text NOT NULL DEFAULT '',
    turn_id         text,
    conversation_id text,
    tables          text[] NOT NULL DEFAULT '{}',
    detail          jsonb NOT NULL DEFAULT '{}'::jsonb,
    -- Whether the copies taken before this change still exist.
    snapshot        boolean NOT NULL DEFAULT false,
    undoes          bigint,
    created_at      timestamptz NOT NULL DEFAULT now(),
    undone_at       timestamptz,
    undone_by       text
);
CREATE INDEX IF NOT EXISTS table_changes_created_idx
    ON public.table_changes (created_at DESC);
"""
_TABLE_CHANGE_COLUMNS = (
    "id, kind, state, summary, sql, actor, turn_id, conversation_id, tables, "
    "detail, snapshot, undoes, created_at, undone_at, undone_by"
)


async def ensure_table_changes() -> bool:
    """Create the change record if absent. Idempotent; never raises."""
    try:
        async with _ledger_conn() as conn:
            await conn.execute(_TABLES_SCHEMA, timeout=KB_COMMAND_TIMEOUT_SECONDS)
    except Exception:  # an app with no tables still answers
        log.exception("could not create the table-change record")
        return False
    return True


async def begin_table_change(
    kind: str,
    *,
    summary: str = "",
    sql: str = "",
    actor: str = "",
    turn_id: str | None = None,
    conversation_id: str | None = None,
    undoes: int | None = None,
) -> int:
    """Reserve a change's id before its transaction starts.

    The id names the copies that transaction takes, so it has to exist first.
    """
    async with _ledger_conn() as conn:
        return await conn.fetchval(
            "INSERT INTO public.table_changes "
            "(kind, summary, sql, actor, turn_id, conversation_id, undoes) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id",
            kind,
            summary,
            sql,
            actor,
            turn_id,
            conversation_id,
            undoes,
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )


async def finish_table_change(
    change_id: int,
    *,
    tables: list[str],
    detail: dict[str, Any],
    snapshot: bool,
) -> None:
    """Mark a change committed, with what Undo needs to put it back."""
    async with _ledger_conn() as conn:
        await conn.execute(
            "UPDATE public.table_changes SET state = 'done', tables = $2, "
            "detail = $3, snapshot = $4 WHERE id = $1",
            change_id,
            tables,
            detail,
            snapshot,
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )


async def finish_pending_detail(change_id: int, detail: dict[str, Any]) -> None:
    """Write down what a restore needs while the change is still pending.

    Called from inside the change's transaction on the other connection, and
    committed here at once: if the process dies between that transaction's
    commit and `finish_table_change`, the next start can still settle it.
    """
    async with _ledger_conn() as conn:
        await conn.execute(
            "UPDATE public.table_changes SET detail = $2 "
            "WHERE id = $1 AND state = 'pending'",
            change_id,
            detail,
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )


async def restore_table_change(change_id: int) -> None:
    """Put a change back in force: the undo of it was itself undone."""
    async with _ledger_conn() as conn:
        await conn.execute(
            "UPDATE public.table_changes SET undone_at = NULL, undone_by = NULL "
            "WHERE id = $1",
            change_id,
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )


async def discard_table_change(change_id: int) -> None:
    """Forget a reserved change whose transaction rolled back."""
    async with _ledger_conn() as conn:
        await conn.execute(
            "DELETE FROM public.table_changes WHERE id = $1 AND state = 'pending'",
            change_id,
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )


async def get_table_change(change_id: int) -> dict[str, Any] | None:
    row = await _read(
        "fetchrow",
        f"SELECT {_TABLE_CHANGE_COLUMNS} FROM public.table_changes WHERE id = $1",  # noqa: S608 - a module constant
        change_id,
    )
    return dict(row) if row else None


async def list_table_changes(
    *, limit: int = 50, table: str | None = None, state: str = "done"
) -> list[dict[str, Any]]:
    """The newest changes first, optionally those that touched one table."""
    rows = await _read(
        "fetch",
        f"SELECT {_TABLE_CHANGE_COLUMNS} FROM public.table_changes "  # noqa: S608 - a module constant
        "WHERE state = $1 AND ($2::text IS NULL OR $2 = ANY (tables)) "
        "ORDER BY id DESC LIMIT $3",
        state,
        table,
        limit,
    )
    return [dict(r) for r in rows]


async def table_changes_after(
    change_id: int, *, include_undos: bool = False
) -> list[dict[str, Any]]:
    """Changes made after `change_id` that still stand, oldest first.

    Putting back the copy taken before `change_id` would lose every one of
    them, so an undo is refused while this is not empty. An undo and the
    change it undid cancel out, so undos are left out unless asked for: after
    undoing the newest change, the one before it can be undone too.
    """
    rows = await _read(
        "fetch",
        f"SELECT {_TABLE_CHANGE_COLUMNS} FROM public.table_changes "  # noqa: S608 - a module constant
        "WHERE id > $1 AND state = 'done' AND undone_at IS NULL "
        "AND ($2 OR kind <> 'undo') ORDER BY id",
        change_id,
        include_undos,
    )
    return [dict(r) for r in rows]


async def table_changes_since(moment: datetime) -> list[dict[str, Any]]:
    """Changes still standing that were made at or after `moment`.

    For the Revert dialog: a savepoint does not cover these tables, so a
    revert of a turn leaves every one of these as it is.
    """
    rows = await _read(
        "fetch",
        f"SELECT {_TABLE_CHANGE_COLUMNS} FROM public.table_changes "  # noqa: S608 - a module constant
        "WHERE created_at >= $1 AND state = 'done' AND undone_at IS NULL "
        "AND kind <> 'undo' ORDER BY id",
        moment,
    )
    return [dict(r) for r in rows]


async def mark_table_change_undone(change_id: int, by: str) -> bool:
    """Record that a change was put back. False if it already had been."""
    async with _ledger_conn() as conn:
        done = await conn.execute(
            "UPDATE public.table_changes SET undone_at = now(), undone_by = $2 "
            "WHERE id = $1 AND undone_at IS NULL",
            change_id,
            by,
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )
    return done.endswith(" 1")


async def table_snapshots_beyond(keep: int) -> list[int]:
    """Ids of changes whose copies are older than the newest `keep`."""
    rows = await _read(
        "fetch",
        "SELECT id FROM public.table_changes WHERE snapshot ORDER BY id DESC OFFSET $1",
        keep,
    )
    return [r["id"] for r in rows]


async def mark_table_snapshots_dropped(change_ids: list[int]) -> None:
    if not change_ids:
        return
    async with _ledger_conn() as conn:
        await conn.execute(
            "UPDATE public.table_changes SET snapshot = false WHERE id = ANY ($1)",
            change_ids,
            timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
        )


# --- the skill log (the amendment in docs/decisions/0008) ---------------------
#
# What the agent did to its own skills, as rows. It was `memory/evolution.md`,
# a page the app prepended to: inside savepoints, so a Revert silently took
# lines out of the one record meant to make self-edits noticeable, and
# unsortable. app/evolve.py decides what a row says; this is only the SQL.

_SKILL_LOG_COLUMNS = (
    'id, at, kind, skill, summary, "trigger", savepoint, change_id, "by", '
    "body, rolled_back_at"
)
SKILL_LOG_IMPORTED = "imported"
SKILL_LOG_ALREADY = "already"


def _skill_log_row(record: Any) -> dict[str, Any]:
    row = dict(record)
    for key in ("at", "rolled_back_at"):
        value = row.get(key)
        if isinstance(value, datetime):
            row[key] = value.isoformat()
    return row


async def log_skill_entry(
    kind: str,
    *,
    skill: str | None = None,
    summary: str = "",
    trigger: str | None = None,
    savepoint: str | None = None,
    change_id: str | None = None,
    by: str | None = None,
) -> bool:
    """Add one row to the skill log. False if it could not be written.

    Never raises: the change it describes has already landed, and a turn must
    not fail over its record. A second row for the same change and kind is
    dropped by the unique index, so a caller that is unsure whether its first
    try landed can simply try again.
    """
    if kind not in SKILL_LOG_KINDS:
        log.warning("not logging a skill entry of unknown kind %r", kind)
        return False
    try:
        async with _ledger_conn() as conn:
            await conn.execute(
                "INSERT INTO public.skill_log "
                ' (kind, skill, summary, "trigger", savepoint, change_id, "by") '
                "VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT DO NOTHING",
                kind,
                skill,
                (summary or "")[:MAX_SKILL_LOG_SUMMARY_CHARS],
                trigger,
                savepoint,
                change_id,
                by,
                timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
            )
    except Exception:
        log.exception("could not log a skill %s for %s", kind, skill)
        return False
    return True


async def list_skill_log(
    limit: int = SKILL_LOG_LIMIT, skill: str | None = None
) -> dict[str, Any] | None:
    """The skill log, newest first: `{"rows": [...], "total": n}`, or None.

    None means the table could not be read, which a caller must show as that
    and never as an empty history. `total` is how many rows match before
    `limit`, so a view can say when it is showing only the newest. Entries
    from the old file sort after everything else, in the file's own order:
    they carry no dates of their own.
    """
    try:
        rows = await _read(
            "fetch",
            f"SELECT {_SKILL_LOG_COLUMNS}, count(*) OVER () AS total "  # noqa: S608 - a constant column list
            "FROM public.skill_log "
            "WHERE $2::text IS NULL OR skill = $2 "
            "ORDER BY (kind = 'legacy'), at DESC, id DESC LIMIT $1",
            max(1, int(limit)),
            skill,
        )
    except Exception:
        log.exception("could not read the skill log")
        return None
    total = int(rows[0]["total"]) if rows else 0
    out = []
    for record in rows:
        row = _skill_log_row(record)
        row.pop("total", None)
        out.append(row)
    return {"rows": out, "total": total}


async def mark_skill_log_rolled_back(savepoints: list[str]) -> int | None:
    """Mark every change logged under one of these savepoints as rolled back.

    A Revert resets the wiki to a savepoint and the skills go back with it,
    but this table is outside every savepoint - so without the mark the log
    would go on describing, and offering to undo, an edit that is no longer
    there. Returns how many rows were marked, or None if the table could not
    be written. Never raises.
    """
    names = [str(name) for name in savepoints if name]
    if not names:
        return 0
    try:
        async with _ledger_conn() as conn:
            done = await conn.fetch(
                "UPDATE public.skill_log SET rolled_back_at = now() "
                "WHERE savepoint = ANY($1::text[]) AND rolled_back_at IS NULL "
                "  AND kind <> 'undo' RETURNING id",
                names,
                timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
            )
    except Exception:
        log.exception("could not mark skill changes as rolled back")
        return None
    return len(done)


async def count_unattributed_skill_log() -> int | None:
    """How many old-file entries name no single skill, or None if unknown.

    A skill's own page is `WHERE skill = $1`, and an old entry that covered
    two skills, or named none, has no skill to match. The page says so with
    this, so that "nothing under this name" is never read as "never changed".
    """
    try:
        count = await _read(
            "fetchval",
            "SELECT count(*) FROM public.skill_log "
            "WHERE kind = 'legacy' AND skill IS NULL",
        )
    except Exception:
        log.exception("could not count the skill log's unattributed entries")
        return None
    return int(count or 0)


_SKILL_LOG_RECORD_INSERT = (
    "INSERT INTO public.skill_log "
    ' (at, kind, skill, summary, "trigger", savepoint, change_id, "by") '
    "SELECT * FROM unnest($1::timestamptz[], $2::text[], $3::text[], $4::text[], "
    " $5::text[], $6::text[], $7::text[], $8::text[]) "
    "ON CONFLICT DO NOTHING RETURNING id"
)
_SKILL_LOG_ENTRY_INSERT = (
    "INSERT INTO public.skill_log "
    ' (at, kind, skill, summary, "trigger", savepoint, body, entry_sha) '
    "SELECT u.at, 'legacy', u.skill, u.summary, u.trig, u.savepoint, u.body, u.sha "
    "FROM unnest($1::timestamptz[], $2::text[], $3::text[], $4::text[], "
    " $5::text[], $6::text[], $7::text[]) "
    " AS u(at, skill, summary, trig, savepoint, body, sha) "
    "ON CONFLICT DO NOTHING RETURNING id"
)


def _entry_is_a_row_already(entry: dict[str, Any], have: set[tuple[str, str]]) -> bool:
    """Whether everything an old entry says is already a `change`/`undo` row."""
    covered = entry.get("covered_by")
    if not covered:
        return False
    kind, ids = covered
    return bool(ids) and all((str(i), str(kind)) in have for i in ids)


async def import_skill_log(
    source: str,
    entries: list[dict[str, Any]],
    records: list[dict[str, Any]] | None = None,
) -> str | None:
    """Copy the old log in, entry by entry. `imported`, `already`, or None.

    Decided per entry, never per file: each entry carries `sha`, a hash of its
    own text, and one already in the table is skipped by the unique index on
    `entry_sha`. So a copy a Revert restores inserts nothing, and a file an
    older image wrote after a rollback gives only the entries it added.

    `records` are rows for the change records still on the volume (a `change`
    each, and an `undo` for one that was undone), written first: the unique
    index on `(change_id, kind)` drops any the table already has. An entry
    whose `covered_by` names only changes that now have such a row is not
    also kept as a `legacy` row, so one change is one row. That is read from
    the table, not from the volume, so it still holds for a restored copy
    once the record itself has aged out.

    One transaction: the rows and the `skill_log_imports` row land together
    or not at all. `entries` are newest first, as the file had them; each
    gets a timestamp a second older than the one before so that order
    survives. `already` means the source had been read before and nothing in
    it was new. None means nothing was written - the caller keeps the file
    and tries again later. Never raises.
    """
    records = records or []
    try:
        async with _ledger_conn() as conn:
            seen = await conn.fetchval(
                "SELECT 1 FROM public.skill_log_imports WHERE source = $1",
                source,
                timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
            )
            added = 0
            if records:
                columns = (
                    "at",
                    "kind",
                    "skill",
                    "summary",
                    "trigger",
                    "savepoint",
                    "change_id",
                    "by",
                )
                done = await conn.fetch(
                    _SKILL_LOG_RECORD_INSERT,
                    *[
                        [
                            str(row.get(column) or "")[:MAX_SKILL_LOG_SUMMARY_CHARS]
                            if column == "summary"
                            else row.get(column)
                            for row in records
                        ]
                        for column in columns
                    ],
                    timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
                )
                added += len(done)
            named = sorted(
                {
                    str(change_id)
                    for entry in entries
                    for change_id in (entry.get("covered_by") or ("", ()))[1]
                }
            )
            have: set[tuple[str, str]] = set()
            if named:
                have = {
                    (str(row["change_id"]), str(row["kind"]))
                    for row in await conn.fetch(
                        "SELECT change_id, kind FROM public.skill_log "
                        "WHERE change_id = ANY($1::text[]) AND kind <> 'legacy'",
                        named,
                        timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
                    )
                }
            now = datetime.now(UTC)
            fresh = [
                (
                    now - timedelta(seconds=position),
                    entry.get("skill"),
                    str(entry.get("summary") or "")[:MAX_SKILL_LOG_SUMMARY_CHARS],
                    entry.get("trigger"),
                    entry.get("savepoint"),
                    str(entry.get("body") or "")[:MAX_SKILL_LOG_BODY_CHARS],
                    entry.get("sha"),
                )
                for position, entry in enumerate(entries)
                if not _entry_is_a_row_already(entry, have)
            ]
            if fresh:
                done = await conn.fetch(
                    _SKILL_LOG_ENTRY_INSERT,
                    *[list(column) for column in zip(*fresh, strict=True)],
                    timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
                )
                added += len(done)
            await conn.execute(
                "INSERT INTO public.skill_log_imports (source, entries) "
                "VALUES ($1, $2) ON CONFLICT (source) DO UPDATE SET "
                "entries = public.skill_log_imports.entries + EXCLUDED.entries, "
                "imported_at = now()",
                source,
                added,
                timeout=LEDGER_WRITE_TIMEOUT_SECONDS,
            )
    except Exception:
        log.exception("could not import the old skill log from %s", source)
        return None
    return SKILL_LOG_ALREADY if seen and not added else SKILL_LOG_IMPORTED


# The first lines `_render_backlog` used to write. Only a file that starts
# this way is the app's; a page a household wrote and happened to name
# `backlog.md` is theirs and is left alone.
# Both headers the projection was ever written with: the bead-graph one up to
# ADR 0024's tasks table, the task-ledger one after. A savepoint from before
# the table, restored by a revert, holds the first.
_BACKLOG_MARKERS = (
    "# Backlog\n\nGenerated from the bead graph after each turn. Do not edit by hand",
    "# Backlog\n\nGenerated from the task ledger after each turn. Do not edit by hand",
)


def retire_backlog_page() -> bool:
    """Delete the old `memory/backlog.md` projection, if it is still there.

    The ledger used to be rendered to that page after every turn. The Tasks
    tab replaced it (docs/decisions/0024), and nothing writes it any more, so
    a copy left on the mount would sit in the tree going stale - or come back
    from a savepoint when a turn from before this release is reverted, since
    the page was inside savepoints and the table never was. Called at startup
    and after every revert for that second reason. Idempotent, never raises.
    """
    path = workspace_root() / BACKLOG_FILE
    try:
        if not path.is_file():
            return False
        if not path.read_text(encoding="utf-8").startswith(_BACKLOG_MARKERS):
            log.warning("leaving %s alone: it is not the app's projection", path)
            return False
        path.unlink()
    except OSError as exc:
        log.warning("could not remove %s: %s", BACKLOG_FILE, exc)
        return False
    log.info("removed the retired %s projection", BACKLOG_FILE)
    return True


# --- the one-shot import of the volume ledgers -------------------------------
#
# The image that first boots with the table copies every $WORK_DIR/*/.beads
# into it before any turn can file into an empty ledger: startup runs before
# the first request is served. `bd` stays in the image for exactly this, and is
# only ever run as `bd export`, which reads. The volume ledgers are never
# written, which makes them the rollback: an older image finds them exactly as
# it left them, minus whatever was filed into the table meanwhile.
#
# Per-user graphs merge into one. An id present in two of them stops the whole
# import rather than picking a winner, and nothing is copied until a person has
# decided - which is also why it is one transaction.

# bd statuses with no column value of their own. `blocked` is what an edge
# already says; a tombstone is a deleted bead.
_BD_STATUS = {"blocked": "open", "tombstone": "closed"}


def _bd_env() -> dict[str, str]:
    # bd prompts on a TTY and would hang a headless run forever.
    return {**os.environ, "BD_NON_INTERACTIVE": "1", "CI": "true"}


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass
class ImportedTask:
    """One bd issue, translated. Pure data, so the mapping is fast-tier tested."""

    id: str
    title: str
    body: str
    status: str
    priority: int
    issue_type: str
    labels: list[str]
    filed_by: str
    close_reason: str | None
    created_at: datetime | None
    updated_at: datetime | None
    closed_at: datetime | None
    notes: list[str]
    blocked_by: list[str]


def _translate(issue: dict[str, Any], source: str) -> ImportedTask:
    notes: list[str] = []
    if text_notes := issue.get("notes"):
        notes.append(str(text_notes))
    # `bd comments add` entries, which `bd export` carries beside `notes`. The
    # volume ledger is read once, so anything not copied here is lost for good.
    for comment in issue.get("comments") or []:
        if not isinstance(comment, dict) or not comment.get("text"):
            continue
        who = comment.get("author") or "unknown"
        when = comment.get("created_at") or "an unknown date"
        notes.append(f"bd comment by {who} on {when}:\n\n{comment['text']}")
    raw_status = str(issue.get("status") or "open")
    status = _BD_STATUS.get(raw_status, raw_status)
    if status not in TASK_STATUSES:
        status = "open"
    if status != raw_status:
        notes.append(f"Imported from bd with status `{raw_status}`.")

    body = str(issue.get("description") or "")
    for key, heading in (("design", "Design"), ("acceptance_criteria", "Acceptance")):
        if extra := issue.get(key):
            body = f"{body}\n\n## {heading}\n\n{extra}".lstrip()

    blocked_by: list[str] = []
    for dep in issue.get("dependencies") or []:
        if not isinstance(dep, dict) or not dep.get("depends_on_id"):
            continue
        if dep.get("type", "blocks") == "blocks":
            blocked_by.append(str(dep["depends_on_id"]))
        else:
            notes.append(
                f"bd dependency `{dep.get('type')}` on `{dep['depends_on_id']}`."
            )

    return ImportedTask(
        id=str(issue["id"]),
        title=str(issue.get("title") or "(untitled)"),
        body=body,
        status=status,
        priority=_clamp_priority(issue.get("priority", 2)),
        issue_type=str(issue.get("issue_type") or "task"),
        labels=[str(x) for x in issue.get("labels") or []],
        filed_by=source,
        close_reason=issue.get("close_reason") or None,
        created_at=_when(issue.get("created_at")),
        updated_at=_when(issue.get("updated_at")),
        closed_at=_when(issue.get("closed_at")) if status == "closed" else None,
        notes=notes,
        blocked_by=blocked_by,
    )


def parse_bd_export(text: str, source: str) -> list[ImportedTask]:
    """Translate `bd export` JSONL into rows. Raises ValueError on a bad line.

    Strict on purpose: a line that will not parse is part of somebody's
    ledger, and an import that skipped it would lose it for good, since a
    source is never read again once imported.
    """
    tasks: list[ImportedTask] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            issue = json.loads(line)
        except json.JSONDecodeError as exc:
            msg = f"{source}: line {lineno} of bd export is not JSON"
            raise ValueError(msg) from exc
        if not isinstance(issue, dict) or issue.get("_type", "issue") != "issue":
            continue
        if not issue.get("id"):
            msg = f"{source}: line {lineno} of bd export has no id"
            raise ValueError(msg)
        tasks.append(_translate(issue, source))
    return tasks


def import_conflicts(
    ledgers: dict[str, list[ImportedTask]], existing: set[str]
) -> dict[str, list[str]]:
    """Ids that would land twice, each with the places it was found.

    Two ledgers holding one id, or a ledger holding an id the table already
    has. Either way the import stops: no rule picks the right copy, and the
    wrong one is silent data loss.
    """
    seen: dict[str, list[str]] = {}
    for source, tasks in ledgers.items():
        for task in tasks:
            seen.setdefault(task.id, []).append(source)
    for task_id in existing & set(seen):
        seen[task_id].insert(0, "the table")
    return {tid: where for tid, where in sorted(seen.items()) if len(where) > 1}


def shipped_applied(states: list[set[str] | None]) -> set[str]:
    """Which manifest ids every ledger had already applied.

    Each user's `.shipped-beads.json` recorded every manifest id as applied
    unless the close was *refused* there - and a refusal only happens in the
    one ledger that holds the bead. So the intersection is exactly "applied
    wherever it lived". A ledger with no state file says nothing and is left
    out, rather than emptying the intersection and re-closing everything -
    including beads a person deliberately reopened (docs/decisions/0010).
    """
    known = [s for s in states if s is not None]
    if not known:
        return set()
    return set.intersection(*known)


async def import_volume_ledgers() -> dict[str, Any]:
    """Copy every not-yet-imported volume ledger into the table. Never raises.

    Returns what happened, which is also what /healthz reports under
    `ledger`. Idempotent: a ledger recorded in `task_imports` is never read
    again, so a second boot does nothing.
    """
    try:
        result = await _import_volume_ledgers()
    except Exception as exc:  # a failed import must not stop the boot
        log.exception("the volume ledger import failed")
        result = {"import": "failed", "detail": f"{type(exc).__name__}: {exc}"[:300]}
    _ledger_state.pop("imported", None)  # a count belongs to one run only
    _ledger_state.update(result)
    if result["import"] in {"blocked", "failed"}:
        log.error(
            "volume ledgers NOT imported (%s): %s. New tasks still file into the "
            "table; the shipped reconcile waits until it is.",
            result["import"],
            result.get("detail"),
        )
    return result


async def _import_volume_ledgers() -> dict[str, Any]:
    if _ledger_state.get("state") != "ready":
        return {"import": "failed", "detail": "the ledger tables are unavailable"}
    slugs = _ledger_slugs()
    rows = await _read("fetch", "SELECT source FROM public.task_imports")
    done = {r["source"] for r in rows}
    pending = [s for s in slugs if s not in done]
    if not pending:
        return {"import": "done" if done else "none", "detail": None}

    ledgers: dict[str, list[ImportedTask]] = {}
    states: list[set[str] | None] = []
    for slug in pending:
        scratch = scratch_dir_for(slug, create=False)
        rc, out, err = await _run("bd", "export", cwd=scratch, env=_bd_env())
        if rc != 0:
            return {
                "import": "failed",
                "detail": f"bd export failed for {slug}: {err.strip()[:200]}",
            }
        ledgers[slug] = parse_bd_export(out, slug)
        state_path = scratch / SHIPPED_STATE_FILE
        states.append(_read_shipped_state(state_path) if state_path.exists() else None)

    all_ids = [t.id for tasks in ledgers.values() for t in tasks]
    rows = await _read(
        "fetch", "SELECT id FROM public.tasks WHERE id = ANY ($1::text[])", all_ids
    )
    conflicts = import_conflicts(ledgers, {r["id"] for r in rows})
    if conflicts:
        detail = "; ".join(f"{tid} in {', '.join(w)}" for tid, w in conflicts.items())
        return {"import": "blocked", "detail": f"ids held twice: {detail}"[:500]}

    async with _ledger_conn() as conn:
        for slug, tasks in ledgers.items():
            await _insert_imported(conn, tasks)
            await conn.execute(
                "INSERT INTO public.task_imports (source, tasks) VALUES ($1, $2)",
                slug,
                len(tasks),
            )
        await conn.executemany(
            "INSERT INTO public.task_shipped (id) VALUES ($1) ON CONFLICT DO NOTHING",
            [(i,) for i in sorted(shipped_applied(states))],
        )
    counts = {slug: len(tasks) for slug, tasks in ledgers.items()}
    log.info("imported volume ledgers into the task table: %s", counts)
    return {"import": "done", "detail": None, "imported": counts}


async def _insert_imported(conn: asyncpg.Connection, tasks: list[ImportedTask]) -> None:
    await conn.executemany(
        "INSERT INTO public.tasks (id, title, body, status, priority, issue_type, "
        " labels, filed_by, close_reason, created_at, updated_at, closed_at) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, coalesce($10, now()), "
        " coalesce($11, $10, now()), $12)",
        [
            (
                t.id,
                t.title,
                t.body,
                t.status,
                t.priority,
                t.issue_type,
                t.labels,
                t.filed_by,
                t.close_reason,
                t.created_at,
                t.updated_at,
                t.closed_at,
            )
            for t in tasks
        ],
    )
    await conn.executemany(
        "INSERT INTO public.task_notes (task_id, body, author, created_at) "
        "VALUES ($1, $2, 'bd import', coalesce($3, now()))",
        [(t.id, n, t.updated_at) for t in tasks for n in t.notes],
    )
    await conn.executemany(
        _ADD_EDGE_SQL, [(b, t.id) for t in tasks for b in t.blocked_by if b != t.id]
    )


# ---------------------------------------------------------------------------
# Direct SQL access to TigerFS backing table — one query, no FUSE round trips
# ---------------------------------------------------------------------------

_kb_pool: asyncpg.Pool | None = None

# Shared by every query below. It carries only what it takes to *build a path*
# - the wide columns are joined back at the outer select, because the
# recursive term drags whatever it selects through every level of the tree.
# `body` used to live here and no longer does: the tree only ever needed
# `path`, and hauling every file's content over the wire on every page load
# was pure waste that got worse once every tree click, every agent Write and
# every deep link started hitting this CTE.
#
# `depth` is a bound, not a feature. A cycle in `parent_id` would otherwise
# spin this query forever, and a directory endpoint makes that reachable on an
# ordinary click rather than only at startup.
MAX_TREE_DEPTH = 32

_PATHS_CTE = f"""
WITH RECURSIVE paths AS (
    SELECT id, filetype, filename AS path, 1 AS depth
    FROM   tigerfs.memory
    WHERE  parent_id IS NULL
    UNION ALL
    SELECT m.id, m.filetype, p.path || '/' || m.filename, p.depth + 1
    FROM   tigerfs.memory m
    JOIN   paths p ON m.parent_id = p.id
    WHERE  p.depth < {MAX_TREE_DEPTH}
)
"""  # noqa: S608 - the only interpolation is MAX_TREE_DEPTH, an int constant

_LIST_SQL = (
    _PATHS_CTE
    + """
SELECT path
FROM   paths
WHERE  filetype = 'file' AND path LIKE '%.md'
ORDER  BY path
"""
)

# No `LIKE '%.md'` here: a deep link to a non-markdown file the agent wrote
# (a .txt, a .csv) should still be readable. The listing stays markdown-only
# so the tree is unchanged - this only widens what a known path can retrieve.
_READ_SQL = (
    _PATHS_CTE
    + """
SELECT m.body, m.headers, m.title, m.author
FROM   paths
JOIN   tigerfs.memory m ON m.id = paths.id
WHERE  paths.filetype = 'file' AND paths.path = $1
"""
)

# The frontmatter of one known file, for a directory's view spec. TigerFS
# parsed it on the way in, so this is a column read and not a YAML parse.
_HEADERS_SQL = (
    _PATHS_CTE
    + """
SELECT m.headers
FROM   paths
JOIN   tigerfs.memory m ON m.id = paths.id
WHERE  paths.filetype = 'file' AND paths.path = $1
"""
)

# Every `VIEW.md` in the workspace with its frontmatter, for the tree's folder
# icons: one scan, so the tree needs no request per folder.
_VIEW_SPECS_SQL = (
    _PATHS_CTE
    + """
SELECT paths.path, m.headers
FROM   paths
JOIN   tigerfs.memory m ON m.id = paths.id
WHERE  paths.filetype = 'file' AND m.filename = 'VIEW.md'
ORDER  BY paths.path
"""
)

# The value `filetype` carries for a directory row. Measured, not read: the
# TigerFS reference documents it as 'dir' and the live table says 'directory',
# and a query filtering on the documented value matches nothing at all - which
# looks exactly like an empty workspace. test_container pins this.
DIRECTORY_FILETYPE = "directory"

# Direct children of one directory, by `parent_id` rather than a path prefix.
# A `LIKE $1 || '/%' AND path NOT LIKE $1 || '/%/%'` formulation would work
# and is worse three ways: `%` and `_` in a directory name are wildcards that
# have to be escaped correctly every time, it scans the materialised paths
# twice, and it silently matches nothing at the workspace root, where `path`
# is '' and the pattern degrades to '/%'. Children are what the table already
# keys on; asking it that question directly needs no escaping at all.
_CHILDREN_SQL = (
    _PATHS_CTE
    + f"""
SELECT p.path || '/' || m.filename AS path,
       m.filename, m.filetype, m.title, m.author, m.headers, m.body
FROM   paths p
JOIN   tigerfs.memory m ON m.parent_id = p.id
WHERE  p.filetype = '{DIRECTORY_FILETYPE}' AND p.path = $1
ORDER  BY m.filename
"""  # noqa: S608 - DIRECTORY_FILETYPE is a module constant, not caller input
)

# The workspace root has no row of its own to join against - it is the set of
# rows with no parent - so it cannot go through the CTE above.
_ROOT_CHILDREN_SQL = """
SELECT m.filename AS path,
       m.filename, m.filetype, m.title, m.author, m.headers, m.body
FROM   tigerfs.memory m
WHERE  m.parent_id IS NULL
ORDER  BY m.filename
"""

# Only asked when a directory came back with no children, to tell an empty
# directory from one that was never there. A typo'd deep link should say "not
# found" rather than render a convincing, empty index.
_DIR_EXISTS_SQL = (
    _PATHS_CTE
    + f"""
SELECT 1
FROM   paths
WHERE  filetype = '{DIRECTORY_FILETYPE}' AND path = $1
"""  # noqa: S608 - DIRECTORY_FILETYPE is a module constant, not caller input
)

# --- a folder's icon: the one SQL write to the wiki's own table -------------
#
# `view.icon` lives in a directory's `VIEW.md`, whose frontmatter is the
# `headers` JSONB column - full-replace through the mount, and the app has no
# YAML writer. So the picker's write does not go through the mount at all:
# each statement below changes one key of one row, in place, and the database
# keeps every other key because nothing else is ever sent. Measured against
# the pinned TigerFS (the amendment in docs/decisions/0018): the mount reads
# the change back at once, `modified_at` moves by the table's own trigger, and
# a savepoint captures it.
#
# Three things `jsonb_set` does not do for us, each measured as a silent
# no-op before it was written around: it returns the target unchanged when
# `view` is missing (hence the `||`), and when `view` is not an object (hence
# the WHERE, and `ICON_UNREADABLE`); and `ON CONFLICT` cannot be used on this
# table at all, because its unique constraint is deferrable.
#
# An empty `view:` is not a missing one: the store keeps `view:`, `view: null`
# and `view: ~` as `{"view": null}` (measured), a key that is present and
# whose type is `null`. The page reads that as the default view, and it holds
# nothing a write could lose, so it takes the same branch as an absent key.
_ICON_SET_SQL = (
    _PATHS_CTE
    + """
UPDATE tigerfs.memory m
SET    headers = jsonb_set(
           CASE WHEN jsonb_typeof(m.headers -> 'view') = 'object' THEN m.headers
                ELSE coalesce(m.headers, '{}'::jsonb) || '{"view": {}}'::jsonb
           END,
           '{view,icon}', to_jsonb($2::text), true)
FROM   paths
WHERE  m.id = paths.id AND paths.filetype = 'file' AND paths.path = $1
  AND  (m.headers IS NULL OR jsonb_typeof(m.headers) = 'object')
  AND  (m.headers IS NULL OR NOT m.headers ? 'view'
        OR jsonb_typeof(m.headers -> 'view') IN ('object', 'null'))
RETURNING m.headers
"""
)

_ICON_CLEAR_SQL = (
    _PATHS_CTE
    + """
UPDATE tigerfs.memory m
SET    headers = m.headers #- '{view,icon}'
FROM   paths
WHERE  m.id = paths.id AND paths.filetype = 'file' AND paths.path = $1
  AND  jsonb_typeof(m.headers) = 'object'
  AND  jsonb_typeof(m.headers -> 'view') = 'object'
  AND  m.headers -> 'view' ? 'icon'
RETURNING m.headers
"""
)

# A folder with no `VIEW.md` gets one holding only the icon. The row is the
# shape the mount itself writes for an all-frontmatter file: an empty body,
# every other column left to its default.
_ICON_CREATE_SQL = (
    _PATHS_CTE
    + f"""
INSERT INTO tigerfs.memory (parent_id, filename, filetype, headers, body)
SELECT paths.id, 'VIEW.md', 'file',
       jsonb_build_object('view', jsonb_build_object('icon', $2::text)), ''
FROM   paths
WHERE  paths.filetype = '{DIRECTORY_FILETYPE}' AND paths.path = $1
RETURNING headers
"""  # noqa: S608 - DIRECTORY_FILETYPE is a module constant, not caller input
)


async def _register_codecs(conn: asyncpg.Connection) -> None:
    """Hand back `jsonb` as a dict rather than as text.

    asyncpg decodes jsonb to `str` by default, so every reader of `headers`
    would otherwise carry its own `json.loads` - and the one that forgot would
    not fail, it would treat a JSON document as a string and quietly find no
    fields in it.
    """
    await conn.set_type_codec(
        "jsonb",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
    )


# A pooled connection can go silent without this process hearing about it: the
# host suspends the machine with its sockets open, the database's end closes
# them while it sleeps, and on resume the first query writes into a socket
# nothing will ever answer. asyncpg has no default timeout, so that query
# waited for as long as TCP cared to - a browser saw Cloudflare's HTTP 524
# after 100 seconds, on a page whose query takes milliseconds.
#
# Reproduced against a real Postgres behind a proxy that stops forwarding
# (tests/test_kb_pool.py), which also showed the part that makes it worse than
# a slow request: *cancelling* the stuck query hangs too, because releasing the
# connection waits on the same dead socket. So a timeout around the caller is
# not a fix. The connection has to be given a timeout of its own, and
# terminated rather than released when it trips.
#
# Three numbers, kept apart because they answer different questions:
#   READ      one listing/read query. They take milliseconds; five seconds is
#             already "something is wrong". Retried once, so a reader waits at
#             most this long before the retry answers.
#   COMMAND   the pool default, for app/search.py's writes and schema, which
#             legitimately take longer than a read.
#   CONNECT   opening a connection, which has to cover a hosted database
#             waking from its own idle suspend.
KB_READ_TIMEOUT_SECONDS = 5.0
KB_COMMAND_TIMEOUT_SECONDS = 30.0
KB_CONNECT_TIMEOUT_SECONDS = 15.0

# After this long with no query, assume the pool's connections may be dead and
# replace them before use instead of finding out by timing out. Measured on the
# wall clock on purpose: asyncpg already retires idle connections after 300s,
# but on event-loop timers, and a suspended machine's loop does not tick. Just
# under that 300s so that a machine which never suspends pays nothing extra.
KB_IDLE_EXPIRE_SECONDS = 240.0

# What a dead or dying connection raises. A real SQL error (asyncpg.PostgresError
# outside the connection class) is not in here and is never retried.
_CONNECTION_FAULTS = (
    TimeoutError,
    OSError,
    asyncpg.PostgresConnectionError,
    asyncpg.InterfaceError,
)

_kb_pool_last_used = 0.0


async def _pool() -> asyncpg.Pool:
    global _kb_pool, _kb_pool_last_used  # noqa: PLW0603 - one pool per process
    now = time.time()
    if _kb_pool is None:
        _kb_pool = await asyncpg.create_pool(
            config.kb_database_url,
            init=_register_codecs,
            command_timeout=KB_COMMAND_TIMEOUT_SECONDS,
            timeout=KB_CONNECT_TIMEOUT_SECONDS,
        )
    elif now - _kb_pool_last_used > KB_IDLE_EXPIRE_SECONDS:
        # Marks every connection for replacement on its next acquire. It
        # closes nothing in use and waits on no socket.
        await _kb_pool.expire_connections()
    _kb_pool_last_used = now
    return _kb_pool


async def _read(method: str, sql: str, *args: Any) -> Any:
    """Run one read-only query, surviving a pool of dead connections.

    `method` is `fetch` or `fetchrow`. On a connection fault the connection is
    *terminated* - not released, which would wait on the dead socket for a
    second timeout - every other pooled connection is marked stale, since they
    went quiet together, and the query runs once more on a fresh one. Reads
    only: retrying is safe because nothing here writes.
    """
    for last_try in (False, True):
        pool = await _pool()
        conn = await pool.acquire(timeout=KB_CONNECT_TIMEOUT_SECONDS)
        try:
            return await getattr(conn, method)(
                sql, *args, timeout=KB_READ_TIMEOUT_SECONDS
            )
        except _CONNECTION_FAULTS as exc:
            conn.terminate()
            await pool.expire_connections()
            if last_try:
                raise
            log.warning(
                "KB query hit a dead connection (%s); retrying on a fresh one",
                type(exc).__name__,
            )
        except asyncio.CancelledError:
            # Releasing a connection with a statement in flight waits for the
            # cancellation to be acknowledged, which a dead socket never does:
            # measured at the full 15s acquire budget. Nothing is worth
            # salvaging from a connection in that state.
            conn.terminate()
            raise
        finally:
            await pool.release(conn)
    msg = "unreachable"
    raise AssertionError(msg)


async def pool() -> asyncpg.Pool:
    """The KB pool, for app/search.py.

    One pool per DSN is the convention in this file, and a third pool on a
    Neon pooler endpoint would cost connections for nothing. Exported
    deliberately narrow: app/search.py writes to `kb_chunks`, a table of its
    own in this same database, and nothing outside this file writes to
    `tigerfs.memory` - that invariant is what keeps the SQL section above
    readable, and this export does not touch it. (Inside this file exactly
    one thing does: `set_dir_icon`, one key of one row.)
    """
    return await _pool()


async def fetch(sql: str, *args: Any) -> list[asyncpg.Record]:
    """One read on the KB pool with `_read`'s guard, for app/search.py and
    app/related.py.

    `pool()` above hands out a bare connection, which is right for search's
    writes. A read made on a person's message wants the other thing: a
    statement timeout, and a connection terminated rather than released when
    its caller gives up - releasing one with a statement in flight waited out
    the whole acquire budget.
    """
    return await _read("fetch", sql, *args)


# Public name for the recursive CTE every listing/read query builds on.
# app/search.py's fusion query needs the exact same path resolution - a second
# copy would be the drift docs/tigerfs-backing-table.md already warns about.
PATHS_CTE = _PATHS_CTE


async def close_pool() -> None:
    """Close the KB pool, bounded and without raising (see app/pool_close.py)."""
    global _kb_pool  # noqa: PLW0603 - one connection pool per process
    if _kb_pool:
        pool = _kb_pool
        _kb_pool = None
        await pool_close.close_pool(pool, "KB")


async def sql_list_files() -> list[str]:
    """Return all markdown file paths in the workspace (single SQL query)."""
    rows = await _read("fetch", _LIST_SQL)
    return [r["path"] for r in rows]


async def sql_read_file(path: str) -> str | None:
    """Return file content by workspace-relative path (single SQL query).

    Parameterised on path rather than fetching every file's body and
    scanning in Python - see the note on `_PATHS_CTE`.
    """
    row = await _read("fetchrow", _READ_SQL, path)
    return row["body"] if row else None


_MENTIONS_SQL = (
    _PATHS_CTE
    + """
SELECT paths.path, m.body
FROM   paths
JOIN   tigerfs.memory m ON m.id = paths.id
WHERE  paths.filetype = 'file' AND paths.path LIKE '%.md'
  AND  position($1 in m.body) > 0
ORDER  BY paths.path
LIMIT  $2
"""
)


async def sql_pages_mentioning(needle: str, *, limit: int = 500) -> list[dict]:
    """Pages whose body contains `needle`, with the body, for a link check."""
    rows = await _read("fetch", _MENTIONS_SQL, needle, limit)
    return [{"path": r["path"], "body": r["body"] or ""} for r in rows]


async def sql_read_document(path: str) -> dict | None:
    """Body *and* frontmatter for one file, in the query the body already cost.

    The store parses frontmatter out of the body on the way in, so a reader
    handed only `body` cannot see the fields at all - which is how a file
    opened by deep link came to render its directory's "this value is empty"
    labels over values it simply had not been told. Widening the select on a
    row already being fetched costs nothing; a second lookup would have cost
    every tree click, which is the trade ADR 0016 split `_PATHS_CTE` to avoid.
    """
    row = await _read("fetchrow", _READ_SQL, path)
    if row is None:
        return None
    headers = row["headers"]
    fields = dict(headers) if isinstance(headers, dict) else {}
    for column in ("title", "author"):
        if row[column] not in (None, ""):
            fields.setdefault(column, row[column])
    return {"body": row["body"], "fields": fields}


async def sql_read_headers(path: str) -> dict | None:
    """Return one file's parsed frontmatter, or None if it has no row.

    `{}` and `None` are different answers: a `VIEW.md` that exists but carries
    no frontmatter is a spec that says nothing, while a missing file is a
    directory that never had one.
    """
    row = await _read("fetchrow", _HEADERS_SQL, path)
    if row is None:
        return None
    headers = row["headers"]
    return headers if isinstance(headers, dict) else {}


async def sql_list_view_specs() -> list[tuple[str, object]]:
    """`(path, headers)` for every `VIEW.md` in the workspace (one query)."""
    rows = await _read("fetch", _VIEW_SPECS_SQL)
    return [(r["path"], r["headers"]) for r in rows]


ICON_OK = "ok"
ICON_REFUSED = "refused"
ICON_NO_FOLDER = "no_folder"
ICON_UNREADABLE = "unreadable"
ICON_RACED = "raced"
ICON_UNAVAILABLE = "unavailable"
ICON_WRITE_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class IconResult:
    """What setting a folder's icon came to. `path` is the folder as stored."""

    status: str
    path: str = ""
    reason: str = ""


def icon_dir(rel_path: str) -> tuple[str | None, str]:
    """The folder a client asked to give an icon, or why not.

    Returns `(workspace-relative path, "")` or `(None, reason)`. Resolved,
    then checked for containment (`resolve_kb_path`), and the path used from
    here on is the resolved one, never the string that was sent: `a/../b`
    names `b`. The workspace root has no row to hold an icon, and the two
    folders the Skills view owns are not drawn in the tree at all.
    """
    resolved = resolve_kb_path(rel_path)
    if resolved is None:
        return None, "not a path inside the wiki"
    rel = resolved.relative_to(workspace_root().resolve()).as_posix()
    if rel in ("", "."):
        return None, "the top of the knowledge base has no icon"
    if rel.split("/", 1)[0] in kbview.SKILLS_VIEW_DIRS:
        return None, "skill folders are shown in the Skills view and have no icon"
    return rel, ""


async def set_dir_icon(rel_path: str, icon: str | None) -> IconResult:
    """Set (`icon` a name) or clear (None) one folder's `view.icon`.

    Outside the turn system, like `toggle_checkbox` and `write_kb_body`: no
    savepoint, no event, allowed while a turn runs. Unlike both it is SQL, not
    a file write - see the note above `_ICON_SET_SQL` - so no other key of the
    folder's `VIEW.md` is ever read, sent or rewritten, and a write racing an
    agent's cannot drop one. The caller has already checked `icon` against the
    set (`icons.clean`); this checks only where it is going.

    A `VIEW.md` whose frontmatter or `view:` is not a mapping is left alone
    (`ICON_UNREADABLE`): there is nowhere in it to put a key without replacing
    what someone wrote. Clearing an icon that is not set changes nothing and
    does not touch the row.
    """
    # In a thread: it resolves the path, which asks the mount.
    dir_path, reason = await asyncio.to_thread(icon_dir, rel_path)
    if dir_path is None:
        return IconResult(ICON_REFUSED, reason=reason)
    spec = f"{dir_path}/{kbview.SPEC_FILE}"
    timeout = ICON_WRITE_TIMEOUT_SECONDS
    try:
        async with _ledger_conn() as conn:
            if icon is None:
                await conn.fetchrow(_ICON_CLEAR_SQL, spec, timeout=timeout)
                exists = await conn.fetchrow(_DIR_EXISTS_SQL, dir_path, timeout=timeout)
                return IconResult(
                    ICON_OK if exists is not None else ICON_NO_FOLDER, dir_path
                )
            updated = await conn.fetchrow(_ICON_SET_SQL, spec, icon, timeout=timeout)
            if updated is not None:
                return IconResult(ICON_OK, dir_path)
            if await conn.fetchrow(_HEADERS_SQL, spec, timeout=timeout) is not None:
                return IconResult(ICON_UNREADABLE, dir_path)
            created = await conn.fetchrow(
                _ICON_CREATE_SQL, dir_path, icon, timeout=timeout
            )
            return IconResult(
                ICON_OK if created is not None else ICON_NO_FOLDER, dir_path
            )
    except asyncpg.UniqueViolationError:
        # Someone created the VIEW.md between the update and the insert.
        return IconResult(ICON_RACED, dir_path)
    except (*_CONNECTION_FAULTS, asyncpg.PostgresError):
        log.exception("could not set the icon of %s", dir_path)
        return IconResult(ICON_UNAVAILABLE, dir_path)


async def sql_list_children(dir_path: str) -> list[dict]:
    """Direct children of one directory, files and subdirectories alike.

    `dir_path` is workspace-relative with no trailing slash; '' is the
    workspace root. Nothing is interpolated into SQL - see `_CHILDREN_SQL` for
    why this is a `parent_id` join and not a path prefix.
    """
    if dir_path in ("", "/"):
        rows = await _read("fetch", _ROOT_CHILDREN_SQL)
    else:
        rows = await _read("fetch", _CHILDREN_SQL, dir_path.strip("/"))
    return [dict(r) for r in rows]


async def sql_dir_exists(dir_path: str) -> bool:
    """Whether a directory row exists. The workspace root always does."""
    path = dir_path.strip("/")
    if not path:
        return True
    return await _read("fetchrow", _DIR_EXISTS_SQL, path) is not None


# ---------------------------------------------------------------------------
# Closing the loop: what this image shipped. See docs/decisions/0010.
# ---------------------------------------------------------------------------

# Repo-relative, and baked into the image by a COPY of this one file.
SHIPPED_MANIFEST = (
    Path(__file__).resolve().parent.parent / "docs" / "shipped-beads.jsonl"
)

# Beside .beads in the per-user scratch dir, mirroring .bootstrap-state.json.
SHIPPED_STATE_FILE = ".shipped-beads.json"


def _read_manifest(path: Path | None = None) -> list[dict]:
    """Parse the shipped-beads manifest. Never raises.

    The path is resolved at call time, not bound as a default: a default
    argument is evaluated once at import and would quietly ignore any later
    override, which is both untestable and wrong the moment anything relocates
    the manifest.

    A hand-appended file will eventually contain a bad line, and the cost of
    that must be one skipped bead rather than a boot that closes nothing - or,
    worse, a boot that fails. Lines carrying only `_comment` are the file's own
    documentation and are skipped in silence.
    """
    path = path or SHIPPED_MANIFEST
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        log.warning("could not read shipped manifest %s: %s", path, exc)
        return []

    entries: list[dict] = []
    for lineno, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            log.warning("shipped manifest line %d is not JSON; skipping", lineno)
            continue
        if not isinstance(entry, dict):
            log.warning("shipped manifest line %d is not an object; skipping", lineno)
            continue
        if not entry.get("id"):
            if "_comment" not in entry:
                log.warning("shipped manifest line %d has no id; skipping", lineno)
            continue
        entries.append(entry)
    return entries


def _ledger_slugs() -> list[str]:
    """Every user slug on this machine that has a bead ledger.

    The user set is not known at startup - it is whoever has ever taken a turn -
    so it is read off the volume. A directory with no .beads is skipped rather
    than initialised: creating one here would put a ledger under a directory
    that may not be a user at all (kb.git, lost+found).
    """
    try:
        candidates = sorted(Path(config.work_dir).iterdir())
    except OSError as exc:
        log.warning("could not scan %s for ledgers: %s", config.work_dir, exc)
        return []
    return [d.name for d in candidates if (d / ".beads").is_dir()]


def _read_shipped_state(path: Path) -> set[str]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    applied = raw.get("applied", []) if isinstance(raw, dict) else []
    return {str(i) for i in applied} if isinstance(applied, list) else set()


async def reconcile_shipped() -> list[str]:
    """Close the tasks this image resolves. Returns the ids closed on this run.

    An idea about the image originates on prod, where the agent can file it and
    nothing more: it has no repo, no git, and the image it is running is
    immutable. The work happens in the repo, and this is the return path - the
    image itself carries the news of what it fixed, so closing the loop needs no
    ssh, no credentials and no human step at deploy time. Startup is the hook
    because a deploy is the event.

    **Applied entries are recorded, and status is deliberately not consulted.**
    Reopening a task is how a human says "this did not actually ship" - and a
    reconciler that checked status instead would close it again on the next
    boot, overruling exactly the person it exists to inform.

    It waits for the volume import: until every volume ledger is in the table,
    "no such task" might mean "not copied yet", and recording that as applied
    would never close it. Never raises: a ledger that cannot be reached must not
    take down the boot it was only reporting to.
    """
    if not import_settled():
        log.warning("not reconciling shipped work while the volume import is unsettled")
        return []
    entries = _read_manifest()
    if not entries:
        return []
    try:
        applied = await _shipped_applied_ids()
    except Exception:
        log.exception("could not read which shipped entries were applied")
        return []
    image = os.environ.get("FLY_IMAGE_REF", "local")
    closed: list[str] = []

    for entry in entries:
        task_id = str(entry["id"])
        if task_id in applied:
            continue
        try:
            status = await _task_status(task_id)
        except Exception:
            log.exception("could not look up shipped task %s", task_id)
            continue
        if status is not None and status != "closed":
            if not await update_task(
                task_id, status="closed", reason=f"shipped in {image}"
            ):
                # Not recorded as applied, so the next boot retries.
                log.warning("shipped task %s is still open", task_id)
                continue
            # The note, not the reason, carries the audit trail: a manifest
            # entry is hand-written and can claim something that never
            # shipped, so the commit is the thing that lets a reader check.
            summary = str(entry.get("summary") or "shipped")
            commit = str(entry.get("commit") or "unknown")
            await note_bead(
                "shipped", task_id, f"{summary} (commit {commit}, image {image})"
            )
            closed.append(task_id)
            log.info("closed shipped task %s", task_id)
        # Absent, or already closed: nothing a later boot could add, so it is
        # recorded either way. An id this household never held is the common
        # case - every household deploys the same manifest.
        await _record_shipped(task_id)
        applied.add(task_id)
    return closed


async def _shipped_applied_ids() -> set[str]:
    rows = await _read("fetch", "SELECT id FROM public.task_shipped")
    return {r["id"] for r in rows}


async def _task_status(task_id: str) -> str | None:
    row = await _read(
        "fetchrow", "SELECT status FROM public.tasks WHERE id = $1", task_id
    )
    return None if row is None else str(row["status"])


async def _record_shipped(task_id: str) -> None:
    """Never raises. Unrecorded means the next boot looks again, which is safe."""
    try:
        async with _ledger_conn() as conn:
            await conn.execute(
                "INSERT INTO public.task_shipped (id) VALUES ($1) "
                "ON CONFLICT DO NOTHING",
                task_id,
            )
    except Exception:
        log.exception("could not record shipped entry %s as applied", task_id)


async def reconcile_shipped_all() -> list[str]:
    """The bd-era name, kept for main.py: there is one ledger now."""
    return await reconcile_shipped()
