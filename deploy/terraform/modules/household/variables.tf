variable "household" {
  description = "One entry of the operator's households.json."
  type = object({
    name        = string
    fly_app     = string
    url         = string
    bead_prefix = string
    host        = optional(string)
    environment = optional(string)
    infra = object({
      # Who may sign in: email address => the name the agent calls them.
      members = map(string)
      # The public hostname. Default: <name>.<operator.zone>.
      hostname = optional(string)
      # false until Fly has issued the certificate, then true. Fly proves
      # ownership of the hostname over DNS and cannot do that through
      # Cloudflare's proxy; left false afterwards, every request bypasses
      # Access. See README.md "A hostname, and a certificate for it".
      proxied = optional(bool, false)
      # true once the app has started for the first time, to make the
      # restricted database role the wiki is mounted with.
      mount_role  = optional(bool, false)
      fly_region  = optional(string)
      neon_region = optional(string)
      # The wiki's database and the role that owns it, and the database the
      # conversations are kept in. The defaults are what a new household is
      # made with. Set them only to bring in a household made by hand, to
      # the names it already has; sessions_database equal to neon_database
      # means one database holds both, and none is made for sessions.
      neon_database     = optional(string, "kb")
      neon_role         = optional(string, "kb_owner")
      sessions_database = optional(string, "sessions")
      # true hands the app Neon's pooled host for both databases. Only for a
      # household that already runs on it. The mount goes through it too
      # until mount_role gives it a URL of its own, which is direct.
      neon_pooled = optional(bool, false)
      # Set to let a machine call /mcp: makes an Access service token, and
      # every call made with it acts as this member.
      mcp_identity_email = optional(string)
      # true to make the database roles household tables run as and hand
      # the app KB_TABLES_DATABASE_URL (docs/decisions/0032). Only with
      # mount_role: on a mount that uses the owning role, a household table
      # is a writable folder. If the operator has a public sites app, this
      # also makes the role that app connects as and hands it the
      # household's connection string.
      tables = optional(bool, false)
      # The household's handle on the public sites app: the first part of
      # every address of theirs there. Default: the household's name.
      site_handle = optional(string)
    })
  })

  validation {
    condition     = length(var.household.infra.members) > 0
    error_message = "A household needs at least one member, or nobody can sign in."
  }

  validation {
    # ALLOWED_EMAILS and HOUSEHOLD_NAMES are comma-separated lists of
    # `email` and `email=Name`, so neither part may hold a comma or an equals.
    condition = alltrue([
      for email, name in var.household.infra.members :
      can(regex("^[^\\s,=@]+@[^\\s,=@]+$", email)) && can(regex("^[^,=]+$", name))
    ])
    error_message = "Each member is \"email\": \"Name\"; neither may contain a comma or an equals sign."
  }

  validation {
    condition = (
      var.household.infra.mcp_identity_email == null
      || contains(keys(var.household.infra.members), coalesce(var.household.infra.mcp_identity_email, "-"))
    )
    error_message = "mcp_identity_email must be one of the household's members."
  }

  validation {
    condition     = !var.household.infra.tables || var.household.infra.mount_role
    error_message = "tables needs mount_role: until the wiki is mounted with its restricted role, every household table is a writable folder on the mount."
  }

  validation {
    # The public app's own rule for a handle (publicsite/config.py), and the
    # names that would shadow one of its routes.
    condition = !var.household.infra.tables || (
      can(regex("^[a-z][a-z0-9-]{1,29}$", coalesce(var.household.infra.site_handle, var.household.name)))
      && !contains(
        ["auth", "static", "preview", "healthz", "api", "favicon", "privacy"],
        coalesce(var.household.infra.site_handle, var.household.name),
      )
    )
    error_message = "The household's site handle (site_handle, or its name) must be a lowercase letter then 1 to 29 lowercase letters, digits or hyphens, and not a word the public app uses itself."
  }
}

variable "operator" {
  description = "The operator's operator.json: the accounts every household of theirs is made in."
  type = object({
    cloudflare_account_id = string
    cloudflare_zone_id    = string
    zone                  = string
    access_team_domain    = string
    fly_org               = string
    fly_region            = string
    neon_region           = string
    neon_org_id           = optional(string)
    # Neon's Free plan keeps at most six hours of history; a paid plan can
    # raise this.
    neon_history_retention_seconds = optional(number, 21600)
    volume_gb                      = optional(number, 5)
  })
}

variable "deploy_repo" {
  description = "owner/name of the operator's private repository, where each household's deploy token is stored as a secret."
  type        = string
}

variable "public_site" {
  description = "The operator's public sites app (the public_site module's `app` output), or null if they have none."
  type = object({
    fly_app = string
    url     = string
  })
  default = null
}
