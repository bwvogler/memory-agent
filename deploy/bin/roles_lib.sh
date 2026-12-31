# shellcheck shell=bash
# shellcheck disable=SC2034 # HELD and STAGE are read by the script that sourced this
# What the scripts that make a database role share (mount_role.sh,
# table_roles.sh). Sourced, never run.
#
# Each of those scripts makes a role by plain SQL, so it inherits nothing,
# runs a grants file, checks the role is a member of nothing, and hands one
# app the role's connection string as a staged Fly secret. The password is
# made fresh for each run and kept nowhere, which is why "does the app
# already hold this connection string" decides what may be done to it.
#
# The caller has run `set -euo pipefail`. Nothing here is called inside a
# `$( )` or an `if`: bash switches `-e` off in both, and a listing that failed
# would then read as an answer.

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

# libpq reads its connection from the environment, so no password is ever an
# argument. psql does not take a whole URL that way, so the owner's is split
# into the variables it does read. A parameter this does not know is refused:
# silently dropping an `sslmode` would be a different connection.
connect_owner() {
  local connection
  export KB_OWNER_URL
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
}

sql() { psql -X -q -v ON_ERROR_STOP=1 "$@"; }
ask() { sql -At -c "$1"; }

# holds <app> <secret>: sets HELD to 1 if the app holds that secret, to ""
# if it does not, and stops the script if it cannot tell.
#
# The listing is read whole before it is searched: one that fails must stop
# here and not read as "no secret". The answer is read into a variable too,
# so that a jq that is missing, or a listing that is not the JSON list
# expected, is also a stop. Tested in an `if`, either would read as "holds
# nothing" and change a password in use.
HELD=""
holds() {
  local listing answer
  listing=$(flyctl secrets list -a "$1" --json)
  answer=$(jq --arg n "$2" 'if type == "array" then any(.[]; (.Name // .name) == $n) else error("not a list") end' <<<"$listing")
  # Only the two answers jq can give. For a listing that came back empty it
  # gives neither and still exits 0, and "not true" is not "holds nothing".
  case "$answer" in
    true) HELD=1 ;;
    false) HELD="" ;;
    *) error "Could not tell whether $1 holds $2: its secrets listing was empty."; exit 1 ;;
  esac
}

# Plain SQL, so the role inherits nothing. The password reaches the server
# as a quoted literal built by format(), read from the environment.
set_password() {  # set_password CREATE|ALTER <role> <exported variable holding the password>
  sql <<SQL
\\getenv pw $3
SELECT format('$1 ROLE $2 LOGIN PASSWORD %L', :'pw') \\gexec
SQL
}

# login_role <role> <password variable> <held> <app>: make the role, or
# decide what to do with one that exists. Sets STAGE to 1 when the role has
# a password this run chose, whose connection string must then be staged.
#
# The password of a role the app already holds a connection string for is
# never changed. The app that is running reads that string again at every
# cold start, and a staged secret does not reach it until the next deploy: a
# changed password would lock it out in between. A role the app holds
# nothing for is one an earlier run made and then failed to hand over; that
# one is given a new password, since nothing else can finish the job.
STAGE=""
login_role() {
  local role=$1 pwvar=$2 held=$3 app=$4 exists
  exists=$(ask "SELECT 1 FROM pg_roles WHERE rolname = '$role'")
  if [ -z "$exists" ]; then
    set_password CREATE "$role" "$pwvar"
    STAGE=1
    say "Created role $role."
  elif [ -n "$held" ]; then
    STAGE=""
    say "Role $role exists and $app holds its connection string; its password is left alone."
  else
    set_password ALTER "$role" "$pwvar"
    STAGE=1
    say "Role $role exists but $app was never given its connection string; set a new password."
  fi
}

# member_of_nothing <role> <what goes wrong otherwise>
member_of_nothing() {
  local members
  members=$(ask "SELECT string_agg(rolname, ', ') FROM pg_roles WHERE pg_has_role('$1', oid, 'member') AND rolname <> '$1'")
  if [ -n "$members" ]; then
    error "$1 is a member of: $members. It must be a member of nothing, or $2."
    exit 1
  fi
}

# stage_role_url <app> <secret> <role> <password variable> [asyncpg]
#
# Stages the owner's connection string with the role and its password
# swapped in, through stdin. `asyncpg` is for a string the Python apps open:
# that driver sends a parameter it does not know to the server as a setting,
# and the server refuses the connection ("unrecognized configuration
# parameter", measured with channel_binding). So for it the parameters libpq
# acts on by itself are left out, and sslmode, which it does read, is kept.
stage_role_url() {
  SECRET_NAME="$2" ROLE_NAME="$3" ROLE_PASSWORD_VAR="$4" URL_FOR="${5:-}" python3 - <<'PY' | flyctl secrets import --stage -a "$1"
import os
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

LIBPQ_ONLY = {"channel_binding", "sslrootcert"}
url = urlsplit(os.environ["KB_OWNER_URL"])
host = url.hostname or ""
if ":" in host:
    host = f"[{host}]"
if url.port:
    host = f"{host}:{url.port}"
password = os.environ[os.environ["ROLE_PASSWORD_VAR"]]
login = f"{os.environ['ROLE_NAME']}:{quote(password, safe='')}"
url = url._replace(netloc=f"{login}@{host}")
if os.environ["URL_FOR"] == "asyncpg":
    kept = [(k, v) for k, v in parse_qsl(url.query) if k not in LIBPQ_ONLY]
    url = url._replace(query=urlencode(kept))
print(os.environ["SECRET_NAME"] + "=" + urlunsplit(url))
PY
}
