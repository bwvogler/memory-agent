# terraform test, from this module's directory. The provider is a stand-in,
# so nothing here reaches an account: it checks what the module works out
# from the registry, which is the table the Worker reads and who may sign in.
# Every address is invented.

mock_provider "cloudflare" {}

variables {
  entry = {}
  operator = {
    cloudflare_account_id = "account"
    cloudflare_zone_id    = "zone"
    zone                  = "example.org"
    access_team_domain    = "team.cloudflareaccess.example"
  }
  households = {
    smiths = {
      hostname = "smiths.example.org"
      members  = ["alex@example.org", "Sam@Example.org"]
    }
    joneses = {
      hostname = "home.example.net"
      members  = ["sam@example.org", "kim@example.org"]
    }
  }
}

run "the_address_defaults_to_app_on_the_zone" {
  command = plan

  assert {
    condition     = output.hostname == "app.example.org"
    error_message = "The default entry address is app.<zone>."
  }
  assert {
    condition     = cloudflare_workers_custom_domain.entry.hostname == "app.example.org"
    error_message = "The Worker is not on the entry address."
  }
  assert {
    condition     = cloudflare_zero_trust_access_application.entry.domain == "app.example.org"
    error_message = "The Access application is not on the entry address."
  }
}

run "everyone_in_any_household_may_sign_in_once_each" {
  command = plan

  assert {
    condition = [for rule in cloudflare_zero_trust_access_policy.members.include : rule.email.email] == [
      "alex@example.org", "kim@example.org", "sam@example.org",
    ]
    error_message = "The policy is not the union of every household's members."
  }
}

run "the_table_maps_each_address_to_its_households" {
  command = plan

  assert {
    condition = jsondecode(local.table) == {
      households = [["joneses", "home.example.net"], ["smiths", "smiths.example.org"]]
      members = {
        "alex@example.org" = [1]
        "kim@example.org"  = [0]
        "sam@example.org"  = [0, 1]
      }
    }
    error_message = "The table the Worker reads is not the registry's membership."
  }
  assert {
    condition     = [for b in cloudflare_workers_script.entry.bindings : b.type if b.name == "HOUSEHOLDS"] == ["secret_text"]
    error_message = "Members' addresses must be a secret binding."
  }
}

run "a_household_hostname_is_lowercased_for_the_worker" {
  command = plan

  variables {
    households = {
      smiths = {
        hostname = "Smiths.Example.org"
        members  = ["alex@example.org"]
      }
    }
  }

  assert {
    condition     = jsondecode(local.table).households == [["smiths", "smiths.example.org"]]
    error_message = "The Worker skips a host that is not lowercase."
  }
}

run "an_address_that_differs_from_a_households_only_in_case_is_refused" {
  command = plan

  variables {
    entry = { hostname = "smiths.example.org" }
    households = {
      smiths = {
        hostname = "Smiths.Example.org"
        members  = ["alex@example.org"]
      }
    }
  }

  expect_failures = [cloudflare_workers_script.entry]
}

run "the_address_can_be_set" {
  command = plan

  variables {
    entry = { hostname = "start.example.org" }
  }

  assert {
    condition     = output.hostname == "start.example.org"
    error_message = "entry.hostname was not used."
  }
}

run "an_address_that_is_a_households_own_is_refused" {
  command = plan

  variables {
    entry = { hostname = "smiths.example.org" }
  }

  expect_failures = [cloudflare_workers_script.entry]
}

run "a_table_too_large_for_one_secret_is_refused" {
  command = plan

  variables {
    households = {
      smiths = {
        hostname = "smiths.example.org"
        members  = [for i in range(200) : "a-rather-long-address-number-${i}@example.org"]
      }
    }
  }

  expect_failures = [cloudflare_workers_script.entry]
}

run "an_address_with_a_scheme_is_refused" {
  command = plan

  variables {
    entry = { hostname = "https://app.example.org" }
  }

  expect_failures = [var.entry]
}

run "no_household_is_refused" {
  command = plan

  variables {
    households = {}
  }

  expect_failures = [var.households]
}
