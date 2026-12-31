terraform {
  required_version = ">= 1.10"

  # State is kept in an HCP Terraform workspace. The organization and the
  # workspace come from TF_CLOUD_ORGANIZATION and TF_WORKSPACE, so this file
  # is the same for every operator. Set the workspace's execution mode to
  # Local: the plan runs on the GitHub runner, where flyctl is.
  cloud {}

  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "~> 5.30"
    }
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

# Credentials come from the environment: CLOUDFLARE_API_TOKEN and
# NEON_API_KEY.
provider "cloudflare" {}

provider "neon" {}
