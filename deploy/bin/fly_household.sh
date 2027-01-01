#!/usr/bin/env bash
# Make what one household needs on Fly, and hand its settings to the app.
#
# Fly has no Terraform provider, so this is the part of provisioning that
# Terraform runs as a script (deploy/terraform/modules/household). It only
# ever ADDS what is missing: an app, its volume, a certificate, a deploy
# token. It never deletes or replaces anything, so running it again is safe,
# and removing a household is done by hand.
#
#   FLY_APP        the app to make
#   FLY_ORG        the Fly organization it belongs to
#   FLY_REGION     where its volume lives; the same region as its database
#   FLY_API_TOKEN  a token that may create apps in that organization
#   VOLUME_GB      size of a new volume (default 5). 0 makes none, for an
#                  app that keeps nothing on disk (the public sites app).
#   APP_HOSTNAME   optional: the public hostname to get a certificate for
#   CERT_NOTE      optional: what to say after asking for that certificate, in
#                  place of the household's "then set proxied: true"
#   DEPLOY_REPO    optional: owner/name of the repository whose deploy
#   SECRET_SUFFIX  workflow needs this app's token, stored there as
#                  FLY_API_TOKEN_<SECRET_SUFFIX>. Needs GH_TOKEN, with
#                  permission to write that repository's secrets.
#   APP_SECRETS    optional: NAME=value lines to stage on the app
#   APP_SECRETS_ONCE  optional: NAME=value lines staged only for a name the
#                  app holds nothing under. For a value that must not change
#                  once it is in use, made fresh by each run and kept nowhere.
#
# Secrets are read from the environment and passed on through stdin, never as
# arguments, so none appears in a process list or in this script's output.
set -euo pipefail

: "${FLY_APP:?}" "${FLY_ORG:?}" "${FLY_REGION:?}"

# What this run did, on the run's summary page as well as in the log:
# Terraform hides a provisioner's output when a value it was handed is
# ephemeral, so a successful apply otherwise says nothing. Never a secret.
say() {
  echo "$*"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    echo "- $*" >> "$GITHUB_STEP_SUMMARY" || true
  fi
}

VOLUME="memory_agent_work"   # the name fly.toml's [mounts] expects
VOLUME_GB="${VOLUME_GB:-5}"

# flyctl's JSON has spelled these keys both ways between releases.
#
# Prints true or false, and fails for anything that is not a JSON list. It
# is called in an assignment and not in an `if`, where a failure - no jq, a
# listing in some other shape - would read as "not there" and go on to create.
# A listing that came back empty is a failure too: jq prints nothing for it
# and exits 0.
present() {  # present <key> <value>, reading a JSON list on stdin
  local answer
  answer=$(jq --arg k "$1" --arg v "$2" \
    'if type == "array"
     then any(.[]; (.[$k] // .[$k | ascii_downcase] // .[$k | ascii_upcase]) == $v)
     else error("not a list") end')
  case "$answer" in
    true | false) echo "$answer" ;;
    *) echo "::error::A listing from flyctl came back empty; nothing was created." >&2; return 1 ;;
  esac
}

# Each listing is read whole before it is searched. Piped straight into the
# test, a listing that FAILED reads as one without the item, and for the
# volume the create that follows succeeds: a second volume, and exit 0.
listing=$(flyctl apps list --org "$FLY_ORG" --json)
found=$(present Name "$FLY_APP" <<<"$listing")
if [ "$found" = "true" ]; then
  say "App $FLY_APP exists."
else
  flyctl apps create "$FLY_APP" --org "$FLY_ORG"
fi

# The volume holds kb.git, scratch and the CLI's sessions. One, never more:
# a second would be a second machine's (docs/decisions/0009).
if [ "$VOLUME_GB" = "0" ]; then
  echo "No volume asked for."
else
  listing=$(flyctl volumes list -a "$FLY_APP" --json)
  found=$(present Name "$VOLUME" <<<"$listing")
  if [ "$found" = "true" ]; then
    say "Volume $VOLUME exists."
  else
    flyctl volumes create "$VOLUME" --size "$VOLUME_GB" --region "$FLY_REGION" --yes -a "$FLY_APP"
  fi
fi

if [ -n "${APP_HOSTNAME:-}" ]; then
  listing=$(flyctl certs list -a "$FLY_APP" --json)
  found=$(present Hostname "$APP_HOSTNAME" <<<"$listing")
  if [ "$found" = "true" ]; then
    say "Certificate for $APP_HOSTNAME exists."
  else
    flyctl certs add "$APP_HOSTNAME" -a "$FLY_APP"
    note="${CERT_NOTE:-}"
    if [ -z "$note" ]; then
      note="Fly issues the certificate once the DNS record resolves. When 'fly certs check $APP_HOSTNAME -a $FLY_APP' says Issued, set this household's \"proxied\": true."
    fi
    say "$note"
  fi
fi

# Staged, not set: nothing restarts. A new app has no machine yet and reads
# these at its first deploy. An existing one keeps running on what it has
# until its next deploy - or until `fly secrets deploy -a <app>`, which
# restarts it and is the operator's call.
if [ -n "${APP_SECRETS:-}" ]; then
  printf '%s\n' "$APP_SECRETS" | flyctl secrets import --stage -a "$FLY_APP"
  say "Staged $(printf '%s\n' "$APP_SECRETS" | grep -c '=') settings on $FLY_APP; they apply at its next deploy."
fi

# The same, for a value that must outlive the run that made it: the public
# app's SESSION_SECRET signs every visitor's cookie, and each run is handed a
# new one. So a name the app already holds is left alone. The listing is
# read whole first, as every listing here is: one that failed must not read
# as "holds nothing" and sign everyone out.
if [ -n "${APP_SECRETS_ONCE:-}" ]; then
  listing=$(flyctl secrets list -a "$FLY_APP" --json)
  fresh=""
  made=""
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    name=${line%%=*}
    found=$(present Name "$name" <<<"$listing")
    if [ "$found" = "true" ]; then
      say "$FLY_APP already holds $name; it is left alone."
    else
      fresh+="$line"$'\n'
      made+=" $name"
    fi
  done <<<"$APP_SECRETS_ONCE"
  if [ -n "$fresh" ]; then
    printf '%s' "$fresh" | flyctl secrets import --stage -a "$FLY_APP"
    say "Staged a new value for$made on $FLY_APP; it applies at its next deploy."
  fi
fi

# Last, because it is the step a token may be refused: the settings above
# are staged either way. A deploy token is scoped to this one app. It is made once: a second one
# would leave the first valid and unaccounted for. To replace it, delete the
# secret and revoke the old token (fly tokens list -a <app>), then run again.
if [ -n "${DEPLOY_REPO:-}" ] && [ -n "${SECRET_SUFFIX:-}" ]; then
  secret="FLY_API_TOKEN_${SECRET_SUFFIX}"
  # Read whole before it is searched: a listing that fails must stop here,
  # not read as "no such secret" and mint a second token.
  secrets=$(gh secret list --repo "$DEPLOY_REPO" --json name --jq '.[].name')
  if grep -qx "$secret" <<<"$secrets"; then
    say "Secret $secret exists on $DEPLOY_REPO."
  else
    # An organization token may not ask Fly for a token ("Not authorized to
    # access this createlimitedaccesstoken"), but it can be narrowed where it
    # stands, with no request to Fly: a copy that may act on this one app and
    # use the builder, and read otherwise. That copy stops working when the
    # organization token does, which a token Fly made would not.
    how="made by Fly"
    if ! token=$(flyctl tokens create deploy -a "$FLY_APP" --name "deploy from $DEPLOY_REPO" --expiry 8760h); then
      how="narrowed from the organization token, and revoked with it"
      by_hand="Make a deploy token yourself, where you are logged in to Fly: 'fly tokens create deploy -a $FLY_APP'. Store its whole output as the secret $secret on $DEPLOY_REPO, then run this again."
      # flyctl prints no app's numeric id: `apps list --json` leaves it 0
      # (measured on the first household). Fly's Machines API returns it.
      # The token goes to curl on stdin, never as an argument.
      case "$FLY_API_TOKEN" in
        *" "*) auth="$FLY_API_TOKEN" ;;
        *) auth="Bearer $FLY_API_TOKEN" ;;
      esac
      app_id=""
      if described=$(printf 'header = "Authorization: %s"\n' "$auth" |
        curl -sS --fail --max-time 30 -K - "${FLY_MACHINES_API:-https://api.machines.dev}/v1/apps/$FLY_APP"); then
        app_id=$(jq -r --arg v "$FLY_APP" \
          'if type == "object" and .name == $v then .internal_numeric_id // empty else empty end' <<<"$described") || app_id=""
      fi
      unset auth
      case "$app_id" in
        "" | 0 | *[!0-9]*)
          echo "::error::Fly would not make a deploy token for $FLY_APP, and Fly gave no numeric id for it to narrow this token to. $by_hand" >&2
          exit 1
          ;;
      esac
      now=$(date +%s)
      caveats=$(jq -cn --arg id "$app_id" --argjson now "$now" \
        '[{type: "IfPresent", body: {
             ifs: [{type: "Apps", body: {apps: {($id): "rwcdC"}}},
                   {type: "FeatureSet", body: {features: {wg: "rwcdC", builder: "rwcdC"}}}],
             else: "r"}},
          {type: "ValidityWindow", body: {not_before: $now, not_after: ($now + 31536000)}}]')
      if ! token=$(printf '%s' "$caveats" | flyctl tokens attenuate); then
        echo "::error::Fly would not make a deploy token for $FLY_APP, and this token could not be narrowed to it. $by_hand" >&2
        exit 1
      fi
      case "$token" in
        "FlyV1 "*) ;;
        *)
          echo "::error::Narrowing this token for $FLY_APP did not print a token. $by_hand" >&2
          exit 1
          ;;
      esac
    fi
    printf '%s' "$token" | gh secret set "$secret" --repo "$DEPLOY_REPO"
    unset token
    say "Stored a deploy token for $FLY_APP as $secret on $DEPLOY_REPO ($how). It expires in a year."
  fi
fi
