#!/usr/bin/env python3
"""Turn google-drive-mcp's token file into the flat credential the app stores.

Called by scripts/google-auth.sh after the Drive consent. Standard library
only, because it runs on a laptop with bare `python3` and no `.venv`.

The package writes a multi-account v2 file that keys the token by an alias
picked at consent time. The app stores the plain Google credential instead -
the package reads it as its legacy v1 shape and migrates it in the container -
so app/mcp_catalog.py can find the refresh token and expiry at fixed keys.

The scope check refuses only what would make Drive WRITABLE: a write scope in
the Drive, Docs, Sheets or Slides families. It deliberately does not refuse
every scope other than drive.readonly. All three Google servers share one OAuth
client and one household account, and Google may report scopes that account
already granted the client (Gmail, Calendar) alongside the one just asked for.
A guard that refused those would refuse every weekly run on the shared client.
They grant nothing new - the same token already exists for those servers - and
the Drive server's own Calendar tools are in its `deny` list regardless.
"""

from __future__ import annotations

import json
import sys

# Scope families whose non-readonly members would let the Drive server write.
_WRITABLE_FAMILIES = frozenset({"drive", "documents", "spreadsheets", "presentations"})


class TokenError(ValueError):
    """The token file cannot be stored: no refresh token, or a write scope."""


def write_scopes(scope: str) -> set[str]:
    """The scopes in `scope` that would make Drive or its documents writable."""
    found = set()
    for s in scope.split():
        if "/auth/" not in s:
            continue  # openid, email, profile: identity, not data
        name = s.rsplit("/", 1)[-1]
        if name.split(".", 1)[0] in _WRITABLE_FAMILIES and not name.endswith(
            ".readonly"
        ):
            found.add(s)
    return found


def flatten(v2: dict) -> dict:
    """The flat Google credential for the default account in a v2 token file."""
    accounts = v2.get("accounts") or {}
    if not accounts:
        msg = "the token file holds no account"
        raise TokenError(msg)
    acct = accounts.get(v2.get("defaultAccount")) or next(iter(accounts.values()))
    if not acct.get("refreshToken"):
        msg = "Google returned no refresh token"
        raise TokenError(msg)
    scope = acct.get("scope", "")
    if "/drive.readonly" not in scope:
        msg = f"the grant does not include drive.readonly (got: {scope or 'nothing'})"
        raise TokenError(msg)
    if bad := write_scopes(scope):
        msg = f"the grant can write, which this app refuses: {' '.join(sorted(bad))}"
        raise TokenError(msg)
    return {
        "access_token": acct.get("accessToken", ""),
        "refresh_token": acct["refreshToken"],
        "expiry_date": acct.get("expiryDate", 0),
        "scope": scope,
        "token_type": acct.get("tokenType", "Bearer"),
    }


def main(argv: list[str]) -> int:
    """Read argv[1], write argv[2]; print why on refusal."""
    src, dst = argv[1], argv[2]
    try:
        with open(src, encoding="utf-8") as fh:  # noqa: PTH123 - bare stdlib script
            flat = flatten(json.load(fh))
    except (OSError, json.JSONDecodeError, TokenError) as exc:
        print(f"drive token refused: {exc}", file=sys.stderr)  # noqa: T201 - CLI output
        return 1
    with open(dst, "w", encoding="utf-8") as fh:  # noqa: PTH123
        json.dump(flat, fh)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
