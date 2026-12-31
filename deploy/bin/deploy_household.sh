#!/usr/bin/env bash
# Deploy the app to one household and check that it came up.
#
# Run from a checkout of the app repository at the commit to deploy: fly.toml
# and the Dockerfile are read from the working directory. Called once per
# household by whichever workflow holds that household's deploy token - an
# operator's private repository (deploy/operator-template/), or this
# repository's own CI until its deploy jobs move there. The steps live here
# and not in a workflow's YAML so that every operator runs the same ones, and
# a fix reaches them all without anyone copying a workflow again.
#
#   FLY_APP        the household's Fly app
#   APP_URL        where its /healthz answers
#   BEADS_PREFIX   its bead prefix, from the registry
#   APP_COMMIT     the commit being deployed (the checkout's own)
#   FLY_API_TOKEN  a deploy token for that one app
#   HEAD_REF       the branch APP_COMMIT must still be the head of. Empty for
#                  an operator pinned to a commit, where nothing can move.
#   HEAD_REMOTE    the remote that branch is read from (default: origin)
#   CONFIG_REPO    optional, for a run started from an operator's private
#   CONFIG_REF     repository: its owner/name, the branch the run is on, and
#   CONFIG_SHA     the commit of it the run was planned from. Read with `gh`,
#                  which needs GH_TOKEN. With these, a run planned from an
#                  operator.json that has since changed deploys nothing.
#   TOKEN_HINT     where the token is expected, for the error that says it is
#                  missing
#   FLY_REGION     optional: the region the app's volume was made in. Passed
#                  for a household Terraform provisioned, so that a first
#                  deploy puts the machine beside that volume and not in
#                  fly.toml's region.
#   TYPESAFE_API_KEY  optional; staged on Fly if set
#
# Secrets are read from the environment and never taken as arguments, so none
# appears in a process list.
set -euo pipefail

: "${FLY_APP:?}" "${APP_URL:?}" "${BEADS_PREFIX:?}" "${APP_COMMIT:?}"
HEAD_REF="${HEAD_REF:-}"
HEAD_REMOTE="${HEAD_REMOTE:-origin}"
IDLE_LIMIT="${IDLE_LIMIT:-1800}"
IDLE_INTERVAL="${IDLE_INTERVAL:-20}"
VERIFY_TRIES="${VERIFY_TRIES:-20}"
VERIFY_INTERVAL="${VERIFY_INTERVAL:-15}"

# Optional secrets the app reads, kept beside the deploy token so a key is
# entered once, in GitHub, and never typed into a shell.
OPTIONAL_SECRETS=(TYPESAFE_API_KEY)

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

# A deploy mid-turn kills that turn. It ends visibly rather than hanging, but
# cutting someone off is still worse than waiting a few minutes. A turn hard-
# times out at 15 minutes, so still busy after 30 means a wedged turn - which
# is exactly what a restart fixes, so deploy anyway rather than never.
#
# The first request may wake a suspended machine; that is harmless. An
# unreachable or unmounted app is not a reason to wait - it is a reason to
# deploy.
wait_idle() {
  local deadline body busy
  deadline=$(( $(date +%s) + IDLE_LIMIT ))
  while :; do
    body=$(curl -sS --max-time 30 "$APP_URL/healthz" || true)
    busy=$(jq -r '.busy | tostring' <<<"$body" 2>/dev/null || true)
    if [ "$busy" != "true" ]; then
      echo "Not busy (busy=${busy:-unknown}); deploying."
      return 0
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "::warning::Still busy after $(( IDLE_LIMIT / 60 )) minutes; deploying anyway - a turn that outlives its own timeout is wedged."
      return 0
    fi
    echo "A turn is running; checking again in ${IDLE_INTERVAL}s."
    sleep "$IDLE_INTERVAL"
  done
}

# Staged, not set: `--stage` saves the value without touching the machine, and
# the `flyctl deploy` below is what applies it - so this costs no second
# restart. Through stdin rather than as an argument.
#
# A secret that is not configured is skipped, which is the shipped state:
# unset means app/decide.py never makes a request (docs/decisions/0022). One
# that IS configured and cannot be staged fails rather than deploying without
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

# BEADS_PREFIX comes from the registry rather than a Fly secret, so the file
# that refuses a duplicate is also the one that sets it. APP_COMMIT is how the
# app knows what it is running, which scripts/deploy_plan.py diffs against. A
# deploy that leaves them out (`fly deploy` by hand) falls back to `kb`, which
# is harmless once a ledger exists (kb.effective_beads_prefix), and reports no
# commit, which the next plan reads as "unknown" and deploys over.
deploy() {
  local region=()
  if [ -n "${FLY_REGION:-}" ]; then region=(--primary-region "$FLY_REGION"); fi
  flyctl deploy --remote-only -a "$FLY_APP" \
    --env "BEADS_PREFIX=$BEADS_PREFIX" \
    --env "APP_COMMIT=$APP_COMMIT" \
    "${region[@]}"
}

# `fly deploy` already waits on Fly's own health check, which only asks
# whether /healthz answers. The fields that say the app is actually usable,
# and is the commit and household it should be, are checked here. No `-f` on
# curl: /healthz answers 503 with a JSON body when the KB is not mounted, and
# that body is what to log.
verify() {
  local i body got
  for i in $(seq 1 "$VERIFY_TRIES"); do
    body=$(curl -sS --max-time 30 "$APP_URL/healthz" || true)
    if jq -e '.kb_mounted == true and .transcripts == "ready"' <<<"$body" >/dev/null 2>&1; then
      jq '{kb_mounted, transcripts, busy, commit, beads_prefix, ledger_prefixes, search: .search.state}' <<<"$body"
      got=$(jq -r '.commit // ""' <<<"$body")
      if [ "$got" != "$APP_COMMIT" ]; then
        error "$FLY_APP reports commit '${got:-none}' after deploying $APP_COMMIT."
        exit 1
      fi
      got=$(jq -r '.beads_prefix' <<<"$body")
      if [ "$got" != "$BEADS_PREFIX" ]; then
        error "$FLY_APP reports bead prefix '$got', but the registry says '$BEADS_PREFIX'."
        exit 1
      fi
      # What the ledgers on the volume were created with, which is what ids
      # are actually made of. A registry edit to an existing household's
      # prefix renames nothing, and lands here.
      if jq -e '.ledger_prefixes == null' <<<"$body" >/dev/null; then
        echo "::warning::$FLY_APP could not read its ledgers' prefixes at startup; the prefix check covers only the configured value."
      elif ! jq -e --arg p "$BEADS_PREFIX" '.ledger_prefixes | all(. == $p)' <<<"$body" >/dev/null; then
        error "$FLY_APP's ledgers use $(jq -c '.ledger_prefixes' <<<"$body"), but the registry says '$BEADS_PREFIX'. A prefix is fixed when a ledger is created; restore the registry's old value."
        exit 1
      fi
      return 0
    fi
    echo "Not ready yet (attempt $i): $body"
    sleep "$VERIFY_INTERVAL"
  done
  error "Deployed, but /healthz never reported kb_mounted=true and transcripts=ready."
  exit 1
}

check_head
check_token
wait_idle
check_head
stage_secrets
deploy
verify
