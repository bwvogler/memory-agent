#!/usr/bin/env bash
# Make the database roles household tables and public sites run as, and hand
# each app the one connection string it needs (docs/decisions/0032).
#
# A household table is a real table the agent restructures by writing SQL,
# and a public site reaches one through SQL a person approved. Each of those
# runs as a role that can do that and nothing else. This script creates the
# roles by plain SQL, so they inherit nothing, runs the two grants files,
# checks what it made, and stages:
#
#   KB_TABLES_DATABASE_URL    on the household's app: household_agent, the
#                             role the agent's SQL and the Tables view use
#   SITE_DATABASE_<HANDLE>    on the public sites app: site_public, which
#                             may call the functions in `site_api` and no more
#
# The second half runs only when SITE_FLY_APP is set. Tables work without a
# public site; a site needs tables.
#
#   KB_OWNER_URL          the KB database, as the role that owns it
#   AGENT_ROLE_PASSWORD   the password a NEW household_agent is given
#   HOUSEHOLD_GRANTS_SQL  path to scripts/household-roles.sql
#   FLY_APP               the household's app
#   FLY_API_TOKEN         a token that may set secrets on every app named here
#
#   SITE_FLY_APP          optional: the public sites app
#   SITE_HANDLE           the household's handle there
#   SITE_ROLE_PASSWORD    the password a NEW site_public is given
#   SITE_GRANTS_SQL       path to scripts/site-public-role.sql
#
# It can run before the app's first start: neither grants file names a table
# the app creates. The password rule is mount_role.sh's, held per secret: a
# role whose connection string an app already holds keeps its password.
set -euo pipefail

: "${KB_OWNER_URL:?}" "${AGENT_ROLE_PASSWORD:?}" "${HOUSEHOLD_GRANTS_SQL:?}" "${FLY_APP:?}"
AGENT="household_agent"   # the names the grants files are written for
SITE="household_site"
PUBLIC="site_public"

# shellcheck source=deploy/bin/roles_lib.sh
. "$(dirname "$0")/roles_lib.sh"

site_secret=""
if [ -n "${SITE_FLY_APP:-}" ]; then
  : "${SITE_HANDLE:?}" "${SITE_ROLE_PASSWORD:?}" "${SITE_GRANTS_SQL:?}"
  # The same rule as the public app's own (publicsite/config.py HANDLE). The
  # handle becomes part of a secret's name, where a hyphen is not allowed
  # and an underscore cannot be in a handle, so no two handles share one.
  if ! [[ "$SITE_HANDLE" =~ ^[a-z][a-z0-9-]{1,29}$ ]]; then
    error "SITE_HANDLE '$SITE_HANDLE' is not a handle: a lowercase letter, then 1 to 29 lowercase letters, digits or hyphens."
    exit 1
  fi
  handle=${SITE_HANDLE//-/_}
  site_secret="SITE_DATABASE_${handle^^}"
  export SITE_ROLE_PASSWORD
fi

export AGENT_ROLE_PASSWORD
connect_owner

# Both listings before anything is made, so that a Fly that cannot be read
# stops the run with the database untouched.
holds "$FLY_APP" KB_TABLES_DATABASE_URL
agent_held=$HELD
site_held=""
if [ -n "$site_secret" ]; then
  holds "$SITE_FLY_APP" "$site_secret"
  site_held=$HELD
  # `GRANT ... WITH INHERIT FALSE, SET TRUE` in the site grants needs it.
  version=$(ask "SHOW server_version_num")
  if [ "$version" -lt 160000 ]; then
    error "Public sites need PostgreSQL 16 or later; this database is $(ask 'SHOW server_version')."
    exit 1
  fi
fi

# --- Tables ------------------------------------------------------------------

# Nothing ever logs in as household_site. It exists to own the one function
# that runs a site's approved statements, and the household grants name it.
exists=$(ask "SELECT 1 FROM pg_roles WHERE rolname = '$SITE'")
if [ -z "$exists" ]; then
  sql -c "CREATE ROLE $SITE NOLOGIN"
  say "Created role $SITE."
fi

login_role "$AGENT" AGENT_ROLE_PASSWORD "$agent_held" "$FLY_APP"
stage_agent=$STAGE

sql -f "$HOUSEHOLD_GRANTS_SQL"

member_of_nothing "$AGENT" "the agent's SQL reaches what those roles can"
member_of_nothing "$SITE" "an approved statement reaches what those roles can"
can_login=$(ask "SELECT rolcanlogin FROM pg_roles WHERE rolname = '$SITE'")
if [ "$can_login" != "f" ]; then
  error "$SITE can log in. Nothing should: ALTER ROLE $SITE NOLOGIN, then run this again."
  exit 1
fi
# The check the app makes at startup (app/tablestore.py), made here first: a
# role that can read the change record is not confined to its own schema.
# Only where the app has made that table already.
reads=$(ask "SELECT CASE WHEN to_regclass('public.table_changes') IS NULL THEN false ELSE has_table_privilege('$AGENT', 'public.table_changes', 'SELECT') END")
if [ "$reads" != "f" ]; then
  error "$AGENT can read public.table_changes, so it is not confined to the household's tables. The app would refuse it."
  exit 1
fi

if [ -n "$stage_agent" ]; then
  stage_role_url "$FLY_APP" KB_TABLES_DATABASE_URL "$AGENT" AGENT_ROLE_PASSWORD asyncpg
  say "Staged KB_TABLES_DATABASE_URL on $FLY_APP; it applies at the next deploy. /healthz then reports tables: ready."
else
  say "Table grants are in place. Nothing to stage on $FLY_APP."
fi

[ -n "$site_secret" ] || exit 0

# --- Public sites ------------------------------------------------------------

login_role "$PUBLIC" SITE_ROLE_PASSWORD "$site_held" "$SITE_FLY_APP"
stage_public=$STAGE

sql -f "$SITE_GRANTS_SQL"

member_of_nothing "$PUBLIC" "a visitor's request reaches what those roles can"
# The app creates site_api.run while acting as household_site, so that the
# function is owned by it. If the grant above did not take, the app fails at
# startup instead; say so here.
switches=$(ask "SELECT pg_has_role(current_user, '$SITE', 'SET')")
if [ "$switches" != "t" ]; then
  error "The owning role cannot SET ROLE $SITE, so the app cannot create the function that runs a site's statements."
  exit 1
fi

if [ -n "$stage_public" ]; then
  stage_role_url "$SITE_FLY_APP" "$site_secret" "$PUBLIC" SITE_ROLE_PASSWORD asyncpg
  say "Staged $site_secret on $SITE_FLY_APP; it applies at that app's next deploy."
else
  say "Site grants are in place. Nothing to stage on $SITE_FLY_APP."
fi
