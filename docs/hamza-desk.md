# The Hamza desk

One screen at `/hamza` on the dashboard. It works in **paper mode only**.

1. Claude (Opus 5.6) reads the latest prices for one instrument and either passes or suggests one trade with a reason, entry, stop
   and target. It cannot choose a size, send an order or change the mode.
2. The Risk Engine sizes the idea and checks it. A refused idea is shown in the feed and cannot be approved.
3. You press **Approve paper trade** or **Skip**. Approving runs the Risk Engine again with fresh prices, then sends once.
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
