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

# What every role-making script shares: the owner's connection, the secrets
# listing, the password rule above, the membership check.
# shellcheck source=deploy/bin/roles_lib.sh
. "$(dirname "$0")/roles_lib.sh"

export MOUNT_ROLE_PASSWORD
connect_owner

# Assigned before it is tested, so a database that cannot be reached stops
# here as itself and is not reported as a wiki that does not exist yet.
ready=$(ask "SELECT to_regclass('public.memory') IS NOT NULL AND to_regnamespace('tigerfs') IS NOT NULL")
if [ "$ready" != "t" ]; then
  error "The wiki's tables do not exist yet. Deploy $FLY_APP and let it start once, then run this again."
  exit 1
fi

# Whether the app already holds a connection string for the role decides
# what may be done to the role's password, so it is read first.
holds "$FLY_APP" KB_MOUNT_DATABASE_URL

login_role "$ROLE" MOUNT_ROLE_PASSWORD "$HELD" "$FLY_APP"

sql -f "$GRANTS_SQL"

member_of_nothing "$ROLE" "the mount shows what those roles can see"

if [ -z "$STAGE" ]; then
  say "Grants are in place. Nothing to stage."
  exit 0
fi

# The owner's connection string with the role and its password swapped in,
# whole: TigerFS is what opens this one.
stage_role_url "$FLY_APP" KB_MOUNT_DATABASE_URL "$ROLE" MOUNT_ROLE_PASSWORD
say "Staged KB_MOUNT_DATABASE_URL on $FLY_APP; it applies at the next deploy. /healthz then reports mount_exposes: []."
