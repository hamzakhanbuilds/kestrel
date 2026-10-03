# Small-size live validation

Before the first sale the seller runs the bot **live, on their own account, at minimum size**, and compares what really happened with
what the backtest and the paper simulator predicted. Simulators do not feel spreads, partial fills, rejections, latency, rate limits
or a broker having a bad day. This is the only way to find out how the adapter behaves with real money in motion, and it is
mandatory for every broker you intend to support at launch (each broker page says how far that adapter has been verified).

> Do this with money you can afford to lose. The bot's safeguards reduce some risks; they do not remove them. Nothing here is advice.

## Before the first live order

1. The [soak test](soak.md) has passed on this version.
2. `bot preflight` passes against the live account (clock, disk, broker, account match, signed limits, license, kill-switch channels,
   and the static IP for India).
3. Work out the minimum-size limits and apply them:

   ```bash
   python tools/live_validation.py plan --equity 5000 --currency USD --max-loss-pct 1
   ```

   It prints the `bot limits ...` command (a tiny risk per trade, two open positions, a few percent per instrument) and the loss you
   would see if both positions stopped out. Run that command with your authenticator code.
4. Trade one or two liquid instruments, in the regular session, with one strategy.
5. Record the backtest's assumed slippage and costs for that strategy (they are in its report), and have a PAPER run of the same
   strategy on the same instruments for the same kind of period (a separate installation with its own data folder is the cleanest way).

## The first day: watch by hand

- Place the first entries yourself in front of the dashboard. Check each fill against the broker's own screen: price, quantity, fees.
- **Check that every position has a stop at the broker** (or that the bot reports it as a synthetic stop, with its reason).
- Do the **kill-switch drill** once, in this order: *Freeze* (new orders stop, working orders cancel), *Flatten* (positions close at
  the best available price), then re-arm with a fresh authenticator code. Confirm each result at the broker. The drill must be recorded
  in the journal; the report below checks for it.
- Stop the bot with a position open, wait a minute, start it again: it must reconcile, find the position and its stop, and carry on
  without a duplicate order. Do this once with the process killed rather than stopped cleanly.
- Let a session expire if your broker has daily logins, and confirm the bot warns, stops opening, and keeps stops alive.

## The comparison (after at least two weeks and 20 closed trades)

```bash
python tools/live_validation.py report --data-dir ./data --from 2026-10-05 --to 2026-10-19 \
    --paper-data-dir ./paper-install/data --assumed-slippage-bps 5 --out validation-report.md
```

Without `--paper-data-dir` the PAPER journal in the same data folder is used. It refuses to run if either journal's hash chain does not verify. It shows, for each strategy, live next to paper: closed trades,
average and 90th-percentile **entry slippage** against the price expected when the order was decided, and costs as a share of
notional. It counts failed or unresolved order submissions, reconciliation mismatches and kill-switch events, and it lists anything
outside its tolerances under *Needs your attention*:

| Finding | What to do |
|---|---|
| Live slippage exceeds the backtest's assumption by more than the tolerance | the backtest was optimistic: re-run it with realistic costs and re-read its results before publishing anything |
| Live slippage is much worse than paper | paper flatters the strategy for this market and size: say so in your material |
| Order submissions with an unknown outcome | read each in the journal; every one is a bug report against an adapter |
| Reconciliation mismatches | find the cause of each; do not go on until you can explain it |
| No kill-switch drill recorded | do the drill |
| Fewer than 20 live trades | continue; fewer proves nothing |

A report with nothing to attend to is a statement about that period, that size and that market only. It does not say the next
period will match.

## Then

- Keep the report with your release records and note which broker, instruments, dates and size it covers.
- Repeat it whenever you change broker, add instruments, or raise the size (slippage grows with size and in thin markets).
- Only after this, consider the seller's [own dated track record](transparency/README.md).
