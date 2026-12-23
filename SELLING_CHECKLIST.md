# Selling checklist (for the seller)

> Not legal advice. Every item below is something **you** complete before the first sale. Rules change: for each jurisdiction
> confirm the current circulars and statutes with a qualified local lawyer or compliance consultant. Tick items off with the date
> and keep the evidence in your compliance folder.

## 1. Everyone, everywhere
- [ ] Company or sole-proprietor registration, bank account, accounting and tax registration in your home jurisdiction.
- [ ] Payment provider account and refund policy; sales tax / VAT / GST handling for digital goods in each country you sell to.
- [ ] A lawyer has reviewed and completed `LICENSE` (EULA), `DISCLAIMER.md` and `PRIVACY.md` for your company and each sale
      jurisdiction (consumer-protection, data-protection, financial-promotion rules).
- [ ] Support process: channel, hours, response targets, escalation, how you handle a customer's trading loss complaint.
- [ ] Marketing review: run `python tools/copy_check.py`; no promised returns, win rates or "risk-free" language in any ad, page,
      video, social post or email. Only dated, labelled historical results with the disclaimer.
- [ ] Track record published only from your own account, dated, with fees and slippage, in the template in `docs/transparency/`.
- [ ] Seller key ceremony done: signing key generated offline, backed up twice, public key embedded in the release build
      (`docs/licensing.md`); license issue log (`issued.jsonl`) is backed up.
- [ ] Release checklist from `archive/RELEASE_REPORT.md` reviewed; the 14-day soak (`docs/soak.md`) and the small-size live validation
      (`docs/live-validation.md`) completed by you on your own account.
- [ ] Release tooling rehearsed: `python -m tools.seller.releasectl sign ...` produces a manifest that `bot update check` accepts on a
      clean install, and `bot update rollback` returns to the previous version (`docs/guides/updates.md`).
- [ ] Opt-in telemetry: decide whether to run a collector at all. With no `telemetry.endpoint` nothing is ever sent; if you run one,
      its address goes in your customers' configuration, `PRIVACY.md` names it, and you store only what `bot telemetry preview` shows.
- [ ] Security checks run and recorded on the release you ship: `python tools/security_check.py all --data-dir ./data`
      (`docs/security-review.md`); consider an independent penetration test before launch.
- [ ] Own dated track record (not simulated or paper results) produced with `python -m tools.seller.trackrecord` and published
      only with its warning (`docs/transparency/`).
- [ ] Incident plan: how you tell customers about a serious defect, how you ship a hotfix, how customers roll back.

- [ ] **Several accounts are for one customer's own money.** The multi-account feature (Task 9) is built for a customer's own
      accounts: it records an ownership confirmation per live account and never pools money or copies trades to other people.
      Selling it for managing other people's accounts (advisers, family offices, "copy trading") is regulated activity in most
      jurisdictions: get your own legal review in each one first. The licence tiers (Standard 1 broker, Pro several brokers,
      Enterprise several accounts at one broker) are enforced in code; decide the default portfolio limits you ship.

## 2. India
- [ ] Understand the current SEBI retail algorithmic-trading framework and exchange circulars as they apply on the day you sell:
      who must register, which order-rate threshold applies, and who is responsible for what (broker, exchange, you, the customer).
- [ ] Exchange empanelment of your algo offering **through a broker** if you provide strategies/algos to retail clients as a
      provider: confirm with a broker and the exchange what is required.
- [ ] Strategy registration with the exchange and the **Algo-ID / strategy ID** issued for each strategy you ship; document how each
      Algo-ID is stored in the product's configuration (`docs/india-compliance.md`).
- [ ] If you sell **black-box strategies** (customers cannot see the logic), check whether SEBI **Research Analyst** registration (or
      an equivalent) is required for you; if the logic is fully disclosed (white-box) confirm what documentation you must provide
      (the product exports per-strategy logic, parameters and risk controls).
- [ ] Customer-side requirements communicated in the quick-start: static IP registered with the broker, broker algo permissions
      enabled, the order-rate limit kept below the self-registration threshold, 5-year audit retention.
- [ ] Each Indian broker's current API terms read and accepted by you (and, where required, by the customer): see `docs/brokers/`.
- [ ] GST registration and invoicing for software sales to Indian customers.

## 3. United States
- [ ] Determine whether selling signals/strategy software triggers investment-adviser or commodity-trading-adviser/CPO rules for
      your product design (software tool vs personalised advice); get a securities lawyer's written view.
- [ ] Pattern-day-trader or successor rules explained in the quick-start for small margin accounts; wash-sale tagging is in the tax
      export but the customer's tax adviser decides treatment.
- [ ] State-level sales tax on software, and privacy-law notices (e.g. state privacy statutes) in `PRIVACY.md`.

## 4. EU / UK
- [ ] Financial-promotion and distribution rules for software that connects to trading accounts; whether any activity needs
      authorisation; consumer-rights rules for digital goods (withdrawal period, statutory warranties).
- [ ] VAT on digital services (OSS in the EU), GDPR/UK-GDPR roles and records of processing, lawful basis for any telemetry (opt-in).
- [ ] Retail product-eligibility: customers may be blocked from some products by their broker; the product honours the blocklist.

## 5. Other markets
- [ ] Restricted or special markets (for example China Stock Connect, where day trading and daily price limits apply): confirm
      local rules before enabling a rule pack for sale.
- [ ] For each additional country: licensing of the activity, data-protection law, export/sanctions screening of buyers.

## 6. Every release
- [ ] Event calendar renewed from the publishers' schedules (`python tools/gen_event_calendar.py`; update the dates and
      `VALID_UNTIL` in the tool first). Customers' bots refuse new entries once the shipped calendar ends.
- [ ] Changelog written; release signed; rollback tested; copy check, security audit and full test suite green; no live positions
      are open on your own demo account when you cut an update.
