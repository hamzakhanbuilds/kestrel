# Video script outlines

Outlines for the seller's training videos. Each is a skeleton: the on-screen steps are accurate to the product; the voice-over is
yours. Rules for every video: show the disclaimer on screen in the first 15 seconds; never say or show a promised return, a win rate or
any wording that suggests trading is safe; show results only with dates, markets, costs and the words "past performance does not predict future results"; never
show a real key, token, account number or authenticator code (use a throwaway paper account and blur the rest).

## 1. Install and first run (6–8 min)

1. Disclaimer card (15 s). What the bot is and is not: a tool that follows your rules, not advice.
2. Requirements: Docker, a machine that stays on, your license, broker credentials.
3. `bash install.sh`: narrate each prompt; show that secrets are typed hidden.
4. The set-up wizard: PAPER first. Broker, instruments, profile, strategies. Show a failing pre-flight item and its fix.
5. `docker compose up -d`; open the dashboard; point out the mode banner and the kill-switch button.
6. Where things live (`data/`, `secrets/`, `config.yaml`) and what to back up.

## 2. Reading the dashboard (5 min)

Status and mode · open positions and their stops · today's P&L and costs · risk page (limits, breakers) · journal · alerts · strategies
(ramp-up, paused) · the daily report. Say what each number means and what it does not.

## 3. Risk: choosing a profile (5 min)

Walk through the [risk guide](risk-guide.md) table with an example account. Explain risk per trade, daily/weekly/drawdown limits, and
what happens when each is hit. Demonstrate the kill switch in PAPER and re-arming with a code.

## 4. Going from paper to live safely (6 min)

The checklist from [live validation](../live-validation.md): minimum size, compare live fills and slippage with paper, what "good enough"
looks like for *you*, and when to stop. No claims about results.

## 5. India: static IP, Algo-ID and sessions (6 min)

Why brokers require a static IP; getting one on a VPS; registering it; `static_ip` in the config; Algo-IDs; the order-rate cap; the
5-year audit retention and the exports. Daily login for your broker and what the bot does when the session ends.

## 6. When something goes wrong (5 min)

`bot status` / `bot preflight` · a stale feed · a rejected order · reconciliation differences · the kill switch · what to send support
(and what never to send). Use the [troubleshooting guide](troubleshooting.md).

## 7. Updates and rollback (3 min)

`bot update check/stage/apply`, why it refuses while positions are open, how to roll back.

## 8. The AI assistant and learning (4 min)

What it can do (explain, suggest, prepare commands you confirm) and cannot (change limits, place orders, see keys). How proposals are
validated, why you approve every change, and how a bad change is rolled back.
