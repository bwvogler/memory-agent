# 0022 — There are two supported hosts, and exactly one is live

**Status:** accepted

## Context

ADR 0002 chose Fly because it was the cheapest host that allowed in-container
FUSE, kept a disk, woke on HTTP and billed nothing while idle. All four are
still true. What changed is that a second kind of host became available for the
price of hardware already owned: a Raspberry Pi 5 with 8 GB and a SATA SSD, in
the household the wiki belongs to.

ADR 0002 never considered a machine at home, and two of its constraints do not
apply to one. Nothing bills while idle, so nothing needs to suspend; and with
no suspend there is no 2 GB ceiling and no reason a tunnel cannot stay up.

The constraint that does apply is the region rule, and it applies harder.
TigerFS turns every `stat` and `read` into SQL, and a house is in no cloud
region: a Pi pointed at the hosted Postgres Fly uses would make every file
operation a round trip across a residential connection.

## Decision

**Fly and a Raspberry Pi are both supported hosts, the same image runs on
both, and `deploy/target` - one committed word, `fly` or `pi` - names the one
that is production.** Three things follow from making it one file:

1. *CI* reads it. When it says `pi`, the `plan deploy` job skips and `fly
   deploy` never runs.
2. *The Pi* reads it, from `origin/main`. When it says `fly`, the Pi's deploy
   timer does nothing.
3. *Laptop scripts* read it. `scripts/prod.sh` hands its arguments to
   `scripts/fly.sh` or `scripts/pi.sh`, so `beads-pull.sh` and the guard hook's
   advice stop naming a host.

Changing hosts is therefore a reviewed commit, and there is no state in which
both deploy pipelines believe they own production.

**On the Pi, Postgres runs beside the app** (`deploy/pi/compose.yml`, the
`localdb` profile), because of the region rule. It stays optional: drop the
profile, give hosted URLs, and the stack still works, slowly.

**The Pi pulls; nothing pushes to it.** `deploy/pi/deploy.sh` runs from a
systemd timer every five minutes and deploys main's head when CI has passed for
that exact commit and something image-relevant changed. This is `plan deploy`
and `fly deploy` turned inside out, and the reason is one fact: this repository
is public. A self-hosted Actions runner on a public repository lets a fork's
pull request choose to run on it - on a machine inside someone's home network,
holding the household's credentials. Pulling needs no inbound access, no
runner, and no secret on GitHub's side or the Pi's.

**Requests arrive through a Cloudflare Tunnel**, as a third container. ADR
0002's host could not run one (README, "Why there is no tunnel here"): it
suspended with the machine and only the route it replaced could wake it. A Pi
does not suspend. The app's port is published on loopback only, so unlike
`<app>.fly.dev` the origin is not reachable except through the tunnel.

## Consequences

**Backups become ours.** On Fly the knowledge base sat in a hosted database
with its own backups and only the volume was unreplicated. On the Pi the wiki,
the ledger and the savepoints are on one SSD. `deploy/pi/backup.sh` dumps both
databases and the `work` volume nightly - to the same SSD unless `BACKUP_DIR`
says otherwise, which the script says loudly, because a copy on the drive that
died restores nothing. This is the largest thing the move gives up.

**The two hosts do not share data, so "one live" is enforced by the cutover,
not by the code.** ADR 0009's failure - two machines, one knowledge base, two
ledgers - cannot happen between a Fly machine on hosted Postgres and a Pi on
its own, because there is no shared knowledge base. What can happen is quieter:
the host that was left behind still answers, from a copy that stopped changing
on the day of the move. `docs/pi-cutover.md` is the procedure, in both
directions, and it moves the database and the volume together because
`kb.git`'s savepoints describe one specific state of the wiki.

**A deploy lags a merge by up to five minutes, and nobody is told when it
fails.** The CI job fails a visible check; the Pi fails a systemd unit on a
machine nobody is looking at. `deploy.sh` records a commit that failed and
does not rebuild it every run, and `deploy.sh status` says what is deployed,
but there is no notification. A bead-worthy gap, accepted for now.

**There is no automatic rollback.** Startup seeds bootstrap files and closes
shipped beads for the new commit, and an older image undoes neither.
`deploy.sh --sha` goes back on purpose.

**CI's deployment history only describes Fly.** `plan deploy` diffs against
the last successful deployment to the `production` environment, and the Pi
records nothing there. That is deliberate: flipping the target back to `fly`
then diffs from the last commit Fly really ran, and ships everything since.

**arm64 is now a tested architecture.** The container tier runs twice, and the
Pi will not deploy a commit whose arm64 run did not pass. TigerFS is pinned in
the `Dockerfile` for the same reason: it was the one binary a rebuild could
change, and two hosts rebuild at different times.

**What would change the calculus:** making the repository private (a
self-hosted runner then reuses the whole CI pipeline and gives failures a
visible check), or wanting the wiki reachable when the house's power or
connection is down - which is an argument for Fly, and the reason it stays
supported rather than being deleted.

## Rejected

**A self-hosted runner on the Pi** - above. Fine for a private repository,
not for this one.

**A manual deploy command only.** No moving parts, and a merged fix that sits
undeployed until somebody remembers, which is the gap the `fly deploy` job
was added to close.

**Building in CI and having the Pi pull an image from a registry.** Faster
deploys and no build on the Pi. But it adds a registry, credentials for it, and
a public image of an app whose `Dockerfile` installs pinned third-party
binaries - for a machine that can build its own image in a few minutes while
nobody is waiting.

**Hosted Postgres only.** Nothing to back up or migrate, and the region rule
broken on every file operation.

## Note on verification

Measured in the session that wrote this, on an x86 machine with no Docker
daemon: the pinned `bd` arm64 release and the TigerFS arm64 binary both exist
at the URLs the `Dockerfile` builds, and both ran under user-mode emulation -
`bd` through an init/create/update/ready/export/close round trip, TigerFS only
as far as `version`. The installer honours `VERSION`. The Postgres image is
multi-arch and keeps its data under `/var/lib/postgresql`, read from the image
config. The compose file parses, and the deploy script's decisions are covered
by `tests/test_pi_deploy.py` against real git and stubbed `docker`/`curl`,
mutation-checked.

Not measured by anyone yet: a FUSE mount on arm64 (the new CI job is the first
attempt), this stack on a real Pi, the tunnel, a timer-driven deploy end to
end, and the data cutover. `docs/pi-cutover.md` is written from the
documentation of the tools it uses, not from having run it.

## Amendment: what an independent review found before any of it ran

The first version was reviewed by a second agent reading the diff cold, before
merge. It found ten defects on the Pi side, four reproduced, none touching
Fly. They are recorded because each is a way this design fails *quietly*, and
quiet failure is the property the context section says to design against.

**A rollback was undone five minutes later.** `--sha <older>` succeeded, and
the next timer run saw main's head not deployed and deployed it - the commit
just rolled away from. `--sha` now writes a `hold` naming main's head; the
timer leaves exactly that commit alone, and a newer merge or `--force`
releases it.

**"CI green" was read from the wrong thing.** Check runs were matched by name,
and one commit can carry two runs of every check - this branch's head had a
push's and a pull request's. The script took whichever the API listed first.
It now reads main's own push run of `ci.yml` for that commit, newest wins, so
the list of names (and the test tying it to `ci.yml`) is gone; what is pinned
instead is that the arm64 tier is a job inside that workflow. `--force`
skipped the CI check too, which was more than "retry a commit that failed
here" needed, and no longer does.

**A broken path filter read as "nothing to deploy"**, on both hosts: any
non-zero exit was treated as exit 1. Only 1 means no now. The Pi also runs the
filter from the commit being deployed rather than the one checked out, or a
change to the filter could not ship itself.

**A backup without its databases was published as complete.** Whether a local
database existed was inferred from what was running, so a database that was
down looked like "Postgres is hosted". It is read from the compose
configuration now, and a configured database that cannot be dumped fails the
run. tar's exit 1 ("a file changed as we read it") is kept with a warning
instead of discarding two good dumps. `tests/test_pi_backup.py` covers both.

**`BACKUP_DIR` had nowhere durable to live.** The runbook said to edit the
installed unit, which `install.sh` rewrites. Both units now read
`/etc/default/memory-agent`, which `install.sh` creates once.

**The cutover lost writes.** It copied the data and then left Fly answering
through the tunnel setup. The runbook now proves the Pi on scratch data first
and copies only after Fly is off its hostname; going back replaces `/work`
rather than unpacking over it.

**A `$` in an env file was silently cut**, because Compose interpolates both
files. Measured: `abc$def` arrives as `abc`, double quotes do not help, single
quotes do. The templates and runbook say so.

**The read-only ledger guard read only the first word after `bd`**, so
`bd --json close` needed no `--write`. That one predates the Pi and applied to
Fly as well. When the first word is a flag every word is now checked.

Smaller: `pi.sh`'s slug lookup drained stdin ahead of the command it was
looking up for; a fetch failure during an internet outage failed the unit
every five minutes; an `ssh://` origin URL was not recognised.

Still not measured by anyone: everything in the note above that needed a Pi.

## Amendment: the host's health is a page inside the app, and `/healthz` stays as it was

**On Fly the host was someone else's problem; on the Pi it is a 2013 SSD in a
house.** The drive is a Samsung 840 EVO on old firmware with a history of read
errors and a clean extended self-test, holding the wiki, the ledger and - until
`BACKUP_DIR` is moved - the backups of both. `/healthz` says whether the
*application* is up. Nothing said whether the drive was getting worse, the
supply was sagging, the backup card was still mounted or last night's backup
ran, and every one of those fails silently.

**So there is a page, `/health`, inside the app, behind the same Cloudflare
Access login as the wiki.** Three parts, each the smallest thing that keeps the
privilege where it already was:

- `deploy/pi/host-health.sh` runs on the host as root every five minutes
  (`memory-agent-host-health.timer`), because `smartctl` needs the raw disk. It
  only reads, and writes one JSON snapshot atomically to
  `/var/lib/memory-agent/health/host.json`.
- `deploy/pi/compose.yml` mounts exactly that directory into the app,
  read-only. The container gains no root, no device and no other host path.
- `app/hosthealth.py` judges the snapshot and `GET /api/host-health` (the same
  auth dependency as every `/api/` route) returns the cards the page paints.

**In the app, rather than a monitor or a `health.` hostname,** because the
in-app page costs no new door. A second hostname is another tunnel route and
another Access policy to keep right; Netdata or Beszel would want their own
privileged access to the host for SMART, and neither knows what a backup of
*this* app looks like or that its database dumps belong in it.

**`/healthz` was left exactly as it was.** It is unauthenticated, by design: a
pinger and `deploy.sh` read it without credentials. A drive's serial number,
its error counts and the layout of the backup disks are not for the internet,
and folding them in would also tie a liveness probe to `smartctl` on a sick
drive. `tests/test_hosthealth.py` pins that `healthz` never reads them.

Four choices in the code look arbitrary and are not:

- **SMART counters are judged by growth over a baseline, never against zero.**
  On 2026-12-15 this drive read 5 = 32, 179 = 32, 183 = 32, 187 = 681. Those
  are its history. The collector writes `smart-baseline.json` beside the
  snapshot on its first successful read and never again, and the page shows
  each counter's delta. A baseline whose serial is not the drive's is ignored
  and said so - delete it after replacing the drive. Firmware older than
  EXT0DB6Q is a standing warning: it explains the history and is fixable.
- **Thresholds live only in `app/hosthealth.py`**, each with its reason, and
  the page paints states it is handed. The collector records raw values (the
  `get_throttled` mask included) so no meaning is written down twice. That is
  also what makes the next step small: a notifier that calls `read()` on the
  same directory and pushes on a change of `state` judges exactly as the page
  does.
- **A snapshot older than 15 minutes withholds every card.** The page turns
  to "collector not running" rather than showing old green numbers, and a
  missing file says the timer is probably not installed. A host without the
  directory at all - Fly - answers `not_collected`, which is not an error, and
  the header button stays hidden there.
- **Each section runs in its own subshell with errexit really on.** The
  first version ran them as `if` conditions, where bash ignores `set -e`; a
  test with a dead Docker daemon then got a snapshot reporting *no
  containers*, as fact, instead of an error. One failing tool now costs its
  own section and never the file, because a collector that dies on the first
  missing tool would show the page "collector not running" and hide everything
  else it knew.

Material 3 has no warning colour role and `static/app.css` allows only roles,
so warning is drawn in the tertiary role; every state also carries its own
icon and word, so colour is never the only signal.

**Measured versus reasoned.** The collector ran against stubbed host tools on
a Mac and in CI (`tests/test_pi_host_health.py`); the stubs answer with
smartctl JSON shaped from the drive's 2026-12-15 readings. The page was
checked in a headless browser against the isolated test stack with the
committed sample snapshot mounted. Nothing here has run on the Pi: `smartctl
-j` against this bridge, `systemctl show --timestamp=unix` on trixie, the
exact `findmnt -J` field types and `vcgencmd bootloader_config`'s output are
all from documentation, and the first real snapshot is the check.
