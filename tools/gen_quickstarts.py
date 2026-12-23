"""Generate ``docs/quickstart/<broker>.md`` (one customer quick-start per adapter) from the code plus a table of broker facts.

    python tools/gen_quickstarts.py            # rewrite the pages
    python tools/gen_quickstarts.py --check    # exit 1 if a page is missing or out of date (used by the tests)

The credential list on every page is read from the adapter's own constructor (``bot.runtime.credentials.credential_specs``), so a page can
never ask for a credential the adapter does not take.  Everything about a broker's website (where a key is created, how a session is
renewed) comes from ``FACTS`` below, which restates what ``docs/brokers/<name>.md`` records, including what is still UNVERIFIED.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

from bot.brokers.registry import default_registry
from bot.runtime.credentials import credential_specs

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "quickstart"


@dataclass(frozen=True)
class Facts:
    title: str
    markets: str
    region: str  # "india" | "us" | "global"
    get_credentials: str
    session: str
    paper: str
    static_ip: bool = False
    status: str = (
        "Tested against a stateful fake of the documented API, not yet against the live service."
    )
    watch: tuple[str, ...] = field(default=())
    live: bool = True  # False: a simulator with no real-money mode


FACTS: dict[str, Facts] = {
    "zerodha": Facts(
        "Zerodha (Kite Connect)",
        "NSE / BSE cash, NSE F&O, MCX",
        "india",
        "Create a Kite Connect app at developers.kite.trade; note its API key and API secret. `bot auth` / the login link gives you a one-time `request_token`.",
        "You log in at Zerodha every trading day (the access token expires at 06:00 IST next day). The bot warns 30 minutes before and stops opening new positions once the session has expired; stops already at the broker are unaffected.",
        "Zerodha has no paper environment: PAPER mode uses the bot's built-in simulator.",
        True,
        "Tested against a stateful fake of the documented API. Verify with one small real order before relying on it.",
        (
            "Equity is approximated (Kite has no net-liquidation figure); compare the bot's equity with the Kite console.",
            "10 orders per second is the broker's limit for unregistered algos; the bot stays at 8 or fewer.",
        ),
    ),
    "upstox": Facts(
        "Upstox",
        "NSE / BSE cash, NSE F&O",
        "india",
        "Create an app in the Upstox developer console and complete the OAuth login to obtain an access token.",
        "The access token lapses daily; you log in again each trading day. The bot reports the expiry early and blocks new entries once it has passed.",
        "No order sandbox: PAPER mode uses the built-in simulator.",
        True,
        "Docs partly read; response shapes UNVERIFIED. Verify with a small real order.",
        ("Rate limit: 2,000 requests per 30 minutes is the binding cap (about one per second).",),
    ),
    "angelone": Facts(
        "Angel One (SmartAPI)",
        "NSE / BSE cash, NSE F&O",
        "india",
        "Create a SmartAPI app (API key); log in with client code, password and TOTP to obtain the JWT token. You also need your local IP, public IP and MAC address (the API requires them on every request).",
        "The JWT carries its own expiry; the bot reports it and refuses to connect once it has passed. Refreshing is not automated: you supply a new token.",
        "No order sandbox: PAPER mode uses the built-in simulator.",
        True,
        "Most endpoint shapes are UNVERIFIED (the documentation pages returned only summaries). Verify with small real orders.",
        ("Register your public IP with Angel One before the first live session.",),
    ),
    "dhan": Facts(
        "Dhan (DhanHQ v2)",
        "NSE / BSE cash, NSE F&O",
        "india",
        "In Dhan's web console generate an access token (JWT) and note your client id.",
        "The token's own expiry is read; once it has passed the bot refuses to connect. Generate a new one when it lapses.",
        "No order sandbox: PAPER mode uses the built-in simulator.",
        True,
        "The best documented of the Indian brokers; some field names are still UNVERIFIED. Verify with a small real order.",
        ("Order placement needs a whitelisted static IP.",),
    ),
    "fyers": Facts(
        "Fyers (API v3)",
        "NSE / BSE cash, NSE F&O",
        "india",
        "Create an app in the Fyers API dashboard (app id) and complete the OAuth login to obtain an access token.",
        "Expiry is assumed to be 06:00 IST next day (UNVERIFIED); log in each trading day.",
        "No order sandbox: PAPER mode uses the built-in simulator.",
        True,
        "The Fyers documentation could not be read when this adapter was written: almost everything is UNVERIFIED. Do not enable it for real money until you have run small real orders and compared every response.",
        (
            "Treat this adapter as a draft until you have verified it on your own account at minimum size.",
        ),
    ),
    "breeze": Facts(
        "ICICI Direct (Breeze)",
        "NSE cash, NSE F&O",
        "india",
        "Create a Breeze app (app key and secret key) and complete the daily login to obtain a session token.",
        "The session token's lifetime is not stated by ICICI; the bot assumes 06:00 IST next day. Log in each trading day.",
        "No order sandbox: PAPER mode uses the built-in simulator.",
        True,
        "Checksum format and several field names are UNVERIFIED. Verify with a small real order.",
        (
            "No market orders are allowed (the bot uses marketable limits) and a plain stop-market is not available: protective stops use a stop-limit with a wide limit.",
            "Hard limits: 100 calls per minute and 5,000 per day; the bot counts them and stops reading at 4,700.",
            "No historical data through this adapter: use another data source for history.",
        ),
    ),
    "kotakneo": Facts(
        "Kotak Neo",
        "NSE / BSE cash, NSE F&O",
        "india",
        "Create the API app in the Neo dashboard (consumer key); log in with TOTP then MPIN to obtain the trade token, `sid` and the `baseUrl` returned by the login call.",
        "Lifetime is not documented; the bot uses the token's own expiry when readable, else the next IST midnight. After any change of static IP you need a new session.",
        "No order sandbox: PAPER mode uses the built-in simulator.",
        True,
        "Field names beyond the documented ones are UNVERIFIED. Verify with a small real order.",
        (
            "The Kotak order API has no client reference field, so the bot keeps a write-ahead state file (`state_file`). Keep it on durable storage: if it is lost, earlier orders appear without a reference and reconciliation flags them.",
            "Two static IPs are allowed and can be changed once every 7 days.",
        ),
    ),
    "alpaca": Facts(
        "Alpaca",
        "US stocks, ETFs, crypto",
        "us",
        "Create API keys in the Alpaca dashboard (paper keys for paper trading, live keys for live).",
        "API keys do not expire daily; rotate them if you suspect exposure.",
        "Alpaca has its own paper environment (`paper-api.alpaca.markets`), used for PAPER mode with your paper keys.",
        False,
        "Several reference pages were unavailable when the adapter was written: confirm everything against a real paper account first.",
        (
            "The free IEX feed is not the full market: spreads and volumes look thinner than they are.",
        ),
    ),
    "tradier": Facts(
        "Tradier",
        "US stocks and ETFs",
        "us",
        "Create an access token and note your account number in the Tradier dashboard (sandbox and production are separate).",
        "Tokens do not expire daily.",
        "Tradier's sandbox is used for PAPER mode.",
        False,
        "The order and balance reference pages were unavailable: run the contract suite against a sandbox account before relying on it.",
    ),
    "schwab": Facts(
        "Charles Schwab",
        "US stocks and ETFs",
        "us",
        "Register an app on the Schwab developer portal and complete the OAuth login; the bot is given the access token, its expiry and the refresh-token expiry. If several accounts are linked you must name the account number.",
        "The access token lasts about 30 minutes (the bot's refresh job renews it) and the refresh token about 7 days, after which you must log in again. The bot tells you how many hours remain.",
        "Schwab has no paper environment: PAPER mode uses the built-in simulator.",
        False,
        "The API specification could not be read (the portal is behind a login). Treat the adapter as a draft and verify with tiny real orders.",
    ),
    "ibkr": Facts(
        "Interactive Brokers",
        "Stocks, ETFs, futures, options and FX worldwide",
        "global",
        "Run TWS or IB Gateway on the same machine and enable the API in its settings. No key is needed: the connection is a local socket (ports 7496/7497 for TWS, 4001/4002 for Gateway; live/paper).",
        "TWS and Gateway restart daily and need a full login weekly. Configure the restart window so the bot waits through it instead of reporting an outage.",
        "Use an IBKR paper account (the paper ports) for PAPER mode.",
        False,
        "Not yet run against a real TWS/Gateway: only against a fake. Run the contract suite on a paper session first.",
        (
            "The API socket is unauthenticated: it only ever listens on this machine, and the bot refuses a non-local host.",
        ),
    ),
    "ccxt": Facts(
        "Crypto exchanges (CCXT: Binance and others)",
        "Crypto spot",
        "global",
        "Create an API key on the exchange with trading permission and withdrawals disabled, and restrict it to your server's IP if the exchange allows.",
        "API keys do not expire daily.",
        "Exchanges with a sandbox/testnet use it for PAPER mode; those without (for example Kraken) use the built-in simulator.",
        False,
        "Never run against a real exchange: only a fake and, where configured, the Binance testnet. Spot only (no futures or margin yet).",
    ),
    "oanda": Facts(
        "OANDA",
        "Spot FX",
        "global",
        "Create a personal access token and note the account id in OANDA's account portal (practice and live are separate).",
        "Tokens do not expire daily.",
        "OANDA's practice account is used for PAPER mode.",
        False,
        "Not yet run against a real practice account: only a fake and the contract suite.",
    ),
    "saxo": Facts(
        "Saxo Bank",
        "Stocks and ETFs, FX spot, futures",
        "global",
        "Create an app in the Saxo developer portal and complete OAuth outside the bot; supply the access token and its expiry, and the instruments to trade.",
        "The bot's refresh job renews the token; an expired token blocks calls.",
        "Saxo's simulation gateway is used for PAPER mode.",
        False,
        "The least verified adapter: most response shapes are unconfirmed. Run it on the simulation gateway and compare every response before touching live.",
        ("You list the instruments to trade; the bot does not discover them.",),
    ),
    "tradovate": Facts(
        "Tradovate",
        "CME-group futures",
        "us",
        "In Tradovate create an API application (`cid`, `sec`); log in to obtain an access token and its expiry; list the contracts to trade (name to exchange).",
        "Tokens last 80 minutes: the bot renews them automatically (the password is never stored). Only two concurrent sessions are allowed: do not log in elsewhere with the same user.",
        "Tradovate's demo environment is used for PAPER mode.",
        False,
        "Tested against a fake only.",
        (
            "The REST API has no quotes or charts: you need another data provider for futures prices.",
        ),
    ),
    "ctrader": Facts(
        "cTrader",
        "FX (demo and live)",
        "global",
        "Create an application in the cTrader Open API portal (client id and secret), authorise your account, and note the access token and your cTID account id.",
        "Tokens are renewed through the Open API; check expiry in the bot's status.",
        "Use a cTrader demo account for PAPER mode.",
        False,
        "Never run against a live server. The account must be a netting account: the bot refuses hedging accounts.",
    ),
    "mt5": Facts(
        "MetaTrader 5",
        "FX with any MT5 broker",
        "global",
        "MetaTrader 5 has no network API: run `tools/mt5_bridge.py` on the Windows machine with the terminal (it listens on the loopback address and needs a bearer token you choose), then give the bot the bridge address and a magic number that marks its orders.",
        "The terminal must stay logged in; the bridge is the only thing the bot talks to.",
        "Use a broker demo account for PAPER mode.",
        False,
        "The reference bridge is tested only against a fake package, never a real terminal.",
        (
            "Hedging accounts are refused; volume changes are not supported (the bot cancels and re-places).",
        ),
    ),
    "perps_practice": Facts(
        "Practice crypto futures (pretend money)",
        "USDT perpetual futures, from public prices",
        "global",
        "Nothing to create: it needs no exchange account and no key.",
        "Not applicable.",
        "It is only a practice account: it cannot be used in LIVE mode.",
        False,
        "A simulator tested against a fake of the public price calls, not yet against a real exchange.",
        (
            "Long and short at 1x. Fees, slippage and funding are charged; USDT counts as 1 US dollar.",
            "Stops and targets fill only while the bot is running. Set-up and limits: [the desk](../hamza-desk.md).",
        ),
        live=False,
    ),
    "paper": Facts(
        "Built-in paper trading (no broker)",
        "Any market the bot has rules for",
        "global",
        "Nothing to create: the simulator needs no account.",
        "Not applicable.",
        "This is PAPER mode: simulated fills against the quotes you give it, with the same Risk Engine, stops and journal as LIVE.",
        False,
        "A simulator: it shows that your set-up works, not what a real market would have done.",
    ),
}


def page(name: str, facts: Facts) -> str:
    cls = default_registry().adapter_class(name)
    specs = [
        s
        for s in (credential_specs(cls) if cls is not None else [])
        if s.parameter not in ("paper", "name", "clock", "specs")
    ]
    lines = [
        f"# Quick-start: {facts.title}",
        "",
        f"**Markets:** {facts.markets}  ",
        f"**Adapter name in the bot:** `{name}`",
        "",
        "> Trading involves risk, including the loss of all the money you put in. Nothing here is advice. Start in PAPER mode and, "
        "when you go live, at the smallest size ([live validation](../live-validation.md)).",
        "",
        "## 1. Before you start",
        "",
        "- A computer or server that stays on during market hours, with the bot installed ([install](../guides/install.md)).",
        f"- {facts.get_credentials}",
    ]
    if facts.static_ip:
        lines += [
            "- A **static IP address** registered with your broker ([how to get one](../india-static-ip.md)). The broker rejects API orders from any other address, and the live pre-flight checks it.",
            "- Your exchange **Algo-ID** for each strategy, if your broker issues one ([India compliance](../india-compliance.md)).",
        ]
    lines += [
        "",
        "## 2. Run set-up",
        "",
        "```bash",
        "bot setup",
        "```",
        "",
        "Set-up asks, in order:",
        "",
    ]
    lines += [
        "1. *LIVE or PAPER?* Choose **paper** first. Live is a deliberate step, taken only after the pre-flight passes and you type the risk acknowledgement.",
        f"2. *Broker:* type `{name}`.",
    ]
    if specs:
        names = ", ".join(f"`{s.parameter}`" + (" (hidden)" if s.secret else "") for s in specs)
        lines.append(
            f"3. *Credentials:* {names}. Secrets are typed hidden and stored in your keychain (or an owner-only file in Docker), never in `config.yaml`."
        )
    else:
        lines.append(
            "3. *Credentials:* none are typed; the connection settings are in the configuration."
        )
    lines += [
        "4. Your account id, the instruments to trade, a risk profile (conservative, balanced or aggressive) and the strategies to run.",
        "",
        "Set-up verifies the broker connection and runs the pre-flight checks before saving anything. Fix every item marked FAIL and run it again.",
        "",
        "## 3. Sessions and renewal",
        "",
        facts.session,
        "",
        "## 4. Paper first",
        "",
        facts.paper,
        "",
    ]
    if facts.live:
        lines += [
            "Let it run for at least a few trading days, watch the dashboard, and read the daily report. Then run the live pre-flight:",
            "",
            "```bash",
            "bot preflight",
            "```",
            "",
            "## 5. Going live",
            "",
            "Switch with `bot mode live` (or the dashboard). The bot asks for your authenticator code and refuses unless the pre-flight passes. Begin at minimum size and compare real fills with what paper showed.",
            "",
        ]
    else:
        lines += ["## 5. Going live", "", "There is no live mode for this one.", ""]
    lines += [
        "## What to know about this broker",
        "",
        f"- **Verification status:** {facts.status}",
        *[f"- {w}" for w in facts.watch],
        f"- Developer notes: [`docs/brokers/{name}.md`](../brokers/{name}.md)."
        if (ROOT / "docs" / "brokers" / f"{name}.md").exists()
        else "",
        "",
        "If something does not work, see [troubleshooting](../guides/troubleshooting.md).",
        "",
    ]
    return "\n".join(line for line in lines if line is not None) + "\n"


def expected_pages() -> dict[Path, str]:
    return {OUT / f"{name}.md": page(name, facts) for name, facts in FACTS.items()}


def main(argv: list[str]) -> int:
    pages = expected_pages()
    if "--check" in argv:
        stale = [
            p.name
            for p, text in pages.items()
            if not p.exists() or p.read_text(encoding="utf-8") != text
        ]
        for name in stale:
            print(f"out of date: docs/quickstart/{name}")
        return 1 if stale else 0
    OUT.mkdir(parents=True, exist_ok=True)
    for path, text in pages.items():
        path.write_text(text, encoding="utf-8")
    print(f"wrote {len(pages)} pages to {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
