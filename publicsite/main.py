"""The public sites app: routes.

    GET  /, /privacy                    what this service is; no sign-in
    GET  /<household>/<slug>            our wrapper page, or sign-in
    GET  /<household>/<slug>/frame      the page the household's agent wrote
    POST /<household>/<slug>/call       one approved statement, as the visitor
    GET  /preview/<household>/<token>   the same three for a draft, read-only,
         .../frame, POST .../call       for a household member; no sign-in
    GET  /auth/login, /auth/callback    Google
    POST /auth/logout
    GET  /healthz

Everything a visitor can cause ends in `db.call`, which is one of six
database functions as a role that can do nothing else. This file decides
who is asking and says no politely; it is not what keeps a household's data
in. See `pages.py` for what confines the agent's page.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)

from . import about, db, google, limits, pages, session
from .config import HANDLE, RESERVED, SLUG, config

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

log = logging.getLogger("publicsite")

STATIC = Path(__file__).parent / "static"
TOKEN = re.compile(r"[A-Za-z0-9_-]{20,80}")
STATEMENT = re.compile(r"[a-z][a-z0-9_]{0,39}")
NEXT = re.compile(r"/[a-z][a-z0-9-]{1,29}/[a-z0-9][a-z0-9-]{1,38}[a-z0-9]")
MAX_CALL_BYTES = 32_000
SIGNIN_SECONDS = 600
PAGE_HOLD_SECONDS = 30.0
HEALTH_TTL_SECONDS = 60.0
MAX_HELD_PAGES = 2000
# Per address, for requests that need no sign-in; per visitor, for calls.
OPEN_PER_MINUTE = 60
CALLS_PER_MINUTE = 240

_STATUS = {
    "not_found": 404,
    "sign_in": 401,
    "not_allowed": 403,
    "unknown_statement": 400,
    "preview_reads_only": 403,
    # The draft's statements changed after this preview was made.
    "preview_stale": 409,
    "too_large": 413,
    "rate_limited": 429,
    "failed": 422,
}

_held: dict[tuple[str, str, int], tuple[dict[str, Any], float]] = {}
_health: dict[str, Any] = {"at": 0.0, "api": None}


def _forget(response: Response, name: str) -> None:
    """Delete one of our cookies, with the attributes it was set with.

    Starlette's `delete_cookie` leaves `Secure` off unless told, and a
    browser ignores any `Set-Cookie` for a `__Host-` name without it, a
    deletion included: Sign out then left the session in place.
    """
    response.delete_cookie(
        name, path="/", secure=config.cookie_secure, httponly=True, samesite="lax"
    )


def _secure_names() -> tuple[str, str]:
    # `__Host-` makes the browser refuse the cookie unless it is Secure, for
    # this host alone and for every path: nothing on a sibling host can set it.
    prefix = "__Host-" if config.cookie_secure else ""
    return f"{prefix}site_session", f"{prefix}site_signin"


def _asset(name: str) -> tuple[bytes, str]:
    data = (STATIC / name).read_bytes()
    return data, hashlib.sha256(data).hexdigest()[:16]


_ASSETS = {name: _asset(name) for name in ("wrapper.js", "wrapper.css")}
_ASSET_TYPES = {"wrapper.js": "text/javascript", "wrapper.css": "text/css"}
ASSET_URLS = {
    "js": f"/static/wrapper.js?v={_ASSETS['wrapper.js'][1]}",
    "css": f"/static/wrapper.css?v={_ASSETS['wrapper.css'][1]}",
}


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    for problem in config.problems():
        log.error("configuration: %s", problem)
    yield
    await db.close()


app = FastAPI(lifespan=_lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def _headers(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """What every response carries, whatever route made it."""
    response = await call_next(request)
    headers = response.headers
    headers.setdefault("Content-Security-Policy", pages.wrapper_csp())
    headers.setdefault("Cache-Control", "no-store")
    headers["X-Content-Type-Options"] = "nosniff"
    headers["Referrer-Policy"] = "no-referrer"
    headers["Permissions-Policy"] = pages.PERMISSIONS
    headers["X-Robots-Tag"] = "noindex, nofollow"
    headers["Cross-Origin-Resource-Policy"] = "same-origin"
    if config.cookie_secure:
        headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


# --- small helpers -----------------------------------------------------------------


def _html(body: str, status: int = 200, *, csp: str | None = None) -> HTMLResponse:
    response = HTMLResponse(body, status_code=status)
    if csp:
        response.headers["Content-Security-Policy"] = csp
    return response


def _message(
    title: str,
    text: str,
    status: int,
    *,
    sign_out: bool = False,
    privacy: bool = False,
) -> Response:
    return _html(
        pages.message(
            title=title,
            text=text,
            assets=ASSET_URLS,
            sign_out=sign_out,
            privacy=privacy,
        ),
        status,
    )


def _not_found() -> Response:
    return _message(
        "Nothing here",
        "There is no page at this address, or it is no longer shared.",
        404,
    )


def _unavailable() -> Response:
    return _message(
        "Not available right now",
        "This page could not be reached. Try again in a minute.",
        503,
    )


def _address(request: Request) -> str:
    return request.headers.get("fly-client-ip") or (
        request.client.host if request.client else "unknown"
    )


def _who(request: Request) -> dict[str, Any] | None:
    """Who is signed in, from the session cookie; None if nobody."""
    who = session.read(
        config.session_secret,
        "session",
        request.cookies.get(_secure_names()[0]),
        max_age=config.session_days * 86400,
    )
    if who and all(isinstance(who.get(k), str) for k in ("sub", "email", "name")):
        return who
    return None


async def _visitor(handle: str, who: dict[str, Any]) -> int:
    """This person's id in one household's records.

    Asked of the database every time and never remembered here. An id held
    in this process outlives a restored database, where the same number can
    belong to someone else, and acting as another visitor is the one mistake
    this app must not make. The price is one small extra call per request.
    """
    visitor = await db.call(
        handle, "visitor_upsert", who["sub"], who["email"], who["name"]
    )
    if not isinstance(visitor, int):
        raise db.UnavailableError(handle)
    return visitor


def _safe_next(path: str) -> str:
    """Where sign-in returns to: a site's own address, or the front page.

    Never an address a request supplied in full, which would make this app a
    way to bounce someone to another site with our name on the link.
    """
    if NEXT.fullmatch(path) and path.split("/")[1] not in RESERVED:
        return path
    return "/"


def _same_origin(request: Request) -> bool:
    """A POST must come from one of our own pages.

    The session cookie is SameSite=Lax, which already keeps it off another
    site's POST. This is the second check, and the one a preview relies on,
    since a preview has no cookie.
    """
    return hmac.compare_digest(
        request.headers.get("origin", ""), _origin(config.public_url)
    )


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


async def _call_body(request: Request) -> tuple[str, dict[str, Any]] | None:
    raw = await request.body()
    if len(raw) > MAX_CALL_BYTES:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    name, args = data.get("name"), data.get("args", {})
    if not isinstance(name, str) or not STATEMENT.fullmatch(name):
        return None
    if not isinstance(args, dict):
        return None
    return name, args


def _answer(result: Any) -> JSONResponse:
    """A `site_api.run` result as a response the wrapper script reads."""
    if not isinstance(result, dict):
        return JSONResponse({"ok": False, "error": "failed"}, status_code=502)
    if result.get("ok"):
        return JSONResponse(result)
    error = str(result.get("error") or "failed")
    body: dict[str, Any] = {"ok": False, "error": error}
    if "state" in result:
        body["state"] = result["state"]
    return JSONResponse(body, status_code=_STATUS.get(error, 400))


def _frame(
    body: str, *, ancestors: tuple[str, ...] = (), status: int = 200
) -> Response:
    return _html(body, status, csp=pages.frame_csp(ancestors))


def _is_frame_load(request: Request) -> bool:
    """Whether the browser says this is a frame being filled.

    A browser that sends no such header is let through; the response's own
    sandbox header confines the page either way.
    """
    return request.headers.get("sec-fetch-dest", "iframe") == "iframe"


# --- plain routes ------------------------------------------------------------------


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    """Unauthenticated, and says nothing that names a household."""
    now = time.monotonic()
    if _health["api"] is None or now - _health["at"] > HEALTH_TTL_SECONDS:
        _health["at"] = now
        try:
            _health["api"] = await asyncio.wait_for(db.versions(), 10.0)
        except TimeoutError:
            _health["api"] = {"ready": 0, "mismatched": 0, "unreachable": -1}
    return {
        "ok": True,
        "configured": not config.problems(),
        "commit": config.commit,
        "households": len(config.databases),
        "api_version": db.API_VERSION,
        "api": _health["api"],
    }


@app.get("/robots.txt")
async def robots() -> PlainTextResponse:
    # The two pages about the service may be fetched: Google checks the
    # addresses on a consent screen. Nothing here is to be listed in a
    # search either way (X-Robots-Tag).
    return PlainTextResponse(
        "User-agent: *\nAllow: /$\nAllow: /privacy$\nAllow: /static/\nDisallow: /\n"
    )


@app.get("/static/{name}")
async def static(name: str, v: str = "") -> Response:
    if name not in _ASSETS:
        return _not_found()
    data, digest = _ASSETS[name]
    cache = "public, max-age=31536000, immutable" if v == digest else "no-cache"
    return Response(
        data, media_type=_ASSET_TYPES[name], headers={"Cache-Control": cache}
    )


# HEAD as well: link checkers ask with it, and these two are linked to from
# outside. Neither needs a database, a sign-in or a complete configuration.
@app.api_route("/", methods=["GET", "HEAD"])
async def root() -> Response:
    return _html(
        about.home(
            service=config.service_name,
            contact=config.contact_email,
            assets=ASSET_URLS,
        )
    )


@app.api_route("/privacy", methods=["GET", "HEAD"])
async def privacy() -> Response:
    return _html(
        about.privacy(
            service=config.service_name,
            contact=config.contact_email,
            session_days=config.session_days,
            signin_minutes=SIGNIN_SECONDS // 60,
            cookies=_secure_names(),
            assets=ASSET_URLS,
        )
    )


# --- sign-in -----------------------------------------------------------------------


@app.get("/auth/login")
async def login(request: Request, next: str = "/") -> Response:  # noqa: A002 - the query's name
    if not limits.allow(f"open:{_address(request)}", OPEN_PER_MINUTE, 60):
        return _message("Slow down", "Too many requests. Try again shortly.", 429)
    if config.problems():
        return _unavailable()
    url, remembered = google.begin()
    remembered["next"] = _safe_next(next)
    response = RedirectResponse(url, status_code=303)
    response.set_cookie(
        _secure_names()[1],
        session.sign(config.session_secret, "signin", remembered),
        max_age=SIGNIN_SECONDS,
        httponly=True,
        secure=config.cookie_secure,
        samesite="lax",
        path="/",
    )
    return response


@app.get("/auth/callback")
async def callback(request: Request, code: str = "", state: str = "") -> Response:
    names = _secure_names()
    remembered = session.read(
        config.session_secret,
        "signin",
        request.cookies.get(names[1]),
        max_age=SIGNIN_SECONDS,
    )
    failed = _message(
        "That sign-in did not complete",
        "Go back to the page you were opening and try again.",
        400,
        privacy=True,
    )
    _forget(failed, names[1])
    if (
        not remembered
        or not code
        or not all(
            isinstance(remembered.get(k), str)
            for k in ("state", "nonce", "verifier", "next")
        )
        or not hmac.compare_digest(state, remembered["state"])
    ):
        return failed
    try:
        who = await google.finish(code, remembered)
    except google.SignInError as exc:
        log.warning("sign-in refused: %s", exc)
        return failed
    response = RedirectResponse(_safe_next(remembered["next"]), status_code=303)
    _forget(response, names[1])
    response.set_cookie(
        names[0],
        session.sign(config.session_secret, "session", who),
        max_age=config.session_days * 86400,
        httponly=True,
        secure=config.cookie_secure,
        samesite="lax",
        path="/",
    )
    return response


@app.post("/auth/logout")
async def logout(request: Request) -> Response:
    if not _same_origin(request):
        return _message("Not signed out", "That request did not come from here.", 403)
    response = _message("Signed out", "You can close this tab.", 200, privacy=True)
    _forget(response, _secure_names()[0])
    return response


# --- a preview: a household member looking at a draft --------------------------------


async def _draft(handle: str, token: str) -> dict[str, Any] | None:
    if not HANDLE.fullmatch(handle) or not TOKEN.fullmatch(token):
        return None
    shown = await db.call(handle, "preview", token)
    if not isinstance(shown, dict) or not shown.get("ok"):
        return None
    out: dict[str, Any] = shown
    return out


@app.get("/preview/{handle}/{token}")
async def preview(handle: str, token: str) -> Response:
    try:
        shown = await _draft(handle, token)
    except db.UnknownHouseholdError:
        return _not_found()
    except db.UnavailableError:
        return _unavailable()
    if shown is None:
        return _message(
            "This preview has ended",
            "Previews last half an hour. Open the site again from your wiki.",
            404,
        )
    return _html(
        pages.wrapper(
            title=str(shown.get("title") or "Preview"),
            frame_src=f"/preview/{handle}/{token}/frame",
            call_url=f"/preview/{handle}/{token}/call",
            name="",
            preview=True,
            assets=ASSET_URLS,
        ),
        csp=pages.wrapper_csp(config.preview_ancestors),
    )


@app.get("/preview/{handle}/{token}/frame")
async def preview_frame(handle: str, token: str, request: Request) -> Response:
    ancestors = config.preview_ancestors
    if not _is_frame_load(request):
        return RedirectResponse(f"/preview/{handle}/{token}", status_code=303)
    try:
        shown = await _draft(handle, token)
    except (db.UnknownHouseholdError, db.UnavailableError):
        shown = None
    if shown is None:
        return _frame(
            pages.frame_message("This preview has ended."),
            ancestors=ancestors,
            status=404,
        )
    return _frame(
        pages.frame_document(
            str(shown.get("html") or ""),
            origin=_origin(config.public_url),
            me=shown.get("me") or {},
            statements=shown.get("statements") or [],
            preview=True,
        ),
        ancestors=ancestors,
    )


@app.post("/preview/{handle}/{token}/call")
async def preview_call(handle: str, token: str, request: Request) -> Response:
    if not _same_origin(request) or request.headers.get("x-site-call") != "1":
        return JSONResponse({"ok": False, "error": "not_allowed"}, status_code=403)
    if not limits.allow(f"preview:{token}", CALLS_PER_MINUTE, 60):
        return JSONResponse({"ok": False, "error": "rate_limited"}, status_code=429)
    body = await _call_body(request)
    if body is None:
        return JSONResponse({"ok": False, "error": "bad_request"}, status_code=400)
    try:
        shown = await _draft(handle, token)
        if shown is None:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        name, args = body
        result = await db.call(
            handle, "run", str(shown["slug"]), None, name, json.dumps(args), token
        )
    except db.UnknownHouseholdError:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    except db.UnavailableError:
        return JSONResponse({"ok": False, "error": "unavailable"}, status_code=503)
    return _answer(result)


# --- a published site ----------------------------------------------------------------


def _valid(handle: str, slug: str) -> bool:
    return bool(HANDLE.fullmatch(handle) and SLUG.fullmatch(slug))


def _hold(handle: str, slug: str, visitor: int, page: dict[str, Any]) -> None:
    """Keep a page just fetched for the frame request that follows it, so one
    visit is one `open` in the household's record, not two."""
    now = time.monotonic()
    for key in [k for k, (_p, at) in _held.items() if now - at > PAGE_HOLD_SECONDS]:
        _held.pop(key, None)
    if len(_held) < MAX_HELD_PAGES:
        _held[(handle, slug, visitor)] = (page, now)


def _take(handle: str, slug: str, visitor: int) -> dict[str, Any] | None:
    hit = _held.pop((handle, slug, visitor), None)
    if hit and time.monotonic() - hit[1] <= PAGE_HOLD_SECONDS:
        return hit[0]
    return None


async def _page(
    handle: str, slug: str, who: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """The published page for this person, and their visitor id."""
    visitor = await _visitor(handle, who)
    page = await db.call(handle, "page", slug, visitor)
    return visitor, page if isinstance(page, dict) else {"ok": False}


@app.get("/{handle}/{slug}")
async def site(handle: str, slug: str, request: Request) -> Response:
    if not _valid(handle, slug):
        return _not_found()
    if not limits.allow(f"open:{_address(request)}", OPEN_PER_MINUTE, 60):
        return _message("Slow down", "Too many requests. Try again shortly.", 429)
    try:
        found = await db.call(handle, "resolve", slug)
        if not isinstance(found, dict) or not found.get("ok"):
            return _not_found()
        who = _who(request)
        if who is None:
            return _html(
                pages.sign_in(
                    title=str(found.get("title") or ""),
                    next_path=f"/{handle}/{slug}",
                    assets=ASSET_URLS,
                )
            )
        visitor, page = await _page(handle, slug, who)
    except db.UnknownHouseholdError:
        return _not_found()
    except db.UnavailableError:
        return _unavailable()
    if page.get("error") == "not_allowed":
        return _message(
            "This page is for invited people",
            f"You are signed in as {who['email']}, which is not on its list. "
            "Ask whoever shared it to add that address, or sign in as someone else.",
            403,
            sign_out=True,
            privacy=True,
        )
    if not page.get("ok"):
        return _not_found()
    _hold(handle, slug, visitor, page)
    return _html(
        pages.wrapper(
            title=str(page.get("title") or ""),
            frame_src=f"/{handle}/{slug}/frame",
            call_url=f"/{handle}/{slug}/call",
            name=who["name"],
            preview=False,
            assets=ASSET_URLS,
        )
    )


@app.get("/{handle}/{slug}/frame")
async def site_frame(handle: str, slug: str, request: Request) -> Response:
    if not _valid(handle, slug):
        return _frame(pages.frame_message("Nothing here."), status=404)
    if not _is_frame_load(request):
        return RedirectResponse(f"/{handle}/{slug}", status_code=303)
    who = _who(request)
    if who is None:
        return _frame(pages.frame_message("Sign in to see this page."), status=401)
    try:
        visitor = await _visitor(handle, who)
        page: dict[str, Any] | None = _take(handle, slug, visitor)
        if page is None:
            visitor, page = await _page(handle, slug, who)
    except (db.UnknownHouseholdError, db.UnavailableError):
        page = None
    if page is None or not page.get("ok"):
        return _frame(
            pages.frame_message("This page is not available."),
            status=_STATUS.get(str((page or {}).get("error")), 404),
        )
    return _frame(
        pages.frame_document(
            str(page.get("html") or ""),
            origin=_origin(config.public_url),
            me=page.get("me") or {},
            statements=page.get("statements") or [],
            preview=False,
        )
    )


@app.post("/{handle}/{slug}/call")
async def site_call(handle: str, slug: str, request: Request) -> Response:
    if not _valid(handle, slug):
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    if not _same_origin(request) or request.headers.get("x-site-call") != "1":
        return JSONResponse({"ok": False, "error": "not_allowed"}, status_code=403)
    who = _who(request)
    if who is None:
        return JSONResponse({"ok": False, "error": "sign_in"}, status_code=401)
    if not limits.allow(f"call:{who['sub']}", CALLS_PER_MINUTE, 60):
        return JSONResponse({"ok": False, "error": "rate_limited"}, status_code=429)
    body = await _call_body(request)
    if body is None:
        return JSONResponse({"ok": False, "error": "bad_request"}, status_code=400)
    name, args = body
    try:
        visitor = await _visitor(handle, who)
        result = await db.call(handle, "run", slug, visitor, name, json.dumps(args))
    except db.UnknownHouseholdError:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    except db.UnavailableError:
        return JSONResponse({"ok": False, "error": "unavailable"}, status_code=503)
    return _answer(result)
