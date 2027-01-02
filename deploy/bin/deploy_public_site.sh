#!/usr/bin/env bash
# Deploy the public sites app and check that it came up
# (publicsite/, docs/decisions/0032).
#
# Run from a checkout of the app repository at the commit to deploy. The
# public app is a second program with its own Dockerfile and fly.toml under
# publicsite/, and that directory is the whole build context, so its image
# cannot contain anything else in the repository.
#
#   FLY_APP        the public app's Fly app
#   APP_URL        where its /healthz answers
#   APP_COMMIT     the commit being deployed (the checkout's own)
#   FLY_API_TOKEN  a deploy token for that one app
#   HEAD_REF       the branch APP_COMMIT must still be the head of. Empty for
#                  an operator pinned to a commit.
#   HEAD_REMOTE    the remote that branch is read from (default: origin)
#   CONFIG_REPO, CONFIG_REF, CONFIG_SHA
#                  as for deploy_household.sh: a run planned from an
#                  operator.json that has since changed deploys nothing
#   TOKEN_HINT     where the token is expected, for the error that says it is
#                  missing
#   FLY_REGION     optional: where the machine goes, instead of fly.toml's
#   GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET
#                  optional; staged on Fly if set
#
# Secrets are read from the environment and never taken as arguments, so none
# appears in a process list.
#
# No wait for idle: this app holds no turn and no state, and a request cut
# off by the restart is one page load a visitor repeats.
set -euo pipefail

: "${FLY_APP:?}" "${APP_URL:?}" "${APP_COMMIT:?}"
HEAD_REF="${HEAD_REF:-}"
HEAD_REMOTE="${HEAD_REMOTE:-origin}"
VERIFY_TRIES="${VERIFY_TRIES:-12}"
VERIFY_INTERVAL="${VERIFY_INTERVAL:-10}"

# The Google sign-in client, which only a person can make. Entered once, as
# repository secrets in a browser, so that it takes no laptop and no flyctl.
# shellcheck disable=SC2034 # read by stage_secrets, in deploy_lib.sh
OPTIONAL_SECRETS=(GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET)

# shellcheck source=deploy/bin/deploy_lib.sh
. "$(dirname "$0")/deploy_lib.sh"

deploy() {
  local region=()
  if [ -n "${FLY_REGION:-}" ]; then region=(--primary-region "$FLY_REGION"); fi
  flyctl deploy publicsite --remote-only -a "$FLY_APP" \
    --env "APP_COMMIT=$APP_COMMIT" \
    "${region[@]}"
}

# `configured` is false when a setting is missing, and the app's log names
# which: on a new app that is the Google client's id and secret, the two a
# person sets. `api.mismatched` counts households whose database functions
# are not the version this build was written against. The wiki app creates
# them, so the two programs can be a deploy apart, and that is a warning.
verify() {
  local i body got
  for i in $(seq 1 "$VERIFY_TRIES"); do
    body=$(curl -sS --max-time 30 "$APP_URL/healthz" || true)
    if jq -e '.ok == true' <<<"$body" >/dev/null 2>&1; then
      jq '{configured, commit, households, api_version, api}' <<<"$body"
      got=$(jq -r '.commit // ""' <<<"$body")
      if [ "$got" != "$APP_COMMIT" ]; then
        error "$FLY_APP reports commit '${got:-none}' after deploying $APP_COMMIT."
        exit 1
      fi
      if ! jq -e '.configured == true' <<<"$body" >/dev/null; then
        error "$FLY_APP is running $APP_COMMIT but is not configured, so nobody can sign in. Its logs name the missing setting (fly logs -a $FLY_APP)."
        exit 1
      fi
      if ! jq -e '.api.mismatched == 0' <<<"$body" >/dev/null; then
        echo "::warning::A household's database functions are a different version from this build's. Deploy that household's app."
      fi
      return 0
    fi
    echo "Not ready yet (attempt $i): $body"
    sleep "$VERIFY_INTERVAL"
  done
  error "Deployed, but /healthz never answered ok."
  exit 1
}

check_head
check_token
stage_secrets
deploy
verify
