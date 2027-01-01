output "hostname" {
  description = "Where the household signs in."
  value       = local.hostname
}

output "access_aud" {
  description = "The Access application's AUD tag, which the app is given as CF_ACCESS_AUD."
  value       = cloudflare_zero_trust_access_application.app.aud
}

output "neon_project_id" {
  value = neon_project.this.id
}

output "deploy_token_secret" {
  description = "The repository secret this household's deploy token is stored as."
  value       = "FLY_API_TOKEN_${local.suffix}"
}

output "mcp_client_id" {
  description = "The service token's id, for a machine calling /mcp. Null when the household has none."
  value       = one(cloudflare_zero_trust_access_service_token.mcp[*].client_id)
}

output "mcp_client_secret" {
  description = "The service token's secret. This one value is kept in the state."
  value       = one(cloudflare_zero_trust_access_service_token.mcp[*].client_secret)
  sensitive   = true
}

output "site_handle" {
  description = "The household's handle on the public sites app. Null unless it has tables and the operator has such an app."
  value       = local.sites ? local.handle : null
}
