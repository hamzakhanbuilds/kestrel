# Global Multi-Market AI Trading System

A commercial, broker-agnostic trading system that customers run with their own capital.
`SPEC.md` is the full specification; `tasks/00_START_HERE.md` explains the seven build tasks (all briefs are in `tasks/`).

**Status:** all five build tasks are implemented and under test: foundation and market rules, the Risk Engine, the order
management system, broker adapters, the backtester and strategies, the AI layer and learning loop, the dashboard / command line /
Telegram interfaces, compliance, licensing, Docker packaging, signed updates and the documentation site. What remains is the
seller's own work, which no code can do for them: the 14-day soak on release hardware, minimum-size live validation per broker,
legal review, and the per-jurisdiction steps in `SELLING_CHECKLIST.md`. See `archive/HANDOFF.md` for the current state, `archive/AUDIT.md` and `archive/BUGS.md`
for what was checked and fixed, and `docs/` (the customer documentation site; `mkdocs serve`).

**Brokers (all tested against fakes only, none run live yet):** Zerodha (Kite), Upstox, Angel One, Fyers, Dhan, ICICI Breeze,
Kotak Neo (India); Alpaca, Interactive Brokers, Tradier, Schwab, Tradovate (US); OANDA, cTrader, MetaTrader 5 (via a bridge), Saxo (FX/multi);
any spot crypto exchange through CCXT (including Binance); plus the internal paper simulator. Several are drafts written from
partly unreadable docs: see `docs/brokers/*.md` (UNVERIFIED lists). TradingView alerts are accepted as signals
(`docs/webhooks/tradingview.md`). Not yet: MetaTrader 4.

## Quick start (customers)

`docs/guides/install.md`: one command with Docker (`deploy/install.sh`, or `deploy/install.ps1` on Windows), then the quick-start for your
broker in `docs/quickstart/`.

## Quick start (development)

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh   # one-time: installs uv
uv sync --extra all                               # Python 3.12 environment from uv.lock
uv run pytest -q                                  # run the tests
uv sync --extra all --group docs && uv run mkdocs serve   # the customer documentation site
```

A plain `uv sync` installs the core only. Add what you use with `--extra`: `ai` (Claude; Gemini needs nothing extra),
`crypto` (CCXT exchanges), `ibkr` (Interactive Brokers), `pdf` (PDF reports), or `all` for these four.

## Safety defaults

* `mode: live` is the shipped default; `mode: paper` (config or env `BOT__MODE=paper`) switches
  everything to paper with its own database and order-ID namespace.
* Every price, quantity and amount is `Decimal`; `float` is banned in the safety-critical packages.
* Nothing in this repository promises returns. Trading involves risk of loss.

## Layout

```
bot/core       domain models, money, config, secrets, logging, journal DB
bot/markets    per-exchange rule packs (data in bot/markets/rules/)
bot/data       instrument master, calendars, FX, freshness, corporate actions, market-data cache
bot/risk       Risk Engine: limits, ceilings, signing, approval tokens, breakers, kill switch
bot/brokers    adapters (see docs/brokers) + paper simulator + registry
bot/backtest   event-driven backtester, walk-forward, Monte Carlo, reports
bot/strategies strategy plugins (8) and indicators
bot/webhooks   inbound alert receivers (TradingView)
bot/oms        order management: write-ahead orders, protective stops, reconciliation, kill switch
bot/ai         advisory AI layer (cannot change limits or place orders)
bot/learning   self-learning loop (proposals only; a person approves)
bot/interfaces dashboard, command line, Telegram, notifications, reports
bot/compliance per-jurisdiction rules, audit / tax / strategy exports, retention
bot/licensing  signed licenses; bot/updates.py signed releases and rollback
bot/runtime    composition root: wires everything, supervision, feeds, `bot run`
deploy/        Docker image, compose file and installers
tools/         seller tools: license and release signing, soak, live validation, security checks
docs/          customer documentation site plus developer references (MkDocs: `mkdocs.yml`)
```
