#!/usr/bin/env bash
# Get the Google credentials that app/mcp_catalog.py's servers need, and
# print the `fly secrets set` line that ships them.
#
# This runs on a LAPTOP and cannot run anywhere else. The servers authenticate
# through a browser consent flow; the container has no browser, and its machine
# suspends when nobody is looking at it. So the flow happens here once, and its
# output travels as a secret. See docs/decisions/0015.
#
# Usage and the Google Cloud console steps live in usage() below rather than
# here, so that running this with no arguments prints them. Two copies would
# drift, and the copy a comment holds is the one nobody sees.
set -euo pipefail

CAL_VERSION=2.6.2   # keep in step with GCAL_MCP_VERSION in the Dockerfile
GM_VERSION=1.3.3    # keep in step with GMAIL_MCP_VERSION in the Dockerfile

# readonly: search and read. compose: drafting - which also grants SENDING,
# because Google made them one scope. app/mcp_catalog.py's `deny` list is what
# stops the send, and it is our own config rather than Google's. If you would
# rather have the hard guarantee than have drafts, drop `,gmail.compose` here
# and delete the `deny` tuple; nothing else changes.
GMAIL_SCOPES="gmail.readonly,gmail.compose"

# Calendar alone is the default because it is the half a consumer account can
# keep: only Gmail's scopes stop the app being published, and publishing is what
# ends the seven-day expiry. See the amendment in docs/decisions/0015.
DO_CAL=1
DO_GMAIL=0
KEYS=""

log() { printf 'google-auth: %s\n' "$*" >&2; }
die() { log "FATAL: $*"; exit 1; }

# Printed by --help AND when run with no argument. The second is the important
# one: "pass the path to the JSON" is useless to someone who does not yet have a
# JSON, and that is precisely who runs this script with no arguments.
usage() {
  cat <<'HELP_END'
Get the Google credentials the calendar MCP server needs (and, if asked, the
gmail one), and print the `fly secrets set` line that ships them. Runs on a
laptop: both servers authenticate through a browser, and the container has
neither one nor a way to be reached by one.

USAGE
  scripts/google-auth.sh <path-to-oauth-client.json>               calendar only
  scripts/google-auth.sh --with-gmail <path>                       both
  scripts/google-auth.sh --gmail-only <path>                       gmail only

  --calendar-only is still accepted, and is now the default.

CALENDAR ONLY (the default) — about ten minutes in the console, once.

  Decide whose account this is, and do all of it signed in as that account.
  A dedicated household account or one member's own both work: the token
  reaches that account's calendars and every calendar shared with it, for
  everyone who uses the wiki.

  1. Create a NEW project, used for nothing else. A project that has already
     asked for Gmail scopes is the wrong one to publish in step 4.
       https://console.cloud.google.com/projectcreate

  2. Enable the Calendar API, and only that one.
       https://console.cloud.google.com/apis/library/calendar-json.googleapis.com

  3. Configure the OAuth consent screen, user type "External" ("Internal" if
     the account is on a Google Workspace domain; then skip step 4). Do not
     add any Gmail scope.
       https://console.cloud.google.com/auth/overview

     Then, for an External app, open Branding and fill in the home page and
     privacy policy links. The form does not mark them as required, but Google
     says production apps need them, and "Publish app" can stay greyed out
     without them. Both must be real public pages; PRIVACY.md in this repo is
     written for this. Add their domain under "Authorized domains" first.
       https://console.cloud.google.com/auth/branding

  4. PUBLISH the app, so its status reads "In production", BEFORE running this
     script. Google expires a refresh token after SEVEN DAYS when the status is
     "Testing" at the moment of consent. Publishing later does not rescue a
     token already issued: consent again.
       https://console.cloud.google.com/auth/audience

     Ignore the offer to submit for verification. Calendar scopes are
     "sensitive", not "restricted", and Google does not require verification
     of an app with fewer than 100 users. The cost is one "Google hasn't
     verified this app" screen: "Advanced", then "Go to ... (unsafe)".

  5. Credentials -> Create credentials -> OAuth client ID -> "Desktop app".
     Download the JSON.
       https://console.cloud.google.com/auth/clients

THEN run this script with the path to that download, e.g.

  scripts/google-auth.sh ~/Downloads/client_secret_1234-abcd.apps.googleusercontent.com.json

A browser opens; consent as the account you chose. The script prints one
`fly secrets set` command; nothing is sent anywhere until you run it.

ADDING GMAIL (--with-gmail) changes steps 1 to 4.

  Use a dedicated household account. The token can read that account's ENTIRE
  mailbox, and so can everyone who uses the wiki through it. Forwarding filters
  decide what lands there.

  Enable the Gmail API as well:
    https://console.cloud.google.com/apis/library/gmail.googleapis.com

  Do NOT publish an External app that asks for Gmail. Its scopes are
  RESTRICTED, and publishing without a third-party security audit gets the
  OAuth client disabled: "Something went wrong", then `401: disabled_client`.
  Setting it back to "Testing" recovers it. That leaves two choices:

    - A Google Workspace account on a domain you own, user type "Internal".
      No verification, no warning screen, no timer. About one paid seat.
    - Status "Testing", with the account added under "Test users", and this
      whole procedure again every SEVEN DAYS.

  One OAuth client serves both servers, so in Testing the CALENDAR token
  expires weekly too.
HELP_END
}

while [ $# -gt 0 ]; do
  case "$1" in
    --calendar-only) DO_CAL=1; DO_GMAIL=0 ;;
    --with-gmail)    DO_CAL=1; DO_GMAIL=1 ;;
    --gmail-only)    DO_CAL=0; DO_GMAIL=1 ;;
    -h|--help)       usage; exit 0 ;;
    -*)              usage >&2; die "unknown flag: $1" ;;
    *)               KEYS="$1" ;;
  esac
  shift
done

if [ -z "$KEYS" ]; then
  usage >&2
  echo >&2
  die "no OAuth client JSON given - see the steps above to produce one"
fi
# A literal ~ means the path was quoted: "~/x.json" does not expand, and the
# resulting "no such file" names a path that looks exactly right, so the reader
# rechecks the filename instead of the quotes. Say what actually happened.
case "$KEYS" in
  '~'*) die "the ~ was not expanded, so this path is literal: $KEYS
             Quotes suppress it. Re-run without them and let tab-completion
             fill the name in, or write \$HOME instead of ~." ;;
esac

if [ ! -f "$KEYS" ]; then
  case "$KEYS" in
    # Google's download ends .apps.googleusercontent.com.json, and the name is
    # long enough that a truncated paste looks complete.
    *.apps.googleusercontent.com)
      die "no such file: $KEYS
           That name is missing its .json - try $KEYS.json" ;;
    *) die "no such file: $KEYS" ;;
  esac
fi
command -v npx >/dev/null || die "npx not found; install Node"

# Fail here rather than after two consent flows. A downloaded Desktop-app client
# has an `installed` key; a Web client has `web` and its redirect URI will not
# match what either server listens on.
python3 - "$KEYS" <<'EOF' || die "that file is not a Desktop-app OAuth client"
import json, sys
with open(sys.argv[1]) as fh:
    data = json.load(fh)
sys.exit(0 if "installed" in data else 1)
EOF

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
log "working in $WORK (deleted on exit)"

emit() {  # emit VAR FILE
  # The printed `fly secrets set` line wraps VAR=VALUE in single quotes, which
  # bash passes through literally with no escaping - so the raw file content
  # IS what belongs after `=`. json.dumps()-ing it here was double-encoding:
  # the secret ended up holding a JSON string literal (its own file content
  # escaped and re-quoted) instead of the file content itself, and every
  # server reading it back failed with "Invalid credentials file format."
  printf '%s=%s' "$1" "$(cat "$2")"
}

SECRETS=()
SECRETS+=("$(emit MCP_GOOGLE_OAUTH_KEYS "$KEYS")")

if [ "$DO_CAL" = 1 ]; then
  log "--- Calendar: a browser will open. Consent as the account whose calendars it should use. ---"
  GOOGLE_OAUTH_CREDENTIALS="$KEYS" \
  GOOGLE_CALENDAR_MCP_TOKEN_PATH="$WORK/cal-tokens.json" \
    npx -y "@cocal/google-calendar-mcp@${CAL_VERSION}" auth
  [ -s "$WORK/cal-tokens.json" ] || die "calendar auth produced no token file"
  SECRETS+=("$(emit MCP_GCAL_TOKEN "$WORK/cal-tokens.json")")
fi

if [ "$DO_GMAIL" = 1 ]; then
  log "--- Gmail: consent as the HOUSEHOLD account, scopes $GMAIL_SCOPES ---"
  # gmail-mcp's OAuth callback hardcodes localhost:3000 unless a positional
  # http(s):// argv entry overrides it (any arg starting with http(s):// -
  # see parseCallbackArg in the package). 3000 is a common dev-server port,
  # so a laptop with something else already listening there fails auth with
  # no way around it short of this override. A Desktop-app OAuth client
  # accepts any localhost port for its loopback redirect, so this needs no
  # change on Google's side - 3501 just avoids calendar's own 3500 above.
  GMAIL_OAUTH_PATH="$KEYS" \
  GMAIL_CREDENTIALS_PATH="$WORK/gmail-credentials.json" \
    npx -y "@klodr/gmail-mcp@${GM_VERSION}" auth "--scopes=${GMAIL_SCOPES}" \
      "http://localhost:3501/oauth2callback"
  [ -s "$WORK/gmail-credentials.json" ] || die "gmail auth produced no token file"
  SECRETS+=("$(emit MCP_GMAIL_TOKEN "$WORK/gmail-credentials.json")")
fi

cat >&2 <<'EOF'

--- Done. Run this to ship them (one command, so it restarts the machine once):

EOF
printf 'fly secrets set \\\n'
printf "  '%s' \\\\\n" "${SECRETS[@]}"
printf '  --app "${FLY_APP:-memory-agent-proud-island-3747}"\n'

# One client secret variable serves both servers, so shipping a new client for
# one strands a token the other was issued by the old client.
if [ "$DO_GMAIL" = 0 ]; then
  cat >&2 <<'EOF'

If Gmail was connected before with a DIFFERENT OAuth client, its token stops
working now. Remove it, or /healthz will report gmail as expired:

  fly secrets unset MCP_GMAIL_TOKEN --app <app>
EOF
elif [ "$DO_CAL" = 0 ]; then
  cat >&2 <<'EOF'

If Calendar was connected with a DIFFERENT OAuth client, its token stops working
now. Run this with --with-gmail instead, to renew both from one client.
EOF
fi

cat >&2 <<'EOF'

Then check /healthz. Under `mcp_catalog`, each server you connected should report
`"state": "ready"`, and within fifteen minutes `"refresh": "valid"` - which is
Google itself confirming the grant, rather than us confirming the variable is set.

  "state": "missing"   that variable did not arrive (expected for a server you
                       chose not to connect)
  "state": "expired"   Google refused the grant; consent again. If a calendar-only
                       token dies after a week, the app was still in Testing when
                       you consented
  "refresh": "unknown" the check could not be completed - not an expiry

These values are credentials to a live account. Do not paste them into a file in
this repo, a bead, or the knowledge base - `fly secrets` is the only place they
belong.
EOF

if [ "$DO_GMAIL" = 1 ]; then
  cat >&2 <<'EOF'

Unless this is an Internal Workspace app, everything connected through this
client expires in SEVEN DAYS, calendar included. Gmail's `days_left` in /healthz
counts it down and the chat page warns at two days or fewer. Put a reminder in
your own calendar as well: this app has no scheduler, so nothing chases you.
EOF
fi
