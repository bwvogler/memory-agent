"""scripts/drive_token.py: the read-only check on a Drive consent.

All three Google servers share one OAuth client and one account, so a Drive
grant may come back listing the Gmail and Calendar scopes that account already
gave the client. The check must accept that and still refuse anything that
would let Drive, Docs, Sheets or Slides be written.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "drive_token.py"
_spec = importlib.util.spec_from_file_location("drive_token", _SCRIPT)
assert _spec is not None
assert _spec.loader is not None
drive_token = importlib.util.module_from_spec(_spec)
sys.modules["drive_token"] = drive_token
_spec.loader.exec_module(drive_token)

AUTH = "https://www.googleapis.com/auth/"
READONLY = AUTH + "drive.readonly"
REFRESH = "1//refresh"


def _v2(scope: str, *, refresh: str = REFRESH) -> dict:
    return {
        "version": 2,
        "defaultAccount": "household",
        "accounts": {
            "household": {
                "accessToken": "ya29.access",
                "refreshToken": refresh,
                "expiryDate": 1_900_000_000_000,
                "scope": scope,
                "tokenType": "Bearer",
            }
        },
    }


def test_a_plain_read_only_grant_is_flattened():
    flat = drive_token.flatten(_v2(f"{READONLY} {AUTH}userinfo.email openid"))

    assert flat["refresh_token"] == REFRESH
    assert flat["expiry_date"] == 1_900_000_000_000
    assert "drive.readonly" in flat["scope"]


def test_the_shared_clients_other_scopes_do_not_refuse_the_grant():
    """The reviewer's case: Google reports what the account already granted
    this client. Refusing it would refuse every weekly run."""
    scope = " ".join(
        (
            READONLY,
            AUTH + "gmail.readonly",
            AUTH + "gmail.compose",
            AUTH + "calendar",
            AUTH + "calendar.events",
        )
    )

    assert drive_token.flatten(_v2(scope))["scope"] == scope


@pytest.mark.parametrize(
    "write",
    [
        "drive",
        "drive.file",
        "drive.appdata",
        "documents",
        "spreadsheets",
        "presentations",
    ],
)
def test_any_write_scope_in_the_drive_families_is_refused(write):
    with pytest.raises(drive_token.TokenError, match="can write"):
        drive_token.flatten(_v2(f"{READONLY} {AUTH}{write}"))


def test_other_readonly_members_of_those_families_are_allowed():
    scope = f"{READONLY} {AUTH}documents.readonly {AUTH}drive.metadata.readonly"

    assert drive_token.flatten(_v2(scope))["scope"] == scope


def test_a_grant_without_drive_readonly_is_refused():
    """A consent screen where the Drive box was unticked returns a token that
    would make every Drive tool fail at call time; say so now instead."""
    with pytest.raises(drive_token.TokenError, match=r"drive\.readonly"):
        drive_token.flatten(_v2(f"{AUTH}userinfo.email"))


def test_a_grant_without_a_refresh_token_is_refused():
    with pytest.raises(drive_token.TokenError, match="refresh token"):
        drive_token.flatten(_v2(READONLY, refresh=""))


def test_main_writes_the_flat_file_and_refuses_loudly(tmp_path, capsys):
    good, bad, out = (
        tmp_path / "good.json",
        tmp_path / "bad.json",
        tmp_path / "out.json",
    )
    good.write_text(json.dumps(_v2(READONLY)), encoding="utf-8")
    bad.write_text(json.dumps(_v2(f"{READONLY} {AUTH}drive")), encoding="utf-8")

    assert drive_token.main(["x", str(good), str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["refresh_token"] == REFRESH

    out.unlink()
    assert drive_token.main(["x", str(bad), str(out)]) == 1
    assert not out.exists()
    assert "can write" in capsys.readouterr().err
