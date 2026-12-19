# Prompt: write Raspberry Pi OS to the SSD

Paste everything below the line into a Claude Code session running **on the
computer the SSD is plugged into**. It stands alone: the agent needs no access
to this repository. It covers step 3 of `docs/pi-setup.md` and stops there.

Written from the tools' documentation and not yet run by anyone. The prompt
tells the agent to check the installed tools' own help rather than trust it.

---

I want you to erase an SSD that is attached to this computer and write
Raspberry Pi OS to it, so it can boot a Raspberry Pi 5 that will run headless
(no screen or keyboard) as an always-on home server. I have already backed up
what was on the SSD.

This is a destructive, irreversible job on a machine that also holds my real
data, so the rules come first.

## Rules

1. **Never write to, format, repartition or unmount any disk except the one I
   confirm in step 2.** Not the system disk, not my backup drive, not a disk
   you are "fairly sure" about.
2. **Do not erase or write anything until I have typed the confirmation in
   step 2.** Looking is fine; changing is not.
3. If more than one disk could be the target, or the target cannot be told
   apart from another disk by model and serial, stop and ask me. Do not guess.
4. Re-identify the disk immediately before the write. Device names
   (`/dev/sdb`, `disk4`, `PhysicalDrive2`) can change when something is
   plugged in or out, so match on **serial number**, not on the name you saw
   earlier.
5. Never ask me to type a password into this chat, and never put one in a
   command line or a file you write. Where a password is needed I will type it
   into the tool's own window or prompt.
6. Do not turn off TLS verification, and download the OS image and the
   imaging tool only from `raspberrypi.com` / `downloads.raspberrypi.com` (or
   the OS's own package manager).
7. If a step fails, stop and tell me what happened and what state the disk is
   in. Do not improvise a different way of writing to a disk.
8. Stop when the SSD is written, checked and safely ejected. Do not go on to
   set up the Pi itself.

## What I expect the target to be

A **Samsung SSD 840 EVO, 250 GB** (about 232 GiB), 2.5-inch SATA, connected
through a USB adapter or directly by SATA. A USB adapter may report its own
name instead of Samsung's, so size and "the disk that is not the system disk"
may be all you get; in that case say so when you ask me to confirm.

## Step 1: look, and change nothing

- Work out the operating system and whether you can run commands with
  administrator rights (you will need them later; tell me how you will ask).
- List every physical disk with its device name, model, serial number, size,
  how it is connected (USB/SATA/NVMe), and its partitions with labels and
  mount points or drive letters.
  - Windows: `Get-Disk`, `Get-Partition`, `Get-Volume`, `Get-PhysicalDisk`.
  - macOS: `diskutil list`, `diskutil info`.
  - Linux: `lsblk -o NAME,SIZE,MODEL,SERIAL,TRAN,MOUNTPOINTS`.
- Mark which disk the operating system is running from.
- If the target shows as encrypted (BitLocker, FileVault, LUKS), tell me. It
  does not prevent erasing it, but I want to know before it is gone.

## Step 2: show me, and wait

Show me a short table of all disks, with the one you believe is the target
marked, and list what is currently on it (partition labels, sizes, a few
top-level folder names if it is readable). Then ask me to reply with exactly:

`ERASE <serial number>`

using the target's serial. Anything else from me, including "yes" or "go
ahead", is not confirmation. If the disk has no readable serial, ask me to
unplug it and plug it back in while you watch which disk disappears and
returns, and use model plus size in the confirmation phrase instead.

## Step 3: ask me for the settings

Ask me these together, then repeat them back before using them:

- **Hostname.** Default `memory-agent`.
- **Username** for the Pi (not `pi`, not `root`).
- **Network:** Ethernet (default, nothing to configure) or Wi-Fi. For Wi-Fi
  ask the network name and country code; I will type the Wi-Fi password into
  the imaging tool myself.
- **Time zone and keyboard layout.** Offer this computer's as the default.
- **SSH key.** Look for an existing public key in `~/.ssh/` (`id_ed25519.pub`
  first). If there is one, offer to use it. If there is none, offer to create
  an ed25519 key and ask me before doing so. I want key login enabled; if we
  end up with password login only, tell me plainly.

## Step 4: write the image

What to write: **Raspberry Pi OS Lite (64-bit)**, current release, for
**Raspberry Pi 5**. It must be the 64-bit Lite image (no desktop).

How: use **Raspberry Pi Imager**, the official tool, and its OS customisation
for the settings above (hostname, user, SSH with my public key, network,
locale). Install it from the OS's package manager (`winget`, `brew`, `apt`)
or from raspberrypi.com.

- Preferred: you install and open Imager, tell me exactly what to choose on
  each screen, and I click. I type the user password (and Wi-Fi password)
  into Imager myself. On the storage screen, tell me the exact name and size
  to pick and tell me to stop if what I see does not match.
- You may drive it from the command line instead **only if** the installed
  version's own `--help` shows it can do everything needed, including the
  customisation, without a password on the command line. Read the help; do
  not rely on what you remember about its flags.
- Do not fall back to `dd`, `diskpart clean`, or any other raw write on your
  own. If Imager cannot do the job, stop and tell me.

Let Imager finish its own verification pass. If verification fails, report it
and stop; do not retry more than once, and say if the failure looks like a
bad cable, adapter or drive.

## Step 5: check the result

After the write, re-read the disk (reconnect it if the OS needs that) and
check, read-only:

- It has two partitions: a small FAT boot partition (labelled `bootfs`) and a
  Linux partition this computer may not be able to read. That is expected on
  Windows and macOS; do **not** accept any offer from the OS to format it.
- The boot partition holds the firmware and kernel files you would expect
  (`config.txt`, `cmdline.txt`, kernel images).
- The customisation landed. How it is stored depends on the OS release
  (a first-run script, `userconf`/`ssh` files, or cloud-init `user-data` /
  `network-config`). Look for whichever this image uses, and confirm it
  contains my hostname, username and SSH public key. **Do not print any
  password hash or Wi-Fi password to the chat**; just say whether it is
  there. If you cannot find the customisation at all, say so clearly, because
  a headless Pi without it cannot be logged into.

Do not edit files on the boot partition unless I ask.

## Step 6: eject, and set up the shortcut

- Safely eject the SSD and tell me when it is safe to unplug.
- Offer to add this to my SSH config (`~/.ssh/config`), and only add it if I
  say yes and no `memory-agent-pi` entry already exists:

  ```
  Host memory-agent-pi
      HostName <hostname>.local
      User <username>
  ```

## Step 7: report

Finish with a short summary:

- which disk was written (model, serial, size) and the exact OS image name
  and version;
- the hostname, username, network choice, and whether SSH is key-only or also
  allows a password;
- the result of Imager's verification and of your checks in step 5;
- anything you could not check, and anything odd you noticed about the drive
  or adapter (slow writes, disconnects, errors).

Then remind me of the next physical steps, and do nothing further:

1. Leave the kit's SD card **out** of the Pi. A Pi 5 tries the SD card before
   USB, and the kit's card has its own OS on it.
2. Plug the SSD's adapter into a **blue** USB 3 port and connect Ethernet.
3. Plug in the kit's own power supply last, wait three minutes, then
   `ssh memory-agent-pi`.
