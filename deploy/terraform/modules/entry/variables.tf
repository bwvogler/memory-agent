variable "entry" {
  description = "operator.json's entry object."
  type = object({
    # The one address everyone is given. Default: app.<operator.zone>.
    hostname = optional(string)
  })

  validation {
    condition     = var.entry.hostname == null || can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", coalesce(var.entry.hostname, "-")))
    error_message = "entry.hostname is a hostname in lowercase, with no scheme and no path."
  }
}

variable "operator" {
  description = "The operator's operator.json. Only what this module reads."
  type = object({
    cloudflare_account_id = string
    cloudflare_zone_id    = string
    zone                  = string
    access_team_domain    = string
  })
}

variable "households" {
  description = "Every household Terraform makes, by name: where it signs in, and its members' addresses."
  type = map(object({
    hostname = string
    members  = list(string)
  }))

  validation {
    condition     = length(var.households) > 0
    error_message = "An entry address needs at least one household with an infra object to send people to."
  }

  validation {
    # A household's name is shown to its own members on the chooser, and is
    # the only thing shown.
    condition     = alltrue([for name, h in var.households : can(regex("^[a-z0-9][a-z0-9-]*$", name))])
    error_message = "A household's name is lowercase letters, digits and hyphens."
  }
}
