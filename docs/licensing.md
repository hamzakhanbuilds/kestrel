# Licensing

Code: `bot/licensing/` (verification, customer side) and `tools/seller/` (issuing, seller side — **not packaged**; the wheel contains
only `bot/`, and a test asserts no private-key code is in `bot/`).

## Format

`BLK1.<key id>.<payload>.<signature>` — Ed25519 over `domain tag + key id + canonical JSON claims`. The signature is checked
**before** the claims are parsed. Claims: license id, customer id, tier, issue/expiry times, grace days, allowed adapters
(`*` only with the all-adapters feature), max brokers/accounts, features, **seller ceilings** (stamped with the license id and fed
to the Risk Engine), seller jurisdictions, hashed machine ids, transfer counters, optional white-label branding.

The product build embeds the seller's **public** key(s) (a map of key id → raw key, passed to `LicenseManager`). A build without a key
trusts nothing, so every LIVE entry is frozen. Key rotation = ship a build with both ids.

## Tiers

| Tier | Includes |
|---|---|
| Standard | 1 broker, core strategies (`trend_following`, `mean_reversion`, `opening_range_breakout`), dashboard, Telegram |
| Pro | all adapters, full strategy library, learning loop, AI layer |
| Enterprise | Pro + multi-account, white-label branding, priority support |

## What happens when

| State | Entries | Stops / exits / flatten |
|---|---|---|
| valid, expiring (≤ 14 days), grace (default 14 days after expiry) | allowed (warnings) | allowed |
| expired beyond grace, missing, invalid/forged, revoked, wrong machine, clock set back | **frozen** (LIVE only) | **always allowed** |

PAPER mode and backtests need no license (evaluation). Nothing in licensing ever cancels or closes a position. The OMS takes an
`entry_gate` callable (`LicenseManager.entry_gate(Mode.LIVE)`): a reason string freezes new `ENTRY`/`SPREAD_LEG` orders only.
The clock guard stores the latest time ever seen next to the license; a clock more than one day behind it freezes entries.

## Machine binding and transfers

The customer runs `bot fingerprint` (Docker: `docker compose run --rm bot fingerprint`) and sends the 32-hex fingerprint (a salted hash of the OS
machine id; the Docker installer reads the host's id into `BOT_MACHINE_ID` in `.env`, because a container cannot see the host's identity). The seller issues a license bound to it. A transfer is a new license for the
new machine with `transfers_used + 1`; the old license is added to the signed revocation list. Once `transfers_allowed` (default 2)
is used up the seller tool refuses. Revocation lists are signed, offline, and replace older ones; an unverifiable list is ignored.

## Seller workflow

```bash
python -m tools.seller.licensectl keygen --dir ./seller-keys           # keep seller.pem OFFLINE; embed public_key.b64 in the build
# Add --live-autonomy only to your own license: without it the AI desk asks before every real-money trade.
python -m tools.seller.licensectl issue --key seller-keys/seller.pem --customer acme --tier pro --days 365 \
    --machine <fingerprint> --jurisdictions IN --out acme.license
python -m tools.seller.licensectl renew --key ... --license acme.license --days 365 --out acme-2.license
python -m tools.seller.licensectl transfer --key ... --license acme.license --machine <new> --out acme-3.license --list revocations.txt
python -m tools.seller.licensectl revoke --key ... --license-id <id> --list revocations.txt
```

Every issue/renew/transfer is appended to `issued.jsonl`. Decision (DECISIONS.md): the private key file is created owner-only and
the tool refuses a key file readable by others.
