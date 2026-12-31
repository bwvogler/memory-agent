"""Sign in with Google: the OpenID Connect code flow, and nothing else.

The flow carries three values a response must match - `state` (this browser
started this sign-in), `nonce` (this ID token answers it) and a PKCE verifier
(only the starter can redeem the code) - all held in a signed cookie between
the two requests. The ID token is then checked the way the wiki app checks
Cloudflare's: signature against the issuer's published keys, issuer,
audience, expiry. Two things beyond that: `email_verified` must be true,
since an address Google has not verified proves nothing; and a visitor is
keyed on `sub`, Google's stable id, never on the address.

Scopes are `openid email profile` and no more: this app learns who someone
is and reaches nothing of theirs.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

from .config import config

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - an address
JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
SCOPE = "openid email profile"
TIMEOUT_SECONDS = 10.0
JWKS_TTL_SECONDS = 3600.0

_keys: dict[str, Any] = {}
_keys_at = 0.0
# Replaced in tests so no request leaves the machine.
transport: httpx.AsyncBaseTransport | None = None


class SignInError(Exception):
    """The sign-in did not prove who the visitor is."""


def redirect_uri() -> str:
    return f"{config.public_url}/auth/callback"


def begin() -> tuple[str, dict[str, str]]:
    """The address to send the browser to, and what to remember meanwhile."""
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    query = urlencode(
        {
            "response_type": "code",
            "client_id": config.google_client_id,
            "redirect_uri": redirect_uri(),
            "scope": SCOPE,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
    )
    return f"{AUTH_URL}?{query}", {"state": state, "nonce": nonce, "verifier": verifier}


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT_SECONDS, transport=transport)


async def _signing_key(kid: str) -> Any:
    global _keys, _keys_at  # noqa: PLW0603 - a small cache
    if kid not in _keys or time.time() - _keys_at > JWKS_TTL_SECONDS:
        async with _client() as client:
            response = await client.get(JWKS_URL)
        response.raise_for_status()
        _keys = {
            k["kid"]: jwt.PyJWK.from_dict(k).key
            for k in response.json().get("keys", [])
            if k.get("kid") and k.get("kty") == "RSA"
        }
        _keys_at = time.time()
    if kid not in _keys:
        msg = "the token was signed with a key Google does not publish"
        raise SignInError(msg)
    return _keys[kid]


async def finish(code: str, remembered: dict[str, str]) -> dict[str, str]:
    """Redeem `code` and return `{sub, email, name}`. Raises SignInError."""
    try:
        async with _client() as client:
            response = await client.post(
                TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": config.google_client_id,
                    "client_secret": config.google_client_secret,
                    "redirect_uri": redirect_uri(),
                    "code_verifier": remembered["verifier"],
                },
            )
        if response.status_code != httpx.codes.OK:
            msg = "Google did not accept the sign-in"
            raise SignInError(msg)
        token = response.json().get("id_token")
        if not isinstance(token, str):
            msg = "Google's answer held no identity"
            raise SignInError(msg)
        kid = jwt.get_unverified_header(token).get("kid") or ""
        claims = jwt.decode(
            token,
            await _signing_key(kid),
            algorithms=["RS256"],
            audience=config.google_client_id,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except (httpx.HTTPError, jwt.PyJWTError, ValueError, KeyError) as exc:
        msg = "the sign-in could not be checked"
        raise SignInError(msg) from exc
    if claims.get("iss") not in ISSUERS:
        msg = "the token did not come from Google"
        raise SignInError(msg)
    if not secrets.compare_digest(str(claims.get("nonce") or ""), remembered["nonce"]):
        msg = "the token does not answer this sign-in"
        raise SignInError(msg)
    if claims.get("email_verified") is not True or not claims.get("email"):
        msg = "Google has not verified that email address"
        raise SignInError(msg)
    return {
        "sub": str(claims["sub"]),
        "email": str(claims["email"]).lower(),
        # Never the address: the name is what a page and other visitors see.
        "name": str(claims.get("name") or "Guest").strip()[:200] or "Guest",
    }
