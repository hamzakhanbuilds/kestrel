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

Other commands: `testers` (who has sent and when), `revoke NAME` (stop accepting), `remove NAME` (also delete their trades).
To stop being reachable: `tailscale funnel --https=10000 off`.

**Never point Funnel at port 8791.** That is your screen; it refuses any address other than `127.0.0.1` and `localhost`.

The monitor keeps its data in `.kestrel-monitor` in your home folder. Funnel puts your PC's Tailscale name in public
certificate logs, so treat the address as public; without a valid invite it accepts nothing.
