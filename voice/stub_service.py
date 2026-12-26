"""A stand-in for the household voice service, for building the Voice tab.

It speaks the wire contract in `docs/decisions/0028` and nothing else: there
is no speech model here. It accepts audio chunks, counts and discards them,
and answers with a fixed script, so the same recording always produces the
same transcript and a browser check can assert on it. It is not in the image
(the Dockerfile copies `app/`, not this) and never runs in production.

    .venv/bin/python -m voice.stub_service --origin http://localhost:8080

The pairing code it prints is what the Voice tab asks for.

What it does implement is the part of the contract that is about not losing
or duplicating anything, because that is what the page has to be built
against: numbered chunks acknowledged once stored, a retransmission
acknowledged again and not counted twice, gaps recorded by the service's own
clock, an idempotent finish, and human edits kept apart from what the
machine said so that reprocessing cannot overwrite them.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import secrets
import struct
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.requests import Request

VERSION = "stub-1"

# One scripted line per SEGMENT_MS of received audio. `overlap` and
# `uncertain` are set on one line each so the page has both to draw.
SEGMENT_MS = 3000
SCRIPT: tuple[dict[str, Any], ...] = (
    {"speaker": "s1", "text": "So for the trip, I think we leave on the Friday."},
    {"speaker": "s2", "text": "Friday works, if we can find someone for the cat."},
    {"speaker": "s1", "text": "I can ask next door.", "overlap": True},
    {"speaker": "s2", "text": "Then the open question is the ferry or the bridge."},
    {
        "speaker": "s1",
        "text": "The ferry is slower but we would not need to drive at night.",
        "uncertain": True,
    },
    {"speaker": "s2", "text": "Let us decide once we have seen the prices."},
)

MODES = ("talk", "discussion")
BUILTIN_SPEAKERS = {
    "guest": "Guest",
    "unknown": "Unknown",
    "ignore": "Ignore",
}

MAX_CHUNK_BYTES = 1024 * 1024
MAX_TEXT_CHARS = 2000
MAX_NAME_CHARS = 80
MAX_PARTICIPANTS = 12
CHUNK_HEADER = struct.Struct(">II")  # seq, duration in ms

TOKEN_TTL_SECONDS = 12 * 3600
DEFAULT_AUDIO_HOURS = 24
MAX_AUDIO_HOURS = 24 * 7

# WebSocket close codes, in the application range.
WS_UNAUTHORISED = 4401
WS_NO_SESSION = 4404
WS_NOT_OPEN = 4409
WS_REPLACED = 4000
WS_BAD_FRAME = 4400


@dataclass
class Segment:
    id: str
    start_ms: int
    end_ms: int
    speaker: str
    full_text: str
    overlap: bool = False
    uncertain: bool = False
    rev: int = 0
    text: str = ""
    final: bool = False
    # What a person changed. Kept apart from the machine's fields, which is
    # what lets a later revision or the reprocess after Stop leave it alone.
    human: dict[str, str] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "rev": self.rev,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "text": self.human.get("text", self.text),
            "speaker": self.human.get("speaker", self.speaker),
            "profile_id": None,
            "similarity": None,
            "overlap": self.overlap,
            "uncertain": self.uncertain,
            "final": self.final,
            "edited": sorted(self.human),
        }


@dataclass
class Session:
    id: str
    mode: str
    conversation_id: str
    title: str
    participants: list[str]
    audio_hours: int
    created: float
    finalize_seconds: float
    next_seq: int = 0
    recorded_ms: int = 0
    received_bytes: int = 0
    formats: list[str] = field(default_factory=list)
    segments: list[Segment] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    speakers: dict[str, dict[str, Any]] = field(default_factory=dict)
    finished_at: float | None = None
    settled: bool = False
    socket: WebSocket | None = None
    _gap_opened: float | None = None

    def __post_init__(self) -> None:
        for key, label in BUILTIN_SPEAKERS.items():
            self.speakers[key] = {"label": label, "name": None, "kind": "builtin"}

    @property
    def state(self) -> str:
        if self.finished_at is None:
            return "open"
        if time.monotonic() < self.finished_at + self.finalize_seconds:
            return "processing"
        self._settle()
        return "ready"

    def _settle(self) -> None:
        # The stand-in for reprocessing the whole recording: every segment
        # becomes final, and nothing a person edited is touched.
        if self.settled:
            return
        self.settled = True
        for segment in self.segments:
            if not segment.final:
                segment.text = segment.full_text
                segment.final = True
                segment.rev += 1

    def segment(self, segment_id: str) -> Segment | None:
        return next((s for s in self.segments if s.id == segment_id), None)

    def _cluster(self, key: str) -> None:
        if key not in self.speakers:
            number = sum(1 for s in self.speakers.values() if s["kind"] == "cluster")
            self.speakers[key] = {
                "label": f"Speaker {number + 1}",
                "name": None,
                "kind": "cluster",
            }

    def accept(self, seq: int, duration_ms: int, size: int) -> list[Segment]:
        """Store one chunk and return the segments it revised."""
        self.next_seq = seq + 1
        self.received_bytes += size
        before = self.recorded_ms
        self.recorded_ms += duration_ms
        revised: list[Segment] = []
        first = before // SEGMENT_MS
        last = self.recorded_ms // SEGMENT_MS
        for index in range(first, last + 1):
            start = index * SEGMENT_MS
            middle = start + SEGMENT_MS // 2
            end = start + SEGMENT_MS
            if before < middle <= self.recorded_ms:
                revised.append(self._revise(index, final=False))
            if before < end <= self.recorded_ms:
                revised.append(self._revise(index, final=True))
        return revised

    def _revise(self, index: int, *, final: bool) -> Segment:
        segment_id = f"seg-{index:04d}"
        segment = self.segment(segment_id)
        if segment is None:
            line = SCRIPT[index % len(SCRIPT)]
            self._cluster(line["speaker"])
            segment = Segment(
                id=segment_id,
                start_ms=index * SEGMENT_MS,
                end_ms=(index + 1) * SEGMENT_MS,
                speaker=line["speaker"],
                full_text=line["text"],
                overlap=bool(line.get("overlap")),
                uncertain=bool(line.get("uncertain")),
            )
            self.segments.append(segment)
        words = segment.full_text.split()
        segment.text = (
            segment.full_text if final else " ".join(words[: len(words) // 2])
        )
        segment.final = final
        segment.rev += 1
        return segment

    def open_gap(self, reason: str) -> dict[str, Any] | None:
        if self._gap_opened is not None or self.finished_at is not None:
            return None
        self._gap_opened = time.monotonic()
        gap = {"at_ms": self.recorded_ms, "wall_ms": None, "reason": reason}
        self.gaps.append(gap)
        return gap

    def close_gap(self) -> dict[str, Any] | None:
        if self._gap_opened is None:
            return None
        gap = self.gaps[-1]
        gap["wall_ms"] = int((time.monotonic() - self._gap_opened) * 1000)
        self._gap_opened = None
        return gap

    def public(self) -> dict[str, Any]:
        state = self.state
        return {
            "session_id": self.id,
            "state": state,
            "mode": self.mode,
            "conversation_id": self.conversation_id,
            "title": self.title,
            "participants": self.participants,
            "retention": {"audio_hours": self.audio_hours},
            "expires_at": self.created + self.audio_hours * 3600,
            "next_seq": self.next_seq,
            "recorded_ms": self.recorded_ms,
            "gaps": self.gaps,
            "speakers": self.speakers,
            "segments": [s.public() for s in self.segments],
        }


def _error(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status)


async def _body(request: Request) -> dict[str, Any] | None:
    try:
        body = await request.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _clean(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    return value if 0 < len(value) <= limit else None


class Service:
    def __init__(
        self,
        *,
        origins: list[str],
        pairing_code: str | None = None,
        finalize_seconds: float = 1.0,
    ) -> None:
        self.pairing_code = pairing_code or f"{secrets.randbelow(10**6):06d}"
        self.finalize_seconds = finalize_seconds
        self.tokens: dict[str, float] = {}
        self.sessions: dict[str, Session] = {}
        self.app = Starlette(
            routes=[
                Route("/capabilities", self.capabilities),
                Route("/pair", self.pair, methods=["POST"]),
                Route("/sessions", self.create_session, methods=["POST"]),
                Route(
                    "/sessions/{session_id}",
                    self.session,
                    methods=["GET", "DELETE"],
                ),
                Route(
                    "/sessions/{session_id}/finish",
                    self.finish,
                    methods=["POST"],
                ),
                Route(
                    "/sessions/{session_id}/segments/{segment_id}",
                    self.patch_segment,
                    methods=["PATCH"],
                ),
                Route(
                    "/sessions/{session_id}/speakers",
                    self.add_speaker,
                    methods=["POST"],
                ),
                Route(
                    "/sessions/{session_id}/speakers/{key}",
                    self.patch_speaker,
                    methods=["PATCH"],
                ),
                WebSocketRoute("/sessions/{session_id}/stream", self.stream),
            ],
            middleware=[
                # The origin list is the point: a microphone endpoint that
                # answered any page would be one any page could drive.
                Middleware(
                    CORSMiddleware,
                    allow_origins=origins,
                    allow_methods=["GET", "POST", "PATCH", "DELETE"],
                    allow_headers=["Authorization", "Content-Type"],
                ),
            ],
        )
        self.origins = origins

    # -- authentication ----------------------------------------------------

    def _token_ok(self, token: object) -> bool:
        if not isinstance(token, str):
            return False
        expires = self.tokens.get(token)
        if expires is None:
            return False
        if time.time() >= expires:
            del self.tokens[token]
            return False
        return True

    def _authorised(self, request: Request) -> bool:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        return scheme.lower() == "bearer" and self._token_ok(token)

    def _guarded(self, request: Request) -> tuple[Session | None, JSONResponse | None]:
        if not self._authorised(request):
            return None, _error(401, "Not paired, or the pairing has expired.")
        session = self.sessions.get(request.path_params["session_id"])
        if session is None:
            return None, _error(404, "No such session.")
        return session, None

    # -- routes ------------------------------------------------------------

    async def capabilities(self, _request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "service": "memory-agent-voice",
                "version": VERSION,
                "stub": True,
                "modes": ["discussion"],
                "participation": ["passive"],
                "replay": False,
                "profiles": False,
            }
        )

    async def pair(self, request: Request) -> JSONResponse:
        body = await _body(request)
        code = body.get("code") if body else None
        if not isinstance(code, str) or not secrets.compare_digest(
            code.strip(), self.pairing_code
        ):
            return _error(403, "That pairing code is not the one this service shows.")
        token = secrets.token_urlsafe(32)
        expires = time.time() + TOKEN_TTL_SECONDS
        self.tokens[token] = expires
        return JSONResponse({"token": token, "expires_at": expires})

    async def create_session(self, request: Request) -> JSONResponse:
        if not self._authorised(request):
            return _error(401, "Not paired, or the pairing has expired.")
        body = await _body(request)
        if body is None:
            return _error(400, "Expected a JSON object.")
        mode = body.get("mode")
        if mode not in MODES:
            return _error(400, "mode must be talk or discussion.")
        conversation_id = _clean(body.get("conversation_id"), 200)
        if conversation_id is None:
            return _error(400, "conversation_id is required.")
        if body.get("consent") is not True:
            return _error(400, "Recording needs everyone's agreement first.")
        retention = body.get("retention")
        hours = (
            retention.get("audio_hours") if isinstance(retention, dict) else None
        ) or DEFAULT_AUDIO_HOURS
        if not isinstance(hours, int) or not 1 <= hours <= MAX_AUDIO_HOURS:
            return _error(400, f"audio_hours must be 1 to {MAX_AUDIO_HOURS}.")
        raw = body.get("participants") or []
        if not isinstance(raw, list) or len(raw) > MAX_PARTICIPANTS:
            return _error(400, f"At most {MAX_PARTICIPANTS} participants.")
        participants = [n for n in (_clean(p, MAX_NAME_CHARS) for p in raw) if n]
        session = Session(
            id=secrets.token_urlsafe(12),
            mode=mode,
            conversation_id=conversation_id,
            title=_clean(body.get("title"), MAX_NAME_CHARS) or "",
            participants=participants,
            audio_hours=hours,
            created=time.time(),
            finalize_seconds=self.finalize_seconds,
        )
        self.sessions[session.id] = session
        return JSONResponse(session.public(), status_code=201)

    async def session(self, request: Request) -> Response:
        session, refusal = self._guarded(request)
        if session is None:
            return refusal or _error(404, "No such session.")
        if request.method == "DELETE":
            del self.sessions[session.id]
            if session.socket is not None:
                with contextlib.suppress(RuntimeError):
                    await session.socket.close(WS_NO_SESSION)
            return Response(status_code=204)
        return JSONResponse(session.public())

    async def finish(self, request: Request) -> JSONResponse:
        session, refusal = self._guarded(request)
        if session is None:
            return refusal or _error(404, "No such session.")
        # Idempotent: a second finish reports the state and restarts nothing.
        if session.finished_at is None:
            session.close_gap()
            session.finished_at = time.monotonic()
        return JSONResponse(session.public())

    async def patch_segment(self, request: Request) -> JSONResponse:
        session, refusal = self._guarded(request)
        if session is None:
            return refusal or _error(404, "No such session.")
        segment = session.segment(request.path_params["segment_id"])
        if segment is None:
            return _error(404, "No such segment.")
        body = await _body(request)
        if body is None:
            return _error(400, "Expected a JSON object.")
        human = dict(segment.human)
        # `null` takes a correction back, so an undo leaves no "edited" mark.
        if "text" in body:
            if body["text"] is None:
                human.pop("text", None)
            else:
                text = _clean(body["text"], MAX_TEXT_CHARS)
                if text is None:
                    return _error(400, f"text must be 1 to {MAX_TEXT_CHARS} chars.")
                human["text"] = text
        if "speaker" in body:
            if body["speaker"] is None:
                human.pop("speaker", None)
            elif body["speaker"] not in session.speakers:
                return _error(400, "speaker is not one of this session's speakers.")
            else:
                human["speaker"] = body["speaker"]
        segment.human = human
        return JSONResponse(segment.public())

    async def add_speaker(self, request: Request) -> JSONResponse:
        session, refusal = self._guarded(request)
        if session is None:
            return refusal or _error(404, "No such session.")
        body = await _body(request)
        name = _clean(body.get("name") if body else None, MAX_NAME_CHARS)
        if name is None:
            return _error(400, f"name must be 1 to {MAX_NAME_CHARS} chars.")
        manual = sum(1 for s in session.speakers.values() if s["kind"] == "manual")
        key = f"m{manual + 1}"
        session.speakers[key] = {"label": name, "name": name, "kind": "manual"}
        return JSONResponse({"key": key, **session.speakers[key]}, status_code=201)

    async def patch_speaker(self, request: Request) -> JSONResponse:
        session, refusal = self._guarded(request)
        if session is None:
            return refusal or _error(404, "No such session.")
        key = request.path_params["key"]
        speaker = session.speakers.get(key)
        if speaker is None:
            return _error(404, "No such speaker.")
        if speaker["kind"] == "builtin":
            return _error(400, "Guest, Unknown and Ignore cannot be renamed.")
        body = await _body(request)
        if body is None or "name" not in body:
            return _error(400, "name is required (null clears it).")
        if body["name"] is None:
            speaker["name"] = None
        else:
            name = _clean(body["name"], MAX_NAME_CHARS)
            if name is None:
                return _error(400, f"name must be 1 to {MAX_NAME_CHARS} chars.")
            speaker["name"] = name
        return JSONResponse({"key": key, **speaker})

    # -- the stream --------------------------------------------------------

    async def stream(self, ws: WebSocket) -> None:
        # CORS does not cover a WebSocket: the browser sends it from any page
        # and only tells the server where from.
        if ws.headers.get("origin") not in self.origins:
            await ws.close(WS_UNAUTHORISED)
            return
        await ws.accept()
        # A browser cannot set headers on a WebSocket, and a token in the
        # URL ends up in logs. So the first message is the credential.
        try:
            hello = json.loads(await asyncio.wait_for(ws.receive_text(), 10))
        except (TimeoutError, ValueError, KeyError, WebSocketDisconnect):
            await _close(ws, WS_UNAUTHORISED)
            return
        if not isinstance(hello, dict) or not self._token_ok(hello.get("token")):
            await _close(ws, WS_UNAUTHORISED)
            return
        session = self.sessions.get(ws.path_params["session_id"])
        if session is None:
            await _close(ws, WS_NO_SESSION)
            return
        if session.finished_at is not None:
            await _close(ws, WS_NOT_OPEN)
            return
        if session.socket is not None:
            await _close(session.socket, WS_REPLACED)
        session.socket = ws
        await ws.send_json(
            {
                "type": "hello",
                "next_seq": session.next_seq,
                "recorded_ms": session.recorded_ms,
            }
        )
        try:
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if message.get("bytes") is not None:
                    if not await self._chunk(session, ws, message["bytes"]):
                        break
                elif message.get("text") is not None:
                    await self._control(session, ws, message["text"])
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            if session.socket is ws:
                session.socket = None
                # The stream went away without a pause: that is a gap, and
                # the service records it because the page may be gone.
                session.open_gap("connection")

    async def _chunk(self, session: Session, ws: WebSocket, frame: bytes) -> bool:
        if not CHUNK_HEADER.size <= len(frame) <= MAX_CHUNK_BYTES:
            await _close(ws, WS_BAD_FRAME)
            return False
        seq, duration_ms = CHUNK_HEADER.unpack_from(frame)
        if session.finished_at is not None:
            await _close(ws, WS_NOT_OPEN)
            return False
        if seq < session.next_seq:
            # A retransmission of something already stored: say so again,
            # count nothing.
            await ws.send_json({"type": "ack", "seq": seq, "duplicate": True})
            return True
        if seq > session.next_seq:
            await ws.send_json({"type": "nack", "expected": session.next_seq})
            return True
        closed = session.close_gap()
        if closed is not None:
            await ws.send_json({"type": "gap", "gap": closed})
        revised = session.accept(seq, duration_ms, len(frame) - CHUNK_HEADER.size)
        for segment in revised:
            await ws.send_json(
                {
                    "type": "segment",
                    "segment": segment.public(),
                    "speakers": session.speakers,
                }
            )
        # The ack is last, so it also means "everything this chunk changed
        # has been sent".
        await ws.send_json(
            {"type": "ack", "seq": seq, "recorded_ms": session.recorded_ms}
        )
        return True

    async def _control(self, session: Session, ws: WebSocket, text: str) -> None:
        try:
            message = json.loads(text)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        if kind == "format":
            mime = _clean(message.get("mime"), 100)
            if mime:
                session.formats.append(mime)
        elif kind == "pause":
            reason = message.get("reason")
            gap = session.open_gap("device" if reason == "device" else "paused")
            if gap is not None:
                await ws.send_json({"type": "gap", "gap": gap})
        elif kind == "resume":
            gap = session.close_gap()
            if gap is not None:
                await ws.send_json({"type": "gap", "gap": gap})


async def _close(ws: WebSocket, code: int) -> None:
    with contextlib.suppress(RuntimeError):
        await ws.close(code)


def create_app(**kwargs: Any) -> Starlette:
    return Service(**kwargs).app


def main(announce: Callable[[str], None] = print) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--origin",
        action="append",
        required=True,
        help="A page origin allowed to call this service. Repeatable.",
    )
    parser.add_argument("--code", help="Pairing code. Random when omitted.")
    args = parser.parse_args()
    service = Service(origins=args.origin, pairing_code=args.code)
    announce(f"Voice stub on http://{args.host}:{args.port}")
    announce(f"Pairing code: {service.pairing_code}")
    announce("Transcripts are scripted. No audio is kept.")
    uvicorn.run(service.app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
