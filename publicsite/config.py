"""All configuration, read from the environment once.

Which households this app serves is the whole registry, and it is read from
secrets: the connection string of a household's `site_public` role, under
the household's handle. A handle is the first part of every address here, so
two households cannot collide and nothing central has to hand out names.

It can be given two ways. `SITE_DATABASE_<HANDLE>` is one secret per
household, the handle in capitals with `-` as `_` (a handle cannot hold an
underscore, so the name maps back to exactly one handle). That is the form
provisioning writes (deploy/bin/table_roles.sh), because one household's
credential can then be set without knowing any other's. `SITE_DATABASES` is
one JSON object from handle to connection string, for a local run. A handle
given both ways with different values is a configuration problem and not a
silent choice between them.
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
MIN_SECRET_CHARS = 32
# Handles that would shadow a route of this app, or read as one.
RESERVED = frozenset(
    {"auth", "static", "preview", "healthz", "api", "favicon", "privacy"}
)
# Loose on purpose: enough to catch a name or an address of a page put here.
EMAIL = re.compile(r"[^\s@<>\"]+@[^\s@<>\"]+\.[^\s@<>\"]+")


PER_HOUSEHOLD = "SITE_DATABASE_"


def _usable(handle: str) -> bool:
    return bool(HANDLE.fullmatch(handle)) and handle not in RESERVED


def _from_json() -> dict[str, str]:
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
        if _usable(str(handle)) and dsn
    }


def _per_household() -> dict[str, str]:
    found: dict[str, str] = {}
    for name, dsn in os.environ.items():
        if not name.startswith(PER_HOUSEHOLD) or not dsn.strip():
            continue
        suffix = name[len(PER_HOUSEHOLD) :]
        handle = suffix.lower().replace("_", "-")
        # Only a name a handle could have produced: capitals, never a hyphen.
        if suffix == handle.upper().replace("-", "_") and _usable(handle):
            found[handle] = dsn.strip()
    return found


def _databases() -> dict[str, str]:
    return {**_from_json(), **_per_household()}


def _given_twice() -> list[str]:
    """Handles whose two sources disagree."""
    one, other = _from_json(), _per_household()
    return sorted(h for h in one.keys() & other.keys() if one[h] != other[h])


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
    # Pasted by a person, often on a phone, where a stray space comes along.
    google_client_id: str = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    google_client_secret: str = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    # Signs the session cookie. Changing it signs everyone out.
    session_secret: str = os.environ.get("SESSION_SECRET", "")
    session_days: int = int(os.environ.get("SESSION_DAYS", "30"))
    # What this copy of the service is called, on `/` and `/privacy`. Google
    # wants it to be the app name on the consent screen, word for word.
    service_name: str = os.environ.get("SERVICE_NAME", "").strip() or "Household pages"
    # Who a visitor writes to, above all to have what is kept about them
    # deleted. Shown to anyone, so an address meant to be public.
    contact_email: str = os.environ.get("CONTACT_EMAIL", "").strip()
    # The household apps allowed to show a preview in a frame, as origins,
    # space-separated. A published site is never framed by anyone.
    preview_ancestors: tuple[str, ...] = field(
        default_factory=lambda: _origins("PREVIEW_ANCESTORS")
    )
    # Off only for a local run over plain http.
    cookie_secure: bool = os.environ.get("COOKIE_SECURE", "1") != "0"
    # The commit this build was deployed from, which the deploy passes in
    # and /healthz reports so the next deploy can tell what is running.
    commit: str = os.environ.get("APP_COMMIT", "")
    given_twice: tuple[str, ...] = field(default_factory=lambda: tuple(_given_twice()))

    def problems(self) -> list[str]:
        out: list[str] = []
        if not self.public_url.startswith(
            ("https://", "http://localhost", "http://127.0.0.1")
        ):
            out.append("PUBLIC_URL must be this app's https:// address")
        if not self.databases:
            out.append(
                "no SITE_DATABASE_<HANDLE> or SITE_DATABASES names a household, "
                "so every page is a 404"
            )
        if self.given_twice:
            out.append(
                "given in SITE_DATABASES and as SITE_DATABASE_<HANDLE> with "
                f"different values: {', '.join(self.given_twice)}"
            )
        if not (self.google_client_id and self.google_client_secret):
            out.append("GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are not both set")
        # Nobody is asked for their details by a service that does not say who
        # to ask about them.
        if not EMAIL.fullmatch(self.contact_email):
            out.append("CONTACT_EMAIL must be the address visitors write to")
        if len(self.session_secret) < MIN_SECRET_CHARS:
            out.append(f"SESSION_SECRET must be at least {MIN_SECRET_CHARS} characters")
        return out


config = Config()
