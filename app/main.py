"""HTTP surface: submit a turn, stream it back, revert it.

Auth is handled by Cloudflare Access in front of this process, and verified
again here (see app/auth.py for why both).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import gzip
import hashlib
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles

from . import (
    agent,
    chat_search,
    costview,
    decide,
    evolve,
    icons,
    interact,
    kb,
    kbview,
    mcp_catalog,
    mcp_chat,
    mcp_server,
    outside,
    outside_writes,
    plans,
    questions,
    related,
    schedule,
    search,
    signals,
    sites,
    sitestore,
    tablecheck,
    tables,
    tablesql,
    tablestore,
    tableview,
    taskview,
)
from .auth import Identity, current_identity, display_name_for
from .config import config
from .conversations import EDIT_KIND, EDIT_UNDONE_KIND, conversations
from .outbox import OutboxFullError, Pending, outbox
from .session_store import PostgresSessionStore
from .turns import (
    Turn,
    TurnInProgressError,
    TurnState,
    notify_instance_change,
    registry,
    spawn,
    wait_for_instance_change,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from starlette.staticfiles import PathLike
    from starlette.types import Scope

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("memory-agent")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

HEARTBEAT_SECONDS = 15  # Cloudflare's 524 is a time-to-next-byte timeout (~125s).

store: PostgresSessionStore | None = None

# Every route below is authenticated. Handlers that need the caller take
# `identity: CurrentUser`; handlers that only need the *check* declare it as a
# route dependency instead, so there is no unused parameter pretending to be
# used. Both run the same verification.
CurrentUser = Annotated[Identity, Depends(current_identity)]
AUTHENTICATED = [Depends(current_identity)]


# Compose gates the app on `pg_isready`, which answers for the postmaster and
# not for the database this DSN names, so the first connection can lose a race
# the healthcheck already declared won. One attempt at boot made that permanent
# for the life of the process: no transcripts, no skill ledger, and a stack
# that reported itself completely healthy. Retry briefly instead.
SESSION_STORE_ATTEMPTS = 5
SESSION_STORE_BACKOFF_S = 2.0


async def _start_session_store() -> PostgresSessionStore | None:
    """Connect the durable store, or give up and say so loudly."""
    candidate = PostgresSessionStore(config.session_database_url)
    for attempt in range(1, SESSION_STORE_ATTEMPTS + 1):
        try:
            await candidate.start()
        except Exception:
            if attempt == SESSION_STORE_ATTEMPTS:
                log.exception(
                    "session store unavailable after %d attempts; transcripts "
                    "will not be durable and the skill ledger will be empty. "
                    "/healthz reports transcripts=unavailable.",
                    SESSION_STORE_ATTEMPTS,
                )
                return None
            log.warning(
                "session store not ready (attempt %d/%d); retrying in %.0fs",
                attempt,
                SESSION_STORE_ATTEMPTS,
                SESSION_STORE_BACKOFF_S,
            )
            await asyncio.sleep(SESSION_STORE_BACKOFF_S)
        else:
            return candidate
    return None


async def _relabel_search_reads() -> None:
    """Bring search outcomes logged before img-mx6 up to the current label.

    Never raises: this corrects evidence, and a boot must not fail for it. It
    is awaited, before the first request, so it is bounded by the session
    store's statement timeout. See PostgresSessionStore.mark_trimmed_search_reads.
    """
    if not store:
        return
    try:
        changed = await store.mark_trimmed_search_reads(
            search.RERANK_KEEP_AT_LEAST, search.RERANK_DROP_BELOW
        )
    except Exception:
        log.exception("could not relabel earlier search outcomes")
        return
    if changed:
        log.info("set aside %d search read(s) Jev would have trimmed", changed)


async def _repair_session_costs() -> None:
    """Re-measure turn costs that were recorded as session totals.

    Never raises, for the reason above: this corrects a ledger, and a boot
    must not fail for it. Awaited before the first request, so no turn can be
    recording a cost while its conversation's earlier rows are rewritten.
    See PostgresSessionStore.repair_session_costs.
    """
    if not store:
        return
    try:
        changed = await store.repair_session_costs()
    except Exception:
        log.exception("could not re-measure earlier turn costs")
        return
    if changed:
        log.info("re-measured the cost of %d earlier turn(s)", changed)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    problems = config.validate()
    for problem in problems:
        log.error("CONFIG: %s", problem)

    kb.assert_scratch_outside_kb()

    # Assert the mount before accepting traffic. A knowledge base that is not
    # mounted produces no errors anywhere - just an agent that mysteriously
    # knows nothing - so this check is the difference between a five-minute
    # diagnosis and a two-hour one.
    if not kb.is_mounted():
        log.error(
            "KB mount at %s does not look live. Control surface probe: %s. "
            "The agent will start but will have NO knowledge base.",
            config.kb_mount,
            kb.probe_control_surface(),
        )
    else:
        log.info("KB mount healthy: %s", kb.probe_control_surface())
        agent.seed_guide()
        agent.retire_memory_file()
        agent.seed_bootstrap()
        # The ledger's old markdown projection; the Tasks tab replaced it
        # (docs/decisions/0024). In a thread: a FUSE read and unlink block.
        await asyncio.to_thread(kb.retire_backlog_page)

    # After seeding, so a first deploy of this feature indexes the seeded
    # corpus without waiting for someone to take a turn. Never raises - see
    # search.start(); a boot backfill failure is reported at /healthz, not
    # thrown here.
    await search.start()
    # The work ledger (docs/decisions/0024): tables first, then the one-shot
    # copy of every volume ledger, before the first request can file into an
    # empty table. Then the prefixes, so a new task follows the ids that came
    # across, and only then the shipped reconcile, which needs to know that
    # "not in the table" means "never existed". None of these raises.
    await kb.ensure_ledger()
    # The skill log was `memory/evolution.md`. Its entries go into the table
    # the line above created, and only then is the file removed (the
    # amendment in docs/decisions/0008). Never raises; a failure keeps the
    # file for the next boot.
    if kb.is_mounted():
        await evolve.import_evolution_log()
    await kb.import_volume_ledgers()
    await kb.refresh_ledger_prefixes()
    # The return path for ideas the agent filed about the image it runs on -
    # see docs/decisions/0010.
    if closed := await kb.reconcile_shipped_all():
        log.info("closed shipped tasks: %s", closed)
    # Household tables (docs/decisions/0032): checks that the second
    # connection is the narrow role it must be, and settles any change a
    # restart cut off. Off without KB_TABLES_DATABASE_URL. Never raises.
    await tablestore.start()
    # After tables: a site is a face on one, and hooks into their changes.
    await sitestore.start()
    # After search.start() and the ledger, so their tables exist to be seen.
    # In a thread: it is a directory listing on the FUSE mount, which blocks.
    await asyncio.to_thread(kb.exposed_tables, refresh=True)
    spawn(search.reindex(), name="search-backfill")

    # Before any turn takes a savepoint: a HEAD git cannot read fails every
    # one of them, and the only other symptom is a Revert with nothing to
    # revert to. Logs an ERROR and reports `broken` at /healthz; never raises.
    await kb.check_savepoint_head()

    global store  # noqa: PLW0603 - the store outlives every request
    if config.session_database_url:
        store = await _start_session_store()
    signals.attach_store(store)
    decide.attach_store(store)
    conversations.attach_store(store)
    # Never raises: a failure turns chat search off and /healthz says so.
    await chat_search.start(store)
    outside.attach_store(store)
    outside_writes.attach_store(store)
    await _relabel_search_reads()
    await _repair_session_costs()
    # Before the first request, while no turn can be running.
    if closed := await conversations.close_orphaned_turns():
        log.warning("closed %d turn(s) orphaned by a restart: %s", len(closed), closed)
    if dropped := await conversations.close_orphaned_queued():
        log.warning("dropped %d message(s) queued before a restart", len(dropped))
    if cleared := await conversations.delete_empty():
        log.info("deleted %d conversation(s) nothing was ever said in", cleared)
    if ended := await outside_writes.close_orphaned():
        log.warning(
            "ended %d write turn(s) from other apps cut off by a restart", ended
        )
    if settled := await outside.settle_stale():
        log.info("logged %d message(s) whose reply never came", settled)
    conversations.start_flusher()
    # After the orphans above are closed, so their turns have ended and can
    # be read. On the first deploy this is the whole backfill.
    spawn(chat_search.index(), name="chat-search-backfill")
    # Before the dispatcher, which is what starts a run.
    await schedule.start()
    dispatcher = spawn(_drain_outbox(), name="outbox")

    # The MCP surface is a MOUNTED sub-app, and a mount's own lifespan never
    # runs. Its session manager therefore has to be started from here or every
    # /mcp request fails on the happy path with "Task group is not initialized".
    # Two servers, so two: /mcp/chat is its own (app/mcp_chat.py).
    async with mcp_server.session_manager(), mcp_chat.session_manager():
        yield

    schedule.stop()
    dispatcher.cancel()
    await _shutdown()


async def _shutdown() -> None:
    """Drain, then close both pools - each step even if the one before failed.

    Both pool closes are bounded and never raise (app/pool_close.py); the
    `finally` chain keeps that true here as well. A dead connection used to
    time out the store's close, which skipped the KB pool's entirely and made
    uvicorn report a failed shutdown.
    """
    try:
        # Drains anything still queued before the store closes underneath it.
        await conversations.stop_flusher()
    finally:
        try:
            if store:
                await store.close()
        finally:
            try:
                sitestore.stop()
                await tablestore.close()
            finally:
                await kb.close_pool()


# A bare POST /mcp (no trailing slash - the URL published everywhere,
# including to Claude's connector config) only matches this Mount via
# Starlette's default redirect_slashes 307 to /mcp/ - disabling it (tried and
# reverted) 404s the exact published URL instead, since the sub-app's own
# route only matches the post-redirect remainder. The 307 itself was never the
# bug: measured directly against the .fly.dev origin, bypassing Access
# entirely, its Location header was http://, not https://, because
# entrypoint.sh ran uvicorn without --proxy-headers and it never learned TLS
# was terminated at Fly's edge. Claude's OAuth-bearing POST understandably
# refused to follow a same-origin scheme downgrade. Fixed in entrypoint.sh;
# this Mount's default redirect behavior is correct and should stay.
app = FastAPI(title="memory-agent", lifespan=lifespan)


# Read once: procfs, and it does not change after the entrypoint set it.
_TCP_RETRIES2 = kb.tcp_retries2()


# The same published-URL problem one level down, with a different cause. A
# bare /mcp/chat does not match its own mount (which needs the slash), but
# it does match /mcp's, as the path /chat - so no slash redirect is ever
# tried and the address a person pastes into a connector answers 404. Sent on
# by hand, with the 307 that keeps the method and body.
@app.api_route("/mcp/chat", methods=["GET", "POST", "DELETE"], include_in_schema=False)
async def mcp_chat_without_slash(request: Request) -> RedirectResponse:
    return RedirectResponse(
        str(request.url.replace(path="/mcp/chat/")), status_code=307
    )


@app.get("/healthz")
async def healthz() -> JSONResponse:
    """Unauthenticated liveness probe.

    Exposes `busy` so an external pinger can avoid suspending the host while a
    detached turn is still running. See the "Do not suspend mid-turn" section
    of docs/architecture.md - this endpoint is the hook, not the solution.

    `transcripts` reports the durable store as one of `ready`, `unconfigured`
    or `unavailable`. It is deliberately NOT part of `ok`: a turn that cannot
    reach its ledger should still answer the user, which is the same call kb.py
    makes about beads. But it has to be *visible*, because the alternative is
    what already happened - a stack whose store failed to start reported itself
    perfectly healthy, and the only symptom was two tests failing much later
    for reasons that looked unrelated to each other and to the cause.
    """
    # In a thread, and bounded: a mount waiting on a dead database connection
    # must not stop this answering (tests/test_mount_stall.py).
    mount = await kb.mount_health()
    mounted = mount.mounted
    # Kicks off an OAuth probe when the cached verdicts are stale, and returns
    # immediately - this endpoint never waits on Google. See mcp_catalog.
    mcp_catalog.schedule_health_refresh()
    if store is not None:
        transcripts = "ready"
    elif not config.session_database_url:
        transcripts = "unconfigured"
    else:
        transcripts = "unavailable"
    return JSONResponse(
        {
            "ok": mounted,
            "kb_mounted": mounted,
            "transcripts": transcripts,
            "control_surface": mount.control_surface,
            # Database tables the mount shows beside the wiki: each is
            # writable and droppable through plain file writes, outside every
            # savepoint. `[]` is the goal (a mount role that cannot see them,
            # KB_MOUNT_DATABASE_URL); `null` means not checked. Not part of
            # `ok` - a restart changes nothing - but it must not be invisible.
            "mount_exposes": mount.exposes,
            # A queued message counts: a deploy that restarted now would drop
            # it, so the pipeline's wait-for-idle waits for the queue as well.
            # So does a schedule that is due: the timer that woke the machine
            # polls until this is false, which keeps it up for the run.
            "busy": registry.any_running() or len(outbox) > 0 or schedule.due_now(),
            # What runs on a timer. `next_due` well in the past while the
            # machine is awake, or a `last_run` that stopped moving, means
            # something is wrong here or with the timer that wakes the machine.
            "schedules": schedule.status(),
            # Household tables: `off` with no second connection configured,
            # `refused` when that connection is not the narrow role it has to
            # be. Not part of `ok`, like every optional subsystem here.
            "tables": tablestore.status(),
            "sites": sitestore.status(),
            "queued": len(outbox),
            # Which household's ledger this is: the configured prefix, and the
            # prefixes the ledger's ids actually use (read at startup, after
            # the volume import; `null` if unread, `[]` if it is empty).
            # The deploy job fails unless every one of the second matches
            # the operator's registry, since ids that drift from it
            # collide across households (docs/decisions/0023).
            "beads_prefix": config.beads_prefix,
            "ledger_prefixes": kb.ledger_prefixes(),
            # The commit this image was built from, or `null` when the deploy
            # did not say (one made by hand). The deploy plan diffs against
            # it, per household, to decide whether a merge has anything to
            # ship here.
            "commit": config.app_commit or None,
            # How many times the kernel resends on a dead connection before
            # a read of the mount fails: 6 is seconds, the default 15 is
            # sixteen minutes (entrypoint.sh).
            "tcp_retries2": _TCP_RETRIES2,
            # The task ledger (docs/decisions/0024). `state` is the tables
            # (`ready`, `unavailable`, `unknown`); `import` is the one-shot
            # copy of the old volume ledgers: `done`, `none`, `blocked` (two
            # ledgers share an id and nothing was copied - a person decides),
            # `failed` (retried next boot) or `unknown`, with `detail`. Not part
            # of `ok`: a turn still answers without it, and signals log their
            # failure - but a ledger that is not recording must be visible.
            "ledger": kb.ledger_status(),
            # Not part of `ok` either. The surface is always mounted and always
            # verified; this says whether a machine caller could get past that
            # verification, which is the difference between "MCP is off" and
            # "MCP is on and refusing every call".
            "mcp": mcp_server.enabled(),
            # The other direction: outbound servers this app connects to as a
            # client. Each reports a `state` - `missing`, `expired`, `expiring`
            # or `ready` - never a secret's value. A server whose credential is
            # missing is dropped silently from the agent's toolset, and this is
            # the one place that says so; without it "the calendar tools are
            # gone" and "the calendar tools never existed" look identical from
            # outside.
            #
            # Not folded into `ok`, for the same reason as `transcripts`: an
            # expired Google token is not a reason to fail a liveness probe and
            # have the host restarted, since no restart would fix it. It needs a
            # person with a browser, so it needs to be VISIBLE, not fatal.
            "mcp_catalog": mcp_catalog.status(),
            # `state` is `hybrid` (Voyage key set, pgvector live), `lexical`
            # (full-text only - the default, needs no key) or `unavailable`
            # (the kb_chunks schema itself could not be created). Not folded
            # into `ok` for the same reason as `transcripts` above: an unset
            # VOYAGE_API_KEY is a correct, supported deployment, and a
            # restart would not change it - but "lexical-only" and "broken"
            # must not be indistinguishable from outside. See
            # docs/decisions/0020.
            "search": search.status(),
            # Search over what was said in chat (app/chat_search.py): `ready`,
            # `unconfigured` (no session database, so no chats to search) or
            # `unavailable` (its tables could not be created). Not part of
            # `ok`, like the wiki's search above it.
            "chat_search": chat_search.status(),
            # The typed-decision model (app/decide.py). `state` is `off` (no
            # TYPESAFE_API_KEY - the shipped default, and it means no request
            # is ever made), `ready`, or `unavailable` (the last call failed).
            # `enforcing` is the part to read: a purpose that is asked but not
            # listed there is being logged and changes nothing. Never awaits
            # TypeSafe and is not part of `ok` - every caller already does
            # what it did before when a decision is missing, so no restart
            # would improve anything. See docs/decisions/0022.
            "decisions": decide.status(),
            # Whether turns are being savepointed: `ok`, `failing` (the last
            # attempt failed), `broken` (kb.git's HEAD is unreadable - found
            # at startup) or `unknown` (nothing tried yet). Not part of `ok`:
            # a turn that cannot be checkpointed still answers, and a restart
            # repairs no git object. Visible because it was not, for four
            # months (the amendment in docs/decisions/0003).
            "savepoints": kb.savepoint_health(),
        },
        status_code=200 if mounted else 503,
    )


@app.get("/api/me")
async def me(identity: CurrentUser) -> dict[str, str]:
    return {"email": identity.email}


def _decode_attachments(files: list[dict[str, Any]]) -> list[tuple[str, bytes]]:
    """Validate and decode the `files` payload, or raise the right HTTP error.

    Separate from the route and from any filesystem work so the limits can be
    tested as arithmetic. Everything here is checked BEFORE a turn is created:
    a rejected upload should leave no turn behind for the UI to stream.
    """
    decoded: list[tuple[str, bytes]] = []
    total = 0
    for entry in files:
        name = kb.safe_upload_name(str(entry.get("name") or ""))
        if name is None:
            raise HTTPException(400, "attachment is missing a usable filename")
        try:
            blob = base64.b64decode(str(entry.get("data") or ""), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise HTTPException(400, f"attachment {name} is not valid base64") from exc
        if not blob:
            raise HTTPException(400, f"attachment {name} is empty")
        if len(blob) > config.max_upload_bytes:
            raise HTTPException(
                413, f"attachment {name} exceeds {config.max_upload_bytes} bytes"
            )
        total += len(blob)
        if total > config.max_upload_total_bytes:
            raise HTTPException(
                413,
                f"attachments exceed {config.max_upload_total_bytes} bytes in total",
            )
        decoded.append((name, blob))
    return decoded


_MAX_SELECTION_CHARS = 4000


# How long a message waits to learn whether the page beside it still exists.
VIEWER_CONTEXT_SECONDS = 2.0


async def _viewer_context(raw: dict[str, Any] | None) -> dict[str, str] | None:
    """`_resolve_viewer_context` in a thread, and bounded.

    It asks the mount whether the open page exists, and after a long sleep
    the mount can take as long as the kernel does to give up on a dead
    connection. The page is a hint and the message is not, so past the bound
    the message goes without the page. What was selected is the person's own
    text and is kept.
    """
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_resolve_viewer_context, raw), VIEWER_CONTEXT_SECONDS
        )
    except TimeoutError:
        log.warning("the mount did not say whether the open page exists; left it out")
        return _resolve_viewer_context({**(raw or {}), "path": ""})


def _resolve_viewer_context(raw: dict[str, Any] | None) -> dict[str, str] | None:
    """Validate the browser's `context` field, or drop what doesn't hold up.

    Never raises: the wiki pane's idea of "what's open" can be seconds stale
    by the time this reaches the server (the file could have been deleted, or
    a hostile client could send a made-up path), and a message must still
    send even if its attached context doesn't check out - this degrades to
    "no file context" rather than a 400.
    """
    if not raw:
        return None
    out: dict[str, str] = {}
    path = str(raw.get("path") or "")
    if path:
        resolved = kb.resolve_kb_path(path)
        if resolved is not None and resolved.is_file():
            out["path"] = path
    selection = str(raw.get("selection") or "").strip()
    if selection:
        out["selection"] = selection[:_MAX_SELECTION_CHARS]
    return out or None


def _stage_attachments(
    user_slug: str, turn_id: str, decoded: list[tuple[str, bytes]]
) -> list[Path]:
    """Write decoded attachments into the turn's upload directory."""
    staged: list[Path] = []
    for name, blob in decoded:
        path = kb.resolve_upload_path(user_slug, turn_id, name)
        if path is None:
            raise HTTPException(400, f"attachment {name} has an unusable filename")
        path.write_bytes(blob)
        staged.append(path)
    return staged


# uuid4().hex, which is what turns.Registry stamps every turn id with. Checked
# before anything touches the filesystem: an id that fails this can never be a
# real turn, so there is no reason to let it reach a path lookup at all.
_TURN_ID = re.compile(r"\A[0-9a-f]{32}\Z")

# A pure allowlist, never mimetypes.guess_type: this route serves attacker-
# controlled bytes back over an authenticated origin that can also submit a
# turn, so the one thing that must never happen is an upload coming back as
# text/html or image/svg+xml (both are scripting contexts on this origin).
# Everything not listed is an opaque download, not a render.
_UPLOAD_MEDIA_TYPES = {
    ".md": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/plain; charset=utf-8",
    ".json": "text/plain; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def _upload_media_type(name: str) -> tuple[str, bool]:
    """(content-type, inline?) for an uploaded file's name. Pure, so it is
    testable as a lookup table rather than through a route."""
    media_type = _UPLOAD_MEDIA_TYPES.get(Path(name).suffix.lower())
    if media_type is None:
        return "application/octet-stream", False
    return media_type, True


def _sse_frame(seq: int, kind: str, data: str) -> str:
    return f"id: {seq}\nevent: {kind}\ndata: {_sse_escape(data)}\n\n"


_SSE_HEADERS = {
    # Cloudflare and cloudflared will happily buffer text/event-stream and
    # deliver the whole turn in one lump at the end. These three headers are
    # what stop that. Re-test after every deploy: this has regressed more
    # than once.
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


@app.get("/api/conversations")
async def list_conversations(identity: CurrentUser) -> dict[str, Any]:  # noqa: ARG001
    """Every household conversation, newest first. See docs/decisions/0012:
    there is no per-user filter - conversations are household-shared."""
    if not store:
        return {"conversations": []}
    return {"conversations": await store.list_conversations()}


@app.post("/api/conversations")
async def create_conversation(identity: CurrentUser) -> JSONResponse:  # noqa: ARG001
    """Start a new, empty conversation. The explicit "New chat" kb-nb4 asked for.

    Only an id: the row is written by the first thing that happens in it
    (`_ensure_saved`), so a chat opened and never used leaves nothing behind.
    """
    conversation_id = uuid.uuid4().hex
    await conversations.get_or_load(conversation_id)
    return JSONResponse({"conversation_id": conversation_id}, status_code=201)


async def _ensure_saved(conv: Any, created_by: str) -> None:
    """Write the conversation's row if nothing has been logged in it yet.

    Before the first event or turn, because both have a foreign key to it: an
    event flushed without one fails, and is retried forever. Raises if the
    store does, so the browser puts the message back in the composer. Also
    what keeps a tab left open on a chat `delete_empty` removed working.
    """
    if store is not None and conv.next_seq == 0:
        await store.create_conversation(conv.id, created_by)


@app.patch("/api/conversations/{conversation_id}")
async def update_conversation(
    conversation_id: str,
    request: Request,
    identity: CurrentUser,  # noqa: ARG001
) -> dict[str, Any]:
    if not store:
        raise HTTPException(409, "no durable store configured")
    body = await request.json()
    if "title" in body:
        await store.set_conversation_title(conversation_id, str(body["title"] or ""))
    if "archived" in body:
        await store.set_conversation_archived(
            conversation_id, archived=bool(body["archived"])
        )
    return {"ok": True}


@app.get("/api/conversations/{conversation_id}/events")
async def stream_conversation(
    conversation_id: str,
    request: Request,
    identity: CurrentUser,  # noqa: ARG001
) -> StreamingResponse:
    """SSE stream for a whole conversation, replayable via Last-Event-ID.

    `0` (a fresh EventSource, no header at all) means "from the beginning" -
    the change from the old per-turn stream, which only ever replayed one
    turn. Household-shared: unlike the old route, there is no ownership check
    here at all - any allowlisted member watches the same stream. See
    docs/decisions/0017.

    SSE rather than WebSocket, unchanged from the old route: it survives
    Access cleanly with cookie auth, reconnects with replay for free, and
    browsers cannot set headers on `new WebSocket()`.
    """
    conv = await conversations.get_or_load(conversation_id)
    try:
        last_seq = int(request.headers.get("Last-Event-ID", "0"))
    except ValueError:
        last_seq = 0

    async def generate():
        cursor = last_seq
        # Anything older than the in-memory tail lives only in Postgres - a
        # fresh Conversation object after a restart, or a reconnect from
        # further back than EVENT_BUFFER_MAX events ago.
        if store is not None and cursor < conv.earliest_buffered_seq:
            history = await store.read_conversation_events(
                conversation_id, after_seq=cursor
            )
            for row in history:
                cursor = row["seq"]
                yield _sse_frame(row["seq"], row["kind"], row["data"])

        while True:
            if await request.is_disconnected():
                return
            for event in conv.since_buffered(cursor):
                cursor = event.seq
                yield _sse_frame(event.seq, event.kind, event.data)
            # A comment frame counts as bytes, which keeps Cloudflare's
            # time-to-next-byte timer from firing during long silent thinking.
            yield ": keepalive\n\n"
            await conv.wait_for_change(timeout=HEARTBEAT_SECONDS)

    return StreamingResponse(
        generate(), media_type="text/event-stream", headers=_SSE_HEADERS
    )


@app.post("/api/conversations/{conversation_id}/messages")
async def post_message(
    conversation_id: str, request: Request, identity: CurrentUser
) -> JSONResponse:
    """Submit a message into a conversation.

    Three answers, all 202:

    * A turn is already running IN THIS conversation: the message is injected
      into it - turn-taking by injection, see `agent._input_stream` and
      docs/decisions/0017.
    * The instance is free: a new turn starts.
    * Anything else - another conversation's turn, a reflection, a revert, a
      turn that is just closing its input, or attachments for a running turn:
      the message is QUEUED (`app/outbox.py`) and starts the moment the
      instance frees. It used to be a 409 that bounced the text back. A
      running reflection is paused so the message goes first
      (`agent.preempt_reflection`).

    Exactly one turn runs at a time, instance-wide (savepoints are
    workspace-wide - ADR 0009), unchanged: the queue only decides who calls
    `Registry.begin` next.
    """
    body = await request.json()
    prompt = (body.get("message") or "").strip()
    images = body.get("images") or []
    files = body.get("files") or []
    if not prompt and not images and not files:
        raise HTTPException(400, "message is required")
    decoded = _decode_attachments(files)
    viewer_context = await _viewer_context(body.get("context"))

    # A chat logged from claude.ai is a record. The agent was not in it and has
    # no session to resume, so an answer here would look like it had read it.
    if outside.is_outside(conversation_id):
        raise HTTPException(409, outside.read_only_reason())

    conv = await conversations.get_or_load(conversation_id)
    await _ensure_saved(conv, identity.email)
    item = Pending(
        conversation_id=conversation_id,
        actor_email=identity.email,
        user_slug=identity.slug,
        prompt=prompt,
        images=images,
        decoded=decoded,
        viewer_context=viewer_context,
        plan=bool(body.get("plan")),
    )
    return await _submit(conv, item)


async def _submit(conv: Any, item: Pending) -> JSONResponse:
    """Inject, start or queue one message. `post_message`'s three answers,
    shared with a plan decision (`decide_plan`), which is a message too."""
    conversation_id = item.conversation_id
    running = registry.running()
    # Never overtake: a message already queued for this conversation (one
    # with attachments, say) goes before this one, so this one queues too.
    queued_here = any(q.conversation_id == conversation_id for q in outbox)

    if (
        running is not None
        and running.conversation_id == conversation_id
        and running.inbox is not None
        and not running.inbox_closed
        and item.joins(running)
        and not queued_here
    ):
        event = _inject(running, conv, item)
        return JSONResponse(
            {"turn_id": running.id, "injected": True, "seq": event.seq}, status_code=202
        )

    if running is None and not len(outbox):
        try:
            turn = registry.begin(
                user_email=item.actor_email,
                interactive=True,
                conversation_id=conversation_id,
                actor_email=item.actor_email,
            )
        except TurnInProgressError as exc:  # pragma: no cover - no await above
            running = exc.running
        else:
            await _launch(turn, conv, item)
            return JSONResponse(
                {"turn_id": turn.id, "injected": False}, status_code=202
            )

    return await _enqueue(conv, item, running)


def _record_decision(conv: Any, item: Pending) -> None:
    """Append the `plan_resolved` a decision carries, now that the message
    making it has a turn. Synchronous: it sits beside the user_message."""
    if not item.resolution:
        return
    conv.append(item.resolution_kind, item.resolution, actor=item.actor_email)
    if item.plan_ref in conv.open_plans:
        conv.open_plans.remove(item.plan_ref)


def _reopen_plan(conv: Any, item: Pending) -> None:
    """A queued decision that will never start leaves its plan undecided."""
    if item.resolution:
        conv.decided_plans.discard(item.plan_ref)


def _plan_marks(item: Pending) -> dict[str, Any]:
    """What a `user_message` event says about plan mode, if anything - so
    the bubble can show that a message asked for a plan or decided one."""
    marks: dict[str, Any] = {}
    if item.plan:
        marks["plan"] = True
    # Only a plan decision: `plan_ref` on a message is what the review digest
    # follows back to a plan, and a question card's answers are not one.
    if item.plan_ref and item.resolution_kind == plans.RESOLVED_KIND:
        marks["plan_ref"] = item.plan_ref
    elif item.plan_ref:
        # A question card's answers: the server composed the text, so the
        # bubble may render it as markdown, as it does a plan decision.
        marks["card_ref"] = item.plan_ref
    if item.scheduled:
        # Nobody typed this; the bubble says what did.
        marks["scheduled"] = item.scheduled["name"]
    return marks


def _inject(running: Turn, conv: Any, item: Pending) -> Any:
    """Push a message into the turn already running for its conversation."""
    # turn_id/actor are duplicated into the JSON payload as well as the
    # column: the SSE frame only forwards (seq, kind, data), and the client
    # needs both to detect a turn boundary and attribute the bubble without a
    # second round trip. See docs/decisions/0017.
    assert running.inbox is not None  # noqa: S101 - every conversation turn has one
    # Sent to the CLI with the message and echoed back when it reads it,
    # which is when agent._mark_read appends `user_message_read`.
    message_uuid = str(uuid.uuid4())
    event = conv.append(
        "user_message",
        interact.json_event(
            text=item.prompt,
            images=bool(item.images),
            turn_id=running.id,
            actor=item.actor_email,
            message_uuid=message_uuid,
            **_plan_marks(item),
        ),
        turn_id=running.id,
        actor=item.actor_email,
    )
    # The seq bounds the hand-edit note `agent._input_stream` builds for this
    # message: edits after the previous user_message and before this one.
    # Resolved there because it may need the store, and this must not await.
    running.inbox.put_nowait(
        (
            item.prompt,
            item.images or None,
            item.actor_email,
            item.viewer_context,
            event.seq,
            message_uuid,
        )
    )
    running.awaiting_read.append(message_uuid)
    running.injected_by.add(item.actor_email)
    return event


def _waiting_for(running: Turn | None, conversation_id: str) -> dict[str, str]:
    """Why a queued message is waiting, for its bubble.

    `waiting_kind` and `waiting_actor` let the client say "your turn" to the
    person whose turn it is and a name to everyone else - the server cannot,
    since the event is shared by the whole household. `waiting_for` is the
    third-person wording, for a client that predates the other two.
    """
    if running is None:
        return {
            "waiting_kind": "queue",
            "waiting_for": "the messages queued ahead of it",
        }
    if running.reflection:
        return {
            "waiting_kind": "reflection",
            "waiting_for": "a background reflection to pause",
        }
    if running.scheduled:
        return {
            "waiting_kind": "scheduled",
            "waiting_for": "a scheduled run to finish",
        }
    if running.outside:
        who = display_name_for(running.actor_email or running.user_email)
        return {
            "waiting_kind": "other",
            "waiting_for": f"{who} to finish writing from another Claude app",
        }
    if running.conversation_id == conversation_id:
        return {
            "waiting_kind": "same_conversation",
            "waiting_for": "the agent to finish its reply",
        }
    if running.conversation_id and running.actor_email:
        return {
            "waiting_kind": "turn_elsewhere",
            "waiting_actor": running.actor_email,
            "waiting_for": f"{display_name_for(running.actor_email)}'s turn "
            "in another conversation",
        }
    return {"waiting_kind": "other", "waiting_for": "another task to finish"}


async def _enqueue(conv: Any, item: Pending, running: Turn | None) -> JSONResponse:
    """Queue a message, tell its conversation, and pause a reflection."""
    try:
        position = outbox.add(item)
    except OutboxFullError as exc:
        raise HTTPException(429, str(exc)) from exc
    conv.append(
        "queued",
        interact.json_event(
            queue_id=item.id,
            text=item.prompt,
            images=bool(item.images),
            files=item.file_names(),
            actor=item.actor_email,
            **_waiting_for(running, item.conversation_id),
            position=position,
            # Composed by the app from a card or a plan decision, not typed.
            # Cancelled, it goes back to the card, never into the composer,
            # where sending it would be an ordinary message with no note.
            **({"decision": True} if item.resolution else {}),
        ),
        actor=item.actor_email,
    )
    if running is not None and running.reflection:
        agent.preempt_reflection(running)
    notify_instance_change()
    # Durable now, so a restart before dispatch can find it and say it was
    # dropped (conversations.close_orphaned_queued) instead of leaving a
    # bubble that waits forever.
    await conversations.flush_one(item.conversation_id)
    return JSONResponse(
        {"queued": True, "queue_id": item.id, "position": position}, status_code=202
    )


async def _launch(turn: Turn, conv: Any, item: Pending) -> None:
    """Stage, announce and spawn a turn that `Registry.begin` just admitted.

    Shared by a message that found the instance free and by
    `_dispatch_outbox`. Every failure finishes the turn: between begin() and
    the spawn, nothing else could.
    """
    try:
        staged = _stage_attachments(item.user_slug, turn.id, item.decoded)
    except (OSError, HTTPException) as exc:
        log.exception("could not stage attachments for turn %s", turn.id)
        turn.finish(TurnState.ERROR, error=f"could not save attachments: {exc}")
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(500, "could not save attachments") from exc

    # From begin() until run_turn is spawned, nothing else can finish this
    # turn: it is RUNNING with no task, so Stop answers 409, every message for
    # this conversation is injected into an inbox nobody reads, and every
    # other conversation is queued behind it - until a restart. So any failure
    # in between ends the turn here and tells the conversation so.
    try:
        # Before anything the agent could do: the guard reads this.
        turn.plan_mode = item.plan
        message = conv.append(
            "user_message",
            interact.json_event(
                text=item.prompt,
                images=bool(item.images),
                turn_id=turn.id,
                actor=item.actor_email,
                # The elapsed clock counts from here, so it is the turn's age
                # on any page that opens the chat, not the page's.
                started_at=turn.started_at,
                **_plan_marks(item),
            ),
            turn_id=turn.id,
            actor=item.actor_email,
        )
        _record_decision(conv, item)
        if item.resolution_kind == questions.RESOLVED_KIND:
            turn.card_ref = item.plan_ref
        # A plan decision or a card's answers: the message is one line and
        # the work it starts is in the note (agent._effort_for).
        turn.decides = bool(item.plan_ref)
        # After the append, bounded by its seq: a queued message is told about
        # edits made while it waited, and nothing it sent is what clears them.
        # Never raises, so it cannot strand the turn.
        note = agent.edit_note(
            await conversations.unseen_edits(
                item.conversation_id, before_seq=message.seq
            )
        )
        # Model-only text, in front of the request: the plan a decision is
        # about, then the plan-mode contract, then news of hand edits.
        note = "\n\n".join(
            part
            for part in (item.note, plans.PLAN_MODE_NOTE if item.plan else "", note)
            if part
        )
        for path in staged:
            turn.append(
                "attachment",
                interact.json_event(
                    name=path.name, url=f"/api/uploads/{turn.id}/{quote(path.name)}"
                ),
            )

        resume = None
        # A scheduled run starts cold: it judges today, not last week's tail.
        if store and not item.scheduled:
            try:
                conv_row = await store.get_conversation(item.conversation_id)
                resume = (conv_row or {}).get("session_id")
            except Exception:
                # Losing `resume` costs this turn the SDK's own memory of the
                # conversation; refusing would cost the reply. The event log -
                # what the household sees - is unaffected either way.
                log.exception(
                    "could not look up the session to resume for %s",
                    item.conversation_id,
                )

        work = agent.run_turn(
            turn,
            prompt=item.prompt,
            user_slug=item.user_slug,
            resume=resume,
            images=item.images or None,
            files=staged or None,
            viewer_context=item.viewer_context,
            edit_note=note,
            # Not for a plan decision: its text is "approved" and the plan,
            # which is nothing a person said about the wiki. A question card's
            # answers carry `plan_ref` too, so they get none either. That
            # falls out of the flag, and was not decided for them. Nor for a
            # scheduled run, which nobody typed: its prompt is the same every
            # time and it starts without `resume`, so the first run would use
            # the pages up for the later ones and for whoever replies.
            offer_related=not (item.plan_ref or item.scheduled),
        )
        if item.scheduled:
            work = _run_scheduled(item.scheduled, turn, work)
        turn.task = spawn(work, name=f"turn-{turn.id}")
    except BaseException:
        if not turn.finished:
            turn.finish(TurnState.ERROR, error="the turn could not be started")
            questions.reopen(turn)
            turn.append(
                "turn_failed",
                interact.json_event(turn_id=turn.id, error=turn.error or ""),
            )
        raise


# How often the dispatcher looks even when nothing woke it. A backstop: a
# finished turn and a queued message both wake it at once.
OUTBOX_POLL_SECONDS = 5.0


async def _drain_outbox() -> None:
    """Start queued messages, then any deferred reflection, as the instance frees.

    Runs for the life of the process. Woken by `turns.notify_instance_change`
    (every Turn.finish, every enqueue), and polls as a backstop.
    """
    while True:
        try:
            await _dispatch_outbox()
        except Exception:
            log.exception("the outbox dispatcher failed; retrying")
        await wait_for_instance_change(OUTBOX_POLL_SECONDS)


async def _dispatch_outbox() -> None:
    """Start the next queued message if the instance is free.

    Queued messages go before a deferred or paused reflection: a person
    waiting beats background housekeeping. Later messages for the SAME
    conversation that need no staging are injected into the turn just
    started, so three queued follow-ups become one turn, not three.
    """
    while registry.running() is None:
        head = next(iter(outbox), None)
        if head is None:
            # A schedule goes behind people and ahead of housekeeping.
            row = await schedule.due()
            if row is not None:
                try:
                    await _start_scheduled(row)
                except Exception:
                    log.exception("could not start schedule %s", row["id"])
                    schedule.back_off()
                return
            if registry.running() is None and not len(outbox):
                await agent.start_pending_reflection()
            return
        # Loaded before begin(), because no await may sit between a turn
        # being admitted and its user_message being appended: a message for
        # the same conversation arriving in that gap would be injected, and
        # drawn, ahead of the one that started the turn.
        conv = await conversations.get_or_load(head.conversation_id)
        if registry.running() is not None:
            return
        item = outbox.pop_front()
        if item is None:
            continue
        if item.id != head.id:  # the head was cancelled during the load
            outbox.push_front(item)
            continue
        try:
            turn = registry.begin(
                user_email=item.actor_email,
                interactive=True,
                conversation_id=item.conversation_id,
                actor_email=item.actor_email,
            )
        except TurnInProgressError:  # an /mcp call or a revert won the race
            outbox.push_front(item)
            return
        conv.append(
            "queue_started", interact.json_event(queue_id=item.id, turn_id=turn.id)
        )
        try:
            await _launch(turn, conv, item)
        except Exception as exc:
            log.exception("could not start queued message %s", item.id)
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            conv.append(
                "queue_dropped",
                interact.json_event(
                    queue_id=item.id, reason=f"it could not be started: {detail}"
                ),
            )
            _reopen_plan(conv, item)
            continue
        # Taken only now. Left in the outbox while _launch awaited, they kept
        # post_message's `queued_here` true, so a message sent meanwhile was
        # queued behind them instead of injected ahead of them; it is taken
        # here too, in order.
        for follower in outbox.take_injectable(item.conversation_id, turn):
            conv.append(
                "queue_started",
                interact.json_event(queue_id=follower.id, turn_id=turn.id),
            )
            _inject(turn, conv, follower)
        await conversations.flush_one(item.conversation_id)
        return


async def _start_scheduled(row: dict[str, Any]) -> None:
    """Start one due schedule as a turn in its own chat.

    The turn is begun BEFORE the claim, so the occurrence is only ever spent
    by a caller already holding the instance. Until it is claimed the turn has
    said nothing, and nobody's message can join it (`Pending.joins`).
    """
    conversation_id = row["conversation_id"]
    email = row["created_by"]
    await conversations.ensure_row(
        conversation_id, email, schedule.chat_title(row["name"])
    )
    conv = await conversations.get_or_load(conversation_id)
    if registry.running() is not None or len(outbox):
        return
    turn = registry.begin(
        user_email=email,
        interactive=False,
        conversation_id=conversation_id,
        actor_email=email,
    )
    turn.scheduled = row["id"]
    run = None
    try:
        run = await schedule.claim(row, turn.id)
    finally:
        if run is None:
            turn.finish(TurnState.DONE)
            await schedule.refresh()
    if run is None:
        return
    item = Pending(
        conversation_id=conversation_id,
        actor_email=email,
        user_slug=Identity(email=email, subject="").slug,
        prompt=row["prompt"],
        note=schedule.run_note(run, datetime.now(UTC)),
        scheduled=run,
    )
    try:
        await _launch(turn, conv, item)
    except Exception:
        log.exception("could not start scheduled run %s", run["run_id"])
        await schedule.finish(run, turn)
    await conversations.flush_one(conversation_id)


async def _run_scheduled(run: dict[str, Any], turn: Turn, work: Any) -> None:
    """A run's turn, and the record of how it ended on every way out."""
    try:
        await work
    finally:
        await schedule.finish(run, turn)


@app.delete("/api/conversations/{conversation_id}/queue/{queue_id}")
async def cancel_queued(
    conversation_id: str, queue_id: str, identity: CurrentUser
) -> dict[str, Any]:
    """Take a queued message back before it starts.

    Any household member may, the same as Stop and Revert (ADR 0017). 409
    once it has started or was already cancelled - the stream will have said
    which.
    """
    item = outbox.get(queue_id)
    if item is None or item.conversation_id != conversation_id:
        raise HTTPException(409, "that message has already started or was cancelled")
    outbox.cancel(queue_id)
    conv = await conversations.get_or_load(conversation_id)
    _reopen_plan(conv, item)
    conv.append(
        "queue_cancelled",
        interact.json_event(queue_id=queue_id, by=identity.email),
        actor=identity.email,
    )
    await conversations.flush_one(conversation_id)
    return {"cancelled": queue_id, "text": item.prompt}


@app.get("/api/turns/{turn_id}")
async def get_turn(turn_id: str, identity: CurrentUser) -> dict[str, Any]:  # noqa: ARG001
    """Polling fallback, for a caller that would rather not hold an SSE
    connection open - the `--live` test tier in particular, which polls this
    in a loop instead of consuming a stream. No ownership check, matching
    every other turn route now - see docs/decisions/0017.

    For a conversation turn, `events` is filtered out of the conversation's
    own buffer by `turn_id`; `turn.events` itself stays empty in that case
    (see turns.Turn.append), so reading it directly here would silently
    under-report.
    """
    turn = registry.get(turn_id)
    if not turn:
        raise HTTPException(404, "no such turn")
    events = [
        {"seq": e.seq, "kind": e.kind, "data": e.data} for e in _turn_events(turn)
    ]
    # summary()'s event_count reads turn.events directly, which is empty for
    # a conversation turn (see turns.Turn.append) - overridden here so it
    # does not silently under-report against the `events` list above.
    return {**turn.summary(), "event_count": len(events), "events": events}


def _turn_events(turn: Turn) -> list:
    """A turn's events, wherever they live.

    For a conversation turn they are filtered out of the conversation's own
    buffer by `turn_id`; `turn.events` itself stays empty in that case (see
    turns.Turn.append), so reading it directly would silently under-report.
    """
    if turn.conversation_id is None:
        return list(turn.events)
    conv = conversations.get(turn.conversation_id)
    if conv is None:
        return []
    return [e for e in conv.events if e.turn_id == turn.id]


async def _reply_text(turn: Turn) -> str:
    """What the agent said on `turn`, as the person read it.

    Deltas when there are any - `text` is the non-streaming fallback and
    repeats them - and only the main agent's words: subagent output goes out
    as `agent_text` and never joined the reply.

    A conversation turn is read from Postgres, not the in-memory tail: after a
    restart the tail holds none of an old turn's events, and a flag quoting an
    empty reply would hand reflection nothing to judge.
    """
    if turn.conversation_id is None:
        events = [(e.kind, e.data) for e in turn.events]
    else:
        events = [
            (e["kind"], e["data"])
            for e in await conversations.turn_events(turn.conversation_id, turn.id)
        ]
    deltas = [data for kind, data in events if kind == "text_delta"]
    if deltas:
        return "".join(deltas)
    return "\n\n".join(data for kind, data in events if kind == "text")


def _message_text(data: str | None) -> str:
    """The text of a `user_message` event's JSON payload, or ''."""
    try:
        return str(json.loads(data or "{}").get("text") or "")
    except (TypeError, ValueError, AttributeError):
        return ""


async def _load_turn(turn_id: str) -> Turn | None:
    """The turn, from memory if this process still has it, else rebuilt.

    The registry is a dict in this process, so every deploy empties it - while
    the conversation, its buttons included, replays from Postgres. Rebuilt
    from what is durable: enough for a Flag (prompt, skills, conversation) and
    a Revert (savepoint). Never put back into the registry: it is a record of
    a finished turn, not a turn, and the registry's job is the running one.
    Reflection and /mcp turns have no durable record and stay 404 once gone.
    """
    turn = registry.get(turn_id)
    # A write turn from another Claude app (app/outside_writes.py) is read
    # from its row even while this process still holds it: the Turn it ran as
    # belongs to no conversation, and the row is what says which chat it was
    # logged in.
    if turn is not None and not turn.outside:
        return turn
    facts = await conversations.turn_facts(turn_id)
    if facts is None:
        return None
    turn = Turn(
        id=turn_id,
        user_email=facts["actor_email"],
        conversation_id=facts["conversation_id"],
    )
    turn.actor_email = facts["actor_email"]
    turn.savepoint = facts["savepoint"]
    # Not now: a revert's preview asks which hand edits came after the turn.
    if facts.get("started_at") is not None:
        turn.started_at = facts["started_at"].timestamp()
    turn.skills = set(facts.get("skills") or [])
    if facts.get("outcome") in (signals.OUTCOME_REVERTED, signals.OUTCOME_FLAGGED):
        turn.human_label = facts["outcome"]
    first = next(
        (
            e
            for e in await conversations.turn_events(facts["conversation_id"], turn_id)
            if e["kind"] == "user_message"
        ),
        None,
    )
    turn.prompt = _message_text(first["data"]) if first else ""
    # Finished either way: a row still reading `running` after a restart is a
    # turn the restart cut off, and startup has already closed it in the log.
    turn.state = TurnState.ERROR if facts["state"] == "error" else TurnState.DONE
    return turn


def _taken_elsewhere(turn: Turn) -> bool:
    """Whether a model in another Claude app took this turn, not ours."""
    return bool(turn.outside) or outside.is_outside(turn.conversation_id or "")


@app.post("/api/turns/{turn_id}/flag")
async def flag_turn(
    turn_id: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """Say "that reply was wrong" without reverting anything.

    The commonest wrong turn writes no file - a wrong answer, a link that
    opens nothing - so Revert has nothing to roll back and, until this, no
    signal was filed at all. A flag files one, with the person's note, and
    starts a reflection that is handed that note directly, so it never has to
    be said again in the thread. Household-shared like every turn route.
    """
    turn = await _load_turn(turn_id)
    if not turn:
        raise HTTPException(404, "no such turn")
    if not turn.finished:
        raise HTTPException(409, "this turn is still running")
    if _taken_elsewhere(turn):
        # A flag starts a reflection on this household's agent and its
        # skills, and that agent took no part in this turn.
        raise HTTPException(
            409,
            "this turn was taken in another Claude app, so there is "
            "nothing of this agent's to flag; Revert undoes what it wrote",
        )
    try:
        body = await request.json()
    except ValueError:
        body = {}
    note = str((body or {}).get("note") or "").strip()
    if len(note) > signals.MAX_NOTE_CHARS:
        raise HTTPException(
            413, f"a note is at most {signals.MAX_NOTE_CHARS} characters"
        )

    reply = await _reply_text(turn)
    who = display_name_for(identity.email)
    bead_id = await signals.on_flag(turn, identity.slug, note, reply, flagged_by=who)
    if turn.conversation_id:
        # Shown on the turn for everyone, on every later visit. The note is
        # visible to the household like any other part of the thread.
        await agent.announce(
            turn.conversation_id,
            "flag",
            turn_id=turn.id,
            by=who,
            note=note,
            bead=bead_id or "",
        )
    if bead_id:
        spawn(
            agent.reflect_on_flag(
                turn,
                identity.slug,
                bead_id,
                trigger_detail=signals.flag_brief(turn, note, reply, who),
            ),
            name=f"flag-reflect-{turn.id}",
        )
    return {"signal_bead": bead_id}


@app.post("/api/turns/{turn_id}/stop")
async def stop_turn(turn_id: str, identity: CurrentUser) -> dict[str, Any]:  # noqa: ARG001
    """Cancel a running turn. See agent._run_turn's CancelledError handling.

    Household-shared: whoever asked and whoever stops it may be different
    people, which is fine - the trace up to this point is already durable
    (app/conversations.py), and the SDK's own transcript holds the partial
    work for a later resume.
    """
    turn = registry.get(turn_id)
    if not turn:
        raise HTTPException(404, "no such turn")
    if turn.finished:
        raise HTTPException(409, "this turn has already finished")
    # A reflection holds a task only so a message can pause it; stopping one
    # outright would throw away work that agent.preempt_reflection keeps.
    if turn.task is None or turn.reflection:
        raise HTTPException(409, "this turn cannot be stopped")
    turn.task.cancel()
    return {"stopping": turn_id}


@app.get("/api/turns/{turn_id}/revert-preview")
async def revert_preview(turn_id: str, identity: CurrentUser) -> dict[str, Any]:  # noqa: ARG001
    """Hand edits and skill-change undos a revert of this turn would roll back.

    Asked by the Revert button before it reverts. It has to be the server's
    answer: an edit is logged in whichever conversation its editor had open,
    so the chat a person is reverting from cannot see the others. See
    docs/decisions/0026.
    """
    turn = await _load_turn(turn_id)
    if not turn:
        raise HTTPException(404, "no such turn")
    return {
        "edits": await asyncio.to_thread(kb.edits_since, turn.started_at),
        # The other write that takes no savepoint: a skill change undone since
        # this turn started comes back with the reset.
        "skill_undos": await asyncio.to_thread(evolve.undone_since, turn.started_at),
        # A savepoint does not cover household tables, so a revert leaves
        # these exactly as they are. Named so that nobody assumes otherwise.
        "table_changes": await _table_changes_since(turn.started_at),
    }


async def _table_changes_since(started_at: float) -> list[dict[str, Any]] | None:
    """Table changes still standing since a turn began; None if unreadable."""
    if not tablestore.ready():
        return []
    try:
        rows = await kb.table_changes_since(datetime.fromtimestamp(started_at, UTC))
    except Exception:
        log.exception("could not read table changes for a revert preview")
        return None
    return [{"id": r["id"], "kind": r["kind"], "summary": r["summary"]} for r in rows]


_SAVEPOINT_KINDS = (
    ("turn-", "turn"),
    ("reflect-", "reflection"),
    ("laptop-", "laptop"),
)


async def _describe_savepoints(names: list[str]) -> list[dict[str, Any]]:
    """What each later savepoint was, for the person about to undo it.

    A conversation turn is named by who asked, when, where and what; anything
    else by its kind, since reflection, /mcp and laptop sessions have no
    conversation row to read.
    """
    turn_ids = [n.removeprefix("turn-") for n in names if n.startswith("turn-")]
    rows = {r["turn_id"]: r for r in await conversations.turns_by_id(turn_ids)}
    out: list[dict[str, Any]] = []
    for name in names:
        kind = next(
            (k for prefix, k in _SAVEPOINT_KINDS if name.startswith(prefix)), ""
        )
        entry: dict[str, Any] = {"savepoint": name, "kind": kind or "other"}
        row = rows.get(name.removeprefix("turn-")) if kind == "turn" else None
        if row:
            entry.update(_turn_row_facts(row))
        elif kind == "turn":
            entry["kind"] = "mcp"
        out.append(entry)
    return out


def _turn_row_facts(row: dict[str, Any]) -> dict[str, str]:
    return {
        "who": display_name_for(row["actor_email"]),
        "when": row["started_at"].isoformat() if row["started_at"] else "",
        "conversation": row["title"] or "",
        "text": _message_text(row["first_message"])[:120],
    }


# Said in the 409 whenever a revert would undo turns that took no savepoint,
# because the list of those is only as complete as what was recorded.
UNLISTED_NOTE = (
    "Savepoints were failing during this stretch. Chat turns without one are "
    "listed; a reflection or connected-app turn without one is listed only if "
    "it ran since the server last restarted, and any earlier one would be "
    "undone too without being named here."
)


async def _unsavepointed_since(
    turn: Turn, later: list[str]
) -> list[dict[str, Any]] | None:
    """Turns a revert to `turn` also undoes that no savepoint names.

    A savepoint that failed leaves no commit, so `savepoints_after` cannot see
    the turn - but the reset takes its writes all the same. Conversation turns
    are durable (`conversation_turns.savepoint IS NULL`); a reflection or /mcp
    turn is known only from this process's own failure record. Each is named
    by the savepoint it would have had, so `confirm` names it like any other.
    None if the store could not be read: "none" and "could not look" must not
    look alike to a revert.
    """
    rows = await conversations.turns_without_savepoint(turn.started_at, turn.id)
    if rows is None:
        return None
    own = {turn.savepoint, f"turn-{turn.id}", f"reflect-{turn.id}"}
    seen = set(later) | own
    out: list[dict[str, Any]] = []
    for row in rows:
        name = f"turn-{row['turn_id']}"
        if name in seen:
            continue
        seen.add(name)
        out.append(
            {"savepoint": name, "kind": "turn", "no_savepoint": True}
            | _turn_row_facts(row)
        )
    for name in kb.failed_savepoints_since(turn.started_at):
        if name in seen:
            continue
        seen.add(name)
        kind = next(
            (k for prefix, k in _SAVEPOINT_KINDS if name.startswith(prefix)), ""
        )
        # A `turn-` failure with no conversation row is an /mcp turn, exactly
        # as _describe_savepoints reads a `turn-` savepoint with no row.
        out.append(
            {
                "savepoint": name,
                "kind": "mcp" if kind == "turn" else kind or "other",
                "no_savepoint": True,
            }
        )
    return out


@app.post("/api/turns/{turn_id}/revert", response_model=None)
async def revert_turn(
    turn_id: str, request: Request, identity: CurrentUser
) -> dict[str, Any] | JSONResponse:
    """Roll the knowledge base back to this turn's savepoint.

    Safe to expose in the UI: TigerFS undo is itself reversible. No ownership
    check: any allowlisted household member may revert any turn - see
    docs/decisions/0017's household-thread consequence.

    A savepoint is the whole workspace at the moment a turn started, so
    reverting to it also undoes every turn that started afterwards, anyone's.
    That used to be bounded only by the in-memory registry, which a deploy
    empties; now that a turn survives a restart, the bound is explicit. When
    later savepoints exist the first call answers 409 with `later` - who and
    what each one was - and nothing changes; the revert happens only when
    `confirm` names exactly that list. Exactly, so a turn that started
    between the question and the click is asked about rather than swept in.

    The list includes turns whose own savepoint failed (`no_savepoint`), which
    the reset undoes just the same and kb.git has no record of - see
    `_unsavepointed_since` and the amendment in docs/decisions/0003.
    """
    turn = await _load_turn(turn_id)
    if not turn:
        raise HTTPException(404, "no such turn")
    if not turn.savepoint:
        raise HTTPException(409, "this turn has no savepoint to revert to")
    # The revert holds the instance for as long as it runs, through the same
    # door every turn uses. A check-then-proceed is not enough: the reset is
    # the slow part (up to kb.RESET_TIMEOUT_SECONDS over FUSE), and a turn
    # admitted during it would savepoint a half-reset tree, or have its files
    # rewritten under it - and its own savepoint then records the wreckage.
    # Holding it also makes a message sent meanwhile get the usual 409, a
    # flag's waiting reflection keep waiting, and a deploy wait (/healthz busy).
    try:
        hold = registry.begin(
            user_email=identity.email, interactive=False, actor_email=identity.email
        )
    except TurnInProgressError as exc:
        raise HTTPException(409, "a turn is running; revert once it finishes") from exc
    try:
        return await _revert_holding(turn, turn.savepoint, request, identity)
    finally:
        hold.finish(TurnState.DONE)


async def _revert_holding(
    turn: Turn, savepoint: str, request: Request, identity: CurrentUser
) -> dict[str, Any] | JSONResponse:
    """The body of revert_turn, run while it holds the instance."""
    later = await kb.savepoints_after(savepoint)
    if later is None:
        raise HTTPException(
            409,
            "this turn's savepoint is no longer in the history - an earlier "
            "revert already rolled back past it",
        )
    # The reset takes every write since the savepoint, and a turn whose own
    # savepoint failed is in that span with nothing in kb.git to say so.
    unsaved = await _unsavepointed_since(turn, later)
    if unsaved is None:
        raise HTTPException(
            409,
            "could not check which turns this revert would undo; nothing was "
            "changed - try again shortly",
        )
    undoes = later + [entry["savepoint"] for entry in unsaved]
    try:
        body = await request.json()
    except ValueError:
        body = {}
    confirmed = (body or {}).get("confirm") or []
    if undoes and sorted(map(str, confirmed)) != sorted(undoes):
        content: dict[str, Any] = {
            "detail": "reverting this turn also undoes later turns",
            "later": await _describe_savepoints(later) + unsaved,
        }
        if unsaved:
            content["unlisted"] = UNLISTED_NOTE
        return JSONResponse(status_code=409, content=content)

    # Capture what is about to be rolled back before rolling it back: once the
    # reset lands, the working tree matches the savepoint and the diff is empty.
    diff_stat = await kb.diff_since_savepoint(savepoint)

    ok = await kb.undo_to_savepoint(savepoint)
    if not ok:
        raise HTTPException(500, "undo failed; check the server log")
    # A savepoint from before the Tasks tab still holds the retired backlog
    # page, and a reset to it brings the page back, stale. Remove it again.
    await asyncio.to_thread(kb.retire_backlog_page)
    # The same for `evolution.md`, which every savepoint from before the
    # Skills view holds: a restored copy is removed, and its entries are
    # inserted only if no import ever ran. Then the rows this reset took the
    # edits of are marked, since the table is outside every savepoint and
    # would otherwise go on offering to undo a change that is already gone.
    # Neither raises; a revert that happened must not report failure here.
    await evolve.import_evolution_log()
    await kb.mark_skill_log_rolled_back([savepoint, *undoes])

    # A revert is a write through the mount too: every reverted file's
    # modified_at moves, so its chunks go invisible immediately (the liveness
    # join in app/search.py) even before this pass runs. This closes the
    # window by re-indexing the reverted content, rather than leaving search
    # to describe a page that was rolled back.
    spawn(search.reindex(), name="reindex")

    # A revert is the strongest signal this system gets: a human saying "that
    # was wrong" about one exact turn. Recorded, not acted on - see
    # app/signals.py and bead kb-3sv.
    # Not for writes made from another Claude app: the signal is evidence
    # about this household's agent and its skills, which took no part.
    bead_id = None
    if not _taken_elsewhere(turn):
        bead_id = await signals.on_revert(
            turn, identity.slug, diff_stat, reverted_by=identity.email
        )
        # If this was a reflection turn, the revert is also a rejection of
        # the self-edit it made. Recorded so the loop cannot re-propose it.
        await signals.note_rejected_proposals(turn, identity.slug)
    # The answers a question card's turn wrote are gone and its question
    # pages are back, so the card is open again - for this turn and for each
    # later conversation turn the reset took with it.
    undone = [(turn.conversation_id, turn.id)]
    for name in undoes:
        if name.startswith("turn-"):
            facts = await conversations.turn_facts(name.removeprefix("turn-"))
            if facts:
                undone.append((facts["conversation_id"], facts["turn_id"]))
    for conversation_id, undone_id in undone:
        if conversation_id:
            await questions.reopen_after_revert(conversation_id, undone_id)
    # Search over what was said marks the clicked turn from the outcome
    # ledger. The later turns the reset took with it are `ok` there, and
    # stay so; this is what lets a result say their writes are gone too.
    # A turn taken elsewhere has no row in that ledger, so it is noted here.
    await chat_search.note_undone(undone if _taken_elsewhere(turn) else undone[1:])
    return {"reverted_to": savepoint, "signal_bead": bead_id}


def _pending_turn(turn_id: str, identity: CurrentUser) -> Turn:  # noqa: ARG001
    """The turn a human is answering, or the right HTTP error.

    No ownership check: any allowlisted household member may answer a
    question or a permission prompt on any running turn, since the turn is
    now visible to all of them - see docs/decisions/0017.
    """
    turn = registry.get(turn_id)
    if not turn:
        raise HTTPException(404, "no such turn")
    return turn


@app.post("/api/turns/{turn_id}/answer")
async def answer_turn(
    turn_id: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """Answer a question the agent asked mid-turn.

    409 rather than 500 on a request id that is unknown or already answered,
    because both are ordinary: two clicks on one form, or a tab that reconnected
    and replayed the question after another tab had already answered it.
    """
    turn = _pending_turn(turn_id, identity)
    body = await request.json()
    request_id = str(body.get("request_id") or "")
    answers = [str(a) for a in (body.get("answers") or [])]
    notes = str(body.get("notes") or "")
    if not request_id:
        raise HTTPException(400, "request_id is required")
    answer = {"answers": answers, "notes": notes, "actor": identity.email}
    if not turn.resolve(request_id, answer):
        raise HTTPException(409, "that question is not waiting for an answer")
    return {"answered": request_id}


@app.post("/api/turns/{turn_id}/location")
async def share_location(
    turn_id: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """A device's answer to `mcp__ask__locate_user`: a fix, or a refusal.

    The same 409 as `/answer` for a request that is no longer waiting, which
    is ordinary here too: two of one person's devices may both answer.
    """
    turn = _pending_turn(turn_id, identity)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "expected a JSON object")
    request_id = str(body.get("request_id") or "")
    if not request_id:
        raise HTTPException(400, "request_id is required")
    try:
        answer = interact.parse_location(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    answer["actor"] = identity.email
    if not turn.resolve(request_id, answer):
        raise HTTPException(409, "that location request is no longer waiting")
    return {"located": request_id}


@app.post("/api/turns/{turn_id}/permission")
async def decide_permission(
    turn_id: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """Allow or deny a tool the agent asked to use."""
    turn = _pending_turn(turn_id, identity)
    body = await request.json()
    request_id = str(body.get("request_id") or "")
    decision = str(body.get("decision") or "")
    if not request_id:
        raise HTTPException(400, "request_id is required")
    if decision not in ("allow", "deny"):
        raise HTTPException(400, "decision must be 'allow' or 'deny'")
    answer = {
        "decision": decision,
        "note": str(body.get("note") or ""),
        "actor": identity.email,
    }
    if not turn.resolve(request_id, answer):
        raise HTTPException(409, "that request is not waiting for a decision")
    return {"decided": request_id, "decision": decision}


@app.post("/api/conversations/{conversation_id}/plans/{plan_id}")
async def decide_plan(
    conversation_id: str, plan_id: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """Approve a proposed plan, ask for changes to it, or discard it.

    Not a round-trip into a running turn like `/answer`: the turn that
    proposed the plan has usually finished, possibly before a restart. The
    plan is read from the conversation's durable log, and an approval or a
    request for changes becomes the conversation's next MESSAGE - started,
    queued or refused exactly as a typed one would be. See app/plans.py.

    Any household member may decide any plan, as with a question (ADR 0017).
    409 for a plan already decided, which is ordinary: two people, two tabs.
    """
    if not plans.PLAN_ID.match(plan_id):
        raise HTTPException(404, "no such plan")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "expected a JSON object")
    try:
        decision = plans.parse_decision(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    conv = await conversations.get_or_load(conversation_id)
    plan, resolution = await plans.state(conversation_id, plan_id)
    if plan is None:
        raise HTTPException(404, "no such plan")
    # No await between this check and the add: two approvals of one plan
    # must not both start its work.
    if resolution is not None:
        raise HTTPException(409, "that plan has already been decided")
    if plan_id in conv.decided_plans:
        raise HTTPException(
            409, "a decision on that plan is already queued; cancel it to change it"
        )
    conv.decided_plans.add(plan_id)
    resolved = interact.json_event(
        plan_id=plan_id,
        decision=decision["decision"],
        actor=identity.email,
        comments=len(decision["comments"]) + bool(decision["note"]),
    )

    sent: dict[str, Any] = {}
    try:
        if decision["decision"] != plans.REJECT:
            text, note = plans.decision_message(plan, decision)
            response = await _submit(
                conv,
                Pending(
                    conversation_id=conversation_id,
                    actor_email=identity.email,
                    user_slug=identity.slug,
                    prompt=text,
                    plan=decision["decision"] == plans.REVISE,
                    note=note,
                    plan_ref=plan_id,
                    # Appended by `_launch` when this message gets its turn,
                    # which is now unless it had to queue.
                    resolution=resolved,
                ),
            )
            sent = json.loads(bytes(response.body))
        else:
            conv.append(plans.RESOLVED_KIND, resolved, actor=identity.email)
            if plan_id in conv.open_plans:
                conv.open_plans.remove(plan_id)
    except BaseException:
        # Nothing was started (a full queue, say), so the plan is still open.
        conv.decided_plans.discard(plan_id)
        raise

    await conversations.flush_one(conversation_id)
    return {"plan_id": plan_id, "decision": decision["decision"], **sent}


@app.post("/api/conversations/{conversation_id}/questions/{card_id}")
async def answer_questions(
    conversation_id: str, card_id: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """Send a person's answers to a card of questions.

    `decide_plan`'s shape, for `decide_plan`'s reason: the turn that showed
    the card has usually finished, so the card is read from the durable log
    and the answers become the conversation's next MESSAGE, started or queued
    as a typed one would be. See app/questions.py.

    Any household member may answer any card. 409 for one already answered.
    """
    if not questions.CARD_ID.match(card_id):
        raise HTTPException(404, "no such card")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "expected a JSON object")

    conv = await conversations.get_or_load(conversation_id)
    card, resolution = await questions.state(conversation_id, card_id)
    if card is None:
        raise HTTPException(404, "no such card")
    try:
        answers = questions.parse_answers(body, card)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    # No await between this check and the add: two people sending answers to
    # one card must not start two turns. `decided_plans` is the same set a
    # plan decision uses - ids are random, and it means "a message deciding
    # this is on its way".
    if resolution is not None:
        raise HTTPException(409, "that card has already been answered")
    if card_id in conv.decided_plans:
        raise HTTPException(
            409, "answers to that card are already queued; cancel them to change them"
        )
    conv.decided_plans.add(card_id)
    try:
        text, note = questions.answers_message(card, answers)
        response = await _submit(
            conv,
            Pending(
                conversation_id=conversation_id,
                actor_email=identity.email,
                user_slug=identity.slug,
                prompt=text,
                note=note,
                plan_ref=card_id,
                # Appended by `_launch` when this message gets its turn.
                resolution=interact.json_event(
                    card_id=card_id,
                    actor=identity.email,
                    answered=sum(a["status"] == questions.ANSWER for a in answers),
                    passed=sum(a["status"] != questions.ANSWER for a in answers),
                ),
                resolution_kind=questions.RESOLVED_KIND,
            ),
        )
        sent = json.loads(bytes(response.body))
    except BaseException:
        # Nothing was started (a full queue, say), so the card is still open.
        conv.decided_plans.discard(card_id)
        raise

    await conversations.flush_one(conversation_id)
    return {"card_id": card_id, **sent}


@app.post("/api/reflect")
async def reflect(identity: CurrentUser) -> JSONResponse:
    """Run a reflection turn now, instead of waiting for a signal to trigger one.

    This exists because signal-gated reflection alone is untestable at this
    scale. When Stage 3 was built the ledger held 6 turns and zero reverts, so
    a loop that only fires on a signal would have been dead code shipped
    unexercised - the worst way to deploy self-modification. See ADR 0008.
    """
    # Non-interactive even though a person pressed the button: reflection runs
    # under _reflection_options, which installs no question tool and no
    # permission callback, and the flag has to say the same thing the options do.
    try:
        turn = registry.begin(user_email=identity.email, interactive=False)
    except TurnInProgressError as exc:
        raise HTTPException(409, str(exc)) from exc
    spawn(
        agent.run_reflection(turn, identity.slug, trigger="manual"),
        name=f"reflection-{turn.id}",
    )
    return JSONResponse({"turn_id": turn.id}, status_code=202)


@app.get("/api/skills", dependencies=AUTHENTICATED)
async def skills_overview(skill: str | None = None) -> dict[str, Any]:
    """What the agent's skills are, how each is doing, and what changed.

    The page a person would want before trusting an agent that rewrites its
    own instructions without asking, and what the Skills view draws: every
    skill a turn is offered and where it came from (plus the ones a
    reflection retired), the turns that read it by outcome with when it was
    last read, and the history of changes with whether each can still be
    undone. `usage` is null for a skill no recorded turn has read - not
    zeros, which would say the ledger looked and found nothing when there may
    be no ledger.

    `log` is the skill log (`public.skill_log`), newest first; `?skill=`
    narrows it to one skill's rows. `log_total` is how many rows there are,
    so a view showing only the newest can say so. **A log that cannot be read
    is `log: null` with `log_error`, never an empty list** - "the agent has
    changed nothing" and "could not look" must not draw the same screen -
    and `changes` is null with it. `changes` is the newest of the same rows
    in the shape this route has always returned.

    With `?skill=`, `log_unattributed` is how many entries from the old
    `evolution.md` name no single skill and so are on no skill's page (null
    if they could not be counted). The page says so, because an empty `log`
    for one skill is otherwise read as "never changed".

    The view is also where a skill's files are read, since the file tree
    leaves `skills/` and `retired-skills/` to it (the amendment in
    docs/decisions/0018). With `?skill=`, `files` is every markdown file of
    that skill in the image and in both folders (`evolve.skill_files`);
    without it, `loose_files` is what lies under the two folders and belongs
    to no listed skill. Between them they hold every path the tree stopped
    showing, which is the condition that amendment rests on. Either is
    **null with `files_error`** when the wiki's listing could not be read.
    """
    # The name exactly as asked, neither cut nor stripped. A skill is any
    # directory holding a `SKILL.md`, and the store will hold one named with
    # 70 characters or a trailing space; cutting the name here once put such
    # a skill's files on no page at all - not its own, since the prefix no
    # longer matched, and not "Other files", since its full name is listed.
    # It is only ever compared and passed as a query parameter.
    wanted = skill or None
    listed = await asyncio.to_thread(agent.skill_inventory)
    retired = await asyncio.to_thread(evolve.retired_skills)
    kb_paths: list[str] | None
    try:
        kb_paths = await kb.sql_list_files()
    except Exception:
        log.exception("could not list the wiki's files for the Skills view")
        kb_paths = None
    usage: dict[str, dict] = {}
    if store:
        try:
            usage = {str(r["skill"]): r for r in await store.skill_signal_summary()}
        except Exception:
            log.exception("could not read skill usage")
    history = await evolve.skill_history(skill=wanted)
    out: dict[str, Any] = {
        "skills": [
            {**entry, "usage": usage.get(entry["name"])}
            for entry in [*listed, *retired]
        ],
        "ledger": "ready" if store else "unconfigured",
        "skill": wanted,
    }
    if wanted:
        files = evolve.skill_files(wanted, kb_paths)
        if files is not None:
            tier = next((e["tier"] for e in out["skills"] if e["name"] == wanted), None)
            evolve.mark_inline(files, str(tier) if tier else None)
        out["files"] = files
    else:
        names = {str(e["name"]) for e in out["skills"]}
        out["loose_files"] = evolve.loose_skill_files(kb_paths, names)
    if kb_paths is None:
        out["files_error"] = "the wiki's file listing could not be read"
    if history is None:
        return out | {
            "log": None,
            "log_total": None,
            "log_error": "the skill log could not be reached",
            "changes": None,
        }
    return (
        out
        | {
            "log": history["rows"],
            "log_total": history["total"],
            "changes": evolve.changes_in(history),
        }
        | ({"log_unattributed": history.get("unattributed")} if wanted else {})
    )


@app.get("/api/skills/source", dependencies=AUTHENTICATED)
async def skill_source(skill: str = "", file: str = "") -> dict[str, Any]:
    """The body of one file of a built-in skill, to be read and not edited.

    For the image tier only: `kb-curator`'s instructions and references are
    on the container's disk, not in the wiki, so no wiki route can show them.
    A knowledge-base skill's files need no route of their own - they are read
    and saved by path like any page. `evolve.read_image_skill_file` is the
    whole of the checking: a name that is not an image skill is a 404 before
    any path is built, and the file is resolved, then checked for
    containment, then for being markdown, then for size.
    """
    body, why = await asyncio.to_thread(evolve.read_image_skill_file, skill, file)
    if body is None:
        if why == evolve.IMAGE_FILE_REFUSED:
            raise HTTPException(400, "not a markdown file of this skill")
        if why == evolve.IMAGE_FILE_TOO_LARGE:
            raise HTTPException(413, "too large to show")
        raise HTTPException(404, "not found")
    return {"skill": skill, "file": file, "content": body}


@app.post("/api/skills/changes/{change_id}/undo")
async def skill_change_undo(change_id: str, identity: CurrentUser) -> dict[str, Any]:
    """Put one skill back as it was before one self-edit, and nothing else.

    Revert on a reflection turn is a workspace-wide reset and takes every
    later turn with it. This restores only the files that one change touched,
    and only if each still holds what the change left there - a skill changed
    again since is a 409. Outside the turn system, like the undo of a hand
    edit and for the same reason (docs/decisions/0026): it takes no savepoint,
    so it works while the agent is working.

    An undo is also a rejection, so it files the same `REJECTED self-edit`
    bead a Revert does. Without it the next reflection reads the same
    evidence and makes the same change again.
    """
    who = display_name_for(identity.email)
    status, record = await asyncio.to_thread(evolve.undo_change, change_id, who)
    if record is None or status == evolve.UNDO_NOT_FOUND:
        raise HTTPException(404, "no such change")
    if status == evolve.UNDO_ALREADY:
        return {"undone": change_id, "signal_bead": None}
    if status == evolve.UNDO_CONFLICT:
        raise HTTPException(
            409,
            "this skill has changed since, so that change cannot be undone on "
            "its own - undo the later change first, or ask the agent to restore it",
        )
    if status != evolve.UNDO_DONE:
        raise HTTPException(500, "undo failed; check the server log")

    bead_id = await signals.note_rejected_change(identity.slug, record)
    await evolve.log_undo(record, who)
    for origin in record.get("origins") or []:
        await agent.announce(
            str(origin[0]),
            "skill_change_undone",
            turn_id=str(origin[1]),
            change_id=change_id,
            by=who,
            bead=bead_id or "",
        )
    # The skill's text moved, so its chunks are stale until this runs.
    spawn(search.reindex(), name="reindex")
    return {"undone": change_id, "signal_bead": bead_id}


@app.get("/api/sessions")
async def list_sessions(identity: CurrentUser) -> dict[str, Any]:
    if not store:
        return {"sessions": []}
    return {"sessions": await store.sessions_for(identity.email)}


@app.get("/api/signals", dependencies=AUTHENTICATED)
async def signal_summary() -> dict[str, Any]:
    """What the Stage 2 ledger has actually captured so far.

    This exists so bead kb-3sv - "do the captured signals justify building
    Stage 3?" - can be answered by looking, rather than by arguing. Read the
    rates next to `totals`: a skill loaded on every turn is present in every
    revert whether or not it had anything to do with it.
    """
    if not store:
        return {
            "totals": {},
            "skills": [],
            "no_skill": {},
            "note": "no session store configured",
        }
    return {
        "totals": await store.turn_totals(),
        "skills": await store.skill_signal_summary(),
        # Turns that read no skill at all: invisible in `skills` by
        # construction, and the bucket where a fix cannot be a skill edit.
        "no_skill": await store.no_skill_totals(),
    }


@app.get("/api/costs", dependencies=AUTHENTICATED)
async def cost_summary() -> dict[str, Any]:
    """What turns have cost, by week and by kind of turn.

    Until this existed nothing recorded a token: the SDK reported usage and
    cost on every result and `signals.observe_message` read three other
    fields. `costed` is the number of turns in a row that carry a cost at all
    - rows written before the columns existed have none, and a turn that died
    before the CLI reported a result never will - so a median is over `costed`
    turns, not `turns`.

    `weeks` is the whole of what turns cost. `models` and `effort` are that
    same money divided two other ways and must not be added to it;
    `side_calls` is extra, and is in tokens because nothing reports its price.
    """
    if not store:
        return {
            "weeks": [],
            "models": [],
            "effort": [],
            "side_calls": [],
            "note": "no session store configured",
        }
    return {
        "weeks": await store.cost_summary(),
        # The same spend split by model, from the CLI's own per-model figures:
        # a subagent on a different model is a row of its own.
        "models": await store.cost_by_model(),
        # And by the reasoning effort the CLI reported: AGENT_EFFORT as it
        # was applied, after any downgrade for the model or a raise.
        "effort": await store.cost_by_effort(),
        # Model calls that are not turns (conversation titles). Tokens only -
        # a direct API call reports no cost and no price table is kept here.
        "side_calls": await store.side_call_summary(),
    }


# The most turns one Costs view reads. Far above a household's year; past it
# the view says the range was cut short rather than summing part of it.
COST_VIEW_MAX_ROWS = 20_000


@app.get("/api/costs/explore", dependencies=AUTHENTICATED)
async def cost_explore(request: Request) -> dict[str, Any]:
    """The Costs view: one range of turns, cut the way the reader asked.

    `/api/costs` above is the fixed weekly table and is left alone - the live
    tier reads it. This one takes the knobs (`range` or `from`/`to`,
    `bucket`, `group`, and `kind`/`model`/`person`/`outcome` filters, each
    repeatable) and returns everything `static/costs.js` draws. The rows are
    read once and `costview.build` does the arithmetic in Python, where
    pytest sees it; nothing from the query string reaches SQL except two
    timestamps, as parameters.

    No store is a 503, never an empty view: "nothing was spent" and "the
    ledger could not be read" must not look alike.
    """
    if not store:
        raise HTTPException(503, "no session store configured")
    query = request.query_params
    raw: dict[str, Any] = {
        name: query.get(name) for name in ("range", "from", "to", "bucket", "group")
    }
    raw.update({name: query.getlist(name) for name in costview.FILTERS})
    params = costview.normalise(raw, datetime.now(UTC))
    try:
        rows = await store.cost_rows(
            params.previous_start, params.end, COST_VIEW_MAX_ROWS
        )
    except Exception as exc:
        log.warning("cost view: could not read the ledger: %s", exc)
        raise HTTPException(503, "the cost ledger could not be read") from exc
    truncated = len(rows) > COST_VIEW_MAX_ROWS
    view = costview.build(
        rows[:COST_VIEW_MAX_ROWS],
        params,
        name_of=display_name_for,
        truncated=truncated,
    )
    try:
        view["side_calls"] = await store.side_call_summary()
        view["decisions"] = await store.decision_summary()
    except Exception as exc:  # noqa: BLE001 - the extras must not cost the view
        log.warning("cost view: extras unavailable: %s", exc)
        view.setdefault("side_calls", None)
        view.setdefault("decisions", None)
    # Its own try: null here must mean this could not be read, not the above.
    try:
        logged = await store.outside_turn_rows(
            params.start, params.end, COST_VIEW_MAX_ROWS
        )
        view["outside"] = costview.outside(logged[:COST_VIEW_MAX_ROWS])
        view["outside_truncated"] = len(logged) > COST_VIEW_MAX_ROWS
    except Exception as exc:  # noqa: BLE001 - nor this
        log.warning("cost view: turns from other apps unavailable: %s", exc)
        view["outside"] = None
    return view


@app.get("/api/related", dependencies=AUTHENTICATED)
async def related_summary() -> dict[str, Any]:
    """What the related-pages lookups did: how long they took, how many gave
    up, what they offered at which distance, and what the agent then read.

    Read from the `related` events in the conversation log, newest
    `related.SUMMARY_LOOKUPS` of them, so it needs no ledger of its own and
    starts with the first lookup after a deploy. `settings` is beside the
    figures because both numbers being judged - the distance ceiling and the
    time budget - are settings, and a figure without the setting it was
    measured under says nothing. See `related.summarise` for what each block
    answers and the two things it cannot see.
    """
    settings = {
        "max_pages": config.related_max_pages,
        "max_distance": config.related_max_distance,
        "timeout_ms": round(related.TIMEOUT_SECONDS * 1000),
        "search": search.status().get("state"),
    }
    if not store:
        return {"settings": settings, "note": "no session store configured"}
    rows = await store.related_lookups(related.SUMMARY_LOOKUPS)
    return {
        "settings": settings,
        "limit": related.SUMMARY_LOOKUPS,
        **related.summarise(rows),
    }


@app.get("/api/decisions", dependencies=AUTHENTICATED)
async def decision_summary() -> dict[str, Any]:
    """What the typed-decision model was asked, and whether it was right.

    One row per purpose, verdict and outcome. `agreed` counts decisions that
    matched what the existing rule did anyway; `acted` counts the ones that
    actually changed something, which is zero for a purpose not listed in
    `JEV_ENFORCE`. A row whose `result` is `unknown` is a decision the app
    never learned the truth about. This is the evidence to read before enforcing a
    purpose - see docs/decisions/0022.
    """
    status = decide.status()
    if not store:
        return {
            "status": status,
            "decisions": [],
            "note": "no session store configured",
        }
    rows = await store.decision_summary()
    tokens = sum(int(row.get("input_tokens") or 0) for row in rows)
    return {
        "status": status,
        "decisions": rows,
        "input_tokens": tokens,
        # Output is free, so input tokens are the whole bill.
        "estimated_cost_usd": round(tokens * decide.PRICE_PER_MTOK / 1_000_000, 6),
    }


# A task id arrives in a URL. Real ones are short (`kb-3sv`); this only stops a
# pasted essay from becoming a query parameter.
MAX_TASK_ID_CHARS = 64


def _schedule_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **_iso_row(row),
        "when": schedule.describe(row["spec"]),
        "created_by_name": display_name_for(row["created_by"]),
    }


def _iso_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value.isoformat() if isinstance(value, datetime) else value
        for key, value in row.items()
    }


@contextlib.contextmanager
def _schedules_reachable() -> Iterator[None]:
    """503 for a database fault: "nothing is scheduled" must never be a guess."""
    try:
        yield
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("the schedules could not be reached")
        raise HTTPException(503, "the schedules could not be reached") from exc


@app.get("/api/schedules", dependencies=AUTHENTICATED)
async def schedules_list() -> dict[str, Any]:
    """Everything that runs on a timer. Created by asking the agent, which puts
    a permission card in front of it (app/schedule.py)."""
    with _schedules_reachable():
        rows = await kb.list_schedules()
    return {
        "schedules": [_schedule_json(r) for r in rows],
        "enabled": schedule.enabled(),
        "max_per_day": config.schedule_max_runs_per_day,
    }


@app.get("/api/schedules/{schedule_id}", dependencies=AUTHENTICATED)
async def schedule_detail(schedule_id: str) -> dict[str, Any]:
    with _schedules_reachable():
        row = await kb.get_schedule(schedule_id)
        runs = await kb.list_schedule_runs(schedule_id) if row else []
    if row is None:
        raise HTTPException(404, "no such schedule")
    return {**_schedule_json(row), "runs": [_iso_row(r) for r in runs]}


@app.post("/api/schedules/{schedule_id}")
async def schedule_change(
    schedule_id: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """Pause (`{"enabled": false}`) or resume one. Any household member may,
    as with Stop and Revert (ADR 0017)."""
    on = (await request.json()).get("enabled")
    if not isinstance(on, bool):
        raise HTTPException(400, "enabled must be true or false")
    with _schedules_reachable():
        try:
            row = await schedule.set_enabled(schedule_id, on=on)
        except schedule.ScheduleError as exc:
            raise HTTPException(409, str(exc)) from exc
    if row is None:
        raise HTTPException(404, "no such schedule")
    log.info("%s set schedule %s enabled=%s", identity.email, schedule_id, on)
    return _schedule_json(row)


@app.post("/api/schedules/{schedule_id}/run", status_code=202)
async def schedule_run_now(schedule_id: str, identity: CurrentUser) -> dict[str, Any]:
    """Make one due now. It starts when the instance is free, and counts
    toward the daily cap like any other run."""
    if not schedule.enabled():
        raise HTTPException(409, "scheduled runs are turned off here")
    with _schedules_reachable():
        row = await kb.get_schedule(schedule_id)
        if row is None:
            raise HTTPException(404, "no such schedule")
        if not row["enabled"]:
            raise HTTPException(409, "it is paused - resume it first")
        row = await schedule.run_now(schedule_id)
    if row is None:
        raise HTTPException(404, "no such schedule")
    log.info("%s asked schedule %s to run now", identity.email, schedule_id)
    notify_instance_change()
    return _schedule_json(row)


@app.delete("/api/schedules/{schedule_id}")
async def schedule_delete(schedule_id: str, identity: CurrentUser) -> dict[str, Any]:
    """Delete one. Its chat, and everything its runs wrote, stay."""
    with _schedules_reachable():
        gone = await schedule.remove(schedule_id)
    if not gone:
        raise HTTPException(404, "no such schedule")
    log.info("%s deleted schedule %s", identity.email, schedule_id)
    return {"deleted": schedule_id}


@app.get("/api/tasks", dependencies=AUTHENTICATED)
async def tasks_list(
    status: str | None = None,
    quiet: str | None = None,
    label: str | None = None,
    priority: str | None = None,
    filed_by: str | None = None,
    q: str | None = None,
    sort: str | None = None,
) -> dict[str, Any]:
    """The household's task ledger for the Tasks tab, filtered and counted.

    Read-only. Every task is read, closed and deferred included, and
    `taskview.build` decides what is shown and reports what each filter hid,
    so the counts are tested in Python rather than trusted to the client.

    A ledger that cannot be reached is a 503, never an empty list: "nothing
    to do" and "could not look" must not draw the same screen. `ledger` is
    the import state, so the tab can say when the old volume ledgers have not
    been copied in yet and the list is therefore incomplete.
    """
    filters = taskview.normalise(
        status=status,
        quiet=quiet,
        label=label,
        priority=priority,
        filed_by=filed_by,
        q=q,
        sort=sort,
    )
    tasks = await kb.list_beads(include_closed=True)
    if tasks is None:
        raise HTTPException(503, "the task ledger could not be reached")
    return {"ledger": kb.ledger_status(), **taskview.build(tasks, filters)}


@app.get("/api/tasks/{task_id}", dependencies=AUTHENTICATED)
async def task_detail(task_id: str) -> dict[str, Any]:
    """One task in full: description, notes oldest first, and both directions
    of blocking, each related task with its title and status where it exists.
    """
    if not task_id or len(task_id) > MAX_TASK_ID_CHARS:
        raise HTTPException(404, "no such task")
    try:
        task = await kb.get_task(task_id)
        related = (
            [b["id"] for b in task["blocked_by"]] + list(task["blocks"]) if task else []
        )
        summaries = await kb.task_summaries(related)
    except Exception as exc:
        log.exception("could not read task %s", task_id)
        raise HTTPException(503, "the task ledger could not be reached") from exc
    if task is None:
        raise HTTPException(404, "no such task")

    def link(other: str) -> dict[str, Any]:
        found = summaries.get(other)
        return {
            "id": other,
            "title": found["title"] if found else None,
            "status": found["status"] if found else None,
        }

    task["open_blockers"] = taskview.open_blockers(task)
    task["blocked_by"] = [link(b["id"]) for b in task["blocked_by"]]
    task["blocks"] = [link(other) for other in task["blocks"]]
    return {"ledger": kb.ledger_status(), "task": task}


# --- household tables (docs/decisions/0032) ----------------------------------
#
# The view reads and edits rows directly, outside the turn system like a
# ticked checkbox: no savepoint (one would not cover these tables anyway) and
# no busy-turn refusal. Each edit carries the row's version, so a row that
# moved underneath is a 409 and not an overwrite, and each is recorded with
# its own Undo.


def _require_tables() -> None:
    if not tablestore.enabled():
        raise HTTPException(404, "household tables are not set up here")
    if not tablestore.ready():
        raise HTTPException(503, "household tables could not be reached")


def _table_error(exc: Exception) -> HTTPException:
    if isinstance(exc, tablestore.NotFoundError):
        return HTTPException(404, str(exc))
    if isinstance(exc, tablestore.ConflictError):
        return HTTPException(409, str(exc))
    if isinstance(exc, tablesql.TableError):
        return HTTPException(400, str(exc))
    log.exception("a tables request failed", exc_info=exc)
    return HTTPException(503, "household tables could not be reached")


def _history_json(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            **_iso_row(c),
            "actor_name": display_name_for(c["actor"]) if c["actor"] else "",
            "lines": tablestore.describe(c["diff"]).splitlines() if c["diff"] else [],
        }
        for c in tableview.history(rows)
    ]


@app.get("/api/tables", dependencies=AUTHENTICATED)
async def tables_list() -> dict[str, Any]:
    """Every household table, and the recent changes to any of them.

    `state` is `off` when the feature is not configured, and the list is then
    empty by design; a store that should answer and does not is a 503, never
    an empty list.
    """
    if not tablestore.enabled():
        return {"state": "off", "tables": [], "changes": []}
    _require_tables()
    try:
        catalog = await tablestore.catalog()
        changes = await kb.list_table_changes(limit=200)
    except Exception as exc:
        raise _table_error(exc) from exc
    return {
        "state": "ready",
        "tables": tableview.summary(catalog),
        "changes": _history_json(changes)[:50],
    }


@app.get("/api/tables/{name}", dependencies=AUTHENTICATED)
async def tables_read(
    name: str, sort: str | None = None, desc: str | None = None, q: str = ""
) -> dict[str, Any]:
    """One table: its rows, sorted and searched, with every check's result."""
    _require_tables()
    try:
        data = await tablestore.read_table(name)
        changes = await kb.list_table_changes(limit=200)
    except Exception as exc:
        raise _table_error(exc) from exc
    view = tableview.build(
        data["table"],
        data["rows"],
        sort=sort,
        desc=desc in ("1", "true"),
        q=q,
        truncated=data["truncated"],
    )
    return {
        **view,
        "changes": [c for c in _history_json(changes) if name in c["tables"]][:20],
        "checks": await _table_checks(name),
    }


async def _table_checks(name: str) -> list[dict[str, Any]] | None:
    """Every check with what it found for one table; None if it could not run."""
    try:
        async with asyncio.timeout(tables.FINDINGS_TIMEOUT_SECONDS):
            found = await tables.findings()
    except Exception:
        log.exception("could not run the table checks for %s", name)
        return None
    mine = [
        f
        for f in found
        if f["subject"] == name
        or f["subject"].startswith(f"{name}.")
        or f"-> /tables/{name}" in f["subject"]
    ]
    return tablecheck.by_code(mine)


@app.get("/api/tables/{name}/rows/{row_id}", dependencies=AUTHENTICATED)
async def tables_row(name: str, row_id: str) -> dict[str, Any]:
    """One row in full, for its own address. 404 for a row that is gone."""
    _require_tables()
    try:
        data = await tablestore.read_row(name, row_id)
    except Exception as exc:
        raise _table_error(exc) from exc
    return tableview.row_detail(data["table"], data["row"], data["v"])


@app.patch("/api/tables/{name}/rows/{row_id}")
async def tables_cell(
    name: str, row_id: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """Set one cell by hand. `v` is the row version the editor started from."""
    _require_tables()
    body = await request.json()
    try:
        done = await tablestore.update_cell(
            name,
            row_id,
            str(body.get("column") or ""),
            body.get("value"),
            version=str(body.get("v") or ""),
            actor=identity.email,
        )
        data = await tablestore.read_row(name, row_id)
    except Exception as exc:
        raise _table_error(exc) from exc
    return {
        **tableview.row_detail(data["table"], data["row"], data["v"]),
        "change_id": done["change_id"],
    }


@app.post("/api/tables/{name}/rows")
async def tables_add_row(
    name: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """Add one row by hand from `values`: column name to text."""
    _require_tables()
    body = await request.json()
    values = body.get("values")
    if not isinstance(values, dict):
        raise HTTPException(400, "values must be an object")
    try:
        done = await tablestore.add_row(name, values, actor=identity.email)
    except Exception as exc:
        raise _table_error(exc) from exc
    return {"change_id": done["change_id"]}


@app.delete("/api/tables/{name}/rows/{row_id}")
async def tables_delete_row(
    name: str, row_id: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """Delete one row by hand, if it is still the row the page showed."""
    _require_tables()
    body = await request.json() if await request.body() else {}
    try:
        done = await tablestore.delete_row(
            name, row_id, version=str(body.get("v") or ""), actor=identity.email
        )
    except Exception as exc:
        raise _table_error(exc) from exc
    return {"change_id": done["change_id"]}


@app.post("/api/tables/changes/{change_id}/undo")
async def tables_undo(change_id: int, identity: CurrentUser) -> dict[str, Any]:
    """Put one table change back.

    A 409 says why not: later changes still stand, the row has moved, or the
    copies are gone. Outside the turn system, and safe beside a running turn
    only because the store takes one change at a time.
    """
    _require_tables()
    try:
        done = await tablestore.undo(change_id, by=identity.email)
    except Exception as exc:
        raise _table_error(exc) from exc
    try:
        # To the chat the change's card is in, whichever chat the person
        # pressed Undo from: that card is what has to stop offering it.
        await _log_edit(
            str(done.get("conversation_id") or ""),
            tables.UNDONE_KIND,
            id=change_id,
            summary=done["summary"],
            actor=identity.email,
        )
    except Exception:
        log.exception("could not log the undo of table change %s", change_id)
    return done


# --- public sites (docs/decisions/0032) -----------------------------------------
#
# The agent drafts and proposes (app/sites.py). Every change to what the
# public can see or do happens in one of these routes, on a person's click.

_PUBLISH_ID = re.compile(r"^[0-9a-f]{32}$")


def _require_sites() -> None:
    if not sitestore.enabled():
        raise HTTPException(404, "public sites are not set up here")
    if not sitestore.ready():
        raise HTTPException(503, "public sites could not be reached")


def _site_error(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, (tablestore.NotFoundError, tablestore.ConflictError)):
        return _table_error(exc)
    if isinstance(exc, tablesql.TableError):
        return HTTPException(400, str(exc))
    log.exception("a sites request failed", exc_info=exc)
    return HTTPException(503, "public sites could not be reached")


@app.get("/api/sites", dependencies=AUTHENTICATED)
async def sites_list() -> dict[str, Any]:
    """Every site. `off` when the feature is not configured; a store that
    should answer and does not is a 503, never an empty list."""
    if not sitestore.enabled():
        return {"state": "off", "sites": []}
    _require_sites()
    try:
        return {"state": "ready", "sites": await sites.overview()}
    except Exception as exc:
        raise _site_error(exc) from exc


@app.get("/api/sites/{name}", dependencies=AUTHENTICATED)
async def sites_read(name: str) -> dict[str, Any]:
    _require_sites()
    try:
        return await sites.detail(name)
    except Exception as exc:
        raise _site_error(exc) from exc


@app.post("/api/sites/{name}/preview")
async def sites_preview(
    name: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """A short-lived address showing the newest draft, for this page to frame.

    The draft is the agent's HTML, so it is never served from this app: the
    address is on the public app, which confines it (publicsite/pages.py).

    `allow` is a person pressing "Show preview", and names the draft they
    were shown (`draft` in the answer below). Without it, a draft whose
    statements nobody has seen run answers `needs_click` and no address:
    the page opens a site's preview by itself when the agent changes it.
    """
    _require_sites()
    try:
        body = await request.json()
    except ValueError:
        body = {}
    allow = body.get("allow") if isinstance(body, dict) else ""
    allow = allow if isinstance(allow, str) and len(allow) <= 64 else ""  # noqa: PLR2004 - a hash
    try:
        minted = await sitestore.mint_preview(name, by=identity.email, allow=allow)
    except Exception as exc:
        raise _site_error(exc) from exc
    if minted.get("needs_click"):
        return {
            "needs_click": True,
            "reads": minted["reads"],
            "draft": minted.get("draft") or "",
        }
    return {"url": minted["url"], "expires_at": minted["expires_at"].isoformat()}


@app.post("/api/sites/{name}/proposals")
async def sites_propose(
    name: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """A person asking to publish the newest draft, from the site's page.

    It makes the same request the agent's tool makes and shows the same
    review, so there is one way to publish and it always shows the SQL.
    """
    _require_sites()
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "expected a JSON object")
    emails = body.get("emails")
    try:
        draft = await sitestore.version(name)
        asked = await sitestore.propose(
            name,
            draft["n"] if draft else 0,
            audience=str(body.get("audience") or "link"),
            emails=[str(e) for e in emails] if isinstance(emails, list) else [],
            by=identity.email,
        )
        return await sites.proposal_view(asked["publish_id"])
    except Exception as exc:
        raise _site_error(exc) from exc


@app.get("/api/site-proposals/{publish_id}", dependencies=AUTHENTICATED)
async def sites_proposal(publish_id: str) -> dict[str, Any]:
    """One request to publish, read from the store and not from the chat:
    what is shown is what approving would publish."""
    if not _PUBLISH_ID.match(publish_id):
        raise HTTPException(404, "no such request")
    _require_sites()
    try:
        return await sites.proposal_view(publish_id)
    except Exception as exc:
        raise _site_error(exc) from exc


@app.post("/api/site-proposals/{publish_id}")
async def sites_decide(
    publish_id: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """Publish what a request asks for, or turn it down.

    THIS is the publish. No model turn follows it and none is needed: the
    request is a row the store holds, claimed once, so two clicks or two
    people publish once and the second is told it was already decided (409).
    With a table change attached, that change runs first and is undone if
    the publish then fails. Any household member may decide.
    """
    if not _PUBLISH_ID.match(publish_id):
        raise HTTPException(404, "no such request")
    _require_sites()
    body = await request.json()
    decision = body.get("decision") if isinstance(body, dict) else None
    if decision not in ("publish", "reject"):
        raise HTTPException(400, "decision is publish or reject")
    try:
        if decision == "reject":
            asked = await sitestore.reject(publish_id, by=identity.email)
            done: dict[str, Any] = {"decision": "rejected"}
        else:
            result = await sitestore.approve(publish_id, by=identity.email)
            asked = await sitestore.proposal(publish_id)
            done = {
                "decision": "published",
                "address": result["site"]["address"],
                "version": result["site"]["published_version"],
                "change_id": (result["change"] or {}).get("id"),
            }
            change = result["change"]
    except Exception as exc:
        raise _site_error(exc) from exc
    conversation_id = str(asked.get("conversation_id") or "")
    try:
        if decision == "publish" and change is not None:
            # The table change has its own card and its own Undo.
            await _log_edit(
                conversation_id,
                tables.CHANGE_KIND,
                **json.loads(tables.change_event(change, by=identity.email)),
            )
        await _log_edit(
            conversation_id,
            sites.PUBLISHED_KIND if decision == "publish" else sites.REJECTED_KIND,
            publish_id=publish_id,
            site=asked["site"],
            actor=identity.email,
            actor_name=display_name_for(identity.email),
            **{k: v for k, v in done.items() if k != "decision"},
        )
    except Exception:
        log.exception("could not log the decision on publish request %s", publish_id)
    return {"publish_id": publish_id, "site": asked["site"], **done}


@app.post("/api/sites/{name}/unpublish")
async def sites_unpublish(name: str, identity: CurrentUser) -> dict[str, Any]:
    """Take a site down at once. Its address then answers as if it never
    existed. Publishing again is a new request."""
    _require_sites()
    try:
        site = await sitestore.unpublish(name)
    except Exception as exc:
        raise _site_error(exc) from exc
    log.info("site %s unpublished by %s", name, identity.email)
    return {"site": site["name"], "state": site["state"]}


@app.post("/api/sites/{name}/restore")
async def sites_restore(
    name: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """An earlier version again, as a new draft. Publishes nothing."""
    _require_sites()
    body = await request.json()
    try:
        n = int(body.get("version")) if isinstance(body, dict) else 0
    except (TypeError, ValueError):
        n = 0
    try:
        saved = await sitestore.restore(name, n, by=identity.email)
    except Exception as exc:
        raise _site_error(exc) from exc
    return {"site": name, "version": saved["n"]}


@app.get("/api/kb/log", dependencies=AUTHENTICATED)
async def kb_log() -> dict[str, Any]:
    """Recent knowledge-base operations, with per-user attribution."""
    return {"entries": await kb.recent_log()}


@app.get("/api/kb/files", dependencies=AUTHENTICATED)
async def kb_files() -> dict[str, Any]:
    """List markdown files in the KB workspace (single SQL query).

    `files` is every one, which is what a link in chat is checked against.
    `tree` is what the left pane draws, in two lists: `wiki`, the files under
    `wiki/`, whose folders are the pane's top level, and `outside`, anything
    else at the top of the workspace, shown in a muted group below. Left out
    of both are the files under `skills/` and `retired-skills/`, which are
    read in the Skills view (the amendment in docs/decisions/0018), and
    `AGENT_GUIDE.md`, which has its own button. Split here and not in the page
    so a test can say that every path has exactly one of those four places
    (`kbview.place`; the amendment in docs/decisions/0016).
    """
    files = await kb.sql_list_files()
    return {
        "files": files,
        "tree": kbview.tree_files(files),
        "icons": await _dir_icons(),
    }


async def _dir_icons() -> dict[str, str] | None:
    """Each folder's icon name, or None when the specs could not be read.

    An icon is decoration: a listing that arrived must not be thrown away
    because the second query did not. None rather than `{}` so the two are
    not the same answer; the page draws plain folders for either.
    """
    try:
        return kbview.dir_icons(await kb.sql_list_view_specs())
    except Exception:
        log.exception("could not read the folders' icons")
        return None


_ICON_ERRORS = {
    kb.ICON_REFUSED: 400,
    kb.ICON_NO_FOLDER: 404,
    kb.ICON_UNREADABLE: 409,
    kb.ICON_RACED: 409,
    kb.ICON_UNAVAILABLE: 503,
}
_ICON_DETAILS = {
    kb.ICON_NO_FOLDER: "no such folder",
    kb.ICON_UNREADABLE: (
        "this folder's VIEW.md has a view the app cannot read, so there is "
        "nowhere safe to put an icon - ask the agent to repair it"
    ),
    kb.ICON_RACED: "the folder's view changed just now - try again",
    kb.ICON_UNAVAILABLE: "the wiki could not be reached",
}


@app.put("/api/kb/icon", dependencies=AUTHENTICATED)
async def kb_icon(request: Request) -> dict[str, Any]:
    """Set or clear one folder's icon, picked from the page.

    `{path, icon}`: `icon` is a name in the vendored set (`app/icons.py`) or
    null to clear. Outside the turn system like a ticked checkbox - no
    savepoint, works while the agent is working - and it changes one key of
    the folder's `VIEW.md` in place, so no other key can be lost
    (`kb.set_dir_icon`). The name is checked here against the set; the path
    is resolved and checked for containment there.
    """
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "expected an object")
    path = body.get("path")
    if not isinstance(path, str):
        raise HTTPException(400, "path must be text")
    raw = body.get("icon")
    icon: str | None = None
    if raw is not None:
        # A name only: `clean` also reads a number as its digits, which is
        # for a spec the store rewrote, not for a request.
        icon = icons.clean(raw) if isinstance(raw, str) else None
        if icon is None:
            raise HTTPException(400, "not the name of an icon")
    result = await kb.set_dir_icon(path, icon)
    if result.status != kb.ICON_OK:
        raise HTTPException(
            _ICON_ERRORS[result.status],
            result.reason or _ICON_DETAILS[result.status],
        )
    return {"path": result.path, "icon": icon}


@app.get("/api/kb/file", dependencies=AUTHENTICATED)
async def kb_file(path: str) -> dict[str, Any]:
    """Return raw markdown for a KB file, plus its frontmatter (one query).

    `fields` is additive and comes off the row the body was already read from.
    It is what lets a file opened by deep link draw the header its directory
    asked for - without it the renderer knows only that it has no value, which
    is indistinguishable from the value being empty, and it would print the
    spec's "nobody filled this in" label over data it was never given.
    """
    doc = await kb.sql_read_document(path)
    if doc is None:
        raise HTTPException(404, "not found")
    return {"path": path, "content": doc["body"] or "", "fields": doc["fields"]}


@app.patch("/api/kb/checkbox", dependencies=AUTHENTICATED)
async def kb_checkbox(request: Request) -> dict[str, Any]:
    """Flip one GFM task-list checkbox in place, ticked from the rendered page.

    Deliberately outside the turn/savepoint system - see `kb.toggle_checkbox`.
    `index` is the checkbox's 0-based position in document order, the same
    order the browser counted its rendered `<input>` elements in.
    """
    body = await request.json()
    path = str(body.get("path") or "")
    try:
        index = int(body["index"])
    except (KeyError, TypeError, ValueError) as err:
        raise HTTPException(400, "index must be an integer") from err
    # In a thread, as every other read and write of the mount from a route is.
    content = await asyncio.to_thread(
        kb.toggle_checkbox, path, index, checked=bool(body.get("checked"))
    )
    if content is None:
        raise HTTPException(404, "checkbox not found")
    return {"path": path, "content": content}


@app.get("/api/kb/source", dependencies=AUTHENTICATED)
async def kb_source(path: str) -> dict[str, Any]:
    """A file's body as the editor should start from it, and that body's hash.

    Separate from `/api/kb/file` because that one reads by SQL and this one
    reads the mount - see `kb.read_kb_source` for why the editor's text and
    the save's comparison have to come from the reader the write itself uses.
    """
    refusal = kb.edit_refusal(path)
    if refusal:
        raise HTTPException(403, refusal)
    source = await asyncio.to_thread(kb.read_kb_source, path)
    if source is None:
        raise HTTPException(404, "not found")
    return {"path": path, **source}


def _edit_error(result: kb.EditResult, conflict: str) -> HTTPException:
    if result.status == kb.EDIT_CONFLICT:
        return HTTPException(409, conflict)
    if result.status == kb.EDIT_REFUSED:
        return HTTPException(400, result.reason)
    return HTTPException(404, "not found")


async def _log_edit(conversation_id: str, kind: str, **payload: object) -> None:
    """Append a hand-edit event to the conversation it was made beside.

    Standalone, with no turn id: the edit did not happen in a turn, and the
    client must not mistake it for part of one. An edit made beside a chat
    nothing has been said in yet is what saves that chat: its row is only
    written once something happens in it.
    """
    if not conversation_id or not _TURN_ID.match(conversation_id):
        return
    conv = await conversations.get_or_load(conversation_id)
    actor = str(payload.get("actor") or "") or None
    await _ensure_saved(conv, actor or "")
    conv.append(kind, interact.json_event(**payload), actor=actor)


@app.put("/api/kb/file")
async def kb_file_save(request: Request, identity: CurrentUser) -> dict[str, Any]:
    """Save a hand edit to one page's body, and put the diff in the chat.

    Outside the turn system on purpose, like `kb_checkbox`: no
    `Registry.begin`, so it works while the agent is working, and therefore no
    savepoint either - one taken mid-turn would capture the agent's
    half-written files. `base_sha` does the work of both (a page that moved
    underneath the editor is a 409, not an overwrite), and the undo is per
    edit (`kb_edit_undo`). See docs/decisions/0026.
    """
    body = await request.json()
    path = str(body.get("path") or "")
    new_body = body.get("body")
    if not isinstance(new_body, str):
        raise HTTPException(400, "body must be a string")
    result = await asyncio.to_thread(
        kb.write_kb_body, path, new_body, str(body.get("base_sha") or "")
    )
    if result.status == kb.EDIT_UNCHANGED:
        return {"path": path, "sha": kb.body_sha(new_body), "edit_id": None}
    if result.status != kb.EDIT_SAVED:
        raise _edit_error(
            result,
            "this page changed while you were editing it - "
            "copy your text, reload the page, and try again",
        )

    edit_id = uuid.uuid4().hex
    undoable = await asyncio.to_thread(
        kb.save_edit_undo, edit_id, path, result.before, result.after, identity.email
    )
    try:
        await _log_edit(
            str(body.get("conversation_id") or ""),
            EDIT_KIND,
            edit_id=edit_id,
            path=path,
            actor=identity.email,
            undoable=undoable,
            **kb.body_diff(result.before, result.after, path),
        )
    except Exception:
        # The page is saved. Losing the card must not report that as a failure.
        log.exception("could not log hand edit %s to its conversation", edit_id)
    # A hand edit moves modified_at like any write, so its chunks go invisible
    # to search until this pass runs - the same reason a revert reindexes.
    spawn(search.reindex(), name="reindex")
    return {"path": path, "sha": kb.body_sha(result.after), "edit_id": edit_id}


@app.post("/api/kb/edits/{edit_id}/undo")
async def kb_edit_undo(
    edit_id: str, request: Request, identity: CurrentUser
) -> dict[str, Any]:
    """Put back the body one hand edit replaced.

    Only that file, and only if it still holds what the edit wrote: a page
    changed again since is a 409. Files no signal bead - a person undoing
    their own typo is not evidence about the agent.
    """
    result, path = await asyncio.to_thread(kb.undo_kb_edit, edit_id)
    if result.status == kb.EDIT_UNCHANGED:
        return {"path": path, "undone": edit_id}
    if result.status != kb.EDIT_SAVED:
        raise _edit_error(
            result, "this page has changed since that edit, so it cannot be undone"
        )
    body = await request.json() if await request.body() else {}
    try:
        await _log_edit(
            str(body.get("conversation_id") or ""),
            EDIT_UNDONE_KIND,
            edit_id=edit_id,
            path=path,
            actor=identity.email,
        )
    except Exception:
        log.exception("could not log the undo of hand edit %s", edit_id)
    spawn(search.reindex(), name="reindex")
    return {"path": path, "undone": edit_id}


def _spec_payload(
    raw: object, source: str | None
) -> tuple[kbview.View, dict[str, Any]]:
    """Normalise a spec into the shape both view routes return.

    `view` and `page` are always usable objects, never null. A directory with
    no `VIEW.md` gets the defaults rather than a null the client would have to
    branch on - the *absence* is reported by `view_source_path`, which is the
    only thing that actually differs, and is what lets the UI say "this
    directory has no view yet" without pretending it cannot render one.
    """
    view, page, warnings = kbview.normalise(raw)
    return view, {
        "view": asdict(view),
        "page": asdict(page),
        "view_source_path": source,
        "view_error": None,
        "warnings": warnings,
    }


@app.get("/api/kb/dir", dependencies=AUTHENTICATED)
async def kb_dir(path: str = "") -> dict[str, Any]:
    """A directory rendered as an index: its guide, its spec, its entries.

    One query. `GUIDE.md` and `VIEW.md` are children of this directory like
    any other file, so both arrive in the same result set that carries the
    entries - there is nothing extra to fetch.

    A bad spec never costs the reader the page: `kbview.normalise` degrades to
    the default view and reports what it could not use, so the failure mode of
    an agent writing nonsense is a warning above a plain list.
    """
    dir_path = path.strip("/")
    children = await kb.sql_list_children(dir_path)
    if not children and dir_path and not await kb.sql_dir_exists(dir_path):
        raise HTTPException(404, "not found")

    files = [c for c in children if c.get("filetype") == "file"]
    by_name = {c["filename"]: c for c in files}

    spec_row = by_name.get(kbview.SPEC_FILE)
    view, payload = _spec_payload(
        spec_row["headers"] if spec_row else None,
        spec_row["path"] if spec_row else None,
    )

    guide_row = by_name.get(kbview.GUIDE_FILE)
    entries = kbview.build_entries(
        [c for c in files if kbview.is_entry(c["filename"])], view
    )

    # Subdirectories are listed even though the tree already has them, and the
    # duplication is the lesser problem. Without them a directory whose only
    # children are folders renders as "Nothing here yet." over a `recipes/`
    # that plainly exists - which is the same lie as a filter, arrived at by
    # omission rather than by design.
    # With one exception, and only at the workspace root: `skills/` and
    # `retired-skills/` are read in the Skills view, which lists every file
    # in them (`kbview.listed_dirs`, and the amendment in ADR 0018).
    dirs = kbview.listed_dirs(
        dir_path,
        [
            {"path": c["path"], "name": c["filename"]}
            for c in children
            if c.get("filetype") == kb.DIRECTORY_FILETYPE
            and not c["filename"].startswith(".")
        ],
    )

    return {
        "path": dir_path,
        "guide": (
            {"path": guide_row["path"], "content": guide_row["body"] or ""}
            if guide_row
            else None
        ),
        **payload,
        "dirs": sorted(dirs, key=lambda d: d["name"]),
        "groups": [asdict(g) for g in kbview.build_groups(entries, view)],
    }


@app.get("/api/kb/spec", dependencies=AUTHENTICATED)
async def kb_spec(path: str = "") -> dict[str, Any]:
    """Just one directory's spec, for rendering a *file* at that level.

    Deliberately not a `page` key bolted onto `/api/kb/file`: that would put a
    second lookup on every tree click, which is the per-click cost ADR 0016
    split `_PATHS_CTE` to remove. This is one row by path, and the client
    caches it per directory.
    """
    dir_path = path.strip("/")
    source = f"{dir_path}/{kbview.SPEC_FILE}" if dir_path else kbview.SPEC_FILE
    raw = await kb.sql_read_headers(source)
    return _spec_payload(raw, source if raw is not None else None)[1]


@app.get("/api/kb/search", dependencies=AUTHENTICATED)
async def kb_search(q: str, limit: int = 8) -> dict[str, Any]:
    """Ranked passages for the wiki viewer's search box - see app/search.py.

    Same fusion query the agent's `mcp__wiki__search` tool calls, plain JSON
    rather than the rendered text block. A blank query returns no results
    rather than erroring: the UI can call this on every keystroke without a
    special case for an empty box.
    """
    if not q.strip():
        return {"query": q, "state": search.status()["state"], "hits": []}
    hits = await search.search(q, limit)
    return {
        "query": q,
        "state": search.status()["state"],
        "hits": [
            {
                "path": h.path,
                "heading": h.heading,
                "snippet": h.snippet,
                "score": h.score,
            }
            for h in hits
        ],
    }


@app.get("/api/uploads/{turn_id}/{name}")
async def uploaded_file(turn_id: str, name: str, identity: CurrentUser) -> FileResponse:
    """Serve back an attachment's bytes, for the centre pane.

    Ownership is proven by the path, not by looking up the Turn: the slug
    comes from the verified Identity and never appears in the URL, so there is
    no input by which a caller can name another user's directory. A
    `turn.user_email` check would prove the same fact more weakly, and would
    404 a perfectly valid file once the in-process Registry evicts it (bounded
    to 200 turns, oldest-finished first).

    `turn_id` is checked against the shape `Registry` actually stamps BEFORE
    any path is built from it - `resolve_upload_path`'s containment check
    passes for any `turn_id`, since the escape would have already happened one
    directory up, in `uploads_dir_for`. Only `uploads/` is servable, never
    arbitrary scratch: scratch also holds the bead ledger and everything the
    agent fetched from the web, on a volume with no savepoint.
    """
    if not _TURN_ID.fullmatch(turn_id):
        raise HTTPException(404, "no such attachment")
    path = kb.upload_path_for_read(identity.slug, turn_id, name)
    if path is None or not path.is_file():
        raise HTTPException(404, "no such attachment")

    media_type, inline = _upload_media_type(path.name)
    disposition = "inline" if inline else "attachment"
    # safe_upload_name only strips non-printable characters, not quotes or
    # backslashes - both are escaped here so a crafted filename cannot break
    # out of the quoted-string and inject a header.
    safe_name = path.name.replace("\\", "\\\\").replace('"', '\\"')
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'{disposition}; filename="{safe_name}"',
    }
    return FileResponse(path, media_type=media_type, headers=headers)


def _sse_escape(text: str) -> str:
    """SSE data lines cannot contain raw newlines."""
    return text.replace("\r\n", "\n").replace("\n", "\\n")


@app.get("/", dependencies=AUTHENTICATED)
@app.get("/kb", dependencies=AUTHENTICATED)
@app.get("/kb/{path:path}", dependencies=AUTHENTICATED)
@app.get("/c/{conversation_id}", dependencies=AUTHENTICATED)
@app.get("/1on1", dependencies=AUTHENTICATED)
@app.get("/sites", dependencies=AUTHENTICATED)
@app.get("/sites/{site_name}", dependencies=AUTHENTICATED)
@app.get("/tables", dependencies=AUTHENTICATED)
@app.get("/tables/{table_name}", dependencies=AUTHENTICATED)
@app.get("/tables/{table_name}/{row_id}", dependencies=AUTHENTICATED)
@app.get("/tasks", dependencies=AUTHENTICATED)
@app.get("/tasks/{task_id}", dependencies=AUTHENTICATED)
@app.get("/schedules", dependencies=AUTHENTICATED)
@app.get("/schedules/{schedule_id}", dependencies=AUTHENTICATED)
@app.get("/costs", dependencies=AUTHENTICATED)
@app.get("/skills", dependencies=AUTHENTICATED)
@app.get("/skills/{skill_name}", dependencies=AUTHENTICATED)
@app.get("/skills/{skill_name}/{file_path:path}", dependencies=AUTHENTICATED)
async def index() -> HTMLResponse:
    """The merged tree/renderer/chat page, at every URL that used to be two.

    `/` was unauthenticated when it was an empty shell whose every fetch was
    authenticated anyway - that stopped being harmless once `/` became the
    wiki itself, since an open shell that 403s its own tree fetch is a worse
    experience than the Access login redirect it now gets instead. `fly.toml`
    probes `/healthz`, not this route.

    `/kb/{path:path}` still takes no `path` argument: the server has nothing
    to do with it, and the client reads `location.pathname` to pick the
    initial centre pane. Serving the same document rather than redirecting
    means a copied URL is the URL you land on. `/c/{conversation_id}` is the
    same trick for the conversation the chat pane opens - see
    docs/decisions/0017. `/1on1` is where the weekly calendar reminder
    points: the client opens the questions folder and offers a button that
    starts the conversation. Opening it sends nothing. `/tasks` and
    `/tasks/{task_id}` open the Tasks view, read-only (docs/decisions/0024),
    and `/skills` and `/skills/{skill_name}` the Skills view beside it (the
    amendment in docs/decisions/0008); `/skills/{skill_name}/{file_path}` is
    one file of a skill, read in that view.

    `Cache-Control: no-cache` forces revalidation on every load rather than
    disabling caching outright - `ETag`/`Last-Modified` still short-circuit to
    a cheap 304. Neither `FileResponse` nor `StaticFiles` (below) sets this by
    default, so a browser falls back to a heuristic freshness window and can
    keep serving a pre-deploy copy of this page indefinitely.
    """
    return HTMLResponse(_stamped_index(), headers={"Cache-Control": "no-cache"})


# `data-icon-set` names the icon file the page fetches when a folder has an
# icon or the picker opens (the icons amendment in docs/decisions/0018). It is
# stamped like a script so that URL can be kept by the browser for good.
_STAMPED = re.compile(
    r'(href|src)="(/static/[^"?]+\.(?:css|js))"'
    r'|(data-icon-set)="(/static/[^"?]+\.json)"'
)
_stamp_cache: dict[str, tuple[tuple[int, int], str]] = {}


def _asset_stamp(url_path: str) -> str:
    """A short hash of one static file's bytes, remembered until it changes."""
    path = STATIC_DIR / url_path.removeprefix("/static/")
    try:
        stat = path.stat()
        key = (stat.st_mtime_ns, stat.st_size)
        cached = _stamp_cache.get(url_path)
        if cached and cached[0] == key:
            return cached[1]
        stamp = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    except OSError:
        return ""
    _stamp_cache[url_path] = (key, stamp)
    return stamp


def _stamped_index() -> str:
    """`index.html` with `?v=<hash>` on each script and stylesheet it loads.

    `no-cache` (below) is a request to whoever holds a copy, and it was not
    enough: after a deploy Chrome on a phone showed the new page with the
    previous stylesheet and script out of its own HTTP cache, so a button the
    page had just gained was unstyled and did nothing. The page itself was
    fresh, so the URLs it names are where a deploy can force the issue - a
    changed file has a URL nothing has seen before.
    """

    def stamp(match: re.Match[str]) -> str:
        attr = match.group(1) or match.group(3)
        url_path = match.group(2) or match.group(4)
        version = _asset_stamp(url_path)
        return f'{attr}="{url_path}?v={version}"' if version else match.group(0)

    return _STAMPED.sub(stamp, (STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/sw.js")
async def service_worker() -> FileResponse:
    """Served at the origin root rather than /static/sw.js.

    A service worker's default scope is the directory it's served from - a
    file under /static/ would only ever control /static/*, not / or /kb/*,
    without a `Service-Worker-Allowed` header. Serving it here instead lets
    it cover every route this app has for free. No `dependencies=AUTHENTICATED`,
    matching the `/static` mount below: registration must work before, or
    without, a Cloudflare Access session.
    """
    response = FileResponse(STATIC_DIR / "sw.js")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Content-Type"] = "application/javascript"
    return response


# One year, and never revalidated: only ever sent for a URL that names the
# bytes it returns.
_KEEP_FOR_GOOD = "public, max-age=31536000, immutable"
_icon_set_gzip: tuple[str, bytes] | None = None


def _icon_set_gzipped(stamp: str, raw: bytes) -> bytes:
    global _icon_set_gzip  # noqa: PLW0603 - one compressed copy per process
    if _icon_set_gzip is None or _icon_set_gzip[0] != stamp:
        _icon_set_gzip = (stamp, gzip.compress(raw, compresslevel=6))
    return _icon_set_gzip[1]


@app.get(icons.ICON_SET_URL)
async def icon_set(request: Request, v: str = "") -> Response:
    """The vendored icon set, which is the one static file a browser may keep.

    It is 2.8 MB and never changes between releases of the set, so the two
    things `/static` does for every other file are wrong for it. Revalidating
    on every load is a round trip for nothing, and the service worker's shell
    cache is no place for it. The page asks for it by `?v=<hash of the file>`
    (`_stamped_index`); a request whose `v` is that hash is answered
    `immutable`, because that URL can never mean other bytes. Any other
    request - no `v`, or the `v` of an older file - gets `no-cache` like the
    rest of `/static`, so a stale page cannot pin today's file under
    yesterday's name. Compressed here because nothing in this app otherwise
    compresses, and the file shrinks to under a third.

    Declared before the `/static` mount so it answers first. Unauthenticated,
    as that mount is: it is a public icon set.
    """
    stamp = _asset_stamp(icons.ICON_SET_URL)
    if not stamp:
        raise HTTPException(404, "not found")
    headers = {
        "Cache-Control": _KEEP_FOR_GOOD if v == stamp else "no-cache",
        "ETag": f'"{stamp}"',
        "Vary": "Accept-Encoding",
    }
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    raw = await asyncio.to_thread(icons.ICON_SET_PATH.read_bytes)
    if "gzip" in request.headers.get("accept-encoding", "").lower():
        raw = await asyncio.to_thread(_icon_set_gzipped, stamp, raw)
        headers["Content-Encoding"] = "gzip"
    return Response(raw, media_type="application/json", headers=headers)


class _RevalidatingStaticFiles(StaticFiles):
    """Same gap as `index()` above, for every file under `/static/*`.

    No file here is renamed by its contents (ADR 0016), so `/static/app.js`
    is the same path across a deploy, and `no-cache` (revalidate every time)
    is what keeps a browser's heuristic cache from deciding an old copy is
    still fresh. It proved not to be enough by itself, which is why the page
    also asks for its scripts and stylesheet with `?v=<hash>`
    (`_stamped_index`); this header still covers everything the page does
    not name that way.
    """

    def file_response(
        self,
        full_path: PathLike,
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", _RevalidatingStaticFiles(directory=STATIC_DIR), name="static")

# The MCP surface, for a machine caller rather than a browser. Mounted rather
# than routed, because it is a whole ASGI app - which is also why it carries its
# own authentication: a mount does not run this app's dependencies, so the
# `dependencies=AUTHENTICATED` used everywhere above would silently never fire
# here. See app/mcp_server.py and docs/decisions/0014-the-machine-is-a-caller.md.
#
# /mcp/chat is a second server, for a chat held in another Claude app
# (app/mcp_chat.py), and is mounted FIRST: mounts match by prefix in order,
# and /mcp would otherwise take its requests and answer 404.
app.mount("/mcp/chat", mcp_chat.asgi_app(), name="mcp-chat")
app.mount("/mcp", mcp_server.asgi_app(), name="mcp")
