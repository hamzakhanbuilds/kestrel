# Install

The supported install is Docker Compose: the same files on Linux, macOS and Windows (Docker Desktop with WSL 2). Nothing secret is
ever placed in an environment variable or in the image: secrets are files in `secrets/` (mode 0600), mounted read-only.

## Requirements

- Docker Engine (Linux) or Docker Desktop (macOS, Windows) with `docker compose` v2.
- A machine that stays on during market hours: see the [VPS guide](vps.md) or the [small PC guide](small-pc.md).
- Your license file from the seller (without one you can still run PAPER mode).
- A broker account and API credentials: see the [quick-start for your broker](../index.md).

## One command

Linux or macOS, from the `deploy/` folder:

```bash
bash install.sh
```

Windows (PowerShell, from the `deploy` folder):

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
```

The installer checks Docker, creates private `data/` and `secrets/` folders, copies your license, builds the image, runs the
**set-up wizard** (connect and verify your broker, choose a risk profile and strategies) and offers to enrol your dashboard user.
It never prints a secret and never asks for administrator rights.

## Day to day

```bash
docker compose up -d            # start (restarts itself after a reboot)
docker compose logs -f bot      # watch the log
docker compose exec bot bot status      # commands that talk to the running bot go into its container
docker compose exec bot bot preflight
docker compose stop             # stop; stops already placed at the broker stay in force
```

The dashboard is at `https://localhost:8443` on the machine itself (it is published on the loopback address only; to reach it from
elsewhere, put HTTPS and an IP allow-list in front of it). Enrol a user with `docker compose run --rm bot auth <name>`: you choose a
password and add the account to an authenticator app.

## What lives where

| Path | Holds | Back it up? |
|---|---|---|
| `data/` | the journal (append-only, hash-chained), signed risk limits, keys, reports, exports | **Yes**, and keep it private |
| `secrets/` | broker credentials and `license.key`, one file each | Yes, privately (a password manager or an encrypted drive) |
| `config.yaml` | your choices (no secrets) | Yes |

To get a license, run `docker compose run --rm bot fingerprint` and send the result to the seller: it identifies this computer without revealing its id.

The first live start runs the pre-flight automatically; a failure stops the bot from trading and tells you which check failed and how
to fix it. Fresh install to a passing pre-flight is designed to take under twenty minutes with the quick-start for your broker.

## Without Docker

The bot is a Python 3.12 package: `uv sync --frozen --extra all`, then `bot setup` and `bot run`. Secrets then live in the operating system's
keychain. Docker is recommended because it pins every dependency and runs without privileges.
