# Updates and rollback

Updates are **deliberate**. The bot never updates itself on a timer, and an update is never applied while the bot has open LIVE
positions unless a person confirms it explicitly.

## How a release is protected

A release is described by a **manifest** the seller signs with the same key that signs licenses (domain-separated, so a license can
never pass as a release). The manifest lists the version, a changelog, and every download with its SHA-256 and size. The bot:

1. verifies the signature against the seller's public key built into your installation, *before* it reads anything else;
2. downloads each file over HTTPS and refuses it if the size or hash differs from the signed manifest;
3. refuses a release that is not newer than the one running (an update never goes backwards), and one that requires an intermediate
   version first;
4. keeps the previous release so that you can roll back.

## Updating

```bash
bot update check    --manifest release-1.2.0.manifest     # read the changelog; is it newer?
bot update stage    --manifest release-1.2.0.manifest     # download and verify; nothing changes yet
bot update apply    --manifest release-1.2.0.manifest     # switch to it
bot update history
```

`--manifest` is a file or an `https://` address. After `apply`, restart the bot. With Docker the manifest names a container image
pinned by digest, and `apply` writes it into the `BOT_IMAGE` line of your `.env`:

```bash
docker compose exec bot bot update check --manifest /data/release.manifest
docker compose exec bot bot update stage --manifest /data/release.manifest
docker compose run --rm -v "$PWD/.env:/work/.env" bot update apply --manifest /data/release.manifest --env-file /work/.env
docker compose up -d
```

**Positions.** `apply` asks the running bot how many positions are open. If any are, it stops. Protective stops stay at the broker
through a restart, but an update is not worth disturbing a position that is mid-trade: apply it when the book is flat, or confirm it
yourself with `--yes-open-positions` if you have decided that is right. If the running bot cannot be asked (it is stopped, or the
command runs on another machine or in another container), `apply` refuses until you have checked the book yourself and confirmed with
`--yes-open-positions`: it never guesses that nothing is open.

## Rolling back

```bash
bot update rollback --reason "what went wrong"
```

This returns to the release that was running before the last update, records why, and marks the bad version so it is not reinstalled by
accident; wait for a newer release. Rollback is subject to the same open-position check. After a rollback the bot starts, reconciles
with the broker and verifies that every position has its stop before it trades.

## What an update does not touch

`data/` (your journal, signed risk limits and keys), `secrets/` and `config.yaml` are never replaced by an update. Database changes
between versions are applied by numbered migrations when the new version starts, and a failed migration stops the bot before it trades
rather than running on a half-migrated journal.
