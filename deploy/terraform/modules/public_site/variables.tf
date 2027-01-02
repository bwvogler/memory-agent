variable "site" {
  description = "operator.json's public_site object."
  type = object({
    # The Fly app's name. It must be free across all of Fly.
    fly_app = string
    # Where visitors reach it. Default: sites.<operator.zone>.
    hostname = optional(string)
    # false is right for this app: nothing here needs Cloudflare's proxy,
    # since visitors sign in with Google and not through Access. true only
    # if you want Cloudflare in front, and only once Fly has issued the
    # certificate, which it cannot do through the proxy.
    proxied    = optional(bool, false)
    fly_region = optional(string)
    # Sign-in origins of households Terraform does not make, which may also
    # show a preview in a frame. The root module adds the ones it does make.
    preview_origins = optional(list(string), [])
    # What the service is called on its home page and privacy policy: the
    # app name on your Google consent screen, word for word.
    service_name = optional(string)
    # Who visitors write to, above all to have what is kept about them
    # deleted. It is shown to anyone. The app lets nobody sign in without it.
    contact_email = optional(string)
  })

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{0,62}$", var.site.fly_app))
    error_message = "public_site.fly_app is not a Fly app name."
  }

  # Both are staged as one NAME=value line each.
  validation {
    condition     = var.site.service_name == null || can(regex("^[^\\s\"][^\\r\\n\"]{0,79}$", var.site.service_name))
    error_message = "public_site.service_name is one line of up to 80 characters, with no double quote."
  }

  validation {
    condition     = var.site.contact_email == null || can(regex("^[^\\s@<>\"]+@[^\\s@<>\"]+\\.[^\\s@<>\"]+$", var.site.contact_email))
    error_message = "public_site.contact_email is not an email address."
  }
}

variable "operator" {
  description = "The operator's operator.json. Only what this module reads."
  type = object({
    cloudflare_zone_id = string
    zone               = string
    fly_org            = string
    fly_region         = string
  })
}

variable "deploy_repo" {
  description = "owner/name of the operator's private repository, where the app's deploy token is stored as a secret."
  type        = string
}

variable "preview_origins" {
  description = "Every wiki origin allowed to show a preview in a frame, as https://host."
  type        = list(string)

  validation {
    condition     = alltrue([for o in var.preview_origins : can(regex("^https://[^\\s/]+$", o))])
    error_message = "Each preview origin is https://host, with no path and no trailing slash."
  }
}
