"""The public sites app (publicsite/), with the database and Google stubbed.

What keeps a household's data in is the database role, proved in
tests/test_site_public_role.py. This is the app in front of it: who it
decides is asking, what it refuses before the database is reached, and the
headers that confine a page the household's agent wrote.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import time
from typing import Any

import httpx
import jwt
import jwt.algorithms
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app import sitestore
from app.config import SITE_HANDLE_PATTERN
from publicsite import about, db, google, limits, main, pages, session
from publicsite import config as site_config

ORIGIN = "https://sites.example"
SECRET = "s" * 40
CLIENT_ID = "client-id.apps.example"
WHO = {"sub": "sub-ann", "email": "ann@example.com", "name": "Ann"}
PAGE = {
    "ok": True,
    "title": "Lending library",
    "version": 3,
    "html": "<!DOCTYPE html><html><body><h1>Library</h1>"
    "<script>site.query('items')</script></body></html>",
    "statements": [{"name": "items", "kind": "read", "params": []}],
    "me": {"name": "Ann"},
}


class FakeDb:
    """`db.call`, answering as the functions do and recording what was asked."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.answers: dict[str, Any] = {
            "resolve": {"ok": True, "title": "Lending library"},
            "visitor_upsert": 7,
            "page": PAGE,
            "preview": {**PAGE, "slug": "library", "me": {"name": "Preview"}},
            "run": {"ok": True, "rows": [{"name": "ladder"}]},
            "version": 1,
        }

    async def call(self, handle: str, function: str, *args: Any) -> Any:
        if handle != "ourhouse":
            raise db.UnknownHouseholdError(handle)
        self.calls.append((function, *args))
        answer = self.answers[function]
        if isinstance(answer, Exception):
            raise answer
        return answer(*args) if callable(answer) else answer

    def named(self, function: str) -> list[tuple[Any, ...]]:
        return [c for c in self.calls if c[0] == function]


@pytest.fixture
def fake(monkeypatch):
    cfg = site_config.Config(
        public_url=ORIGIN,
        databases={"ourhouse": "postgresql://unused"},
        google_client_id=CLIENT_ID,
        google_client_secret="shh",  # noqa: S106 - a test value
        session_secret=SECRET,
        service_name="Example pages",
        contact_email="owner@example.org",
        preview_ancestors=("https://wiki.example",),
    )
    for module in (main, db, google):
        monkeypatch.setattr(module, "config", cfg)
    out = FakeDb()
    monkeypatch.setattr(db, "call", out.call)
    limits.reset()
    main._held.clear()
    main._health.update(at=0.0, api=None)
    return out


@pytest.fixture
def client(fake):
    with TestClient(main.app, base_url=ORIGIN, follow_redirects=False) as c:
        yield c


def _sign_in(client: TestClient, who: dict[str, str] | None = None) -> None:
    client.cookies.set(
        "__Host-site_session", session.sign(SECRET, "session", who or WHO)
    )


def _call(client: TestClient, path: str, body: Any, **headers: str) -> Any:
    sent = {"Origin": ORIGIN, "X-Site-Call": "1", "Content-Type": "application/json"}
    sent.update(headers)
    return client.post(path, content=json.dumps(body), headers=sent)


# --- who may see what -------------------------------------------------------


def test_a_visitor_who_is_not_signed_in_is_offered_sign_in_and_no_page(client, fake):
    response = client.get("/ourhouse/library")

    assert response.status_code == 200
    assert "Sign in with Google" in response.text
    assert "/auth/login?next=/ourhouse/library" in response.text
    assert "<iframe" not in response.text
    assert fake.named("page") == []


def test_a_signed_in_visitor_gets_our_wrapper_around_a_sandboxed_frame(client, fake):
    _sign_in(client)

    response = client.get("/ourhouse/library")

    assert response.status_code == 200
    assert 'sandbox="allow-scripts"' in response.text
    assert 'src="/ourhouse/library/frame"' in response.text
    assert 'data-call="/ourhouse/library/call"' in response.text
    assert "Ann" in response.text
    # The agent's page is not in ours, in any form.
    assert "<h1>Library</h1>" not in response.text
    assert fake.named("visitor_upsert") == [
        ("visitor_upsert", "sub-ann", "ann@example.com", "Ann")
    ]
    assert fake.named("page") == [("page", "library", 7)]


def test_the_frame_is_the_agents_page_behind_the_bridge_and_the_sandbox_header(
    client, fake
):
    _sign_in(client)
    client.get("/ourhouse/library")

    response = client.get(
        "/ourhouse/library/frame", headers={"Sec-Fetch-Dest": "iframe"}
    )

    assert response.status_code == 200
    csp = response.headers["content-security-policy"]
    assert csp.startswith("sandbox allow-scripts;")
    assert "allow-same-origin" not in csp
    assert "allow-top-navigation" not in csp
    assert "allow-forms" not in csp
    assert "allow-popups" not in csp
    assert "default-src 'none'" in csp
    assert "connect-src" not in csp  # so default-src 'none' is what applies
    assert "form-action 'none'" in csp
    body = response.text
    assert body.startswith("<!doctype html><script>")
    assert body.lower().count("<!doctype") == 1
    assert body.index('window, "site"') < body.index("<h1>Library</h1>")
    assert '"origin": "https://sites.example"' in body
    assert "ann@example.com" not in body  # a display name, never an address
    # One visit is one `open` in the household's record.
    assert len(fake.named("page")) == 1


def test_the_frames_address_opened_directly_goes_to_the_wrapper(client, fake):
    _sign_in(client)

    response = client.get(
        "/ourhouse/library/frame", headers={"Sec-Fetch-Dest": "document"}
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/ourhouse/library"


def test_someone_not_on_the_list_is_told_so_and_shown_nothing(client, fake):
    fake.answers["page"] = {"ok": False, "error": "not_allowed"}
    _sign_in(client)

    response = client.get("/ourhouse/library")

    assert response.status_code == 403
    assert "ann@example.com" in response.text
    assert "<iframe" not in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/nobody/library",
        "/ourhouse/UPPER",
        "/ourhouse/ab",
        "/ourhouse/has.dot",
        "/Our-House/library",
        "/ourhouse/" + "x" * 41,
    ],
)
def test_an_address_that_names_nothing_is_a_404_before_or_at_the_database(
    client, fake, path
):
    _sign_in(client)
    assert client.get(path).status_code == 404
    assert fake.named("page") == []


def test_an_unpublished_site_is_a_404_whoever_asks(client, fake):
    fake.answers["resolve"] = {"ok": False, "error": "not_found"}
    _sign_in(client)

    assert client.get("/ourhouse/library").status_code == 404
    assert fake.named("page") == []


def test_a_database_that_does_not_answer_is_a_503_not_a_stack_trace(client, fake):
    fake.answers["resolve"] = db.UnavailableError("ourhouse")

    response = client.get("/ourhouse/library")

    assert response.status_code == 503
    assert "Traceback" not in response.text


# --- running a statement ----------------------------------------------------


def test_a_call_runs_one_statement_as_the_signed_in_visitor(client, fake):
    _sign_in(client)

    response = _call(
        client,
        "/ourhouse/library/call",
        {"name": "items", "args": {"id": 3, "visitor": "v1"}},
    )

    assert response.json() == {"ok": True, "rows": [{"name": "ladder"}]}
    # The visitor is the session's, passed as its own argument. What the page
    # sent as `visitor` is just another value the database will discard.
    assert fake.named("run") == [
        ("run", "library", 7, "items", '{"id": 3, "visitor": "v1"}')
    ]


def test_who_a_visitor_is_is_asked_of_the_database_on_every_request(client, fake):
    """Never remembered here: after a restored database the same id can be
    someone else, and this app would go on acting as them."""
    _sign_in(client)
    _call(client, "/ourhouse/library/call", {"name": "items"})
    fake.answers["visitor_upsert"] = 12
    _call(client, "/ourhouse/library/call", {"name": "items"})

    assert [c[2] for c in fake.named("run")] == [7, 12]


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Origin": "https://evil.example"}, 403),
        ({"Origin": ""}, 403),
        ({"Origin": "null"}, 403),
        ({"X-Site-Call": ""}, 403),
    ],
)
def test_a_call_from_anywhere_but_our_own_page_is_refused(
    client, fake, headers, status
):
    _sign_in(client)

    response = _call(client, "/ourhouse/library/call", {"name": "items"}, **headers)

    assert response.status_code == status
    assert fake.named("run") == []


def test_a_call_with_nobody_signed_in_is_refused(client, fake):
    response = _call(client, "/ourhouse/library/call", {"name": "items"})

    assert response.status_code == 401
    assert response.json()["error"] == "sign_in"
    assert fake.calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"name": "items; DROP TABLE things"},
        {"name": "Items"},
        {"name": ""},
        {"name": 7},
        {"name": "items", "args": [1, 2]},
        {"name": "items", "args": "id=1"},
        ["items"],
        "items",
        {"name": "items", "args": {"note": "x" * 40_000}},
    ],
)
def test_a_malformed_call_never_reaches_the_database(client, fake, body):
    _sign_in(client)

    response = _call(client, "/ourhouse/library/call", body)

    assert response.status_code == 400
    assert fake.named("run") == []


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ("not_found", 404),
        ("sign_in", 401),
        ("not_allowed", 403),
        ("unknown_statement", 400),
        ("rate_limited", 429),
        ("failed", 422),
    ],
)
def test_a_refusal_by_the_database_keeps_its_reason_and_gets_a_status(
    client, fake, error, status
):
    fake.answers["run"] = {"ok": False, "error": error, "state": "22P02"}
    _sign_in(client)

    response = _call(client, "/ourhouse/library/call", {"name": "items"})

    assert response.status_code == status
    assert response.json() == {"ok": False, "error": error, "state": "22P02"}


def test_one_visitor_cannot_hold_the_database_with_calls(client, fake):
    _sign_in(client)
    statuses = [
        _call(client, "/ourhouse/library/call", {"name": "items"}).status_code
        for _ in range(main.CALLS_PER_MINUTE + 5)
    ]

    assert statuses.count(429) == 5
    assert len(fake.named("run")) == main.CALLS_PER_MINUTE


# --- a preview --------------------------------------------------------------

TOKEN = "t" * 43


def test_a_preview_needs_no_sign_in_and_may_be_framed_only_by_a_household_app(
    client, fake
):
    response = client.get(f"/preview/ourhouse/{TOKEN}")

    assert response.status_code == 200
    assert "Changes are not saved" in response.text
    assert "Sign out" not in response.text
    csp = response.headers["content-security-policy"]
    assert csp.endswith("frame-ancestors https://wiki.example")

    frame = client.get(f"/preview/ourhouse/{TOKEN}/frame")
    assert frame.headers["content-security-policy"].startswith("sandbox allow-scripts;")
    assert frame.headers["content-security-policy"].endswith(
        "frame-ancestors 'self' https://wiki.example"
    )
    assert '"preview": true' in frame.text


def test_a_preview_call_passes_no_visitor_and_carries_the_token(client, fake):
    response = _call(client, f"/preview/ourhouse/{TOKEN}/call", {"name": "items"})

    assert response.status_code == 200
    assert fake.named("run") == [("run", "library", None, "items", "{}", TOKEN)]


def test_an_ended_preview_says_so(client, fake):
    fake.answers["preview"] = {"ok": False, "error": "not_found"}

    assert client.get(f"/preview/ourhouse/{TOKEN}").status_code == 404
    assert client.get(f"/preview/ourhouse/{TOKEN}/frame").status_code == 404
    response = _call(client, f"/preview/ourhouse/{TOKEN}/call", {"name": "items"})
    assert response.status_code == 404
    assert fake.named("run") == []


def test_a_malformed_preview_token_is_not_sent_to_the_database(client, fake):
    assert client.get("/preview/ourhouse/short").status_code == 404
    assert fake.calls == []


# --- what the service says about itself --------------------------------------


@pytest.mark.parametrize("path", ["/", "/privacy"])
def test_the_pages_about_the_service_need_nobody_and_nothing(
    client, fake, monkeypatch, path
):
    # Google opens both addresses, and neither may depend on a sign-in, a
    # database, or a configuration that is complete.
    monkeypatch.setattr(main, "config", site_config.Config(databases={}))

    response = client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert client.head(path).status_code == 200
    assert fake.calls == []


def test_the_home_page_says_what_it_is_and_names_no_household(client, fake):
    text = client.get("/").text

    assert "<h1>Example pages</h1>" in text
    assert "keeps your name, email address and Google account ID" in text
    assert 'href="/privacy"' in text
    assert "ourhouse" not in text
    assert "Lending library" not in text


def test_the_policy_covers_what_it_has_to(client, fake):
    text = client.get("/privacy").text

    for heading in (
        "What is collected",
        "Why",
        "Who can see it",
        "How it is protected",
        "Cookies",
        "How long it is kept",
        "How to have it deleted",
    ):
        assert f"<h2>{heading}</h2>" in text
    assert "Example pages" in text
    assert 'href="mailto:owner@example.org"' in text
    assert "ourhouse" not in text
    # What outlives a deletion is said, each found missing by a review.
    flat = " ".join(text.split())
    assert "history of changes to its records holds what you added" in flat
    assert "saved chats with its assistant" in flat
    assert "a number that stands for you" in flat


def test_the_policys_days_are_the_codes(client, fake, monkeypatch):
    assert about.EVENTS_KEPT_DAYS == sitestore.EVENTS_KEPT_DAYS
    monkeypatch.setattr(
        main, "config", dataclasses.replace(main.config, session_days=9)
    )
    text = " ".join(client.get("/privacy").text.split())

    assert f"more than {sitestore.EVENTS_KEPT_DAYS} days old" in text
    assert "for up to 9 days or until you sign out" in text
    assert f"for up to {main.SIGNIN_SECONDS // 60} minutes" in text


def test_the_policy_names_every_cookie_the_app_sets(client, goog):
    sent = _begin(client, "/ourhouse/library")
    begun = {c.name for c in client.cookies.jar}
    goog.id_token = goog.token(nonce=sent["nonce"])
    client.get("/auth/callback", params={"code": "c0de", "state": sent["state"]})
    names = begun | {c.name for c in client.cookies.jar}

    assert len(names) == 2
    text = client.get("/privacy").text
    for name in names:
        assert f"<code>{name}</code>" in text


def test_what_is_stored_about_a_visitor_has_not_outgrown_the_policy():
    # A column added to either table is something the policy has to say.
    # Change publicsite/about.py first, then this.
    def columns(table: str) -> set[str]:
        block = sitestore._SCHEMA.split(f"CREATE TABLE IF NOT EXISTS {table} (")[1]
        names = re.findall(r"^    ([a-z_]+) ", block.split("\n);")[0], re.MULTILINE)
        added = re.findall(
            rf"ALTER TABLE {re.escape(table)}\s+ADD COLUMN IF NOT EXISTS (\w+)",
            sitestore._SCHEMA,
        )
        return set(names) | set(added)

    assert columns("public.site_visitors") == {
        "id",
        "google_sub",
        "email",
        "name",
        "first_seen",
        "last_seen",
    }
    assert columns("public.site_events") == {
        "id",
        "site_id",
        "visitor_id",
        "kind",
        "statement",
        "changed",
        "at",
    }
    assert google.SCOPE == "openid email profile"


def test_every_page_about_signing_in_links_to_the_policy(client, fake):
    link = 'href="/privacy"'
    assert link in client.get("/ourhouse/library").text
    assert link in client.get("/auth/callback").text
    assert link in client.post("/auth/logout", headers={"Origin": ORIGIN}).text

    fake.answers["page"] = {"ok": False, "error": "not_allowed"}
    _sign_in(client)
    refused = client.get("/ourhouse/library")
    assert refused.status_code == 403
    assert link in refused.text


def test_a_service_name_or_contact_cannot_write_markup(client, fake, monkeypatch):
    monkeypatch.setattr(
        main,
        "config",
        dataclasses.replace(
            main.config,
            service_name="<img src=x>",
            contact_email='"onclick=alert(1)@x.example',
        ),
    )
    for path in ("/", "/privacy"):
        text = client.get(path).text
        assert "<img" not in text
        assert "&lt;img src=x&gt;" in text
        assert '"onclick' not in text


def test_a_policy_with_no_contact_still_says_who_to_ask(client, fake, monkeypatch):
    monkeypatch.setattr(
        main, "config", dataclasses.replace(main.config, contact_email="")
    )
    text = client.get("/privacy").text
    assert "mailto:" not in text
    assert "Ask the household that shared the page with you." in text


def test_robots_may_fetch_the_two_pages_and_nothing_else(client, fake):
    lines = client.get("/robots.txt").text.splitlines()
    assert "Allow: /$" in lines
    assert "Allow: /privacy$" in lines
    assert "Disallow: /" in lines


# --- headers, everywhere ----------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/privacy",
        "/healthz",
        "/robots.txt",
        "/ourhouse/library",
        "/ourhouse/library/frame",
        "/nobody/nothing",
        f"/preview/ourhouse/{TOKEN}",
        "/auth/callback",
        "/static/wrapper.js",
    ],
)
def test_every_response_carries_the_same_floor_of_headers(client, fake, path):
    headers = client.get(path).headers

    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"
    assert "camera=()" in headers["permissions-policy"]
    assert headers["x-robots-tag"] == "noindex, nofollow"
    assert headers["strict-transport-security"].startswith("max-age=")
    assert "default-src 'none'" in headers["content-security-policy"]
    assert "frame-ancestors" in headers["content-security-policy"]
    assert "cache-control" in headers


def test_our_own_pages_load_only_our_own_script_and_are_framed_by_nobody(client, fake):
    _sign_in(client)

    csp = client.get("/ourhouse/library").headers["content-security-policy"]

    assert "script-src 'self'" in csp
    assert "frame-src 'self'" in csp
    assert "unsafe-inline" not in csp
    assert csp.endswith("frame-ancestors 'none'")


def test_static_files_are_cached_for_good_only_under_their_own_hash(client, fake):
    url = main.ASSET_URLS["js"]

    assert "immutable" in client.get(url).headers["cache-control"]
    assert client.get("/static/wrapper.js?v=old").headers["cache-control"] == "no-cache"
    assert client.get("/static/../main.py").status_code == 404
    assert client.get("/static/nope.js").status_code == 404


def test_healthz_counts_households_and_names_none(client, fake):
    body = client.get("/healthz").json()

    assert body["ok"] is True
    assert body["households"] == 1
    assert body["api"] == {"ready": 1, "mismatched": 0, "unreachable": 0}
    assert "ourhouse" not in json.dumps(body)


def test_healthz_says_which_commit_is_running(client, fake, monkeypatch):
    # What the deploy planner diffs against (scripts/deploy_plan.py).
    assert client.get("/healthz").json()["commit"] == ""
    monkeypatch.setattr(
        main, "config", dataclasses.replace(main.config, commit="abc123")
    )
    assert client.get("/healthz").json()["commit"] == "abc123"


# --- the page templates -----------------------------------------------------


def test_a_title_or_name_cannot_write_markup_into_our_page():
    hostile = '"><script>alert(1)</script>'
    out = pages.wrapper(
        title=hostile,
        frame_src="/a/b/frame",
        call_url="/a/b/call",
        name=hostile,
        preview=False,
        assets=main.ASSET_URLS,
    )
    assert "<script>alert(1)</script>" not in out
    assert out.count("<script") == 1  # ours

    for page in (
        pages.sign_in(title=hostile, next_path="/a/bcd", assets=main.ASSET_URLS),
        pages.message(title=hostile, text=hostile, assets=main.ASSET_URLS),
        pages.frame_message(hostile),
    ):
        assert "<script>alert(1)</script>" not in page


def test_what_the_bridge_is_told_cannot_close_its_own_script_element():
    out = pages.frame_document(
        "<p>hello</p>",
        origin=ORIGIN,
        me={"name": "</script><script>alert(1)</script>", "email": "a@b.c"},
        statements=[{"name": "items", "kind": "read", "params": []}],
        preview=False,
    )
    assert out.count("</script>") == 1
    assert "a@b.c" not in out
    assert out.endswith("<p>hello</p>")


# --- the session cookie -----------------------------------------------------


def test_a_session_is_only_what_this_app_signed_recently_for_that_purpose():
    token = session.sign(SECRET, "session", WHO)

    assert session.read(SECRET, "session", token, max_age=60) == WHO
    assert session.read(SECRET, "signin", token, max_age=60) is None
    assert session.read("other" * 8, "session", token, max_age=60) is None
    assert session.read(SECRET, "session", token, max_age=-1) is None
    assert session.read(SECRET, "session", token[:-2] + "xx", max_age=60) is None
    assert session.read(SECRET, "session", "a.b.c", max_age=60) is None
    assert session.read(SECRET, "session", None, max_age=60) is None
    assert session.read("", "session", token, max_age=60) is None
    body, mac = token.split(".")
    forged = session._b64(
        json.dumps({"v": {"sub": "x"}, "t": int(time.time())}).encode()
    )
    assert session.read(SECRET, "session", f"{forged}.{mac}", max_age=60) is None
    assert body != forged


def test_a_forged_session_cookie_is_nobody(client, fake):
    client.cookies.set("__Host-site_session", session.sign("wrong" * 8, "session", WHO))

    response = client.get("/ourhouse/library")

    assert "Sign in with Google" in response.text
    assert fake.named("page") == []


# --- sign in with Google ----------------------------------------------------


class FakeGoogle(httpx.AsyncBaseTransport):
    """Google's token and key endpoints, with a key made here."""

    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.claims: dict[str, Any] = {}
        self.posted: dict[str, str] = {}
        self.status = 200

    def token(self, **changes: Any) -> str:
        now = int(time.time())
        claims = {
            "iss": "https://accounts.google.com",
            "aud": CLIENT_ID,
            "sub": "sub-ann",
            "email": "Ann@Example.com",
            "email_verified": True,
            "name": "Ann",
            "iat": now,
            "exp": now + 600,
            **self.claims,
            **changes,
        }
        return jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": "k1"})

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == google.JWKS_URL:
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
            return httpx.Response(200, json={"keys": [{**jwk, "kid": "k1"}]})
        assert str(request.url) == google.TOKEN_URL
        self.posted = dict(httpx.QueryParams(request.content.decode()))
        return httpx.Response(self.status, json={"id_token": self.id_token})

    id_token = ""


@pytest.fixture
def goog(monkeypatch, fake):
    out = FakeGoogle()
    monkeypatch.setattr(google, "transport", out)
    monkeypatch.setattr(google, "_keys", {})
    return out


def _begin(client: TestClient, next_path: str = "/ourhouse/library") -> dict[str, str]:
    response = client.get("/auth/login", params={"next": next_path})
    assert response.status_code == 303
    location = httpx.URL(response.headers["location"])
    assert str(location).startswith(google.AUTH_URL)
    return dict(location.params)


def test_sign_in_sends_state_nonce_and_a_pkce_challenge_and_asks_for_no_more(
    client, goog
):
    sent = _begin(client)

    assert sent["scope"] == "openid email profile"
    assert sent["redirect_uri"] == "https://sites.example/auth/callback"
    assert sent["code_challenge_method"] == "S256"
    assert len(sent["state"]) >= 24
    assert len(sent["nonce"]) >= 24
    assert len(sent["code_challenge"]) >= 43
    cookie = client.cookies.get("__Host-site_signin")
    remembered = session.read(SECRET, "signin", cookie, max_age=60)
    assert remembered is not None
    assert remembered["state"] == sent["state"]
    # The verifier stays here; only its hash went to Google.
    assert remembered["verifier"] != sent["code_challenge"]


def test_a_completed_sign_in_sets_a_session_and_returns_to_the_page(client, goog):
    sent = _begin(client)
    goog.id_token = goog.token(nonce=sent["nonce"])

    response = client.get(
        "/auth/callback", params={"code": "c0de", "state": sent["state"]}
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/ourhouse/library"
    cookies = response.headers.get_list("set-cookie")
    made = next(c for c in cookies if c.startswith("__Host-site_session="))
    assert "HttpOnly" in made
    assert "Secure" in made
    assert "SameSite=lax" in made
    assert "Path=/" in made
    assert "Domain" not in made
    who = session.read(
        SECRET, "session", client.cookies.get("__Host-site_session"), max_age=60
    )
    assert who == {"sub": "sub-ann", "email": "ann@example.com", "name": "Ann"}
    assert goog.posted["code"] == "c0de"
    assert len(goog.posted["code_verifier"]) >= 43


@pytest.mark.parametrize(
    "changes",
    [
        {"nonce": "someone-elses"},
        {"aud": "another-client"},
        {"iss": "https://evil.example"},
        {"email_verified": False},
        {"email": ""},
        {"exp": 1},
    ],
)
def test_a_token_that_does_not_prove_who_it_is_signs_nobody_in(client, goog, changes):
    sent = _begin(client)
    goog.id_token = goog.token(**{"nonce": sent["nonce"], **changes})

    response = client.get(
        "/auth/callback", params={"code": "c0de", "state": sent["state"]}
    )

    assert response.status_code == 400
    assert not any(
        c.startswith("__Host-site_session=ey") or "site_session=e" in c
        for c in response.headers.get_list("set-cookie")
    )


def test_a_token_signed_by_someone_else_signs_nobody_in(client, goog):
    sent = _begin(client)
    other = FakeGoogle()
    goog.id_token = other.token(nonce=sent["nonce"])

    response = client.get(
        "/auth/callback", params={"code": "c0de", "state": sent["state"]}
    )

    assert response.status_code == 400


def test_a_callback_this_browser_did_not_start_is_refused(client, goog):
    sent = _begin(client)
    goog.id_token = goog.token(nonce=sent["nonce"])

    wrong_state = client.get("/auth/callback", params={"code": "c", "state": "other"})
    assert wrong_state.status_code == 400
    assert goog.posted == {}

    client.cookies.clear()
    no_cookie = client.get(
        "/auth/callback", params={"code": "c", "state": sent["state"]}
    )
    assert no_cookie.status_code == 400
    assert goog.posted == {}


@pytest.mark.parametrize(
    "next_path",
    [
        "https://evil.example/",
        "//evil.example/x",
        "/auth/logout",
        "/ourhouse/library/../../x",
        "/ourhouse/library?x=1",
        "",
    ],
)
def test_sign_in_only_ever_returns_to_a_sites_own_address(client, goog, next_path):
    sent = _begin(client, next_path)
    goog.id_token = goog.token(nonce=sent["nonce"])

    response = client.get(
        "/auth/callback", params={"code": "c0de", "state": sent["state"]}
    )

    assert response.headers["location"] == "/"


def test_sign_out_needs_our_own_page_and_clears_the_session(client, fake):
    _sign_in(client)

    refused = client.post("/auth/logout", headers={"Origin": "https://evil.example"})
    assert refused.status_code == 403

    response = client.post("/auth/logout", headers={"Origin": ORIGIN})
    assert response.status_code == 200
    assert any(
        c.startswith('__Host-site_session="";') or "Max-Age=0" in c
        for c in response.headers.get_list("set-cookie")
    )


# --- configuration ----------------------------------------------------------


def test_a_household_handle_means_the_same_in_both_apps():
    assert site_config.HANDLE.pattern == SITE_HANDLE_PATTERN.pattern


def test_the_registry_drops_what_could_shadow_a_route_or_is_not_a_handle(monkeypatch):
    monkeypatch.setenv(
        "SITE_DATABASES",
        json.dumps(
            {
                "ourhouse": "postgresql://a",
                "auth": "postgresql://b",
                "preview": "postgresql://c",
                "privacy": "postgresql://e",
                "Bad Handle": "postgresql://d",
                "empty": "",
            }
        ),
    )
    assert site_config._databases() == {"ourhouse": "postgresql://a"}

    monkeypatch.setenv("SITE_DATABASES", "not json")
    assert site_config._databases() == {}


def test_each_household_can_be_its_own_secret(monkeypatch):
    # What provisioning writes: one household's credential is set without
    # knowing any other's (deploy/bin/table_roles.sh).
    monkeypatch.delenv("SITE_DATABASES", raising=False)
    monkeypatch.setenv("SITE_DATABASE_THE_SMITHS", "postgresql://a")
    monkeypatch.setenv("SITE_DATABASE_OURHOUSE", " postgresql://b ")
    assert site_config._databases() == {
        "the-smiths": "postgresql://a",
        "ourhouse": "postgresql://b",
    }
    assert site_config._given_twice() == []


@pytest.mark.parametrize(
    "name",
    [
        "SITE_DATABASE_AUTH",  # would shadow a route
        "SITE_DATABASE_PRIVACY",
        "SITE_DATABASE_the_smiths",  # not the spelling a handle produces
        "SITE_DATABASE_A",  # too short to be a handle
        "SITE_DATABASE_",
        "SITE_DATABASE_9LIVES",
    ],
)
def test_a_secret_no_handle_could_have_produced_names_no_household(monkeypatch, name):
    monkeypatch.delenv("SITE_DATABASES", raising=False)
    monkeypatch.setenv(name, "postgresql://a")
    assert site_config._databases() == {}


def test_an_empty_per_household_secret_names_no_household(monkeypatch):
    monkeypatch.delenv("SITE_DATABASES", raising=False)
    monkeypatch.setenv("SITE_DATABASE_OURHOUSE", "  ")
    assert site_config._databases() == {}


def test_a_handle_given_both_ways_is_a_problem_unless_they_agree(monkeypatch):
    monkeypatch.setenv("SITE_DATABASES", json.dumps({"ourhouse": "postgresql://a"}))
    monkeypatch.setenv("SITE_DATABASE_OURHOUSE", "postgresql://a")
    assert site_config._given_twice() == []

    monkeypatch.setenv("SITE_DATABASE_OURHOUSE", "postgresql://b")
    assert site_config._given_twice() == ["ourhouse"]
    problems = site_config.Config(
        public_url="https://sites.example",
        databases=site_config._databases(),
        google_client_id="id",
        google_client_secret="secret",  # noqa: S106 - a test value
        session_secret="x" * 40,
        contact_email="owner@example.org",
        given_twice=tuple(site_config._given_twice()),
    ).problems()
    assert len(problems) == 1
    assert "ourhouse" in problems[0]


def test_an_incomplete_configuration_is_named_not_guessed_at():
    problems = site_config.Config(
        public_url="http://sites.example",
        databases={},
        google_client_id="",
        google_client_secret="",
        session_secret="short",  # noqa: S106 - a test value
        contact_email="",
    ).problems()
    assert len(problems) == 5


@pytest.mark.parametrize("given", ["", "Ann", "https://example.org/me", "a@b"])
def test_nobody_signs_in_to_a_service_that_does_not_say_who_runs_it(
    client, fake, monkeypatch, given
):
    monkeypatch.setattr(
        main, "config", dataclasses.replace(main.config, contact_email=given)
    )
    assert any("CONTACT_EMAIL" in p for p in main.config.problems())
    assert client.get("/healthz").json()["configured"] is False
    assert client.get("/auth/login").status_code == 503


def test_only_the_six_functions_can_be_asked_for():
    with pytest.raises(ValueError, match="not a site_api function"):
        asyncio.run(db.call("ourhouse", "statement_for", "x"))
    assert db.API_VERSION == 1


def test_sign_out_deletes_the_cookie_in_a_way_a_browser_obeys(
    client, fake, monkeypatch
):
    # A browser ignores any Set-Cookie for a `__Host-` name without Secure,
    # a deletion included, so Sign out left the session where it was.
    monkeypatch.setattr(
        main, "config", dataclasses.replace(main.config, cookie_secure=True)
    )
    response = client.post("/auth/logout", headers={"Origin": ORIGIN})
    assert response.status_code == 200
    (cookie,) = [
        c for c in response.headers.get_list("set-cookie") if "site_session" in c
    ]
    assert cookie.startswith("__Host-site_session=")
    assert "Max-Age=0" in cookie
    assert "Secure" in cookie
    assert "Path=/" in cookie


def test_a_page_of_comments_and_no_doctype_is_wrapped_at_once():
    # The pattern that looked for a doctype tried every way of dividing the
    # comments between its repeats: 24 of them took seconds, 40 never ended.
    page = "<!--x-->\n" * 400 + "<html><body>hi</body></html>"
    started = time.monotonic()
    out = pages.frame_document(
        page, origin=ORIGIN, me={"name": "Ann"}, statements=[], preview=False
    )
    assert time.monotonic() - started < 1
    assert "hi" in out
    kept = pages.frame_document(
        "<!--a--><!DOCTYPE html><p>x</p>",
        origin=ORIGIN,
        me={"name": "Ann"},
        statements=[],
        preview=False,
    )
    # A doctype behind comments is still found, and the page keeps one.
    assert kept.lower().count("<!doctype") == 1
