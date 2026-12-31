# Your households

This is the starting point for a **private** repository that runs one or more
households of [memory-agent](https://github.com/bwvogler/memory-agent). It
holds two config files and your secrets. Everything that does the work - the
app, the deploy steps, the Terraform module - lives in the app repository and
is checked out at the commit `operator.json` names.

Keep this repository private and your own. `households.json` holds each
household's member addresses, and the repository's secrets can deploy to
every household in it. Do not share one with another operator: they make
their own from the same template.

| File | What it is |
| --- | --- |
| `operator.json` | Your accounts (Cloudflare, Fly, Neon), your domain, and which commit of the app you run |
| `households.json` | One entry per household: its app, its members, its hostname |
| `.github/workflows/deploy.yml` | Deploys the app to each household not already running `app_ref`; hourly, or by hand |
| `.github/workflows/infra.yml` | Runs Terraform: shows a plan on every config change, applies only when you say |
| `terraform/` | Calls the app repository's household module once per household |

## Before you start: what you are choosing

- **Which code you run.** `app_ref` is a commit or a branch of `app_repo`.
  A branch means every change merged there reaches your households within
  the hour, and the scripts that handle your tokens come from that branch
  too. Pin a commit, or fork the app and point `app_repo` at your fork, unless
  the app repository is yours. Nothing is deployed unless that repository's
  own CI passed for the commit, so a fork needs Actions switched on.
- **Bead prefixes.** Each household needs a `bead_prefix` unique in this
  file. It also must not be one the app repository's
  `docs/shipped-beads.jsonl` names (today: `kb`), because every deployment
  running the image closes those ids at startup. The registry check refuses
  one. If the app repository is your own and those ids are yours, list the
  prefix in `manifest_prefixes`.
- **Cost.** A private repository on GitHub Free has 2,000 Actions minutes a
  month. The hourly run uses about 720 of them when nothing is working, more
  when it holds an app awake through a scheduled run, plus a few minutes per
  deploy.

## One-time setup

1. **Create the repository.** Private, on your account. Copy this directory
   into it, dot-directories included (`.github/`, `.gitignore`).
2. **Cloudflare.** A zone for your domain on your account. Zero Trust set up,
   with an identity provider (One-time PIN is the simplest for personal
   addresses). SSL/TLS mode **Full (strict)** on the zone. Then an API token
   with `Zone / DNS / Edit` on that zone and `Account / Access: Apps and
   Policies / Edit` and `Account / Access: Service Tokens / Edit` on the
   account.
3. **Neon.** An account and a personal API key. Also note the organization's
   id, from its Settings page (`org-...`): Neon refuses to make a project
   without one, and it goes in `operator.json` as `neon_org_id`.
4. **Fly.** An organization with billing set up, and a token that may create
   apps in it:

   ```bash
   fly tokens create org -o <your-org>
   ```

5. **HCP Terraform** (where the state is kept; the free tier is enough). An
   organization, a workspace whose **execution mode is Local**, and a user or
   team API token.
6. **GitHub token for this repository's own secrets.** A fine-grained
   personal access token limited to this repository with `Secrets: Read and
   write`. Terraform uses it to store each household's deploy token here.
7. **Repository variables** (Settings, Secrets and variables, Actions,
   Variables): `TF_CLOUD_ORGANIZATION`, `TF_WORKSPACE`.
8. **Repository secrets**:

   | Secret | From step |
   | --- | --- |
   | `CLOUDFLARE_API_TOKEN` | 2 |
   | `NEON_API_KEY` | 3 |
   | `FLY_ORG_TOKEN` | 4 |
   | `TF_API_TOKEN` | 5 |
   | `DEPLOY_REPO_TOKEN` | 6 |

9. **Fill in `operator.json`.** The Cloudflare account and zone ids are on
   the zone's overview page. `fly_region` and `neon_region` should be the
   same place: every file read is a database query.

## Add a household

1. Add an entry to `households.json`:

   ```json
   {
     "name": "smiths",
     "host": "fly",
     "fly_app": "memory-agent-smiths",
     "url": "https://memory-agent-smiths.fly.dev",
     "bead_prefix": "sm",
     "infra": {
       "members": { "alex@example.org": "Alex", "sam@example.org": "Sam" },
       "proxied": false,
       "mount_role": false
     }
   }
   ```

   `url` is the app's own `fly.dev` address, which is where its health is
   read; it is not where people sign in. That is `<name>.<zone>`, or
   `infra.hostname` if you set one. `fly_app` must be free across all of Fly.

   A household that was made by hand keeps the database names it has:
   `infra.neon_database` and `infra.neon_role` name the wiki's database and
   its owner (a new household gets `kb` and `kb_owner`), and
   `infra.sessions_database` the one conversations are kept in (`sessions`).
   Set the last to the same name as the first when one database holds both.
   `infra.neon_pooled: true` gives the app Neon's pooled host, for a
   household that has always connected through it; leave it out otherwise.

2. Push. The `infra` run's summary shows the plan. Read it: a new household
   adds resources and changes none of another's.
3. Run `infra` by hand with **apply** ticked. It makes the databases, the DNS
   record, the Access application and the Fly app, stages the app's
   settings, and stores the household's deploy token as
   `FLY_API_TOKEN_<NAME>`. Fly will not issue a token to an organization
   token, so the one stored is a copy of `FLY_ORG_TOKEN` narrowed to this
   one app. If narrowing fails, the run ends red with the command to make a
   deploy token yourself; store it under that name and apply again.
4. Give the app its model key, from your own machine (it is the one secret
   Terraform does not hold):

   ```bash
   fly secrets set --stage ANTHROPIC_API_KEY=<key> -a memory-agent-smiths
   ```

   `VOYAGE_API_KEY` the same way if you want semantic search.
5. Run `deploy` by hand. The first deploy creates the machine. It ends by
   checking the app reports the commit, a mounted wiki and the right prefix.
6. Wait for the certificate, then turn the proxy on:

   ```bash
   fly certs check smiths.example.org -a memory-agent-smiths
   ```

   When it says Issued, set `"proxied": true`, push, and apply. Until then
   nobody can sign in, because Access only sees requests that go through
   Cloudflare's proxy. Proxied before the certificate exists, Fly cannot
   issue it.
7. Set `"mount_role": true`, push, and apply. This makes the restricted
   database role the wiki is mounted with and stages its connection string.
   It only works after the first deploy, which is what creates the wiki's
   tables. It takes effect at the next deploy, or at once with
   `fly secrets deploy -a memory-agent-smiths`, which restarts the app.
   Afterwards `/healthz` should report `"mount_exposes": []`.

Optional, per household: Google Calendar and Gmail (the app repository's
`scripts/google-auth.sh`, on a laptop); a machine caller for `/mcp` (set
`infra.mcp_identity_email` to a member; the service token's id and secret are
Terraform outputs); Managed OAuth for `/mcp`, which the Cloudflare provider
does not expose and is switched on in the dashboard.

## What happens when

- **Every hour** `deploy` asks each app which commit it runs. One that is
  behind `app_ref`, and whose commit passed the app repository's CI, is
  deployed. The same run wakes each app so its scheduled runs can start, and
  waits while one works.
- **When the app repository is yours**, its CI can start `deploy` the moment
  a merge passes, so a merge ships in minutes and not within the hour. Make
  a fine-grained GitHub token for this repository only, with Actions: read
  and write, and store it in the app repository as the secret
  `DEPLOY_DISPATCH_TOKEN` on an environment named `deploy-notify`, beside a
  variable `DEPLOY_REPO` holding this repository's `owner/name`. The token
  can start a workflow here and nothing else. It expires; the hourly run
  carries on without it.
- **A deploy that fails** is tried again the next hour, for as long as the
  app is up and behind. An app that does not answer at all is not deployed by
  the timer; the run goes red, and a deploy by hand is the retry.
- **To deploy a household that is already up to date**, run `deploy` by hand
  and give its name in the `household` box. It deploys the same commit
  again, which applies staged settings and tries the deploy token. Only that
  household; the others are deployed only if they are behind.
- **What an apply did** is on the run's summary page, under the plan: one
  line per step, including how the deploy token was made. Terraform keeps
  those lines out of the log.
- **Changing members** stages the new list. It reaches the running app at its
  next deploy. To apply it now: `fly secrets deploy -a <app>`.
- **The household's deploy token** lasts a year, and stops working sooner
  if `FLY_ORG_TOKEN` is revoked, since it is a narrowed copy of it. To
  replace it, or after replacing `FLY_ORG_TOKEN`, delete the
  `FLY_API_TOKEN_<NAME>` secret and apply. A token you made by hand is
  separate: revoke that one with `fly tokens list -a <app>`.

## A household you made by hand

An entry with no `infra` object is deployed by `deploy` and ignored by
Terraform. Store a deploy token for it yourself:

```bash
fly tokens create deploy -a <app>
```

as the repository secret `FLY_API_TOKEN_<NAME>`, where `<NAME>` is the
household's name in capitals with `-` as `_`.

## Taking a household down

Never by an apply. Removing an entry from `households.json` makes the plan
fail while Terraform still has the household: the Neon project and the
Access application refuse to be destroyed, so a slip in a JSON file cannot
delete a wiki.

To remove one:

1. Remove its entry from `households.json` and push. The `infra` run on that
   push fails; that is the refusal above, and the next step clears it.
2. Run the `remove household` workflow with the household's name and its Fly
   app, and the confirmation left empty. Its summary lists what it found and
   deletes nothing.
3. Run it again with the confirmation `remove <name>`. It deletes the Fly app
   (and its volume and certificate), the Neon project, the Access
   application, its policies and service token, the DNS record and the
   deploy token's secret, then takes the household out of the Terraform
   state.

**This deletes the wiki.** Nothing here keeps a copy. A step that fails does
not stop the others, the run ends red naming what is left, and running it
again picks up there. It finds things by the names this module gave them, so
it also clears a household Terraform has already forgotten, and it refuses a
household, or a Fly app, the registry still lists.

Left for you: any `TYPESAFE_API_KEY_<NAME>` secret, and a deploy token
narrowed from the organization's, which cannot be revoked alone and can act
only on an app that no longer exists.

## What is kept where

- **No database password is in the Terraform state.** Connection strings are
  read while a run is in progress and handed straight to Fly.
- **In the state:** resource ids, member addresses, and the `/mcp` service
  token's secret if a household has one.
- **In this repository's secrets:** the provider tokens above and one deploy
  token per household, each limited to its own app.
- **On Fly only:** `ANTHROPIC_API_KEY` and any other key you set by hand.
