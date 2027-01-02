# shellcheck shell=bash
# What the deploy scripts share (deploy_household.sh, deploy_public_site.sh).
# Sourced, never run. The caller has run `set -euo pipefail` and set FLY_APP,
# APP_COMMIT, HEAD_REF and HEAD_REMOTE, and OPTIONAL_SECRETS if it stages any.

error() { echo "::error::$*"; }

# Re-running an old run's failed jobs reuses its plan and its commit, so
# without this the re-run would roll the household back to that commit. It
# fails rather than passes, because a deploy that reports success for a commit
# it did not deploy is how a merge ends up never deployed. Called again just
# before `flyctl deploy`, since the branch can move during the idle wait.
check_head() {
  local head
  # A pinned app commit cannot move, but the pin can: it is a line in the
  # operator's repository. A re-run of an old run there still carries the
  # old pin, and would put the household back on it.
  if [ -n "${CONFIG_REPO:-}" ]; then
    : "${CONFIG_REF:?}" "${CONFIG_SHA:?}"
    head=$(gh api "repos/$CONFIG_REPO/commits/$CONFIG_REF" --jq .sha) || head=""
    if [ "$head" != "$CONFIG_SHA" ]; then
      error "$CONFIG_REPO's $CONFIG_REF is at ${head:-(unreadable)}, not $CONFIG_SHA, which this run was planned from. Its config may have changed; the run for $CONFIG_REF's head deploys instead."
      exit 1
    fi
  fi
  [ -n "$HEAD_REF" ] || return 0
  head=$(git ls-remote "$HEAD_REMOTE" "refs/heads/$HEAD_REF" | cut -f1) || head=""
  if [ "$head" != "$APP_COMMIT" ]; then
    error "$HEAD_REF is at ${head:-(unreadable)}, not $APP_COMMIT. Deploying this commit would roll $FLY_APP back; the run for $HEAD_REF's head deploys it instead."
    exit 1
  fi
}

check_token() {
  if [ -z "${FLY_API_TOKEN:-}" ]; then
    error "No deploy token for $FLY_APP${TOKEN_HINT:+ ($TOKEN_HINT)}. Create one with: fly tokens create deploy -a $FLY_APP"
    exit 1
  fi
}

# Staged, not set: `--stage` saves the value without touching the machine, and
# the `flyctl deploy` below is what applies it - so this costs no second
# restart. Through stdin rather than as an argument.
#
# A secret that is not configured is skipped: a household without a
# TYPESAFE_API_KEY is the shipped state (docs/decisions/0022), and the Google
# client may have been set on Fly by hand. One that IS configured and cannot be staged fails rather than deploying without
# it - a deploy that quietly dropped the key would look exactly like the
# feature being off. Removing it where it is configured does NOT remove a key
# already on Fly - that takes `fly secrets unset`.
#
# It reaches Fly only when something deploys: rotating a key does nothing
# until the next deploy.
stage_secrets() {
  local name value
  for name in "${OPTIONAL_SECRETS[@]}"; do
    value="${!name:-}"
    if [ -z "$value" ]; then
      echo "$name is not configured for $FLY_APP; nothing to stage."
      continue
    fi
    if ! printf '%s=%s\n' "$name" "$value" | flyctl secrets import --stage -a "$FLY_APP"; then
      error "Could not stage $name on Fly. If the deploy token may not set secrets, either set it by hand (fly secrets set $name=... -a $FLY_APP) and remove it here, or replace the deploy token with one that can."
      exit 1
    fi
    echo "Staged $name; the deploy below applies it."
  done
}
