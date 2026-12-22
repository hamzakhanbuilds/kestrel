# The Hamza desk

One screen at `/hamza` on the dashboard. It works in **paper mode** unless you opt in to live, below.

1. Claude (Opus 5.6) reads the latest prices for one instrument and either passes or suggests one trade with a reason, entry, stop
   and target. It cannot choose a size, send an order or change the mode.
2. The Risk Engine sizes the idea and checks it. A refused idea is shown in the feed and cannot be approved.
3. You press **Approve** or **Skip**. Approving runs the Risk Engine again with fresh prices, then sends once.
4. **Kill** offers Freeze (no new orders) or Close everything. Re-arming is done on the main dashboard.

An unanswered idea expires after 15 minutes. Nothing here promises a profit.

## Turning it on

Add an Anthropic API key as the secret `anthropic_api_key`, use `mode: paper`, turn on the dashboard, connect a broker that has a
paper or test account and list the instruments on it, then:

```yaml
ai:
  enabled: true
  hamza: {instruments: ["BINANCE:BTC/USDT"], timeframe: 1h, every_minutes: 15, account: binance-paper}
```

Each look is one paid API call, within the AI layer's daily cost cap (5 USD by default).

## Live mode (real money)

Off unless you add `live` with a daily loss limit. There is no default limit, and `account` must be named:

```yaml
  hamza: {instruments: ["BINANCE:BTC/USDT"], account: binance-live, live: {daily_loss_limit_pct: 1}}
```

The bot itself must be in live mode (with its usual 2FA and start-up checks). Then:

- The desk starts **off**. A person arms it with an authenticator code. The AI cannot.
- Every live trade needs a person's approval and another authenticator code. A code works once, so wait for the next one.
- Arming ends at the end of the trading day, on restart, on a mode change and after any use of the kill switch.
- The desk refuses to work while the Risk Engine's daily loss limit is higher than yours. Lower it on the main dashboard
  (Safety) first. The Risk Engine then stops new trades once the day's loss reaches it.

The limit stops **new** trades. Open positions, fast markets and price gaps can lose more than the limit.
Nothing here promises a profit. You can lose money.
