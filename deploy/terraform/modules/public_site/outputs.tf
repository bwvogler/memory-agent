output "app" {
  description = "What a household needs to know about this app: handed to the household module as public_site."
  value = {
    fly_app = var.site.fly_app
    url     = local.url
  }
  # A household stages its credential on this app, so the app comes first.
  depends_on = [terraform_data.fly]
}

output "hostname" {
  description = "Where visitors reach the public sites app."
  value       = local.hostname
}

output "google_redirect" {
  description = "The redirect address to give the Google sign-in client."
  value       = "${local.url}/auth/callback"
}

output "deploy_token_secret" {
  description = "The repository secret this app's deploy token is stored as."
  value       = "FLY_API_TOKEN_PUBLIC_SITE"
}
