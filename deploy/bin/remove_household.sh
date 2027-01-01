#!/usr/bin/env bash
# Take one household down: its Fly app, its databases, its hostname and its
# sign-in. The only script here that deletes, and it deletes for good - the
# wiki is in the Neon project.
#
# It finds each thing by the name the household module gave it
# (deploy/terraform/modules/household), so it works whether or not Terraform
# still has the household in its state. It refuses a household the registry
# still lists: removing the entry is the first step and a person's.
#
# Without CONFIRM it only says what it found. With CONFIRM set to
# "remove <household>" it deletes. Something already gone is not an error, so
# a run that stopped partway is run again. A step that fails does not stop
# the rest; the run ends red naming what is left.
#
#   HOUSEHOLD             the name it had in households.json
#   FLY_APP               its Fly app
#   CONFIRM               "remove <household>" to delete; empty to only look
#   REGISTRY, OPERATOR    paths to households.json and operator.json
#   FLY_API_TOKEN         a token that may destroy apps in the organization
#   NEON_API_KEY, CLOUDFLARE_API_TOKEN
#   DEPLOY_REPO           optional: owner/name of the repository holding the
#                         household's deploy token; needs GH_TOKEN
#   TF_DIR                optional: an initialised Terraform directory; the
#                         household is taken out of its state once all else
#                         is gone
#
# Tokens are read from the environment and sent to curl on stdin, never as
# arguments.
set -euo pipefail

: "${HOUSEHOLD:?}" "${FLY_APP:?}" "${REGISTRY:?}" "${OPERATOR:?}"
: "${FLY_API_TOKEN:?}" "${NEON_API_KEY:?}" "${CLOUDFLARE_API_TOKEN:?}"

NEON_API="${NEON_API:-https://console.neon.tech/api/v2}"
CLOUDFLARE_API="${CLOUDFLARE_API:-https://api.cloudflare.com/client/v4}"

error() { echo "::error::$*" >&2; }

say() {
  echo "$*"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    echo "- $*" >> "$GITHUB_STEP_SUMMARY" || true
  fi
}

# These go into URLs and jq filters, so their shape is checked first. The
# name's is the registry's own rule (scripts/deploy_plan.py NAME).
if ! [[ "$HOUSEHOLD" =~ ^[a-z][a-z0-9-]{0,30}$ ]]; then
  error "'$HOUSEHOLD' is not a household name."
  exit 1
fi
if ! [[ "$FLY_APP" =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]]; then
  error "'$FLY_APP' is not a Fly app name."
  exit 1
fi

delete=false
if [ -n "${CONFIRM:-}" ]; then
  if [ "$CONFIRM" != "remove $HOUSEHOLD" ]; then
    error "To delete, the confirmation must read exactly: remove $HOUSEHOLD. Nothing was deleted."
    exit 1
  fi
  delete=true
fi

# A household still in the registry is one the next deploy would bring back,
# and the way production is kept from being named here by mistake. Read into
# a variable before it is tested: a jq that failed must not read as "not
# listed".
listed=$(jq --arg n "$HOUSEHOLD" --arg a "$FLY_APP" \
  'if (.households | type) == "array"
   then any(.households[]; .name == $n or .fly_app == $a)
   else error("no households list") end' "$REGISTRY")
case "$listed" in
  false) ;;
  true)
    error "$HOUSEHOLD, or the app $FLY_APP, is still in the registry. Remove its entry from households.json first. Nothing was deleted."
    exit 1
    ;;
  *)
    error "The registry could not be read. Nothing was deleted."
    exit 1
    ;;
esac

# The entry address (deploy/terraform/modules/entry) is found at Cloudflare
# under the names a household called `entry` would have, so with one in
# operator.json that name would delete its Access application and policy.
# The address is taken away by removing `entry` from operator.json and
# applying. Read into a variable for the registry's reason above.
if [ "$HOUSEHOLD" = "entry" ]; then
  has_entry=$(jq 'if type == "object" then (.entry != null) else error("not an object") end' "$OPERATOR")
  case "$has_entry" in
    false) ;;
    true)
      error "entry is the name of the entry address in operator.json, not a household. To take that away, remove \"entry\" from operator.json and apply. Nothing was deleted."
      exit 1
      ;;
    *)
      error "operator.json could not be read. Nothing was deleted."
      exit 1
      ;;
  esac
fi

operator() {  # operator <key>: a value operator.json must hold
  jq -er --arg k "$1" '.[$k] | select(type == "string" and length > 0)' "$OPERATOR"
}
zone_id=$(operator cloudflare_zone_id)
account_id=$(operator cloudflare_account_id)
fly_org=$(operator fly_org)
neon_org=$(jq -r '.neon_org_id // ""' "$OPERATOR")

left=()   # what a failed step could not look for or delete

call() {  # call <authorization> <method> <url>
  printf 'header = "Authorization: %s"\n' "$1" |
    curl -sS --fail --max-time 60 -X "$2" -K - "$3"
}
neon() { call "Bearer $NEON_API_KEY" "$@"; }
cloudflare() { call "Bearer $CLOUDFLARE_API_TOKEN" "$@"; }

# The ids of what a listing holds under one of the given names, as a JSON
# list. It fails for a listing in another shape or one that spans pages, and
# the caller checks the answer starts a list: jq prints nothing for an empty
# reply and exits 0, which must not read as "nothing there".
ids() {  # ids <items key> <field> <value>..., reading a listing on stdin
  local key="$1" field="$2"
  shift 2
  jq -c --arg key "$key" --arg field "$field" '
    if (.[$key] | type) != "array" then error("not a listing")
    elif ((.result_info.total_pages // 1) > 1) then error("more than one page")
    else [.[$key][] | select(.[$field] as $v | $ARGS.positional | index($v)) | .id]
    end' --args "$@"
}

# Look, then delete each thing found. <what> names it for a person.
sweep() {  # sweep <what> <list command...> -- <items key> <field> <delete url prefix> <caller> <value>...
  local what="$1"
  shift
  local list=()
  while [ "$1" != "--" ]; do list+=("$1"); shift; done
  shift
  local key="$1" field="$2" prefix="$3" caller="$4"
  shift 4
  local listing found id
  if ! listing=$("${list[@]}"); then
    error "Could not list $what."
    left+=("$what (not looked for)")
    return 0
  fi
  if ! found=$(ids "$key" "$field" "$@" <<<"$listing") || [ "${found:0:1}" != "[" ]; then
    error "The listing of $what was not what was expected."
    left+=("$what (not looked for)")
    return 0
  fi
  if [ "$found" = "[]" ]; then
    say "No $what: already gone."
    return 0
  fi
  while read -r id; do
    if [ "$delete" != "true" ]; then
      say "Would delete $what $id."
    elif "$caller" DELETE "$prefix/$id" > /dev/null; then
      say "Deleted $what $id."
    else
      error "Could not delete $what $id."
      left+=("$what $id")
    fi
  done < <(jq -r '.[]' <<<"$found")
}

# --- The Fly app, and with it the volume and the certificate -------------------

if ! listing=$(flyctl apps list --org "$fly_org" --json); then
  error "Could not list Fly apps."
  left+=("the Fly app $FLY_APP (not looked for)")
else
  found=$(jq --arg v "$FLY_APP" \
    'if type == "array" then any(.[]; (.Name // .name) == $v) else error("not a list") end' \
    <<<"$listing") || found=""
  case "$found" in
    false) say "No Fly app $FLY_APP: already gone." ;;
    true)
      if [ "$delete" != "true" ]; then
        say "Would delete the Fly app $FLY_APP, with its volume and certificate."
      elif flyctl apps destroy "$FLY_APP" --yes; then
        say "Deleted the Fly app $FLY_APP, with its volume and certificate."
      else
        error "Could not delete the Fly app $FLY_APP."
        left+=("the Fly app $FLY_APP")
      fi
      ;;
    *)
      error "The listing of Fly apps was not what was expected."
      left+=("the Fly app $FLY_APP (not looked for)")
      ;;
  esac
fi

# --- The databases ----------------------------------------------------------------

sweep "Neon project memory-agent-$HOUSEHOLD" \
  neon GET "$NEON_API/projects?limit=400${neon_org:+&org_id=$neon_org}" \
  -- projects name "$NEON_API/projects" neon "memory-agent-$HOUSEHOLD"

# --- Sign-in and the hostname ------------------------------------------------------
# The application before its policies: a policy in use is refused.

access="$CLOUDFLARE_API/accounts/$account_id/access"
sweep "Access application" \
  cloudflare GET "$access/apps?per_page=1000" \
  -- result name "$access/apps" cloudflare "memory-agent $HOUSEHOLD"
sweep "Access policy" \
  cloudflare GET "$access/policies?per_page=1000" \
  -- result name "$access/policies" cloudflare \
  "memory-agent $HOUSEHOLD: members" "memory-agent $HOUSEHOLD: mcp"
sweep "Access service token" \
  cloudflare GET "$access/service_tokens?per_page=1000" \
  -- result name "$access/service_tokens" cloudflare "memory-agent $HOUSEHOLD: mcp"

# Found by where it points, which holds whatever hostname the household had.
records="$CLOUDFLARE_API/zones/$zone_id/dns_records"
sweep "DNS record" \
  cloudflare GET "$records?type=CNAME&per_page=1000" \
  -- result content "$records" cloudflare "$FLY_APP.fly.dev"

# --- The deploy token's secret -----------------------------------------------------

if [ -n "${DEPLOY_REPO:-}" ]; then
  suffix=$(tr 'a-z-' 'A-Z_' <<<"$HOUSEHOLD")
  secret="FLY_API_TOKEN_$suffix"
  if ! secrets=$(gh secret list --repo "$DEPLOY_REPO" --json name --jq '.[].name'); then
    error "Could not list the secrets of $DEPLOY_REPO."
    left+=("the secret $secret (not looked for)")
  elif ! grep -qx "$secret" <<<"$secrets"; then
    say "No secret $secret on $DEPLOY_REPO: already gone."
  elif [ "$delete" != "true" ]; then
    say "Would delete the secret $secret on $DEPLOY_REPO."
  elif gh secret delete "$secret" --repo "$DEPLOY_REPO"; then
    say "Deleted the secret $secret on $DEPLOY_REPO."
  else
    error "Could not delete the secret $secret."
    left+=("the secret $secret")
  fi
fi

# --- Terraform's record of it ------------------------------------------------------
# Last, and only when everything else is gone: the state is where a later run
# can still read what the household had.

if [ -n "${TF_DIR:-}" ]; then
  address="module.household[\"$HOUSEHOLD\"]"
  if ! state=$(terraform -chdir="$TF_DIR" state list); then
    error "Could not read the Terraform state."
    left+=("the household in the Terraform state (not looked for)")
  elif ! grep -qF "$address." <<<"$state"; then
    say "Not in the Terraform state: already gone."
  elif [ "$delete" != "true" ]; then
    say "Would take $HOUSEHOLD out of the Terraform state."
  elif [ "${#left[@]}" -gt 0 ]; then
    say "Left $HOUSEHOLD in the Terraform state, since not everything was deleted."
  elif terraform -chdir="$TF_DIR" state rm "$address" > /dev/null; then
    say "Took $HOUSEHOLD out of the Terraform state."
  else
    error "Could not take $HOUSEHOLD out of the Terraform state."
    left+=("the household in the Terraform state")
  fi
fi

if [ "${#left[@]}" -gt 0 ]; then
  error "Not everything is gone. Left: $(IFS=';'; echo "${left[*]}"). Run this again, or delete those by hand."
  exit 1
fi
if [ "$delete" = "true" ]; then
  say "$HOUSEHOLD is gone."
else
  say "Nothing was deleted. Run again with the confirmation 'remove $HOUSEHOLD' to delete what is listed above."
fi
