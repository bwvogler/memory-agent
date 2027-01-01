# One instance of the app repository's household module per entry in
# ../households.json that has an "infra" object. An entry without one is
# deployed by the deploy workflow but made and kept by hand.
#
# ../app is the app repository, checked out by the infra workflow at the
# commit operator.json names.
#
# And, if operator.json has a "public_site" object, the one public sites app
# every household with "tables": true is served from.
#
# And, if operator.json has an "entry" object, the one address that sends
# each person who signs in there to their own household.

variable "deploy_repo" {
  description = "owner/name of this repository. The infra workflow passes it."
  type        = string
}

locals {
  operator = jsondecode(file("${path.module}/../operator.json"))
  registry = jsondecode(file("${path.module}/../households.json")).households
  managed  = { for h in local.registry : h.name => h if can(h.infra) }
  site     = try(local.operator.public_site, null)
  # Where each household signs in, which is the origin its wiki shows a
  # site's preview from. Worked out here, as the household module does, and
  # not read from that module: it in turn reads the public site's.
  origins = [
    for h in values(local.managed) :
    "https://${coalesce(try(h.infra.hostname, null), "${h.name}.${local.operator.zone}")}"
  ]
}

module "public_site" {
  source = "../app/deploy/terraform/modules/public_site"
  # One or none. A map and not a count, so that the module's checks on
  # `site` are not run against the null of an operator who has no such app.
  for_each = local.site == null ? {} : { site = local.site }

  site            = each.value
  operator        = local.operator
  deploy_repo     = var.deploy_repo
  preview_origins = concat(local.origins, try(local.site.preview_origins, []))
}

module "entry" {
  source = "../app/deploy/terraform/modules/entry"
  # One or none, as above. Removing "entry" from operator.json removes the
  # address and touches no household.
  for_each = try(local.operator.entry, null) == null ? {} : { entry = local.operator.entry }

  entry    = each.value
  operator = local.operator
  # Hostnames are worked out here, as `origins` is, and not read from the
  # household module: the address has no need to wait for a household's
  # databases or its Fly app.
  households = {
    for name, h in local.managed : name => {
      hostname = coalesce(try(h.infra.hostname, null), "${name}.${local.operator.zone}")
      members  = keys(h.infra.members)
    }
  }
}

module "household" {
  source   = "../app/deploy/terraform/modules/household"
  for_each = local.managed

  household   = each.value
  operator    = local.operator
  deploy_repo = var.deploy_repo
  public_site = one(values(module.public_site)[*].app)
}

output "households" {
  description = "Where each household signs in, and what its deploy token is stored as."
  value = {
    for name, h in module.household : name => {
      hostname            = h.hostname
      deploy_token_secret = h.deploy_token_secret
      neon_project_id     = h.neon_project_id
      mcp_client_id       = h.mcp_client_id
      site_handle         = h.site_handle
    }
  }
}

output "public_site" {
  description = "Where the public sites app is reached, and the redirect address its Google client needs. Null without one."
  value = one([
    for s in values(module.public_site) : {
      hostname            = s.hostname
      google_redirect     = s.google_redirect
      deploy_token_secret = s.deploy_token_secret
    }
  ])
}

output "entry" {
  description = "The one address to give everyone, and the households it sends people to. Null without one."
  value = one([
    for e in values(module.entry) : {
      hostname   = e.hostname
      households = e.households
    }
  ])
}

output "mcp_client_secrets" {
  description = "Each household's /mcp service token secret, for those that have one."
  value       = { for name, h in module.household : name => h.mcp_client_secret }
  sensitive   = true
}
