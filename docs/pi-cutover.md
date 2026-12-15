# Moving production to the Raspberry Pi (and back)

The runbook for `docs/decisions/0022`. Everything here is run by a person, on
the Pi or a laptop. **It was written from the tools' documentation and has not
been run end to end** - read each step's output rather than trusting it, and
fix this file when it turns out to be wrong.

The shape of the move: bring the Pi up as an idle twin and prove it end to
end on scratch data, tunnel included (steps 1 to 4). Then, in one sitting,
take Fly off its hostname, copy the data, and give the hostname to the Pi
(step 5). Then flip `deploy/target` (step 6). Until step 5 Fly is production
and nothing about it has changed.

The order matters and an earlier draft had it wrong: it copied the data and
*then* set up the tunnel, with Fly still answering. Everything the household
wrote in between would have stayed on Fly and been lost. Nothing is copied
until Fly can no longer be reached.

## 1. The Pi itself

`docs/pi-setup.md` is the long version of this step, from a bare SSD to a Pi
you can `ssh` into with Docker installed. In short:

- Raspberry Pi OS, **64-bit**, booted from the SSD rather than the SD card.
  Postgres, the bead ledger (an embedded Dolt database) and `kb.git` are all
  write-heavy.
- `sudo apt install -y git jq curl`, then Docker Engine with the compose plugin
  (Docker's own apt repository; Debian's `docker.io` is older).
- `sudo usermod -aG docker "$USER"`, then log out and back in.
- `ls /dev/fuse` must succeed. If it does not: `sudo modprobe fuse`.
- A Pi 5 boots a kernel with 16 KB memory pages by default. Nothing in this
  image is known to mind, and nothing here has been tried on one. If a binary
  dies at start-up complaining about page size, `kernel=kernel8.img` in
  `/boot/firmware/config.txt` selects the 4 KB kernel.

On your laptop, give the Pi a name `ssh` understands, so its address stays out
of this public repository. `scripts/pi.sh` uses `memory-agent-pi` unless
`PI_HOST` says otherwise:

```
# ~/.ssh/config
Host memory-agent-pi
    HostName <the Pi's address>
    User <you>
```

## 2. The checkout and its two env files

```bash
git clone https://github.com/<owner>/memory-agent.git ~/memory-agent
cd ~/memory-agent/deploy/pi
cp env.example .env            # compose reads this
cp app.env.example app.env     # the app reads this
chmod 600 .env app.env
```

`.env`: generate `POSTGRES_PASSWORD` (`openssl rand -hex 24`) and leave
`TUNNEL_TOKEN` empty for now - take `tunnel` out of `COMPOSE_PROFILES` until
step 4, or the tunnel container restarts in a loop with no token.

**A `$` in either file needs single quotes.** Docker Compose expands `$` in
both, so `KEY=abc$def` reaches the app as `abc`, with a warning that scrolls
past and no error. `KEY='abc$def'` is kept whole; double quotes are not
enough. The JSON values (`MCP_GOOGLE_OAUTH_KEYS` and the two tokens) go in
single quotes too. `docker compose -f deploy/pi/compose.yml config` prints
what the app will actually receive, shown with each `$` doubled.

`app.env`: every value `fly secrets` holds. Fly will not show a secret's value,
only its digest, so they come from wherever you kept them - or from the running
machine, which prints them to your terminal:

```bash
scripts/fly.sh run env | grep -E '^(ANTHROPIC_|AGENT_|CF_ACCESS_|ALLOWED_|HOUSEHOLD_|VOYAGE_|MCP_)'
```

Do **not** copy `KB_DATABASE_URL` or `SESSION_DATABASE_URL`: those become the
local ones in the template, with your new password in place of `CHANGE_ME`.
`CF_ACCESS_AUD` stays the same as long as the same Access application is used.

Then install the timers. The deploy timer starts ticking immediately and does
nothing, because `deploy/target` on main still says `fly`:

```bash
sudo ~/memory-agent/deploy/pi/install.sh
```

The same run installs `memory-agent-host-health.timer`, which writes a
snapshot of the Pi's own health every five minutes for the app's `/health`
page: the SSD's SMART counters, power, disk space, backups, timers. It needs
nothing from the app, so the first snapshot is there within a minute:

```bash
systemctl list-timers memory-agent-host-health.timer --no-pager
sudo jq '{collected_at, firmware: .smart.firmware, throttled: .power.throttled,
          backup_mounted: .disks.backup.mounted,
          errors: [to_entries[] | select(.value | type == "object" and has("error")) | .key]}' \
    /var/lib/memory-agent/health/host.json
sudo jq . /var/lib/memory-agent/health/smart-baseline.json   # written once, by that first run
```

`errors` should be empty. The baseline is what later readings are compared
against, so check it holds what the drive read when it was prepared
(attributes 5, 179 and 183 at 32, 187 at 681); a different number means the
drive changed in between, and that is worth knowing before it becomes the
yardstick. Once the stack is up, `/health` shows the same thing judged.

## 3. An empty database, and a first start to prove the machine

```bash
cd ~/memory-agent
docker compose -f deploy/pi/compose.yml up -d db
deploy/pi/deploy.sh --sha HEAD        # builds the image; expect several minutes
curl -s http://127.0.0.1:8080/healthz | jq '{kb_mounted, transcripts, search: .search.state}'
```

`kb_mounted: true` and `transcripts: "ready"` mean FUSE, TigerFS and Postgres
all work on this hardware, which nothing before this moment had shown. The app
has also just created an empty `memory` workspace and seeded it - that is
scratch, and step 5 throws it away.

## 4. The tunnel, on a trial hostname

Still on scratch data, and Fly still production.

In Cloudflare Zero Trust: Networks → Tunnels → create a tunnel (cloudflared
connector) and copy its token into `deploy/pi/.env` as `TUNNEL_TOKEN`; put
`tunnel` back in `COMPOSE_PROFILES`; then

```bash
docker compose -f deploy/pi/compose.yml up -d
```

Give the tunnel a **trial** public hostname (say `pi.<your domain>`) routed to
`http://app:8080`, and add that hostname to the existing Access application's
domains so the same `AUD` covers it. Log in there and take a turn - ask it to
write a page, open the page, revert the turn. That is the whole product on
this hardware: Access, the tunnel, the model, the mount, a savepoint.

Whatever you write here is discarded in step 5. Do not start using the trial
hostname for real.

## 5. The cutover, in one sitting

Allow an hour, and tell the household. From the first step here until the
last, the app is unreachable.

The database and the volume move **together**. `kb.git` on the volume holds
the savepoints, and each one describes a specific state of the wiki; a volume
from Tuesday beside a database from Thursday makes every Revert button lie.

**5a. Take Fly off its hostname.** The app's real hostname is a proxied
`CNAME` to `<app>.fly.dev`. Delete that record in Cloudflare DNS. Then confirm
both halves before copying anything:

```bash
curl -sI https://<the real hostname>/ | head -1      # must no longer answer from the app
curl -s https://<app>.fly.dev/healthz | jq .busy     # wait for false
```

The second matters because a turn finishing can start a reflection turn on its
own. Wait for `false`, twice, a minute apart. From here nothing can write to
Fly's data: the `.fly.dev` name still wakes the machine, but every request
there fails authentication.

**5b. Throw away the Pi's scratch state:**

```bash
cd ~/memory-agent
dc() { docker compose -f deploy/pi/compose.yml "$@"; }
dc down
docker volume rm memory-agent_pgdata memory-agent_work
dc up -d db
mkdir -p ~/cutover && chmod 700 ~/cutover
```

`~/cutover` is outside the checkout on purpose. Together these files are the
whole wiki, and the checkout is what `docker build` is sent.

**5c. The databases.** Dump with the Pi's own Postgres 18 client, which can
read an older server; a laptop's `pg_dump` older than the hosted server
cannot. Replace the two URLs with the hosted ones (the values of
`KB_DATABASE_URL` and `SESSION_DATABASE_URL` on Fly), in single quotes:

```bash
dc exec -T db pg_dump -Fc --no-owner --no-acl "$HOSTED_KB_URL"      > ~/cutover/kb.dump
dc exec -T db pg_dump -Fc --no-owner --no-acl "$HOSTED_SESSION_URL" > ~/cutover/sessions.dump
dc exec -T db pg_restore -U postgres --no-owner --no-acl -d kb       < ~/cutover/kb.dump
dc exec -T db pg_restore -U postgres --no-owner --no-acl -d sessions < ~/cutover/sessions.dump
```

Read what `pg_restore` prints. A complaint about an extension or role that
only the hosted provider has is expected and harmless; a complaint about a
table in the `tigerfs` schema is not. If both URLs were the same database on
the hosted side, restore the one dump into both.

**5d. The volume**, from your laptop (the machine has `tar`; `fly ssh sftp`
fetches the result):

```bash
scripts/fly.sh run tar -czf /tmp/work.tgz -C /work .
fly ssh sftp get /tmp/work.tgz work.tgz -a <fly app name>
scp work.tgz memory-agent-pi:cutover/
rm work.tgz
```

and on the Pi, into the empty volume before the app starts:

```bash
dc run --rm -T --no-deps --entrypoint tar app -xzf - -C /work < ~/cutover/work.tgz
dc up -d
curl -s http://127.0.0.1:8080/healthz | jq .
scripts/pi.sh doctor        # from the laptop: the ledger, and bd versions
```

`doctor` should list the same user directories Fly's did, and
`scripts/pi.sh bd list` the same beads.

**5e. Give the hostname to the Pi.** Add the app's real hostname to the tunnel
as a public hostname → `http://app:8080` (Cloudflare creates the DNS record
for it), and remove the trial one. The Access application, its policies, the
service tokens and the `/mcp` OAuth configuration all hang off the hostname
and do not change. Log in, open a page you know, take a turn.

If anything in 5b to 5e goes wrong, going back is one step: put the `CNAME`
to `<app>.fly.dev` back. Fly's data has not been touched.

Keep `~/cutover` until the first nightly backup has run and you have looked
inside it, then delete it.

## 6. Flip the target

```bash
git switch -c host-on-the-pi && echo pi > deploy/target
git commit -am "Make the Pi production" && git push -u origin host-on-the-pi
```

Merge it. From that merge on, CI's `plan deploy` skips, and the Pi's timer
deploys main within five minutes of CI passing. Check with:

```bash
ssh memory-agent-pi memory-agent/deploy/pi/deploy.sh status
ssh memory-agent-pi journalctl -u memory-agent-deploy -n 30
```

Also, on the Pi: set `BACKUP_DIR` in `/etc/default/memory-agent` to a second
disk (`docs/pi-setup.md` step 8 prepares the kit's SD card for this), or
arrange to copy `/var/backups/memory-agent` off the machine. Until then the
nightly backup is on the same SSD as the data. That file is created by
`install.sh` and never overwritten by it; the unit files are rewritten on
every install, so a setting made in one of those does not last.

To go back one commit on the Pi: `deploy/pi/deploy.sh --sha <commit>`. The
timer then leaves main's current head alone - the commit you rolled away from
- until something newer is merged, or until `deploy/pi/deploy.sh --force`.
`--force` skips the "did anything relevant change" and "already failed"
checks. It does not skip CI.

**Fly afterwards.** The Fly machine still exists, suspended, attached to the
hosted database as it was on the day of the move. Its `.fly.dev` name is
public, so any request can wake it - it will answer 403 and go back to sleep,
but it is a stale twin holding live credentials. Once the Pi has earned some
trust, `fly scale count 0` removes the machine and keeps the volume, which is
what going back would need.

## Going back to Fly

The same move in the other direction, and for the same reason in the same
order: the Pi comes off the hostname before anything is copied.

1. Remove the hostname from the tunnel (and delete the DNS record Cloudflare
   made for it). Wait for `busy: false` at the Pi's `/healthz`.
2. `deploy/pi/backup.sh` on the Pi gives `kb.dump`, `sessions.dump` and
   `work.tgz` in one new directory under `BACKUP_DIR`.
3. `pg_restore --clean --if-exists --no-owner --no-acl` each dump into the
   hosted databases.
4. `fly scale count 1` if the machine was removed. Then replace `/work` on it
   - *replace*, not unpack over. What is there is the volume as it was on the
   day of the move, and unpacking on top would leave every file deleted since
   in place: two states of the ledger and of `kb.git` merged into one that
   never existed.

   ```bash
   fly ssh sftp shell -a <fly app name>        # then: put work.tgz /tmp/work.tgz
   scripts/fly.sh run find /work -mindepth 1 -delete
   scripts/fly.sh run tar -xzf /tmp/work.tgz -C /work
   fly machine restart <machine id> -a <fly app name>
   ```

   The restart is not optional: the app was running with the old files open.
5. Point the hostname's DNS back at `<app>.fly.dev` (README, Deploy, step 3).
6. Merge `deploy/target` = `fly`. `plan deploy` diffs from the last commit Fly
   actually ran, so everything merged while the Pi was production ships in
   that one deploy.

## Restoring the Pi from a backup

On a fresh SSD: steps 1 to 3 above, then steps 5b to 5d with the newest
directory under `BACKUP_DIR` in place of `~/cutover` - skip the two `pg_dump`
lines and the fetch from Fly, since the backup already holds all three files.
