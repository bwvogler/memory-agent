#!/usr/bin/env bash
# Wake each household's app so anything scheduled runs, and hold it awake while
# it works. Run on a timer by .github/workflows/tick.yml (docs/decisions/0030).
#
#   scripts/tick.sh [url ...]     default: every url in deploy/households.json
#
# The request itself wakes a suspended machine; the app then notices what is
# due by itself. Polling while `busy` is not politeness: the host suspends a
# machine that is receiving no requests, and a run nobody is watching sends
# none, so without this it would be frozen partway through.
#
# /healthz needs no credential and this script holds none. Fails if an app does
# not answer, which is what makes a dead one show up as a red run.
set -euo pipefail

INTERVAL="${TICK_INTERVAL:-20}"
LIMIT="${TICK_LIMIT:-1500}"

hold() {
  local url="$1" body busy deadline
  # A cold start mounts the wiki first, so the first answer may take a while.
  body=$(curl -fsS --max-time 60 --retry 5 --retry-delay 10 --retry-all-errors "$url/healthz") || {
    echo "$url did not answer" >&2
    return 1
  }
  deadline=$(( $(date +%s) + LIMIT ))
  while :; do
    busy=$(jq -r '.busy | tostring' <<<"$body" 2>/dev/null || echo unknown)
    echo "busy=$busy schedules=$(jq -c '.schedules' <<<"$body" 2>/dev/null || echo unknown)"
    [ "$busy" = "true" ] || return 0
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "still busy after ${LIMIT}s; leaving it to the next tick" >&2
      return 0
    fi
    sleep "$INTERVAL"
    body=$(curl -fsS --max-time 60 "$url/healthz") || body='{"busy": true}'
  done
}

if [ "$#" -eq 0 ]; then
  root=$(cd "$(dirname "$0")/.." && pwd)
  mapfile -t urls < <(jq -r '.households[].url' "$root/deploy/households.json")
  set -- "${urls[@]}"
fi

pids=()
for url in "$@"; do
  hold "$url" &
  pids+=("$!")
done
failed=0
for pid in "${pids[@]}"; do
  wait "$pid" || failed=1
done
exit "$failed"
