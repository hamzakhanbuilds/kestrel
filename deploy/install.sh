#!/usr/bin/env bash
# One-command install for Linux and macOS (Docker required).  Run from the repository:   bash deploy/install.sh
# It never prints a secret, never puts one in an environment variable, and never runs as root unless you do.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

say() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

command -v docker >/dev/null 2>&1 || die "Docker is not installed. Install Docker Desktop (macOS) or Docker Engine (Linux) and run this again."
docker compose version >/dev/null 2>&1 || die "'docker compose' is not available. Update Docker to a version that includes Compose v2."
docker info >/dev/null 2>&1 || die "Docker is installed but not running (or you may not use it). Start Docker and try again."

umask 077
mkdir -p data secrets
chmod 700 data secrets

if [ ! -f config.yaml ]; then
  cp config.docker.yaml config.yaml
  say "Created config.yaml from config.docker.yaml."
fi

# The license is bound to this computer, and a container cannot see the host's identity: read it here and pass it in.
host_id() {
  if [ -r /etc/machine-id ]; then tr -d '[:space:]' < /etc/machine-id
  elif [ -r /var/lib/dbus/machine-id ]; then tr -d '[:space:]' < /var/lib/dbus/machine-id
  elif command -v ioreg >/dev/null 2>&1; then ioreg -rd1 -c IOPlatformExpertDevice | awk -F'"' '/IOPlatformUUID/ {print $4}'
  fi
}

if [ ! -f .env ]; then
  { printf 'BOT_IMAGE=%s\n' "${BOT_IMAGE:-trading-bot:1.0.0rc1}"; printf 'BOT_UID=%s\n' "$(id -u)"; printf 'BOT_GID=%s\n' "$(id -g)"; printf 'BOT_MACHINE_ID=%s\n' "$(host_id)"; } > .env
fi

if [ ! -f secrets/license.key ]; then
  say ""
  say "Your license: the file the seller sent you (paste its path), or press Enter to continue in PAPER mode without one."
  read -r -p "License file: " license_path
  if [ -n "${license_path}" ]; then
    [ -f "${license_path}" ] || die "no such file: ${license_path}"
    cp "${license_path}" secrets/license.key
    chmod 600 secrets/license.key
  fi
fi

say ""
say "Building the image (first time only; a few minutes)..."
docker compose build

say ""
say "Set-up: connect your broker, verify the account, choose a risk profile and strategies."
docker compose run --rm \
  -v "$PWD/config.yaml:/app/config.yaml:rw" -v "$PWD/secrets:/run/secrets:rw" bot setup

say ""
read -r -p "Dashboard user name (Enter to skip; you can run 'docker compose run --rm bot auth <name>' later): " dash_user
if [ -n "${dash_user}" ]; then
  docker compose run --rm bot auth "${dash_user}"
fi

say ""
say "Starting the bot..."
docker compose up -d
sleep 5
docker compose ps
say ""
say "Dashboard:   https://127.0.0.1:8443   (a self-signed certificate: your browser will warn once)"
say "Status:      docker compose exec bot bot status"
say "Kill switch: docker compose exec bot bot freeze      (flatten: ... bot flatten)"
say "Logs:        docker compose logs -f bot"
say "License:     docker compose run --rm bot fingerprint      (send the result to the seller)"
