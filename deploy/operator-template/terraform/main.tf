# One instance of the app repository's household module per entry in
# ../households.json that has an "infra" object. An entry without one is
# deployed by the deploy workflow but made and kept by hand.
#
# ../app is the app repository, checked out by the infra workflow at the
# commit operator.json names.

variable "deploy_repo" {
  description = "owner/name of this repository. The infra workflow passes it."
  type        = string
}

locals {
  operator = jsondecode(file("${path.module}/../operator.json"))
  registry = jsondecode(file("${path.module}/../households.json")).households
  managed  = { for h in local.registry : h.name => h if can(h.infra) }
}

module "household" {
  source   = "../app/deploy/terraform/modules/household"
  for_each = local.managed

  household   = each.value
  operator    = local.operator
  deploy_repo = var.deploy_repo
}

output "households" {
  description = "Where each household signs in, and what its deploy token is stored as."
  value = {
    for name, h in module.household : name => {
      hostname            = h.hostname
      deploy_token_secret = h.deploy_token_secret
      neon_project_id     = h.neon_project_id
      mcp_client_id       = h.mcp_client_id
    }
  }
}

output "mcp_client_secrets" {
  description = "Each household's /mcp service token secret, for those that have one."
  value       = { for name, h in module.household : name => h.mcp_client_secret }
  sensitive   = true
}
