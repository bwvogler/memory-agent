# shellcheck shell=bash
# What the deploy scripts share (deploy_household.sh, deploy_public_site.sh).
# Sourced, never run. The caller has run `set -euo pipefail` and set FLY_APP,
# APP_COMMIT, HEAD_REF and HEAD_REMOTE.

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
