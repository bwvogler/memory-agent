# The public sites app (publicsite/, docs/decisions/0032): one per operator,
# serving every household of theirs under that household's handle.
#
# Much less than a household. It has no database of its own, no volume and
# no Access application: visitors sign in with Google, and what it may read
# is one narrow database credential per household, which each household's
# module stages on it (deploy/bin/table_roles.sh).
#
# Two settings are left for a person, because Google has no API for making
# an ordinary sign-in client: GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET, saved
# as secrets of the operator's repository and staged by the app's next deploy.
# deploy/operator-template/README.md has the steps.

locals {
  hostname = coalesce(var.site.hostname, "sites.${var.operator.zone}")
  url      = "https://${local.hostname}"
  region   = coalesce(var.site.fly_region, var.operator.fly_region)
  bin      = abspath("${path.module}/../../../bin")
  origins  = sort(distinct(var.preview_origins))

  # What the app reads that is not a secret. Hashed into the trigger below,
  # so a household added or renamed stages the new list of origins.
  settings = merge(
    # The Google redirect address is built from this and never from a
    # request, so it must be the address visitors use.
    { PUBLIC_URL = local.url },
    # The wikis allowed to show a preview in a frame. A published site is
    # framed by nobody.
    length(local.origins) == 0 ? {} : { PREVIEW_ANCESTORS = join(" ", local.origins) },
    # What / and /privacy say the service is called and who to write to.
    var.site.service_name == null ? {} : { SERVICE_NAME = var.site.service_name },
    var.site.contact_email == null ? {} : { CONTACT_EMAIL = var.site.contact_email },
  )
}

resource "cloudflare_dns_record" "site" {
  zone_id = var.operator.cloudflare_zone_id
  name    = local.hostname
  type    = "CNAME"
  content = "${var.site.fly_app}.fly.dev"
  ttl     = 1
  proxied = var.site.proxied
}

# Signs every visitor's cookie. Each run is handed a new one, and the script
# stages it only if the app holds none: changing it signs everybody out.
ephemeral "random_password" "session" {
  length  = 64
  special = false
}

resource "terraform_data" "fly" {
  triggers_replace = {
    app      = var.site.fly_app
    org      = var.operator.fly_org
    region   = local.region
    hostname = local.hostname
    settings = sha256(jsonencode(local.settings))
    script   = filesha256("${local.bin}/fly_household.sh")
  }

  provisioner "local-exec" {
    command = "${local.bin}/fly_household.sh"
    environment = {
      FLY_APP    = var.site.fly_app
      FLY_ORG    = var.operator.fly_org
      FLY_REGION = local.region
      # Nothing is kept on disk.
      VOLUME_GB        = 0
      APP_HOSTNAME     = local.hostname
      CERT_NOTE        = "Fly issues the certificate once the DNS record resolves; nothing else is needed for it."
      DEPLOY_REPO      = var.deploy_repo
      SECRET_SUFFIX    = "PUBLIC_SITE"
      APP_SECRETS      = join("\n", [for key in sort(keys(local.settings)) : "${key}=${local.settings[key]}"])
      APP_SECRETS_ONCE = "SESSION_SECRET=${ephemeral.random_password.session.result}"
    }
  }
}
