# Moving production to the Raspberry Pi (and back)

The runbook for `docs/decisions/0022`. Everything here is run by a person, on
the Pi or a laptop. **It was written from the tools' documentation and has not
been run end to end** - read each step's output rather than trusting it, and
fix this file when it turns out to be wrong.

The shape of the move: bring the Pi up as an idle twin, copy the data across
at a quiet moment, point the hostname at it, then flip `deploy/target`. Until
that last step Fly is still production and nothing about it has changed.

## 1. The Pi itself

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
step 5, or the tunnel container restarts in a loop with no token.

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
scratch, and step 4 throws it away.

## 4. Copy the data, at a quiet moment

The database and the volume move **together**. `kb.git` on the volume holds
the savepoints, and each one describes a specific state of the wiki; a volume
from Tuesday beside a database from Thursday makes every Revert button lie.
Pick a time nobody is using the app, and check `busy` is `false` at
`/healthz` on Fly before starting.

**Throw away the Pi's scratch state:**

```bash
cd ~/memory-agent
docker compose -f deploy/pi/compose.yml down
docker volume rm memory-agent_pgdata memory-agent_work
docker compose -f deploy/pi/compose.yml up -d db
```

**The databases.** Dump with the Pi's own Postgres 18 client, which can read
an older server; a laptop's `pg_dump` older than the hosted server cannot.
Replace the two URLs with the hosted ones (the values of `KB_DATABASE_URL` and
`SESSION_DATABASE_URL` on Fly):

```bash
dc() { docker compose -f deploy/pi/compose.yml "$@"; }
dc exec -T db pg_dump -Fc --no-owner --no-acl "$HOSTED_KB_URL"      > kb.dump
dc exec -T db pg_dump -Fc --no-owner --no-acl "$HOSTED_SESSION_URL" > sessions.dump
dc exec -T db pg_restore -U postgres --no-owner --no-acl -d kb       < kb.dump
dc exec -T db pg_restore -U postgres --no-owner --no-acl -d sessions < sessions.dump
```

Read what `pg_restore` prints. A complaint about an extension or role that
only the hosted provider has is expected and harmless; a complaint about a
table in the `tigerfs` schema is not. If both URLs were the same database on
the hosted side, restore the one dump into both.

**The volume**, from your laptop (the machine has `tar`; `fly ssh sftp` fetches
the result):

```bash
scripts/fly.sh run tar -czf /tmp/work.tgz -C /work .
fly ssh sftp get /tmp/work.tgz work.tgz -a <fly app name>
scp work.tgz memory-agent-pi:memory-agent/
```

and on the Pi, into the empty volume before the app starts:

```bash
dc run --rm -T --no-deps --entrypoint tar app -xzf - -C /work < work.tgz
dc up -d
curl -s http://127.0.0.1:8080/healthz | jq .
scripts/pi.sh doctor        # from the laptop: the ledger, and bd versions
```

`doctor` should list the same user directories Fly's did, and
`scripts/pi.sh bd list` the same beads. Delete `kb.dump`, `sessions.dump` and
`work.tgz` when done - together they are the whole wiki.

## 5. The tunnel, and the hostname

In Cloudflare Zero Trust: Networks → Tunnels → create a tunnel (cloudflared
connector) and copy its token into `deploy/pi/.env` as `TUNNEL_TOKEN`; put
`tunnel` back in `COMPOSE_PROFILES`; `dc up -d`.

To try it before anyone depends on it, give the tunnel a **second** public
hostname (say `pi.<your domain>`) routed to `http://app:8080`, and add that
hostname to the existing Access application's domains so the same `AUD`
covers it. Log in there and take a turn.

The cutover itself is one DNS change: the app's real hostname is today a
proxied `CNAME` to `<app>.fly.dev`. Delete that record and add the hostname to
the tunnel as a public hostname → `http://app:8080` (Cloudflare creates the
record for it). The Access application, its policies, the service tokens and
the `/mcp` OAuth configuration all hang off the hostname and do not change.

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

Also, on the Pi: point `BACKUP_DIR` in
`/etc/systemd/system/memory-agent-backup.service` at a second disk, or arrange
to copy `/var/backups/memory-agent` off the machine. Until then the nightly
backup is on the same SSD as the data.

**Fly afterwards.** The Fly machine still exists, suspended, attached to the
hosted database as it was on the day of the move. Its `.fly.dev` name is
public, so any request can wake it - it will answer 403 and go back to sleep,
but it is a stale twin holding live credentials. Once the Pi has earned some
trust, `fly scale count 0` removes the machine and keeps the volume, which is
what going back would need.

## Going back to Fly

The same copy in the other direction, then `echo fly > deploy/target`:

1. Quiet moment; `deploy/pi/backup.sh` on the Pi gives `kb.dump`,
   `sessions.dump` and `work.tgz` in one directory.
2. `pg_restore --clean --if-exists --no-owner --no-acl` each dump into the
   hosted databases.
3. `fly scale count 1` if the machine was removed, then unpack `work.tgz` over
   `/work` on it (`fly ssh sftp shell`, then `scripts/fly.sh run tar ...`).
4. Point the hostname's DNS back at `<app>.fly.dev` (README, Deploy, step 3),
   remove it from the tunnel.
5. Merge `deploy/target` = `fly`. `plan deploy` diffs from the last commit Fly
   actually ran, so everything merged while the Pi was production ships in
   that one deploy.

## Restoring the Pi from a backup

On a fresh SSD: steps 1 to 3 above, then step 4 with the newest directory
under `BACKUP_DIR` in place of the dumps from the hosted database and the
tarball from Fly.
