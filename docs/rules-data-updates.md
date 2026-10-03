# Updating market-rule data (fees, taxes, holidays, sessions)

Exchange rules change. None of them is hard-coded: they live in versioned YAML files under
`bot/markets/rules/<pack>/`, and the seller ships updates as data, not code.

## Files

| File | Holds |
|---|---|
| `exchanges*.yaml` | Sessions, holidays/half-days, tick fallbacks, settlement days, short-sale and product rules, MIS square-off times, per exchange |
| `fees*.yaml` | Dated fee/tax versions: brokerage profiles, STT/CTT, exchange charges, SEBI fee, stamp duty, GST, DP charges, SEC/FINRA fees ... |

Every file carries `effective_from` and a `source` note. Numbers that were compiled from secondary
sources are flagged `reference_baseline: true`; **verify them against the exchange's current
official rules before selling in that market.**

## How to change a rate (example: India STT changes on 1 Oct 2027)

1. Open `bot/markets/rules/india/fees.yaml` (or your override copy, see below).
2. Set `effective_to` on the current version to the last day the old rate applies.
3. Copy the version block, set `effective_from` to the first day of the new rates, update the
   `rate_pct` values and write the source (circular number/URL and the date you read it) in `source`.
4. Run the tests: `uv run pytest tests/test_rules.py -k Fees`.

Never edit an old version to "fix" history: backtests and audits rely on the rate that applied
on the trade date. If no version is effective on a date, fee estimation raises
`FeeRulesMissingError` by design - an unknown fee is an error, not a guess.

Values are percentages: `rate_pct: 0.1` means 0.1%. Quote times as strings (`"09:15"`).

## Daily refresh without a new release

Point `rules.rules_dir` (config) at a directory with the same layout (`<pack>/exchanges_xxx.yaml`,
`<pack>/fees.yaml`). Files there override the bundled files of the same name, and any file whose
`effective_from` is later than the bundled ones takes over from that date. Each loaded pack records
a content hash (`DataDrivenRulePack.data_version`) so the audit trail shows which data was used.

## Holidays

* India (`india/exchanges.yaml`): the NSE/BSE holiday list is in the file for each year listed in
  `holiday_coverage_years`. Add next year's list (from the exchange circular published each
  December) **before** that year starts. Until you do, dates in an uncovered year fall back to the
  BSE calendar from `exchange_calendars` and are reported as *approximate*, and beyond the library's
  range the calendar is UNKNOWN and orders are rejected.
* MCX has no library calendar; its holidays currently mirror BSE's (an approximation). Load MCX's
  official list, including its morning-only/evening-only closures (`closed_sessions`).
* Other markets use `exchange_calendars` as the baseline; add `holidays`, `early_closes` or
  `special_sessions` (for example Muhurat trading) in the pack file when the library is wrong.

## Instrument facts are not here

Lot sizes, tick tables, freeze quantities, expiries and price bands come from the broker's daily
instrument file (`bot.data.InstrumentMaster`), not from these files. The tick tables in the data
files are only fallbacks.
