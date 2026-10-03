# Risk guide (for customers)

The developer reference is [Risk Engine](../risk.md). This page explains the same safeguards in plain language, so that you can pick
a profile and know what the bot will do when something goes wrong.

> Safeguards reduce some risks. They do not remove risk: prices can gap through a stop, a broker can fail, and a diversified account
> can still lose money. Past results do not predict future results.

## What every order goes through

Every order the bot wants to send, from any strategy, is first **sized and checked by the Risk Engine**. It is deterministic (no AI,
no guessing). If any information is missing, stale or unexpected, it says **no**. Orders that pass carry a short-lived signed approval
the order system verifies again before anything reaches your broker. A strategy, the AI assistant and the learning loop cannot change
the limits or approve their own orders.

**Every position has a protective stop.** The bot places it at the broker where the broker supports it. If a position ever exists
without one, the bot treats it as an emergency: it tries to place the stop, and if it cannot it closes the position.

## Choosing a profile

| | Conservative | Balanced (default) | Aggressive |
|---|---|---|---|
| Most you risk on one trade (loss if the stop is hit, % of account) | 0.25 % | 0.5 % | 1 % |
| Loss in a day that stops new trades for the day | 1 % | 2 % | 3 % |
| Loss in a week that stops new trades until next week | 2.5 % | 4 % | 6 % |
| Fall from the account's peak that stops everything until you re-arm it | 8 % | 12 % | 20 % |
| Largest total position value, as a multiple of the account | 1× | 1.5× | 2.5× |
| Largest number of open positions | 8 | 12 | 20 |

Pick the profile whose *worst case* you can live with, not the one with the best-looking numbers. The percentages are limits on
particular rules; they are **not** forecasts, and a gap can cost more than the stop distance suggested. Start with Conservative or
Balanced. You can lower any limit; the seller's license sets an upper ceiling that cannot be raised from inside the bot.

## What happens when a limit is hit

| Event | What the bot does | How you resume |
|---|---|---|
| Daily loss limit | stops opening trades for the rest of the day; exits and stops still work | automatic next trading day |
| Weekly loss limit | stops opening trades until the next week | automatic next week |
| Drawdown limit | **full stop**: no new trades | you re-arm with your authenticator code after you have looked at why |
| Four losses in a row | the strategy that lost is paused | you resume it, or it stays paused |
| Data feed goes quiet / broker unreachable | new orders are refused (fail closed); stops at the broker stay in force | automatic when the feed is back and the account reconciles |
| Account disagrees with the broker | that broker is blocked until the difference is understood | you accept or reject the difference |
| A high-impact event is near (central-bank decision, CPI, payrolls, India's budget, earnings you list) | no new entries from 30 minutes before to 15 minutes after, for the markets it affects; exits work | automatic after the window |
| The event calendar has ended | no new entries until it is updated (a warning starts 14 days earlier) | install the current release, or extend `data/events.yaml` |
| **Kill switch** (button, command, Telegram, hotkey) | cancels working orders and closes positions at the best available price | you re-arm it with a fresh authenticator code |

The kill switch is reachable from the dashboard, the command line (`bot freeze`, `bot flatten`), Telegram (`/freeze`, `/kill`) and a
keyboard hotkey. `freeze` stops new orders and cancels working ones; `flatten` also closes positions. Flatten orders go through the
Risk Engine's exit path, which never increases a position.

## The event calendar

The bot ships with a calendar of scheduled high-impact events (US Federal Reserve, CPI and payrolls; ECB; Bank of England; Bank of
Japan; Reserve Bank of India; India's Union Budget), compiled from the publishers' own schedules and renewed with every release.
Add your own events, such as the earnings dates of the shares you trade, in `data/events.yaml`; the bot re-reads the file when it
changes:

```yaml
valid_until: '2027-06-30'        # optional: extends the calendar's end if you maintain a complete one
events:
  - {name: AAPL earnings, category: earnings, ts: '2027-01-28T21:30:00Z', instrument_keys: ['XNAS:AAPL']}
  - {name: Local holiday news, ts: '2027-02-01T05:30:00Z', markets: [XNSE], duration_minutes: 240}
```

Times are UTC. `markets` (exchange codes) or `instrument_keys` limit an event to what it affects; with neither it applies everywhere.

## New strategies start small

A new or newly changed strategy begins at a fraction of its normal size and grows over a set number of trades if it behaves as
expected. This protects you from a strategy that works in testing and not in the market. The learning loop can propose changes, but
only **you** approve them, and a proposal can only reduce risk or reshuffle within your limits.

## What the bot cannot protect you from

- A broker outage while a position is open and its stop is not at the exchange.
- A gap through a stop (the exit happens at the next available price, which can be worse).
- A rule you configured too loosely, a strategy that stopped working, or a market regime it was not built for.
- Anything outside the bot: tax, your broker's margin calls, other accounts, a stolen password.

Start in PAPER. Then go live at the smallest size, read the daily report, and increase only when you are comfortable with what you
have seen. See [live validation](../live-validation.md).
