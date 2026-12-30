"""All configuration, read from the environment once.

SITE_DATABASES is the whole registry: a JSON object from a household's handle
to the connection string of its `site_public` role. A handle is the first
part of every address here, so two households cannot collide and nothing
central has to hand out names. It is a secret, since it holds credentials.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field

# The same rule as the wiki app's SITE_HANDLE_PATTERN (app/config.py); a test
# holds the two to each other.
HANDLE = re.compile(r"[a-z][a-z0-9-]{1,29}")
SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{1,38}[a-z0-9])")
# Handles that would shadow a route of this app.
MIN_SECRET_CHARS = 32
RESERVED = frozenset({"auth", "static", "preview", "healthz", "api", "favicon"})


def _databases() -> dict[str, str]:
    raw = os.environ.get("SITE_DATABASES", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(handle): str(dsn)
        for handle, dsn in data.items()
        if HANDLE.fullmatch(str(handle)) and str(handle) not in RESERVED and dsn
    }


def _origins(name: str) -> tuple[str, ...]:
    return tuple(
        o.rstrip("/")
        for o in os.environ.get(name, "").split()
        if o.startswith(("https://", "http://localhost", "http://127.0.0.1"))
    )


@dataclass(frozen=True)
class Config:
    # Where this app is reached, with no trailing slash. The Google redirect
    # address is built from it, never from a request's Host header.
    public_url: str = os.environ.get("PUBLIC_URL", "").rstrip("/")
    databases: dict[str, str] = field(default_factory=_databases)
    google_client_id: str = os.environ.get("GOOGLE_CLIENT_ID", "")
    google_client_secret: str = os.environ.get("GOOGLE_CLIENT_SECRET", "")
    # Signs the session cookie. Changing it signs everyone out.
    session_secret: str = os.environ.get("SESSION_SECRET", "")
    session_days: int = int(os.environ.get("SESSION_DAYS", "30"))
    # The household apps allowed to show a preview in a frame, as origins,
    # space-separated. A published site is never framed by anyone.
    preview_ancestors: tuple[str, ...] = field(
        default_factory=lambda: _origins("PREVIEW_ANCESTORS")
    )
    # Off only for a local run over plain http.
    cookie_secure: bool = os.environ.get("COOKIE_SECURE", "1") != "0"

    def problems(self) -> list[str]:
        out: list[str] = []
        if not self.public_url.startswith(
            ("https://", "http://localhost", "http://127.0.0.1")
        ):
            out.append("PUBLIC_URL must be this app's https:// address")
        if not self.databases:
            out.append("SITE_DATABASES names no household, so every page is a 404")
        if not (self.google_client_id and self.google_client_secret):
            out.append("GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are not both set")
        if len(self.session_secret) < MIN_SECRET_CHARS:
            out.append(f"SESSION_SECRET must be at least {MIN_SECRET_CHARS} characters")
        return out


config = Config()
