# Beta-tester monitoring

A tester uses Kestrel as usual and can choose to share **closed trades and their P&L** with one person, who watches them on a
read-only screen on their own computer (macOS or Windows).

## What is shared, and what cannot be

For each closed trade: symbol, side, quantity, entry price, exit price, open and close time, profit or loss, costs, currency,
paper or live, and a scrambled trade number.

Nothing else can be sent or stored. This is enforced by the data format, not by the screen:

* `bot/sharing/wire.py` is the whole message. An unknown field rejects it, and every value has a strict pattern, so there is no
  text field for a key, note or account number.
* The tester's bot copies those fields one by one out of its journal. It never serialises a whole record, config or log.
* The monitor's database has columns for those fields and the name you gave the tester, and nothing else.
* Traffic goes one way. The tester's bot posts to the monitor; the monitor has no way to connect to or ask anything of it.
* The receiving port has one route, which takes trades and returns only "accepted" or a refusal.

Limits: the figures are what the tester's bot reports, so someone who edits their own copy can report false ones. Open
positions and balances are not shared. Days in "Today" are UTC days.

## Tester: share your trades (optional)

You need the invite the monitor's owner sends you. In your Kestrel folder:

```bash
uv run bot share preview      # shows exactly what would be sent
uv run bot share on           # paste the invite, read the list, type yes
uv run bot share status
uv run bot share off          # stop
```

Only trades closed after you say yes are sent. Add `--history` to `share on` to include earlier ones. Sharing happens while the
bot is running, about once a minute; if the monitor is off, the trades are sent when it is back. Run these from the folder you
run the bot from, so they read the same `config.yaml`. In Docker, run them inside the bot's container.

## Tester: trading with real money (optional)

A tester may run live on their own bot and their own broker account. It is their decision: nothing in sharing or in the monitor
can arm, switch on, stop or change their bot. The safeguards are the same as for anyone:

* **License.** Live mode needs a license the owner issued for that computer (steps below); paper does not.
  The tester sends the result of `uv run bot fingerprint` and saves the license as `license.key` in the bot's data folder.
* **Authenticator (2FA).** The tester enrols their own with `uv run bot auth NAME`. Switching to live and arming the desk both
  ask for a current code.
* **Risk limits.** The Risk Engine checks every order against the signed limits, never above the license's ceilings.
* **ON/OFF and Kill.** Both are on the tester's own screen. Kill, the daily loss stop, three losses in a row, a restart or a mode
  change end the arming, and a person has to arm again.
* **Desk rules.** The survival budget and a passing backtest are required (see [the Hamza desk](hamza-desk.md)).

Real money can be lost. Nothing here promises a profit.

## Owner (Hamza): licenses for testers who trade live

A tester cannot go live without a license signed with your key, on a copy of Kestrel that holds your public key. Paper testers
need neither. Do this on your Mac (the signing tool refuses the key file on Windows), from the Kestrel folder.

**Once: make your signing key**, outside the Kestrel folder:

```bash
uv run python -m tools.seller.licensectl keygen --dir "$HOME/kestrel-seller"
```

It prints a key id, and writes `seller.pem` (private) and `public_key.b64` (public) into that folder. **Never put `seller.pem`
in the repository, a chat, an email or an installer.** Keep a backup somewhere safe and offline: anyone who has it can make
licenses, and if you lose it you need a new key and new licenses.

Then create `bot/licensing/public_keys.json` with the key id and the line from `public_key.b64`:

```json
{"<key id>": "<contents of public_key.b64>"}
```

This file is public and safe to commit. Every copy, APK or installer for live testers has to be built with it.

**For each live tester:** they run `uv run bot fingerprint` and send you the result. You issue a license for that computer:

```bash
uv run python -m tools.seller.licensectl issue --key "$HOME/kestrel-seller/seller.pem" --log "$HOME/kestrel-seller/issued.jsonl" \
  --customer alex --tier pro --days 90 --machine <their fingerprint> --out "$HOME/kestrel-seller/alex.license"
```

Send them `alex.license` privately. They save it as `license.key` in their bot's data folder (`data/`) and restart the bot. The
`pro` tier is needed for the AI desk. A license sets the highest risk limits their bot can use, and after it expires (plus 14
days) new entries stop while stops and exits keep working. Renew with `licensectl renew` (see [licensing](licensing.md)).

## Owner (Hamza): run the monitor

One-time setup on your Mac or Windows PC:

1. Install [uv](https://docs.astral.sh/uv/) and get the Kestrel folder, then run `uv sync` in it.
2. Install [Tailscale](https://tailscale.com/download) and sign in. Testers do **not** need Tailscale.
3. Make only the receiving port reachable: `tailscale funnel --bg --https=10000 8790`. Tailscale may first ask you to enable
   Funnel for your account. It prints your address, such as `https://your-pc.your-tailnet.ts.net:10000`.

Then, for each tester, make an invite and send it to them privately (whoever has it can send trades under that name):

```bash
uv run python -m bot.monitor invite alex --url https://your-pc.your-tailnet.ts.net:10000
```

Run the monitor and open <http://127.0.0.1:8791>:

```bash
uv run python -m bot.monitor run
```

The monitor only shows what was sent. To stop a tester's live trading you have to ask them: it has no button and no connection
that could do it.

Other commands: `testers` (who has sent and when), `revoke NAME` (stop accepting), `remove NAME` (also delete their trades).
To stop being reachable: `tailscale funnel --https=10000 off`.

**Never point Funnel at port 8791.** That is your screen; it refuses any address other than `127.0.0.1` and `localhost`.

The monitor keeps its data in `.kestrel-monitor` in your home folder. Funnel puts your PC's Tailscale name in public
certificate logs, so treat the address as public; without a valid invite it accepts nothing.
