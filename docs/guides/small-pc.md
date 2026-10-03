# Running on a small PC or a Mac mini

A home machine works well if you treat it like a server: always on, on a wired connection, and set up so that a restart or a power
cut does no harm.

## Hardware and network

- A Mac mini, a small Linux mini-PC or a quiet desktop with 8 GB of RAM or more and an SSD.
- **Wired Ethernet**, not Wi-Fi. A small UPS (battery backup) is worth having: it turns a power cut into a clean shutdown.
- **A fixed public IP** if your broker requires one (India does): ask your internet provider for a static address. A home address
  that changes when the router reconnects will make the broker reject orders until you update it. A mobile hotspot or a shared VPN
  address is not suitable. See [India: static IP](../india-static-ip.md).

## Settings that matter

| Setting | Why |
|---|---|
| Never sleep; allow the display to sleep | macOS: *Battery/Energy → Prevent automatic sleeping*. Linux: mask the sleep targets. Windows: set *Sleep: Never*. |
| Start after a power failure | macOS: *Energy → Start up automatically after a power failure*. Others: the BIOS/UEFI setting *Restore on AC power loss*. |
| Automatic login is **not** needed | the bot runs as a service under Docker; keep the disk encrypted instead (FileVault, LUKS, BitLocker). |
| Automatic updates | install security updates automatically but do **not** allow automatic reboots during market hours. |
| Time | leave "set time automatically" on: the bot checks drift at start and every hour. |

## Install

Install Docker (Docker Desktop on macOS and Windows, Docker Engine on Linux), then follow the [install guide](install.md). On macOS
and Windows Docker Desktop must be configured to **start when you log in**, and the machine must be logged in after a restart: the
containers have `restart: unless-stopped`, so they come back when Docker does.

## Protecting the machine

- Keep the machine on a trusted home network; do not forward any port to it. The dashboard is only on the loopback address. If you
  want to use the dashboard from your phone on your home network, put HTTPS and an allow-list in front of it, and never expose it to
  the internet.
- Back up `data/` and `secrets/` regularly to an encrypted drive. Test a restore once.
- If you travel, leave the machine running and use Telegram for alerts and the kill switch.

## Before you rely on it

Pull the power cable while the bot is running in PAPER with an open position and start it again: it should reconcile, find the
position and its stop, and carry on. If it does not, do not run it live on that machine.
