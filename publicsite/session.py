"""Signed values for cookies: the session, and the sign-in in progress.

A value is JSON, base64, a timestamp and an HMAC over all of it. Standard
library only. The cookie is what proves who a visitor is, so three things are
checked on the way back in: the signature, in constant time; the age; and
the purpose, so a sign-in cookie can never be read as a session.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

# A clock a minute ahead of ours is still the same moment.
SKEW_SECONDS = 60


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _mac(secret: str, purpose: str, body: str) -> str:
    key = hashlib.sha256(f"{purpose}:{secret}".encode()).digest()
    return _b64(hmac.new(key, body.encode(), hashlib.sha256).digest())


def sign(secret: str, purpose: str, value: dict[str, Any]) -> str:
    """`value` as a string only the holder of `secret` could have made."""
    body = _b64(json.dumps({"v": value, "t": int(time.time())}).encode())
    return f"{body}.{_mac(secret, purpose, body)}"


def read(
    secret: str, purpose: str, token: str | None, *, max_age: int
) -> dict[str, Any] | None:
    """What `sign` was given, or None for anything forged, stale or malformed."""
    if not secret or not token or token.count(".") != 1:
        return None
    body, mac = token.split(".")
    if not hmac.compare_digest(mac, _mac(secret, purpose, body)):
        return None
    try:
        data = json.loads(_unb64(body))
        age = time.time() - int(data["t"])
        value = data["v"]
    except (ValueError, KeyError, TypeError):
        return None
    if age < -SKEW_SECONDS or age > max_age or not isinstance(value, dict):
        return None
    return value
