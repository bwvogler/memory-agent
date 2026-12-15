#!/usr/bin/env bash
# Deploy main to this Raspberry Pi, if there is anything to deploy.
#
# Run every few minutes by memory-agent-deploy.timer (see install.sh), and by
# hand when you want to. It is the Pi's version of the `plan deploy` and
# `fly deploy` jobs in .github/workflows/ci.yml, turned inside out: the repo is
# public, so nothing on GitHub is allowed to reach into this machine, and the
# Pi asks instead. "Merging to main deploys" stays true; it just takes up to
# one timer interval longer. See docs/decisions/0022.
#
# What a timer run does, in order, stopping quietly at the first "no":
#   1. main's deploy/target must say `pi`. Otherwise Fly is production and this
#      machine leaves itself alone.
#   2. main's head must differ from the commit deployed here, and from a commit
#      that already failed here (a broken build is not retried every 5 minutes).
#   3. Something image-relevant must have changed - scripts/image-relevant.sh,
#      the same list CI uses.
#   4. CI must have passed for that exact commit: main's own run of the CI
#      workflow, which includes the arm64 container tier.
#   5. Build, wait for the agent to be idle, restart, and require /healthz to
#      report a mounted KB and a ready transcript store.
#
# Usage:
#   deploy/pi/deploy.sh              what the timer runs
#   deploy/pi/deploy.sh --force      deploy main's head even if it failed here
#                                    before, changes nothing image-relevant, or
#                                    a --sha rollback is holding. CI must still
#                                    have passed.
#   deploy/pi/deploy.sh --sha REV    deploy exactly REV: no target, relevance
#                                    or CI check. First bring-up and rollback.
#                                    Holds there until main moves (see below).
#   deploy/pi/deploy.sh status       what is deployed, and what main wants
#
# State, under PI_STATE_DIR (/var/lib/memory-agent):
#   deployed   the commit running here, written only after /healthz agreed
#   failed     a commit that did not deploy here; not retried without --force
#   hold       main's head at the moment of a --sha rollback. While main is
#              still that commit the timer leaves the rollback alone - without
#              this, five minutes after rolling back from a bad commit the
#              timer would put it straight back.
set -euo pipefail

# Everything is inside main() and the file ends with `main "$@"; exit`. Bash
# reads a script as it runs it, and step 5 checks out a different commit of
# THIS file underneath the running process - without the wrapper, the second
# half of a deploy would be executed from whatever the new version happens to
# have at the same byte offset.
main() {
    local repo state app_url github_repo
    repo="${PI_REPO_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}"
    state="${PI_STATE_DIR:-/var/lib/memory-agent}"
    app_url="${PI_APP_URL:-http://127.0.0.1:8080}"

    # The workflow whose run on main must have succeeded. See ci_state.
    local ci_workflow=".github/workflows/ci.yml"

    local idle_wait="${PI_IDLE_WAIT_SECONDS:-1800}"
    local idle_poll="${PI_IDLE_POLL_SECONDS:-20}"
    local verify_attempts="${PI_VERIFY_ATTEMPTS:-20}"
    local verify_interval="${PI_VERIFY_INTERVAL_SECONDS:-15}"

    log() { printf '%s deploy: %s\n' "$(date -Is)" "$*" >&2; }
    die() { log "FATAL: $*"; exit 1; }
    compose() { docker compose -f "$repo/deploy/pi/compose.yml" "$@"; }
    recorded() { [[ -f "$state/$1" ]] && tr -d '[:space:]' < "$state/$1" || true; }

    cd "$repo"
    github_repo="${PI_GITHUB_REPO:-$(git remote get-url origin \
        | sed -E 's#^(git@github\.com:|ssh://git@github\.com/|https://github\.com/)##; s#\.git$##')}"

    local mode=auto sha=""
    case "${1:-}" in
        "")       ;;
        --force)  mode=force ;;
        --sha)    mode=sha; sha="${2:-}"; [[ -n "$sha" ]] || die "usage: deploy.sh --sha REV" ;;
        status)   mode=status ;;
        *)        die "usage: deploy.sh [--force | --sha REV | status]" ;;
    esac

    if [[ $mode == status ]]; then
        printf 'deployed here   %s\n' "$(recorded deployed || true)"
        printf 'failed here     %s\n' "$(recorded failed || true)"
        printf 'held by --sha   %s\n' "$(recorded hold || true)"
        printf 'checkout        %s\n' "$(git rev-parse HEAD)"
        printf 'origin/main     %s (as of the last fetch)\n' "$(git rev-parse origin/main 2>/dev/null || echo unknown)"
        printf 'deploy/target   %s (on origin/main)\n' \
            "$(git show origin/main:deploy/target 2>/dev/null | tr -d '[:space:]' || echo unknown)"
        printf 'healthz         %s\n' "$(curl -sS --max-time 10 "$app_url/healthz" 2>&1 || true)"
        return 0
    fi

    mkdir -p "$state" || die "cannot create $state; run deploy/pi/install.sh, or set PI_STATE_DIR"
    # A `sudo deploy.sh` would leave root-owned state files and git objects
    # behind. The timer's user could then build and restart but not record it,
    # and would redeploy the same commit on every run.
    [[ -O "$state" ]] || die "$state belongs to another user. Run this as the user the timer runs as (not with sudo)."

    # One deploy at a time: the timer and a person at the keyboard can overlap.
    # flock rather than a lock directory, because this machine can lose power
    # mid-deploy and a lock that survives that blocks every deploy after it.
    if command -v flock >/dev/null; then
        exec 9>"$state/lock"
        flock -n 9 || { log "another deploy is running; leaving it to it."; return 0; }
    fi

    # --- decide ---------------------------------------------------------------

    local deployed failed hold new_hold=""
    deployed="$(recorded deployed)"
    failed="$(recorded failed)"
    hold="$(recorded hold)"

    if [[ $mode == sha ]]; then
        git fetch -q origin || log "WARNING: fetch failed; deploying $sha from what is already here."
        sha="$(git rev-parse --verify "${sha}^{commit}")" || die "no such commit: $sha"
        log "deploying $sha because you asked for it by name."
        # Anything other than main's head is a rollback (or a bring-up before
        # the target flips), and the timer must not undo it. Written only once
        # the deploy has succeeded, below.
        new_hold="$(git rev-parse --verify -q origin/main || true)"
        [[ "$new_hold" != "$sha" ]] || new_hold=""
    else
        # Not fatal: a home connection drops, and a unit that fails every five
        # minutes for the length of an outage buries the failures that matter.
        if ! git fetch -q origin main; then
            log "could not fetch origin/main; will try again next run."
            return 0
        fi
        sha="$(git rev-parse origin/main)"

        local target
        target="$(git show "$sha:deploy/target" 2>/dev/null | tr -d '[:space:]' || true)"
        if [[ "$target" != pi ]]; then
            log "deploy/target on main is '${target:-missing}', not pi; this machine is not production. Nothing to do."
            return 0
        fi

        if [[ "$sha" == "$deployed" ]]; then
            return 0   # the usual answer, every five minutes: say nothing
        fi

        if [[ $mode != force ]]; then
            if [[ -n "$hold" && "$sha" == "$hold" ]]; then
                log "holding at ${deployed:-nothing}: you deployed it with --sha while main was at $sha. A new commit on main, or --force, releases the hold."
                return 0
            fi

            if [[ "$sha" == "$failed" ]]; then
                log "$sha already failed to deploy here; waiting for a new commit. --force retries it."
                return 0
            fi

            # Relevance before CI: the diff is local and free, the CI answer is
            # a rate-limited API call. A skip is NOT recorded as a deploy, for
            # the reason CI's plan job gives - the base must stay the commit
            # that is really running, or a later diff would start too late.
            #
            # Captured, then fed in - not piped. The filter exits at its first
            # match, and under pipefail a `git diff` killed by that closed pipe
            # would turn "yes, relevant" into a non-zero status that reads as no.
            #
            # The filter is the NEW commit's copy, run from a temp file: the
            # checkout still holds the old one, and a commit that adds a path
            # to the list is exactly the commit the old list would skip. And
            # only exit status 1 means "nothing relevant". Anything else - a
            # missing file, a syntax error - is a broken filter, and reading
            # that as "no" would stop every deploy while reporting nothing.
            if [[ -n "$deployed" ]] && git cat-file -e "${deployed}^{commit}" 2>/dev/null; then
                local changed filter rc=0
                changed="$(git diff --name-only "$deployed" "$sha")"
                filter="$(mktemp)"
                git show "$sha:scripts/image-relevant.sh" > "$filter" \
                    || { rm -f "$filter"; die "cannot read scripts/image-relevant.sh at $sha"; }
                bash "$filter" pi <<<"$changed" || rc=$?
                rm -f "$filter"
                case $rc in
                    0) ;;
                    1) return 0 ;;
                    *) die "scripts/image-relevant.sh at $sha exited $rc; cannot tell whether $sha needs deploying." ;;
                esac
            fi
        fi

        # Not skipped by --force. Forcing is for "it failed here" and "the
        # filter says nothing changed"; it is not a way to ship a commit whose
        # tests did not pass. --sha is the one way past this, and says so.
        case "$(ci_state "$sha")" in
            green)   ;;
            pending) log "CI has not finished for $sha (or never ran, e.g. [skip ci]); will look again next run."; return 0 ;;
            failed)  log "CI FAILED for $sha; not deploying it."; return 0 ;;
            *)       log "could not read CI results for $sha; will look again next run."; return 0 ;;
        esac
        log "deploying $sha (was ${deployed:-nothing})."
    fi

    # --- act ------------------------------------------------------------------

    # Fails loudly on a modified tracked file, which is right: a checkout
    # somebody has been editing in place is not something to build over.
    git checkout -q --detach "$sha" || die "could not check out $sha; is the checkout dirty?"

    # Build BEFORE waiting for idle. A build on a Pi takes minutes and does not
    # touch the running container, so the wait should come after it, not before.
    if ! compose build app; then
        echo "$sha" > "$state/failed"
        die "build failed for $sha. The running container is untouched."
    fi

    # A restart mid-turn cuts someone off. A turn hard-times out at 15 minutes,
    # so still busy after 30 means it is wedged - which a restart is the cure
    # for. An app that does not answer at all is not a reason to wait either.
    local deadline body busy
    deadline=$(( $(date +%s) + idle_wait ))
    while :; do
        body="$(curl -sS --max-time 30 "$app_url/healthz" 2>/dev/null || true)"
        busy="$(jq -r '.busy | tostring' <<<"$body" 2>/dev/null || true)"
        [[ "$busy" == true ]] || break
        if (( $(date +%s) >= deadline )); then
            log "WARNING: still busy after ${idle_wait}s; restarting anyway - a turn that outlives its own timeout is wedged."
            break
        fi
        sleep "$idle_poll"
    done

    if ! compose up -d --remove-orphans; then
        echo "$sha" > "$state/failed"
        die "docker compose up failed for $sha."
    fi

    local i
    for (( i = 1; i <= verify_attempts; i++ )); do
        body="$(curl -sS --max-time 30 "$app_url/healthz" 2>/dev/null || true)"
        if jq -e '.kb_mounted == true and .transcripts == "ready"' <<<"$body" >/dev/null 2>&1; then
            echo "$sha" > "$state/deployed"
            # A rollback must not forgive the commit it rolled back from, so
            # --sha clears the marker only for the commit it names.
            if [[ $mode != sha || "$sha" == "$failed" ]]; then
                rm -f "$state/failed"
            fi
            if [[ -n "$new_hold" ]]; then
                echo "$new_hold" > "$state/hold"
                log "holding here while main stays at $new_hold."
            else
                rm -f "$state/hold"
            fi
            log "deployed $sha: $(jq -c '{kb_mounted, transcripts, busy, search: .search.state}' <<<"$body")"
            # Old image layers pile up on a small SSD. Dangling ones only.
            docker image prune -f >/dev/null 2>&1 || true
            return 0
        fi
        sleep "$verify_interval"
    done

    # No automatic rollback. Startup has already seeded bootstrap files and
    # closed shipped beads for this commit, and neither is undone by starting
    # an older image - so going back is a decision, made with --sha.
    echo "$sha" > "$state/failed"
    die "started $sha, but /healthz never reported kb_mounted=true and transcripts=ready. Last answer: ${body:-nothing}
Roll back with: deploy/pi/deploy.sh --sha ${deployed:-<previous commit>}"
}

# green | pending | failed | unknown, for one commit.
#
# Asks for main's own run of the CI workflow on this commit - the push event,
# on the branch main - and reads the run's overall conclusion. One answer for
# the whole workflow, so there is no list of job names here to drift from
# ci.yml, and a job added there is required here the day it merges.
#
# It was a list of check-run names first, and that was wrong in a way that
# only real data showed: one commit can carry the same check name several
# times (a branch pushed at the same commit, a pull request's run beside the
# push's), and a cancelled duplicate read as "CI failed". Scoping to main's
# push run is what makes the answer about the merge and nothing else. If there
# are several (a re-run is the same run; a second push of the same commit is
# not), the newest decides.
#
# Unauthenticated on purpose: the repo is public, and a token on this machine
# would be one more secret for nothing. That means GitHub's anonymous rate
# limit (60 requests an hour per address), which is why this is the LAST check
# rather than the first - it is only reached when there is really something new.
ci_state() {
    local sha="$1" body
    body="$(curl -fsS --max-time 30 -H 'Accept: application/vnd.github+json' \
        "https://api.github.com/repos/${github_repo}/actions/runs?head_sha=${sha}&branch=main&event=push&per_page=50")" \
        || { echo unknown; return 0; }
    jq -r --arg wf "$ci_workflow" '
        [ .workflow_runs[] | select(.path == $wf and .event == "push" and .head_branch == "main") ]
        | sort_by(.created_at) | last
        | if . == null or .status != "completed" then "pending"
          elif .conclusion == "success" then "green"
          else "failed" end' <<<"$body" 2>/dev/null || echo unknown
}

main "$@"; exit
