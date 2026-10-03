# Troubleshooting

Start with `bot status` and `bot preflight`: between them they say what the bot thinks is wrong and how to fix it. In Docker prefix the
command with `docker compose exec bot` (the bot answers on a private socket inside its container); set-up, `auth` and
`fingerprint` do not need the bot running and use `docker compose run --rm bot <command>`.

## The pre-flight fails

Each failing check prints what it found and what to do. The common ones:

| Check | Meaning | Fix |
|---|---|---|
| Clock | your computer's clock differs from internet time by more than the allowed drift | turn on automatic time; on a VPS check `chronyd`/`systemd-timesyncd` |
| Disk | less free space than the minimum | free space; the journal and exports live in `data/` |
| Broker | the connection or the account check failed | check credentials and the session ([your broker's quick-start](../index.md)); for India check the static IP |
| Account match | the account id you gave differs from the connected account | you connected credentials for a different account |
| Static IP (India) | the machine's public IP is not the one in `brokers[].static_ip` | register the current address with the broker and update `config.yaml`; see [static IP](../india-static-ip.md) |
| Limits | the signed risk limits are missing or do not verify | run `bot setup` again, or restore `data/risk_limits.yaml` and its `.sig` together |
| License | no valid license | copy `license.key` into `secrets/` (Docker) or `data/`; PAPER works without one |
| Kill-switch channels | the dashboard and Telegram routes could not be confirmed | start the bot first (they are checked at every live start) |

## The bot starts in PAPER or refuses to go live

LIVE is the default, but the bot goes live only if the pre-flight passes. If it falls back or stops, read the first lines of
`docker compose logs bot`: the reason is stated.

## "Entries frozen"

Your license is missing, invalid, revoked, bound to another machine, expired beyond its grace period, or the computer's clock was set back.
Exits and stops still work. `bot status` shows the license line; contact the seller (a renewal, or a transfer if you changed computer).

## No trades are happening

That is often correct. Check, in this order: `bot status` (is trading running? is the kill switch armed?), `bot risk` (is a breaker
tripped?), `bot strategies` (is the strategy paused or in ramp-up?), the market's hours and holidays, and `bot journal` for
`REJECTED` decisions with the reason. A rejection is the Risk Engine doing its job: for example "position too small for the risk budget"
means the stop is wide relative to your account.

## A feed is stale / "broker heartbeat missing"

The bot stopped new orders because it cannot see the market (it fails closed). It resumes by itself when quotes return. If it persists:
internet or DNS problems, the broker's session expired (log in again), or you hit the broker's rate limit.

## The session expired (India and others)

Several brokers need a login each trading day. The bot warns before the session ends and stops opening new positions once it has;
stops already at the broker stay in force. Log in again as the broker's quick-start describes and restart.

## Reconciliation says my account differs from the broker

The bot found a position or order it did not expect (for example you traded by hand). It blocks that broker until you decide: accept the
broker's version (`bot resolve`) or investigate. It never guesses.

## I cannot sign in to the dashboard

Wrong password or code counts toward a lock-out. Wait for the lock-out to pass and check the clock on your phone and on the server (the
code depends on time). To enrol again: `bot auth <name>`.

## Docker specifics

| Symptom | Cause |
|---|---|
| `permission denied` on `secrets/` or `data/` | the folders must belong to the user in `BOT_UID` (the installer sets it to yours) |
| the container restarts in a loop | `docker compose logs bot`: usually a configuration error, printed plainly |
| no dashboard | published on `127.0.0.1:8443` only: use an SSH tunnel from another machine |

## Asking for help

Run `bot export audit` is **not** needed for support. Send the seller: the output of `bot status`, `bot preflight`, the bot version
(`bot version`) and the time of the problem. **Never send passwords, API keys, authenticator secrets or the contents of `secrets/`.**
