# Prompt: prepare the Raspberry Pi after its first boot

Paste everything below the line into a Claude Code session on **your own
computer**, once the Pi has booted from the SSD and `ssh memory-agent-pi`
logs in. The agent works over SSH, so nothing needs installing on the Pi
first. It stands alone and needs no checkout of this repository.

It covers steps 5 to 8 of `docs/pi-setup.md` plus the clone from step 10, and
stops before anything that involves a secret. Written from the tools'
documentation and not yet run by anyone.

---

I have a Raspberry Pi 5 (8 GB) that has just booted for the first time from a
SATA SSD on a USB adapter, running Raspberry Pi OS Lite (64-bit), headless.
It will be an always-on home server running a Docker Compose stack. I want
you to check it is healthy, update it, and install what the stack needs.

You reach it from this computer with `ssh memory-agent-pi` (an entry in my
SSH config). If that does not connect, stop and tell me; do not scan my
network or guess addresses.

## Rules

1. Run commands on the Pi through `ssh memory-agent-pi '<command>'`. Change
   nothing on this computer.
2. **Never format, wipe or repartition anything except the SD card in step 6,
   and only after I type the confirmation there.** The SSD the Pi boots from
   is never touched.
3. Never ask me to type a password into this chat or put one in a command. If
   `sudo` asks for a password, stop and give me the command to run myself.
4. Do not create, read or print any secrets. This job needs none. Do not
   create `.env` files.
5. Install software only from Raspberry Pi OS's own apt repositories and
   Docker's official install (`get.docker.com` or Docker's apt repository).
6. Before each reboot tell me you are about to reboot. Afterwards wait for
   SSH to come back (up to five minutes, retrying) and confirm the Pi is
   still running from the SSD before continuing.
7. For any tool whose options you are not sure of (`raspi-config`,
   `rpi-eeprom-config`), read its own help or current settings on the Pi
   rather than relying on memory.
8. If a check fails, stop at that point and tell me what you saw. Do not skip
   ahead and do not apply a fix beyond the ones this prompt names without
   asking.

## Step 1: is it really running from a healthy SSD?

Read-only:

```bash
uname -m                                  # must be aarch64
cat /etc/os-release                       # report the release
findmnt -n -o SOURCE /                    # expect /dev/sda2, not /dev/mmcblk0p2
lsblk -o NAME,SIZE,MODEL,SERIAL,TRAN,MOUNTPOINTS
df -h /                                   # root should have grown to fill the SSD
vcgencmd get_throttled                    # expect throttled=0x0
sudo dmesg | grep -iE 'uas|usb-storage|reset|under-voltage' | tail -30
lsusb -t                                  # the SSD should be on a 5000M (USB 3) port
free -h
```

Tell me plainly if:

- the root filesystem is on `mmcblk0` (the Pi booted the SD card, not the
  SSD). Stop; I need to remove the card.
- `get_throttled` is not `0x0` or there are under-voltage lines. That is a
  power problem; stop.
- the SSD is on a 480M port. It is in a USB 2 socket; ask me to move it to a
  blue one.
- there are repeated `reset` lines against the SSD. The adapter may dislike
  UASP. Find its ID with `lsusb`, explain the fix (adding
  `usb-storage.quirks=<vid>:<pid>:u` to the single line in
  `/boot/firmware/cmdline.txt`), and ask me before applying it.

Then the drive's health:

```bash
sudo apt update && sudo apt install -y smartmontools
sudo smartctl -a /dev/sda || sudo smartctl -d sat -a /dev/sda
```

Report the model, firmware version, power-on hours, `Reallocated_Sector_Ct`,
`Wear_Leveling_Count` and any failing attribute. This is a 2013 Samsung 840
EVO: if its firmware is older than `EXT0DB6Q`, tell me (that version fixed a
slow-read bug, and updating needs Samsung's tool on a PC). Give me your
honest read on whether the drive is fit to hold a database.

## Step 2: update

```bash
sudo apt full-upgrade -y
sudo rpi-eeprom-update -a
```

Reboot, wait, and re-check `findmnt -n -o SOURCE /`.

## Step 3: make USB the first boot choice

A Pi 5 tries the SD card before USB by default. I am going to put an SD card
in for backups (step 6), so USB must come first or the Pi may boot the card.

Show me the current `BOOT_ORDER` (`rpi-eeprom-config`). Set it so USB
mass storage is tried before the SD card, using `raspi-config`'s
non-interactive mode or `rpi-eeprom-config`, whichever the installed version
supports. Reboot, then show me the new `BOOT_ORDER` and explain in one line
what order it encodes. Do not go on to step 6 unless this is confirmed.

## Step 4: TRIM

```bash
lsblk -D /dev/sda
sudo systemctl enable --now fstrim.timer
```

If `DISC-MAX` is `0B`, TRIM is not reaching the drive through this adapter.
Tell me, and leave it: do not write udev rules to force it.

## Step 5: Docker and the tools the stack needs

```bash
sudo apt install -y git jq curl util-linux gzip
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
```

Group membership needs a new login, so use a fresh SSH connection for:

```bash
docker run --rm hello-world       # must work without sudo
docker compose version            # must be 2.20 or newer
ls -l /dev/fuse                   # must exist; if not: sudo modprobe fuse, and tell me
command -v flock
getconf PAGESIZE                  # report it (16384 is the Pi 5 default)
sudo systemctl is-enabled docker  # must be enabled, so the stack returns after a power cut
```

Remove the `hello-world` container image afterwards.

## Step 6: the SD card as a backup disk

Only after step 3 is confirmed. This step erases an SD card.

1. Ask me to insert the kit's 128 GB SD card into the Pi, and wait for me to
   say it is in.
2. Show me `lsblk -o NAME,SIZE,MODEL,TRAN,MOUNTPOINTS`. The card must be
   `mmcblk0`, about 119 GiB, and **the root filesystem must still be on
   `sda`**. If either is not true, stop.
3. Ask me to reply with exactly `ERASE SD CARD`. Nothing else counts.
4. Then, unmounting any of the card's partitions that were auto-mounted:

   ```bash
   sudo wipefs -a /dev/mmcblk0
   sudo mkfs.ext4 -L backup /dev/mmcblk0
   sudo mkdir -p /mnt/backup
   grep -q 'LABEL=backup' /etc/fstab || \
     echo 'LABEL=backup /mnt/backup ext4 defaults,nofail 0 2' | sudo tee -a /etc/fstab
   sudo systemctl daemon-reload
   sudo mount /mnt/backup
   sudo mkdir -p /mnt/backup/memory-agent
   sudo chown "$USER" /mnt/backup/memory-agent
   findmnt /mnt/backup               # must print a line
   ```

5. Reboot once more with the card in. Confirm the Pi came back **on the
   SSD** (`findmnt -n -o SOURCE /` shows `sda`) and that `/mnt/backup` is
   mounted. If it booted the card instead, tell me at once.

If I say I do not want to use the SD card, skip this step and say in the
report that backups have no second disk yet.

## Step 7: fetch the code, and stop

```bash
git clone https://github.com/bwvogler/memory-agent.git ~/memory-agent
```

If `~/memory-agent/deploy/pi/compose.yml` does not exist on `main`, the Pi
support has not been merged yet: check out the branch
`claude/zealous-sagan-jtv2sz` instead and tell me, because the checkout must
be switched to `main` after the merge.

Do **not** copy the env files, run `install.sh`, build the image or start any
container. Those need secrets and are my next step.

## Step 8: report

A short summary:

- OS release, kernel, page size, and that it is aarch64;
- the SSD: model, firmware, health figures, USB speed, whether TRIM works,
  and whether the UASP quirk was needed;
- power: the `get_throttled` result;
- the boot order before and after;
- Docker and Compose versions, and that `/dev/fuse` exists;
- the backup disk: mounted or skipped;
- which branch `~/memory-agent` is on;
- everything you could not check or chose not to do, and anything odd.

Then tell me the next step is **step 2 of `docs/pi-cutover.md`** in that
checkout (the two env files), which I will do myself.
