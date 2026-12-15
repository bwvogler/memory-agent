# Getting a Raspberry Pi 5 ready, on an SSD that used to be in a Windows PC

The step before `docs/pi-cutover.md`. That runbook starts from "Raspberry Pi
OS, 64-bit, booted from the SSD"; this one gets you there from a boxed Pi 5
kit and a 2.5" SATA SSD that still has a Windows life on it.

**Not run end to end by its author.** Written from the tools' documentation,
for a Pi 5 (8 GB) starter kit and a Samsung 840 EVO 250 GB. Read what each step
prints, and fix this file where it is wrong.

You need:

- the Pi 5, its power supply and case;
- the SSD, and a **USB 3.0-to-SATA adapter** that supports UASP (ASMedia-based
  ones behave best on a Pi);
- a computer to work from (Windows steps are given; a Mac or Linux machine
  works the same way with different tools);
- somewhere with at least as much free space as the SSD has *used*, for the
  backup in step 1;
- an Ethernet cable to your router. Wi-Fi works, but this is a server.

The order matters in one place: **step 3 erases the SSD.** Do not start it
until step 2 says the backup is good.

## 1. Save what is on the SSD

Connect the SSD to the Windows PC - back on a SATA cable inside it, or through
the USB adapter. It shows up as a drive letter.

- **If Windows asks for a BitLocker recovery key**, the drive is encrypted.
  The key is in the Microsoft account that set it up
  (account.microsoft.com/devices/recoverykey). Without it the data is not
  readable, by you or anyone, and there is nothing to save.
- **If the SSD is the disk this PC boots from**, do all of step 1 from that
  running Windows, then move on.

Pick one of these. The first is the safer default.

**A whole-disk image (recommended).** One file that holds everything,
including things you would not think to copy, and that Windows can open later
like a drive.

1. Download **Disk2vhd** from Microsoft Sysinternals (free, no install).
2. Run it as administrator. Tick every volume that belongs to the SSD, leave
   "Use Vhdx" ticked, and set the output file on a *different* drive: the PC's
   other disk, an external drive, or a network share.
3. Create. The file is roughly the size of the used space, not the full
   250 GB.

**Or just copy the files.** Open the drive in Explorer and copy what you want
to another drive or to cloud storage. If the SSD was a Windows system disk,
what matters is almost always under `Users\<your name>\`: Documents, Desktop,
Pictures, Downloads, and `AppData` if you want application settings.
Everything else is Windows and installed programs, which a copy cannot bring
back to life anyway.

## 2. Prove the backup before you destroy the original

- **Image:** double-click the `.vhdx` (or Disk Management → Action → Attach
  VHD). It appears as a drive. Open a few files from different folders, then
  right-click the drive → Eject.
- **File copy:** open a few of the copied files, and compare the folder sizes
  (Properties) against the originals.

Then put a second copy of the backup somewhere else if it is the only copy of
anything you care about. An image on one external drive is one drive failure
from gone.

## 2a. While it is still in a Windows PC: check the drive (optional, worth it)

Only possible on a real SATA connection, not usually through a USB adapter.

- Install **Samsung Magician**. Note the drive's health and "Total Bytes
  Written".
- The 840 EVO had a firmware bug that made old data very slow to read. The fix
  is firmware `EXT0DB6Q`. If Magician offers a firmware update, take it.

If the drive reports bad health here, stop and use a different SSD. It is
about to hold the only copy of the wiki's ledger and database.

## 3. Write Raspberry Pi OS to the SSD (this erases it)

To hand this step to a Claude Code session on the computer the SSD is plugged
into, paste it the prompt in `docs/pi-flash-agent-prompt.md`. It asks you to
confirm the disk by serial number before anything is erased. By hand:

1. Connect the SSD to the computer through the USB adapter.
2. Install and open **Raspberry Pi Imager** (raspberrypi.com/software).
3. Device: **Raspberry Pi 5**.
4. OS: **Raspberry Pi OS (other) → Raspberry Pi OS Lite (64-bit)**. Lite has no
   desktop, which is right for a machine with no screen. It must be 64-bit.
5. Storage: the SSD. **Check the size and name.** Imager will happily erase
   whichever disk you pick, including your backup drive.
6. When it offers to customise settings, say yes:
   - hostname: `memory-agent` (anything; you will use it to connect);
   - a username and a strong password;
   - Wi-Fi only if you will not use Ethernet;
   - your time zone;
   - **Services → enable SSH.** "Password authentication" is fine to start;
     a public key is better if you already have one.
7. Write, and wait for it to verify. Eject the SSD.

## 4. Assemble and first boot

1. Fit the heatsink/fan and case as the kit's leaflet shows.
2. **Leave the kit's SD card out.** A Pi 5 tries the SD card before USB, and
   the kit's card comes with its own copy of the OS - with it inserted, the Pi
   boots that and ignores your SSD.
3. Plug the SSD's adapter into a **blue** USB 3 port. Plug in Ethernet.
4. Plug in the kit's power supply last. Use that supply, not a phone charger:
   the Pi only gives USB devices enough current for an SSD when it detects a
   5 A supply.
5. Wait two or three minutes. The first boot resizes the disk and restarts.

Connect from your computer (PowerShell on Windows has `ssh` built in):

```
ssh <username>@memory-agent.local
```

If the name does not resolve, look up the Pi's address in your router's list
of connected devices and use that. While you are in the router, give the Pi a
**reserved (fixed) address** so it does not move.

## 5. Check the Pi is really running from a healthy SSD

Steps 5 to 8, and the clone in step 10, can be handed to a Claude Code session
on your own computer, working over `ssh memory-agent-pi`: paste it the prompt
in `docs/pi-prepare-agent-prompt.md`. It stops before anything that needs a
secret. By hand:

```bash
findmnt -n -o SOURCE /            # expect /dev/sda2, not /dev/mmcblk0p2
lsblk -o NAME,SIZE,MODEL,TRAN     # the SSD, with TRAN = usb
vcgencmd get_throttled            # expect throttled=0x0
sudo dmesg | grep -iE 'uas|usb-storage|reset|under-voltage' | tail -20
```

- `throttled` not `0x0`, or under-voltage lines: a power problem. Check the
  supply and cable before anything else.
- Repeated `reset` lines against the SSD: the adapter's chipset dislikes UASP.
  Find its ID with `lsusb` (for example `152d:0578`), then add
  `usb-storage.quirks=152d:0578:u` to the single line in
  `/boot/firmware/cmdline.txt` (space-separated, same line) and reboot. Slower,
  but stable.

Drive health, now that Linux can see it:

```bash
sudo apt update && sudo apt install -y smartmontools
sudo smartctl -a /dev/sda || sudo smartctl -d sat -a /dev/sda
```

Look at `Reallocated_Sector_Ct` (want 0), `Wear_Leveling_Count` (the
normalised value counts down from 100) and the firmware version line.

## 6. Update, and make the SSD the first boot choice

```bash
sudo apt full-upgrade -y
sudo rpi-eeprom-update -a         # bootloader firmware
sudo raspi-config                 # Advanced Options → Boot Order → USB first
sudo reboot
```

With USB first, the Pi boots the SSD even if an SD card is inserted later,
which step 8 relies on.

Keep the SSD trimmed. Many USB adapters hide TRIM from Linux:

```bash
lsblk -D /dev/sda                 # DISC-MAX of 0B means TRIM is not reaching it
sudo systemctl enable --now fstrim.timer
```

If `DISC-MAX` is `0B`, the weekly trim does nothing. That costs some write
speed over the years and is not urgent; enabling it needs a udev rule for your
adapter's ID and is worth doing later rather than guessing now.

## 7. Install what the stack needs

```bash
sudo apt install -y git jq curl
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
exit                              # log out, then ssh back in
```

Back in:

```bash
docker run --rm hello-world       # Docker works, without sudo
docker compose version            # the compose plugin is there
ls -l /dev/fuse                   # must exist; if not: sudo modprobe fuse
uname -m                          # aarch64
```

## 8. Give the backups a second disk (the kit's SD card)

`deploy/pi/backup.sh` writes its nightly backup to the SSD unless told
otherwise, and a backup on the drive that died restores nothing. The 128 GB SD
card from the kit is a second physical disk you already own.

Only after step 6 (USB first in the boot order):

```bash
# insert the SD card, then:
lsblk                                         # it is mmcblk0; CHECK before the next line
sudo wipefs -a /dev/mmcblk0
sudo mkfs.ext4 -L backup /dev/mmcblk0
sudo mkdir -p /mnt/backup
echo 'LABEL=backup /mnt/backup ext4 defaults,nofail 0 2' | sudo tee -a /etc/fstab
sudo mount /mnt/backup && sudo mkdir -p /mnt/backup/memory-agent
sudo chown "$USER" /mnt/backup/memory-agent
```

`nofail` matters: without it a dead SD card stops the Pi booting. Later, when
`docs/pi-cutover.md` has you install the timers, `install.sh` creates
`/etc/default/memory-agent`. Uncomment its `BACKUP_DIR` line there:

```bash
sudoedit /etc/default/memory-agent     # BACKUP_DIR=/mnt/backup/memory-agent
```

That file is the right place because `install.sh` never overwrites it. The
installed unit files look like the obvious place and are not: they are
rewritten every time `install.sh` runs.

`nofail` has a cost to know about. If the card dies or is pulled out,
`/mnt/backup` is then just an empty folder on the SSD, and the backups quietly
land there. `findmnt /mnt/backup` printing a line means the card is really
mounted; check it whenever you look at the backups. Once the app runs, its
`/health` page checks it for you every five minutes and turns red when the
card is missing, and warns while `BACKUP_DIR` still points at the SSD.

This protects against the SSD failing. It does not protect against the Pi
being stolen or the house flooding; copy `/mnt/backup/memory-agent` off the
machine now and then.

## 9. From your computer: a name for the Pi

The repo's laptop scripts reach the Pi as `ssh memory-agent-pi`. Add to
`~/.ssh/config` (on Windows: `C:\Users\<you>\.ssh\config`):

```
Host memory-agent-pi
    HostName <the Pi's reserved address>
    User <username>
```

`ssh memory-agent-pi` should now log in. The scripts themselves are bash, so
on Windows run them from WSL or Git Bash.

## 10. Carry on with the app

Continue at **step 2 of `docs/pi-cutover.md`** (the checkout and its two env
files). Step 1 there is what you have just done. Until the pull request that
adds the Pi support is merged, clone the branch instead of main:

```bash
git clone -b claude/zealous-sagan-jtv2sz https://github.com/<owner>/memory-agent.git ~/memory-agent
```

and switch the checkout to main once it is merged (`git switch main && git
pull`), since the deploy timer follows main.
