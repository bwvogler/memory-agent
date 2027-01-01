# The entry address (docs/decisions/0023, the entry-address amendment): one
# hostname an operator gives to everyone. A person signs in there and is
# sent to their own household's address; a member of several chooses; anyone
# else is refused. It is not a household and serves none: each household
# keeps its own hostname, Access application and deployment.
#
# All of it is Cloudflare's, so there is no Fly app, no script and no deploy:
# a Worker on the hostname, and an Access application in front of it whose
# policy is every member of every household.

locals {
  hostname = coalesce(var.entry.hostname, "app.${var.operator.zone}")
  names    = sort(keys(var.households))
  # Lowercased, as the Worker only sends anyone to a lowercase host: a name
  # typed with a capital in the registry would otherwise be a row it skips,
  # and that household's members would be told they belong to none.
  hosts = { for name, h in var.households : name => lower(h.hostname) }

  # Who may sign in here: everyone who may sign in anywhere. Lowercased, as
  # the Worker lowercases the address it is given.
  members = sort(distinct(flatten([
    for h in values(var.households) : [for email in h.members : lower(email)]
  ])))

  # What the Worker looks an address up in. Households are numbered so that
  # a hostname is written once, however many members it has: the whole
  # table has to fit in one secret.
  table = jsonencode({
    households = [for name in local.names : [name, local.hosts[name]]]
    members = {
      for email in local.members : email => [
        for i, name in local.names : i
        if contains([for m in var.households[name].members : lower(m)], email)
      ]
    }
  })
}

resource "cloudflare_zero_trust_access_policy" "members" {
  account_id = var.operator.cloudflare_account_id
  name       = "memory-agent entry: members"
  decision   = "allow"
  include    = [for email in local.members : { email = { email = email } }]

  lifecycle {
    ignore_changes = [connection_rules]
  }
}

resource "cloudflare_zero_trust_access_application" "entry" {
  account_id       = var.operator.cloudflare_account_id
  name             = "memory-agent entry"
  type             = "self_hosted"
  domain           = local.hostname
  session_duration = "24h"

  policies = [{ id = cloudflare_zero_trust_access_policy.members.id, precedence = 1 }]

  lifecycle {
    # Left as the dashboard has them, for the household module's reason:
    # Terraform reads a setting the configuration leaves out as one to
    # clear. No prevent_destroy here: taking `entry` out of operator.json is
    # how this is removed, and nothing is lost with it.
    ignore_changes = [
      allowed_idps,
      auto_redirect_to_identity,
      http_only_cookie_attribute,
    ]
  }
}

resource "cloudflare_workers_script" "entry" {
  account_id         = var.operator.cloudflare_account_id
  script_name        = "memory-agent-entry"
  main_module        = "worker.mjs"
  content            = file("${path.module}/worker.mjs")
  compatibility_date = "2026-01-01"

  bindings = [
    {
      name = "TEAM_DOMAIN"
      type = "plain_text"
      text = var.operator.access_team_domain
    },
    {
      name = "AUD"
      type = "plain_text"
      text = cloudflare_zero_trust_access_application.entry.aud
    },
    # Members' addresses. A secret, so Cloudflare's dashboard and API do not
    # show it again once written; it is never in the Worker's source. It is
    # in the Terraform state, as the same addresses already are.
    {
      name = "HOUSEHOLDS"
      type = "secret_text"
      text = local.table
    },
  ]

  # Nothing is logged: a log line here would be about who signed in.
  observability = {
    enabled = false
  }

  lifecycle {
    precondition {
      # Cloudflare's limit on one variable is 5 KB. Refused here, because a
      # table cut short would refuse some members and not say which.
      condition     = length(local.table) <= 5000
      error_message = "The table of members is larger than one Worker secret holds (5 KB). See docs/decisions/0023, the entry-address amendment."
    }
    precondition {
      condition     = !contains(values(local.hosts), local.hostname)
      error_message = "The entry address is also a household's own address. Give one of them another hostname."
    }
  }
}

# Not on workers.dev: the Worker would refuse a request arriving there, as it
# carries no Access token, but there is no reason for the address to exist.
resource "cloudflare_workers_script_subdomain" "entry" {
  account_id       = var.operator.cloudflare_account_id
  script_name      = cloudflare_workers_script.entry.script_name
  enabled          = false
  previews_enabled = false
}

# Makes the DNS record and the certificate itself. After the Access
# application, so the hostname never answers without sign-in in front of it.
resource "cloudflare_workers_custom_domain" "entry" {
  account_id = var.operator.cloudflare_account_id
  zone_id    = var.operator.cloudflare_zone_id
  hostname   = local.hostname
  service    = cloudflare_workers_script.entry.script_name

  depends_on = [cloudflare_zero_trust_access_application.entry]
}
