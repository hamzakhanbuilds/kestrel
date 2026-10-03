# Deployment

| File | What it is |
|---|---|
| `install.sh` | one-command install for Linux and macOS (Docker required): creates private `data/` and `secrets/`, reads this computer's id into `.env`, builds the image, runs set-up |
| `install.ps1` | the same for Windows (Docker Desktop with WSL 2) |
| `Dockerfile` | the customer image: multi-stage, installed from `uv.lock` with `--frozen`, non-root user, health check on the bot's private control socket |
| `docker-compose.yml` | read-only root file system, all capabilities dropped, no privilege escalation, dashboard published on 127.0.0.1 only, secrets mounted read-only |
| `config.docker.yaml` | the starting configuration (LIVE by default; `bot setup` fills in your broker and strategies) |
| `.env.example` | what `install.sh` writes: image tag, user and group ids, the host's machine id |

Start with `docs/guides/install.md`. Day to day: `docker compose up -d`; commands that talk to the running bot go through
`docker compose exec bot bot <command>`; set-up, `auth` and `fingerprint` use `docker compose run --rm bot <command>`.
