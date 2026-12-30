terraform {
  # Ephemeral resources, which keep every database password out of the state.
  required_version = ">= 1.10"

  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "~> 5.13"
    }
    # Neon's own provider, which continues kislerdm/neon. Still a beta, and
    # Terraform installs a beta only when it is pinned exactly.
    neon = {
      source  = "neondatabase/neon"
      version = "0.19.0-beta.4"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.7"
    }
  }
}
