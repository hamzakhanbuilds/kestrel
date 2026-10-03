# Running on a VPS

A small cloud server is the usual home for the bot: it stays on, has a stable address, and survives a power cut at your house. It is
also the easiest way to get the **static IP address** that Indian brokers now require for API orders.

## Choosing one

| Need | Why |
|---|---|
| Linux (Ubuntu LTS or Debian), 2 vCPU, 2–4 GB RAM, 20 GB disk | the bot is light; the journal grows slowly |
| A **reserved / elastic / static IP** you can keep when the server restarts | brokers whitelist this exact address |
| A region close to your broker's servers | lower latency; for India, a Mumbai or nearby region |
| Automatic snapshots or backups of the disk | `data/` is your journal |
| Time synchronisation (default on most images) | the bot refuses to trade if its clock drifts |

Prices, free tiers and which providers offer a reserved IP change often: check the provider's current terms. Several large cloud
providers and many smaller VPS hosts sell a reserved IP for a small monthly fee. See [India: static IP](../india-static-ip.md) for the
details of registering it with the broker.

## Setting it up

1. Create the server with SSH key login only. Turn off password login for SSH.
2. Update the system, then install Docker Engine and the compose plugin from Docker's own instructions.
3. Create an unprivileged user for the bot and add it to the `docker` group. Never run the bot as root.
4. Firewall: allow SSH (ideally from your own address only) and **nothing else inbound**. The dashboard listens on the loopback
   address only. To reach it, use an SSH tunnel: `ssh -L 8443:127.0.0.1:8443 user@server`, then open `https://localhost:8443`.
5. Copy the bot's folder to the server and run `bash deploy/install.sh` ([install](install.md)).
6. Register the server's public IP with your broker **before** the first live session, and put it in `config.yaml`
   (`brokers[].static_ip`). The pre-flight compares it with the address the bot actually runs from.
7. Turn on unattended security updates for the operating system, but not automatic reboots in market hours.

## Keeping it healthy

- `docker compose ps` shows the health check: the container is healthy when the bot answers on its private control socket.
- Enable the Telegram bot (see the configuration reference) so a crash, a stale feed or a kill-switch event reaches your phone.
- Restart policy is `unless-stopped`: after a reboot the bot comes back, reconciles with the broker, and checks that every position
  still has its protective stop **before** it opens anything new.
- Take a snapshot of the disk (or copy `data/`) daily. The journal is append-only; never edit it.
- Review [updates and rollback](updates.md) before the first update.

## What a VPS does not change

You are still responsible for the account, the trades and compliance with the rules where you live. A server in another country does
not move your legal location, and some brokers restrict API logins from certain regions: read your broker's terms.
