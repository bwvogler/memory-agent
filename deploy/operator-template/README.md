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
| `terraform/` | Calls the app repository's household module once per household, and its public-site module if `operator.json` asks for one |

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

## Tables and public sites

A household can keep tables (rows the agent restructures by writing SQL) and
publish a site over them that people outside the household sign in to with
Google. Both are off until you ask. Tables need nothing but the household;
sites need one more app, shared by all your households.

**Tables, for one household.** Set `"tables": true` in its `infra`, push,
and apply. It needs `"mount_role": true` first, and the plan refuses it
without: until the wiki is mounted with its restricted role, a table is a
writable folder on the mount. The apply makes two database roles by SQL and
stages `KB_TABLES_DATABASE_URL` on the app. It takes effect at the next
deploy; `/healthz` then reports `"tables": {"state": "ready"}`.

When you already have a public sites app, the same apply stages this
household's connection string on it, and **the public app does not pick it
up by itself**: it is redeployed only when its own code changes. Run
`deploy` with `household` set to `public-site` afterwards, or
`fly secrets deploy -a <public app>`. Until then the household's addresses
there answer "not found".

**The public sites app, once.**

1. Add to `operator.json`:

   ```json
   "public_site": {
     "fly_app": "memory-agent-sites-yourname",
     "service_name": "Example pages",
     "contact_email": "pages@example.org"
   }
   ```

   `service_name` and `contact_email` are what the app's home page (`/`) and
   its privacy policy (`/privacy`) say. The name has to be the app name on
   your Google consent screen, word for word. The address is public, and
   visitors are told to write there to have what is kept about them deleted,
   so use one you read. Without it the app runs but nobody can sign in.

   `fly_app` must be free across all of Fly. Visitors reach it at
   `sites.<zone>`; set `hostname` for another name, and `fly_region` if it
   should not be the operator's. Leave `proxied` out: this app sits behind
   no Access application, so it has no use for Cloudflare's proxy.

2. Push, and apply. That makes the DNS record, the Fly app, its certificate
   and its deploy token (the secret `FLY_API_TOKEN_PUBLIC_SITE`), and stages
   its address, a session secret, and the list of your households' wikis
   that may show a preview. For each household with `"tables": true` it also
   makes the role the public app connects as and stages that household's
   connection string on the public app, and stages the public app's address
   on the household's.

3. Make the Google sign-in client. This is the one step no tool can do:
   Google has no API for an ordinary sign-in client. In the Google Cloud
   console (APIs & Services; newer consoles call it Google Auth Platform):
   set up the consent screen for
   **External** users with the scopes `openid`, `email` and `profile`, and
   **publish** it (left in Testing, only the test users you list can sign
   in). Its home page is `https://<hostname>` and its privacy policy
   `https://<hostname>/privacy`. To have the consent screen show the app's
   name and not only its domain, verify the branding there; Google asks
   that the root domain (`<zone>`, not the subdomain) be verified in Search
   Console by an owner of the project. Then create an OAuth client of type **Web application** whose
   authorized redirect URI is the `google_redirect` the apply printed:
   `https://<hostname>/auth/callback`.

4. Save the client as two secrets of this repository (Settings, Secrets and
   variables, Actions), named `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.
   A browser is enough. The next deploy of the public app copies them to
   Fly. To replace one, change it here and do step 5 again. Or set them on
   Fly yourself and leave them out here:

   ```bash
   fly secrets set --stage GOOGLE_CLIENT_ID=<id> GOOGLE_CLIENT_SECRET=<secret> -a <fly_app>
   ```

5. Run `deploy` by hand with `household` set to `public-site`. By name,
   because the plain run deploys the public app only when it is behind,
   and an app that an earlier run already tried is not behind: what you
   staged in step 4 would sit unapplied. Each household whose settings
   changed needs a deploy too (`household` input, or
   `fly secrets deploy -a <app>`). The public app's deploy fails, saying
   so, until step 4 is done.

The same holds for anything staged on the public app later (a household
gaining tables, a wiki added to the previews it may show): ask for
`public-site` by name.

A household's handle is the first part of its addresses there:
`https://<hostname>/<handle>/<site>`. It is the household's name unless
`infra.site_handle` says otherwise, and the registry check refuses two alike.
**Choose it before the first site is published and do not change it.** The
connection string is stored under the handle, so a new handle looks like a
household the public app has never met: the apply sets a new password, the
app is still running on the old one, and that household's published sites
stop answering until the public app is deployed again. Every address
already given out changes too.

A household Terraform does not make can use the same scripts by hand
(`app/deploy/bin/table_roles.sh`; its header lists what it reads). List its
wiki's origin under `public_site.preview_origins` so a preview may be shown
there.

**Read `https://<hostname>/privacy` before you publish anything**: you are the
one making those statements. They describe what the code stores, and they
promise that you delete someone's record when they ask. There is no button
for that yet. For each household whose page they opened, in this order:

1. Look up and note their id, in the household's wiki database as its owner:
   `SELECT id, email, name FROM public.site_visitors WHERE email = lower('...');`
2. Ask the household, or its agent, to delete what they put on its pages.
   Those rows hold `v<id>`, and sometimes their name or address.
3. Put the address in a copy of `app/scripts/forget-site-visitor.sql` and run
   it with `psql`, as the owner. It deletes their record, takes their address
   off every list of invited people, and clears the household's history of
   table changes, which otherwise keeps the rows step 2 deleted. That also
   means no earlier table change can be undone.

The log of what they opened stays, tied to nobody, and goes after 180 days.
Chats with the agent and pages it wrote are not searched, and the policy says
so.

Taking a household down does not yet remove its connection string from the
public app. Afterwards:
`fly secrets unset SITE_DATABASE_<HANDLE> -a <public app>`, the handle in
capitals with `-` as `_`.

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
- **The public sites app** is deployed by the same run when a change under
  `publicsite/` has reached `app_ref`, and never because the wiki app
  changed. Ask for it by name with the `household` input: `public-site`.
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

## One address for everyone

Each household signs in at its own address. If you would rather give
everyone the same one, add this to `operator.json`:

```json
"entry": {}
```

and apply. `app.<zone>` then sends each person who signs in there to their
own household's address, keeping the page they asked for. Someone in more
than one of your households is asked which, and shown only theirs. Someone
in none is refused. Set `"hostname"` inside it for another name. Nobody
signs in twice: both addresses are in your Access team.

Before the first apply with it:

- **Your Cloudflare API token needs `Account / Workers Scripts / Edit`**,
  beside what it already has. The address is a Cloudflare Worker, and the
  apply makes it, its DNS record, its certificate and its own Access
  application. If the apply is refused making the hostname, add
  `Zone / Workers Routes / Edit` on the zone too.
- **The name must be free**: no DNS record and no Access application on it.
  A household's own address cannot be the entry address.

Things to know:

- **Only households with an `infra` object are in it**, since their members
  are the ones this repository knows. Adding or removing a member is still
  one edit to `households.json` and an apply, which updates the household
  and this address together.
- **Connectors keep the household's own address.** `/mcp` at the entry
  address answers 404: a service token or a login belongs to one household's
  Access application.
- **Sign-in settings are per application.** If you chose identity providers
  or instant sign-in for your households in Cloudflare's dashboard, choose
  the same for `memory-agent entry`; an apply leaves those as you set them.
- **If a household used to live at this address**, its members' bookmarks
  and links keep working through the redirect. An installed app should be
  removed and installed again from the household's address, and a connector
  pointed at the old address needs the new one.
- **Taking it away** is removing `entry` from `operator.json` and applying.
  No household is touched.

## What is kept where

- **No database password is in the Terraform state.** Connection strings are
  read while a run is in progress and handed straight to Fly.
- **In the state:** resource ids, member addresses, and the `/mcp` service
  token's secret if a household has one.
- **At Cloudflare:** member addresses, in each household's Access policy.
  With an entry address they are there twice more: in its Access policy,
  and in a secret on its Worker saying which households each address
  belongs to, which Cloudflare does not show again once written. The
  Worker's code holds none, and it logs nothing.
- **In this repository's secrets:** the provider tokens above and one deploy
  token per household, each limited to its own app.
- **On Fly only:** `ANTHROPIC_API_KEY` and any other key you set by hand,
  the Google client's id and secret among them; and the passwords of the
  table and site roles and the public app's session secret, each made
  during an apply, handed straight to Fly, and never replaced once an app
  holds it.
