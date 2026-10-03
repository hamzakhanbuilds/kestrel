# Transparency

How results are shown, and what they do and do not mean.

> Past performance does not predict future results. Every result below describes what a rule did on particular data, over particular
> dates, with particular costs. None of it is a forecast, advice or a promise.

## 1. The walk-forward pack (reproducible, synthetic data)

The pack in this repository is produced by `tools/transparency_pack.py`:

```bash
python tools/transparency_pack.py build  --out ./transparency-pack
python tools/transparency_pack.py verify --pack ./transparency-pack
```

- Each strategy is tested **walk-forward**: parameters are chosen on an in-sample period, then used on the out-of-sample period that
  follows, which was never used to choose them. Every window lists both periods with their dates; only the **out-of-sample** columns
  are evidence of anything.
- `verify` re-runs the test and compares every number. A pack whose numbers do not reproduce, or whose files were edited, is rejected.
- The data is **synthetic** (random numbers with fixed seeds). It proves that the machinery runs end to end and shows how a report
  reads. It is not market history.
- Cost, slippage and look-ahead checks are part of each report; see [the strategy reports](../strategies/reports/README.md).

## 2. The seller's own track record

The only performance claim the seller may publish is a **dated statement from the seller's own live account**, produced from the
journal:

```bash
python -m tools.seller.trackrecord --data-dir ./data --label "Seller live account, <broker>" \
    --from 2026-06-01 --to 2026-10-01 --out ./track-record
```

It writes `track-record.md` and `trades.csv`. The statement:

- carries the period, the generation time, the currency and the account label;
- is built from closed trades only, after every recorded cost, with the average entry slippage against the expected price;
- includes every trade, so a reader can recompute each total, and a SHA-256 of that list;
- records the journal's hash-chain head, and the tool **refuses to run if the chain does not verify**;
- has no win-rate headline, no annualised figure and no forward-looking sentence.

Use the [template](track-record-template.md) for the page around it. Publish it only with the warning it carries, and never alone as
the whole of an advertisement. Do not show a period selected because it looks good: publish the full history from the date the
account started trading the product, and update it on a regular schedule.

## 3. What not to publish

Simulated or paper results presented as live results; results from an account that is not the seller's; a window chosen after the
fact; a result without costs; a percentage return without the starting balance and the dates; any statement that a result "will",
"should" or "can be expected to" repeat. The copy check (`tools/copy_check.py`) runs over all text in the repository and fails the
build on promised returns, win-rate promises and wording that says a result is assured.
