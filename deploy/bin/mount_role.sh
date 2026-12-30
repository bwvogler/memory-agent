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
# An existing role's password is never changed. The app that is running reads
# its connection string again at every cold start, and a staged secret does
# not reach it until the next deploy: a changed password would lock the wiki
# out in between.
set -euo pipefail

: "${KB_OWNER_URL:?}" "${MOUNT_ROLE_PASSWORD:?}" "${GRANTS_SQL:?}" "${FLY_APP:?}"
ROLE="kb_mount"   # the name the grants file is written for

error() { echo "::error::$*"; }

# libpq reads its connection from the environment, so neither password is
# ever an argument. psql does not take a whole URL that way, so the owner's is
# split into the variables it does read. A parameter this does not know is
# refused: silently dropping an `sslmode` would be a different connection.
export KB_OWNER_URL MOUNT_ROLE_PASSWORD
export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-30}"
eval "$(python3 - <<'PY'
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
)"
sql() { psql -X -q -v ON_ERROR_STOP=1 "$@"; }
ask() { sql -At -c "$1"; }

# Assigned before it is tested, so a database that cannot be reached stops
# here as itself and is not reported as a wiki that does not exist yet.
ready=$(ask "SELECT to_regclass('public.memory') IS NOT NULL AND to_regnamespace('tigerfs') IS NOT NULL")
if [ "$ready" != "t" ]; then
  error "The wiki's tables do not exist yet. Deploy $FLY_APP and let it start once, then run this again."
  exit 1
fi

created=""
exists=$(ask "SELECT 1 FROM pg_roles WHERE rolname = '$ROLE'")
if [ -n "$exists" ]; then
  echo "Role $ROLE exists; its password is left alone."
else
  # Plain SQL, so the role inherits nothing. The password reaches the server
  # as a quoted literal built by format(), read from the environment.
  sql <<SQL
\\getenv pw MOUNT_ROLE_PASSWORD
SELECT format('CREATE ROLE $ROLE LOGIN PASSWORD %L', :'pw') \\gexec
SQL
  created=1
  echo "Created role $ROLE."
fi

sql -f "$GRANTS_SQL"

members=$(ask "SELECT string_agg(rolname, ', ') FROM pg_roles WHERE pg_has_role('$ROLE', oid, 'member') AND rolname <> '$ROLE'")
if [ -n "$members" ]; then
  error "$ROLE is a member of: $members. It must be a member of nothing, or the mount shows what those roles can see."
  exit 1
fi

if [ -z "$created" ]; then
  echo "Grants are in place. KB_MOUNT_DATABASE_URL was staged when the role was made."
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
echo "Staged KB_MOUNT_DATABASE_URL on $FLY_APP; it applies at the next deploy. /healthz then reports mount_exposes: []."
