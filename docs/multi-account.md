# Several broker accounts

You can connect more than one of your own broker accounts, including two at the same broker. You can look at them one at a
time or together, and you can send one trade to several of them at once. This page explains how it works and what it never does.

## Your own accounts only

When you connect an account for real money, you confirm that it is **yours and that you are trading your own money**. The
dashboard records who confirmed it and when. Kestrel does not pool money, copy trades to other people, or manage accounts for
anyone else. If you want to use it for other people's accounts, you need your own legal advice first. In many countries that is
regulated work, and this software doesn't do it for you.

## Looking at your accounts

The account chip in the top bar shows which account you are looking at. Tap it (or press **Alt+A**) to choose another one, or
**All accounts**.

- Choosing an account **only changes what you see**. It never decides where an order goes.
- **All accounts** shows your combined value in your base currency, each account's share, what is held where, and your limits
  in use for the whole portfolio and for each account.
- An account that can't be checked right now (its connection dropped, its positions don't match the broker's, or its currency
  can't be converted) is **shown with the reason and left out of the total**. It is never quietly dropped.
- Each installation runs in one mode. LIVE accounts are red and PAPER accounts are blue, and the two are never added together.

## Sending a trade to several accounts

Open **New trade**. Choose the instrument, buy or sell, the limit price and the stop. The stop is required. Then tick the
accounts it should go to. **Nothing is ticked for you.**

- **Check the order** runs the real safety checks for each account without sending anything. You see each account's size,
  sized from **that account's own balance**, plus the loss if the stop is hit and any reason an account can't take the order.
- An account that can't take the order is greyed out with the reason, for example "this broker doesn't list this
  instrument", "the login has expired" or "trading is stopped here by the kill switch".
- The confirm step lists every account by name and mode, and the total loss if every stop is hit. A LIVE trade also asks for
  your authenticator code.
- Each account gets **its own order, its own approval and its own stop**. If one account refuses or fails, the trade is **not
  moved to another account**. You see one row per account saying what happened.
- If some accounts fill and others don't, every filled account keeps its protective stop. You get one plain message saying
  what filled and what didn't.

## Where a strategy's trades go

Each strategy is assigned to one or more accounts, with a share between 5% and 100% that can only make its trades smaller.
Routing rules on an account narrow what it takes:

| Rule | Means |
|---|---|
| `market:xnse` | only trades on that exchange |
| `asset:crypto` | only that kind of instrument |
| `strategy:trend_following` | only that strategy's trades |

An account with no rules takes any market its broker lists. **A trade that no account takes is not sent anywhere.** It is
written to the activity log. With one account only, an existing setup keeps working as before.

## Limits across accounts

Every check runs twice: once for the account (its own balance, positions and limits) and once for the whole portfolio, in your
base currency. So buying the same share at three brokers can't slip past a per-instrument limit. Each account has its own
daily, weekly and drawdown stops, and the portfolio has its own. When the portfolio stop trips, new trades stop on **every**
account. A stale price or exchange rate on any account stops new trades rather than guessing.

## Stopping trading

- **One account:** freeze it or close everything there from its page.
- **One broker:** freeze every account at that broker.
- **Everything:** the **Stop trading** button at the top, on every screen, as before.

Each account is handled at the same time, so a slow broker doesn't delay the others. The result lists every account as done,
partial or failed, with the reason. Re-arming needs your authenticator code. On Telegram, use `/freeze`, `/kill`, `/accounts`,
`/use` and `/positions`. In the command line, use `bot freeze --account NAME` or `bot freeze --broker NAME`.

## Disconnecting an account

**Disconnect** stops new orders to that account. Open positions there are **not closed**: their protective stops stay where the
broker holds them. If it has positions, the page asks you to confirm first.

## Licence

The Standard licence covers one broker. Pro covers several brokers. Several accounts at the **same** broker need the
multi-account (Enterprise) licence. The limit is checked when you connect an account, and again when the bot starts. If the
licence can't be read, the connection is refused.
