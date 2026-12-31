#!/usr/bin/env bash
# Make the database role a household's wiki is mounted with, and hand the app
# its connection string.
#
# TigerFS shows every table its role can see as a directory, where plain file
# writes edit and drop it. So the mount gets a role that can see the wiki and
# nothing else (scripts/kb-mount-role.sql, docs/decisions/0024). This script
# creates that role, runs the grants, checks the role inherited nothing, and
# stages KB_MOUNT_DATABASE_URL on the app.
#
# Run it only after the app has started once: the grants name the wiki's own
# tables, which TigerFS creates at the first mount.
#
#   KB_OWNER_URL         the KB database, as the role that owns it
#   MOUNT_ROLE_PASSWORD  the password a NEW role is given
#   GRANTS_SQL           path to scripts/kb-mount-role.sql
#   FLY_APP              the app to stage the connection string on
#   FLY_API_TOKEN        a token that may set that app's secrets
#
# The password of a role the app already holds a connection string for is
# never changed. The app that is running reads that string again at every
# cold start, and a staged secret does not reach it until the next deploy: a
# changed password would lock the wiki out in between. A role the app holds
# nothing for is one an earlier run made and then failed to hand over; that
# one is given a new password, since nothing else can finish the job.
set -euo pipefail

: "${KB_OWNER_URL:?}" "${MOUNT_ROLE_PASSWORD:?}" "${GRANTS_SQL:?}" "${FLY_APP:?}"
ROLE="kb_mount"   # the name the grants file is written for

error() { echo "::error::$*"; }

# What this run did, on the run's summary page as well as in the log:
# Terraform hides a provisioner's output when a value it was handed is
# ephemeral, so a successful apply otherwise says nothing. Never a secret.
say() {
  echo "$*"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    echo "- $*" >> "$GITHUB_STEP_SUMMARY" || true
  fi
}

# libpq reads its connection from the environment, so neither password is
# ever an argument. psql does not take a whole URL that way, so the owner's is
# split into the variables it does read. A parameter this does not know is
# refused: silently dropping an `sslmode` would be a different connection.
export KB_OWNER_URL MOUNT_ROLE_PASSWORD
export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-30}"
# Into a variable first: the status of a substitution written straight into
# `eval` is thrown away, and a refused URL would then go on to psql with
# whatever connection the environment already described.
connection=$(python3 - <<'PY'
import os
import shlex
import sys
from urllib.parse import parse_qsl, unquote, urlsplit

PARAMS = {
    "sslmode": "PGSSLMODE",
    "channel_binding": "PGCHANNELBINDING",
    "sslrootcert": "PGSSLROOTCERT",
    "options": "PGOPTIONS",
}
url = urlsplit(os.environ["KB_OWNER_URL"])
found = {
    "PGHOST": url.hostname or "",
    "PGPORT": str(url.port or 5432),
    "PGUSER": unquote(url.username or ""),
    "PGPASSWORD": unquote(url.password or ""),
    "PGDATABASE": unquote(url.path.lstrip("/")),
}
for key, value in parse_qsl(url.query):
    if key not in PARAMS:
        sys.exit(f"KB_OWNER_URL has a parameter this script does not pass on: {key}")
    found[PARAMS[key]] = value
if not all(found[k] for k in ("PGHOST", "PGUSER", "PGDATABASE")):
    sys.exit("KB_OWNER_URL is not a postgres URL with a host, a role and a database")
for name, value in found.items():
    print(f"export {name}={shlex.quote(value)}")
PY
)
eval "$connection"
sql() { psql -X -q -v ON_ERROR_STOP=1 "$@"; }
ask() { sql -At -c "$1"; }

# Assigned before it is tested, so a database that cannot be reached stops
# here as itself and is not reported as a wiki that does not exist yet.
ready=$(ask "SELECT to_regclass('public.memory') IS NOT NULL AND to_regnamespace('tigerfs') IS NOT NULL")
if [ "$ready" != "t" ]; then
  error "The wiki's tables do not exist yet. Deploy $FLY_APP and let it start once, then run this again."
  exit 1
fi

# Whether the app already holds a connection string for the role decides
# what may be done to the role's password, so it is read first, and read
# whole: a listing that fails must stop here and not read as "no secret".
# The answer is read into a variable too, so that a jq that is missing, or a
# listing that is not the JSON list expected, is also a stop. Tested in an
# `if`, either would read as "holds nothing" and change a password in use.
listing=$(flyctl secrets list -a "$FLY_APP" --json)
held=$(jq 'if type == "array" then any(.[]; (.Name // .name) == "KB_MOUNT_DATABASE_URL") else error("not a list") end' <<<"$listing")
# Only the two answers jq can give. For a listing that came back empty it
# gives neither and still exits 0, and "not true" is not "holds nothing".
case "$held" in
  true) held=1 ;;
  false) held="" ;;
  *) error "Could not tell whether $FLY_APP holds KB_MOUNT_DATABASE_URL: its secrets listing was empty."; exit 1 ;;
esac

# Plain SQL, so the role inherits nothing. The password reaches the server
# as a quoted literal built by format(), read from the environment.
set_password() {  # set_password CREATE|ALTER
  sql <<SQL
\\getenv pw MOUNT_ROLE_PASSWORD
SELECT format('$1 ROLE $ROLE LOGIN PASSWORD %L', :'pw') \\gexec
SQL
}

stage=""
exists=$(ask "SELECT 1 FROM pg_roles WHERE rolname = '$ROLE'")
if [ -z "$exists" ]; then
  set_password CREATE
  stage=1
  say "Created role $ROLE."
elif [ -n "$held" ]; then
  say "Role $ROLE exists and $FLY_APP holds its connection string; its password is left alone."
else
  # An earlier run made the role and stopped before the app was given its
  # connection string. That password is gone, and no app holds it, which is
  # the one time changing it locks nobody out.
  set_password ALTER
  stage=1
  say "Role $ROLE exists but $FLY_APP was never given its connection string; set a new password."
fi

sql -f "$GRANTS_SQL"

members=$(ask "SELECT string_agg(rolname, ', ') FROM pg_roles WHERE pg_has_role('$ROLE', oid, 'member') AND rolname <> '$ROLE'")
if [ -n "$members" ]; then
  error "$ROLE is a member of: $members. It must be a member of nothing, or the mount shows what those roles can see."
  exit 1
fi

if [ -z "$stage" ]; then
  say "Grants are in place. Nothing to stage."
  exit 0
fi

# The owner's connection string with the role and its password swapped in.
python3 - <<'PY' | flyctl secrets import --stage -a "$FLY_APP"
import os
from urllib.parse import quote, urlsplit, urlunsplit

url = urlsplit(os.environ["KB_OWNER_URL"])
host = url.hostname or ""
if ":" in host:
    host = f"[{host}]"
if url.port:
    host = f"{host}:{url.port}"
login = f"kb_mount:{quote(os.environ['MOUNT_ROLE_PASSWORD'], safe='')}"
print("KB_MOUNT_DATABASE_URL=" + urlunsplit(url._replace(netloc=f"{login}@{host}")))
PY
say "Staged KB_MOUNT_DATABASE_URL on $FLY_APP; it applies at the next deploy. /healthz then reports mount_exposes: []."
