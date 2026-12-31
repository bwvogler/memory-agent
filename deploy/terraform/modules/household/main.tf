# Everything one household's deployment needs outside Fly's own deploy
# (docs/decisions/0023): its databases, its hostname, who may sign in, and
# the Fly app those are handed to.
#
# Fly has no Terraform provider - it archived its own in 2024 - so the app,
# volume, certificate and deploy token are made by deploy/bin/fly_household.sh,
# run from here. That script only ever adds what is missing.
#
# No database password is stored in the state. Connection strings are read
# through ephemeral resources, which exist only while a plan or apply runs,
# and are handed straight to Fly.

locals {
  name     = var.household.name
  infra    = var.household.infra
  hostname = coalesce(local.infra.hostname, "${local.name}.${var.operator.zone}")
  suffix   = upper(replace(local.name, "-", "_"))
  bin      = abspath("${path.module}/../../../bin")
  grants   = abspath("${path.module}/../../../../scripts/kb-mount-role.sql")

  # Household tables and public sites (docs/decisions/0032). A site needs
  # the tables it shows, and an app to be served from.
  household_grants = abspath("${path.module}/../../../../scripts/household-roles.sql")
  site_grants      = abspath("${path.module}/../../../../scripts/site-public-role.sql")
  handle           = coalesce(local.infra.site_handle, local.name)
  sites            = local.infra.tables && var.public_site != null

  # A household made by hand may keep its conversations in the wiki's own
  # database. Then there is no second database to make.
  shared = local.infra.sessions_database == local.infra.neon_database

  # What the app reads that is not a password. Hashed into the trigger below,
  # so changing who may sign in stages the new list on Fly.
  settings = merge(
    {
      CF_ACCESS_TEAM_DOMAIN = var.operator.access_team_domain
      CF_ACCESS_AUD         = cloudflare_zero_trust_access_application.app.aud
      ALLOWED_EMAILS        = join(",", sort(keys(local.infra.members)))
      HOUSEHOLD_NAMES       = join(",", [for email in sort(keys(local.infra.members)) : "${email}=${local.infra.members[email]}"])
    },
    local.infra.mcp_identity_email == null ? {} : {
      MCP_IDENTITY_EMAIL = local.infra.mcp_identity_email
      MCP_CLIENT_IDS     = cloudflare_zero_trust_access_service_token.mcp[0].client_id
    },
    # The app needs both, and tables, before it offers a site tool.
    local.sites ? {
      SITE_HANDLE     = local.handle
      SITE_PUBLIC_URL = var.public_site.url
    } : {},
  )
}

# --- Databases ---------------------------------------------------------------

resource "neon_project" "this" {
  name                      = "memory-agent-${local.name}"
  org_id                    = var.operator.neon_org_id
  region_id                 = coalesce(local.infra.neon_region, var.operator.neon_region)
  database_name             = local.infra.neon_database
  database_user             = local.infra.neon_role
  history_retention_seconds = var.operator.neon_history_retention_seconds

  lifecycle {
    # The wiki. Removing a household from the registry must fail here, not
    # delete it; taking one down is done by hand.
    prevent_destroy = true
  }
}

resource "neon_database" "sessions" {
  count      = local.shared ? 0 : 1
  project_id = neon_project.this.id
  branch_id  = neon_project.this.branch.id
  name       = local.infra.sessions_database
  owner_name = neon_project.this.database_user

  lifecycle {
    # The conversations. Its name and whether it exists are registry values,
    # so an edit to sessions_database on a household that has one must fail
    # here, not delete it.
    prevent_destroy = true
  }
}

# The app gets the direct connection unless infra.neon_pooled asks for
# Neon's pooler, which is there for a household made by hand that has always
# run on it. The mount follows the app's URL until the mount role exists
# (entrypoint.sh falls back to KB_DATABASE_URL), so with neon_pooled and no
# mount_role it goes through the pooler too. The mount role's own URL is
# always the direct one (KB_OWNER_URL below).
ephemeral "neon_connection_uri" "kb" {
  project_id = neon_project.this.id
  database   = neon_project.this.database_name
  role       = neon_project.this.database_user
}

ephemeral "neon_connection_uri" "sessions" {
  project_id = neon_project.this.id
  database   = local.shared ? neon_project.this.database_name : neon_database.sessions[0].name
  role       = neon_project.this.database_user
}

# What the app is handed. Neon's API and Neon's console spell the same URL
# with its two parameters in opposite orders (measured: the API gives
# channel_binding first), and a household made by hand runs on the console's.
# Staging the API's would change nothing the database sees, but it changes
# the secret, so an operator could no longer tell "the same URL" from "a
# different one" by Fly's digest. sslmode is put first, the console's order,
# and every other parameter is kept as given. A URL in any other shape is
# passed through untouched.
locals {
  given_uris = {
    kb       = local.infra.neon_pooled ? ephemeral.neon_connection_uri.kb.uri_pooler : ephemeral.neon_connection_uri.kb.uri
    sessions = local.infra.neon_pooled ? ephemeral.neon_connection_uri.sessions.uri_pooler : ephemeral.neon_connection_uri.sessions.uri
  }
  app_uris = {
    for k, u in local.given_uris : k => (
      length(split("?", u)) != 2 ? u : join("?", [
        split("?", u)[0],
        join("&", concat(
          [for p in split("&", split("?", u)[1]) : p if startswith(p, "sslmode=")],
          [for p in split("&", split("?", u)[1]) : p if !startswith(p, "sslmode=")],
        )),
      ])
    )
  }
}

# --- Hostname and who may sign in ----------------------------------------------

resource "cloudflare_dns_record" "app" {
  zone_id = var.operator.cloudflare_zone_id
  name    = local.hostname
  type    = "CNAME"
  content = "${var.household.fly_app}.fly.dev"
  ttl     = 1
  proxied = local.infra.proxied
}

resource "cloudflare_zero_trust_access_policy" "members" {
  account_id = var.operator.cloudflare_account_id
  name       = "memory-agent ${local.name}: members"
  decision   = "allow"
  include    = [for email in sort(keys(local.infra.members)) : { email = { email = email } }]

  lifecycle {
    # Not set here, and Cloudflare fills it in on a policy made in its
    # dashboard. See the application below.
    ignore_changes = [connection_rules]
  }
}

resource "cloudflare_zero_trust_access_service_token" "mcp" {
  count      = local.infra.mcp_identity_email == null ? 0 : 1
  account_id = var.operator.cloudflare_account_id
  name       = "memory-agent ${local.name}: mcp"
  # client_secret_version is left to the provider, whose default is 1. A
  # token imported from outside has no version in the state, so its first
  # plan shows `+ client_secret_version = 1` and no lifecycle setting stops
  # that. A secret is replaced when the version goes UP, and a token that
  # was never rotated is at 1: read the token's version before applying an
  # import, and do not apply one whose version is higher.
}

# Its own policy, and first: Access evaluates Service Auth before the identity
# policies, and a token in an Allow policy is sent toward a login it cannot
# complete.
resource "cloudflare_zero_trust_access_policy" "mcp" {
  count      = local.infra.mcp_identity_email == null ? 0 : 1
  account_id = var.operator.cloudflare_account_id
  name       = "memory-agent ${local.name}: mcp"
  decision   = "non_identity"
  include    = [{ service_token = { token_id = cloudflare_zero_trust_access_service_token.mcp[0].id } }]

  lifecycle {
    ignore_changes = [connection_rules]
  }
}

resource "cloudflare_zero_trust_access_application" "app" {
  account_id       = var.operator.cloudflare_account_id
  name             = "memory-agent ${local.name}"
  type             = "self_hosted"
  domain           = local.hostname
  session_duration = "24h"

  policies = concat(
    [for p in cloudflare_zero_trust_access_policy.mcp : { id = p.id, precedence = 1 }],
    [{ id = cloudflare_zero_trust_access_policy.members.id, precedence = 2 }],
  )

  lifecycle {
    # Its AUD tag is what the app checks every request against.
    prevent_destroy = true
    # These four are the operator's, chosen in Cloudflare's dashboard, and
    # an apply must not put them back: Terraform reads a setting the
    # configuration does not mention as one to clear. Managed OAuth is how a
    # person's own login reaches /mcp (docs/decisions/0014), and the list of
    # identity providers is who may sign in at all. Only these four: any
    # other setting changed in the dashboard is still cleared by an apply,
    # and the plan says so.
    ignore_changes = [
      oauth_configuration,
      allowed_idps,
      auto_redirect_to_identity,
      http_only_cookie_attribute,
    ]
  }
}

# --- The Fly app -----------------------------------------------------------------

resource "terraform_data" "fly" {
  # Runs again when anything it hands to Fly changes. It never runs on
  # destroy: nothing here deletes an app or its volume.
  triggers_replace = {
    app      = var.household.fly_app
    org      = var.operator.fly_org
    region   = coalesce(local.infra.fly_region, var.operator.fly_region)
    hostname = local.hostname
    project  = neon_project.this.id
    sessions = local.shared ? neon_project.this.id : neon_database.sessions[0].id
    settings = sha256(jsonencode(local.settings))
    pooled   = local.infra.neon_pooled
    script   = filesha256("${local.bin}/fly_household.sh")
  }

  provisioner "local-exec" {
    command = "${local.bin}/fly_household.sh"
    environment = {
      FLY_APP       = var.household.fly_app
      FLY_ORG       = var.operator.fly_org
      FLY_REGION    = coalesce(local.infra.fly_region, var.operator.fly_region)
      VOLUME_GB     = var.operator.volume_gb
      APP_HOSTNAME  = local.hostname
      DEPLOY_REPO   = var.deploy_repo
      SECRET_SUFFIX = local.suffix
      APP_SECRETS = join("\n", concat(
        [for key in sort(keys(local.settings)) : "${key}=${local.settings[key]}"],
        [
          "KB_DATABASE_URL=${local.app_uris.kb}",
          "SESSION_DATABASE_URL=${local.app_uris.sessions}",
        ],
      ))
    }
  }
}

# --- The role the wiki is mounted with ------------------------------------------

# Made by SQL and not as a neon_role: a role made through Neon's API is a
# member of neon_superuser, which is every right the grants file withholds.
ephemeral "random_password" "mount" {
  length  = 40
  special = false
}

resource "terraform_data" "mount_role" {
  count = local.infra.mount_role ? 1 : 0

  triggers_replace = {
    project = neon_project.this.id
    grants  = filesha256(local.grants)
    script  = filesha256("${local.bin}/mount_role.sh")
    lib     = filesha256("${local.bin}/roles_lib.sh")
  }

  provisioner "local-exec" {
    command = "${local.bin}/mount_role.sh"
    environment = {
      FLY_APP             = var.household.fly_app
      APP_URL             = var.household.url
      GRANTS_SQL          = local.grants
      KB_OWNER_URL        = ephemeral.neon_connection_uri.kb.uri
      MOUNT_ROLE_PASSWORD = ephemeral.random_password.mount.result
    }
  }

  depends_on = [terraform_data.fly]
}

# --- The roles household tables and public sites run as -------------------------

# Made by SQL for the mount role's reason: a neon_role would be a member of
# neon_superuser. household_agent is the app's second connection, where the
# agent's SQL runs; site_public is what the public sites app connects as.
# Each gets a password of its own, kept nowhere, and deploy/bin/table_roles.sh
# never changes one an app already holds a connection string for.
ephemeral "random_password" "agent" {
  length  = 40
  special = false
}

ephemeral "random_password" "site" {
  length  = 40
  special = false
}

resource "terraform_data" "table_roles" {
  count = local.infra.tables ? 1 : 0

  triggers_replace = {
    project          = neon_project.this.id
    app              = var.household.fly_app
    site             = local.sites ? "${var.public_site.fly_app}/${local.handle}" : ""
    household_grants = filesha256(local.household_grants)
    site_grants      = filesha256(local.site_grants)
    script           = filesha256("${local.bin}/table_roles.sh")
    lib              = filesha256("${local.bin}/roles_lib.sh")
  }

  provisioner "local-exec" {
    command = "${local.bin}/table_roles.sh"
    environment = {
      FLY_APP              = var.household.fly_app
      KB_OWNER_URL         = ephemeral.neon_connection_uri.kb.uri
      AGENT_ROLE_PASSWORD  = ephemeral.random_password.agent.result
      HOUSEHOLD_GRANTS_SQL = local.household_grants
      # Empty when the operator has no public sites app: the script then
      # makes the table roles and stops.
      SITE_FLY_APP       = local.sites ? var.public_site.fly_app : ""
      SITE_HANDLE        = local.handle
      SITE_ROLE_PASSWORD = ephemeral.random_password.site.result
      SITE_GRANTS_SQL    = local.site_grants
    }
  }

  # After the mount role: tables are refused without it (variables.tf), and
  # it is the step that fails if the app has never started.
  depends_on = [terraform_data.fly, terraform_data.mount_role]
}
