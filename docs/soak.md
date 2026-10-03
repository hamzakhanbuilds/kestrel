# The 14-day soak test

The soak test runs the whole bot continuously in **PAPER** across at least four adapters and decides pass or fail from measurements,
not from opinion. It exists to find the bugs that only appear over time: memory that creeps up, file handles or tasks that are never
released, a position left without a stop after a reconnect, state that stops agreeing with the broker (bug classes #26 and #27 in the
[bug matrix](bug-matrix.md)). The seller runs the full 14 days once before the first sale and again after any large change.

> A passing soak shows that the software ran for that period without the problems it measures. It does not show that the software is
> free of bugs, and it says nothing about how any strategy performs.

## What it runs

`tools/soak.py` builds the real application (the same composition root as `bot run`: Risk Engine, order management, protection
manager, supervisor, feeds, reconciliation) with four paper adapters labelled like real ones (`kite`, `ibkr`, `alpaca`, `ccxt`), two
24-hour instruments each, a strategy that opens and closes positions on a cycle with a protective stop, and a mean-reverting random-walk
market. `--chaos-every N` drops one adapter's connection every N seconds, so reconnection, catch-up and reconciliation are exercised for
real.

## Running it

A short soak (a first check, and what the tests run):

```bash
python tools/soak.py run --seconds 120 --chaos-every 20 --out soak-short
```

The full 14 days (336 hours), on the machine and operating system your customers will use, with nothing else heavy running:

```bash
nohup python tools/soak.py run --hours 336 --chaos-every 3600 --out soak-14d > soak-14d.log 2>&1 &
```

It samples every 60 seconds and writes each sample to `soak-14d/samples.jsonl` as it goes, so you can look at a run in progress:

```bash
python tools/soak.py evaluate --samples soak-14d/samples.jsonl
```

At the end it writes `soak-report.txt` and exits with status 0 for a pass and 1 for a fail. Keep the samples and the report with your
release records. If the machine restarts, the run is invalid: start again.

## What is measured

Resident memory, CPU time, open file handles, threads, asyncio tasks, Python object count, journal events, database size, open
positions, positions without a stop, unreconciled adapters, supervisor crashes and restarts.

## What a pass means

All of these must hold:

| Check | How it is decided |
|---|---|
| No memory growth trend | after a 20 % warm-up: a robust (Theil-Sen) slope, a Mann-Kendall significance test, and a projected growth larger than 10 % of the baseline or 25 MB |
| No growth in file handles, threads or asyncio tasks | the same test, with floors of 20 handles, 5 threads, 50 tasks |
| Zero unprotected positions | no position stays without a protective stop beyond the grace period (the normal moment between a fill and its stop) |
| Zero unreconciled state | no adapter stays flagged beyond the grace period (the circuit breaker's cool-off after a dropped connection is 30 s by default, so the grace is 75 s for short runs and 120 s for the full run), and at the end the order system and every broker agree on every position |
| No crashes | no supervised task crashed or was given up on |
| It was really trading | closed trades and open positions occurred: a soak with no activity proves nothing |

Database growth is reported (bytes per event and per day) and judged by the disk-space pre-flight, not as a leak: the journal is
append-only by design and is never trimmed.

## Running it against real broker paper accounts

The simulator proves the bot's own behaviour. To also soak the real adapters, run the actual bot in PAPER against each broker's paper
or sandbox environment where one exists (Alpaca, Tradier, OANDA, Tradovate demo, IBKR paper, Binance testnet) for the same 14 days and
record the same samples from `bot status` and the process; the `evaluate` command judges any `samples.jsonl` in the format above.
Brokers without a sandbox (Zerodha and most Indian brokers) can only be exercised by the simulator, which is why the
[live validation](live-validation.md) at minimum size matters.

## If it fails

Read the failing line: it names the check and gives the numbers. A leak is a bug to fix, not a threshold to raise. Log it in the bug
register, fix it with a regression test, and run the soak again from the start.
