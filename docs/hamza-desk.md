# The Hamza desk

One screen at `/hamza` on the dashboard. A big switch turns **auto trading** ON or OFF. While it is ON, an AI model
looks at the listed instruments and trades on its own. Nobody approves each trade.

- **OFF** works at once. No new trades, and entry orders that have not filled are cancelled. Open positions keep their stops
  and targets. **Kill** is the separate emergency control (freeze, or close everything).
- **The Risk Engine** sizes every trade and can veto it. The AI cannot choose a size or change the mode.
- **Every trade is explained** in the feed (size, entry, stop, target, money at risk and why) and recorded in the journal.
- An entry that has not filled after 15 minutes is cancelled.
- The desk starts OFF, also after a restart. It can never switch itself on.

## Practice crypto futures

The `perps_practice` account follows an exchange's public USDT perpetual prices (Binance by default) and trades them with
pretend money. It needs no exchange account and no key, and it cannot trade for real: the bot refuses it in live mode.
`config.yaml`:

```yaml
brokers:
  - name: futures-practice
    adapter: perps_practice
    instruments: ["CRYPTO:BTC/USDT-PERP", "CRYPTO:ETH/USDT-PERP"]
    options: {starting_cash: "10000"}
ai:
  enabled: true
  hamza: {instruments: ["CRYPTO:BTC/USDT-PERP", "CRYPTO:ETH/USDT-PERP"], account: futures-practice, timeframe: 1h}
```

Long and short at 1x only, so there is no borrowed money and no liquidation. Fees (0.05% per fill), slippage and funding
are charged to the practice account; funding is not part of a trade's recorded result. USDT counts as 1 US dollar. Stops
and targets are watched by the bot, so they fill only while it runs. The account is kept in the data folder
(`practice-<name>.json`).

With the Balanced limits (0.5% risk per trade, 15% in one coin) the Risk Engine refuses a trade whose stop is closer
than about 3.3% to the entry.

## The stops

| Stop | Default | Setting |
| --- | --- | --- |
| Loss in one day | 2% | `daily_loss_limit_pct` |
| Risk on one trade | 1% at most | `max_risk_per_trade_pct` |
| Losses in a row | 3 | `max_losses_in_a_row` |

The two percentages are ceilings the desk checks against the Risk Engine's own limits: if the engine allows more, the desk
will not switch on. Sizing comes from the engine. Its default risk per trade is 0.5%. To risk 1%, set it on the main
dashboard (Safety). The engine also halves size during its ramp-up days on a new live account.

The daily stop blocks **new** trades. Open positions, fast markets and price gaps can lose more than that.

## Survival budget

Set `survival_budget` to the most the desk may ever lose, in the base currency. Trading losses and AI costs both come out
of it, including the loss on open positions. Winning trades fill it back up to the starting amount and no further.

At zero the desk is **shut down**: auto trading and chat stop, unfilled entries are cancelled, open positions keep their
stops and targets. A restart does not bring it back. Only you can, with `bot desk-reset` and an authenticator code.
A trade that risks more than what is left is not sent. Without a budget the rule is off in paper mode, and live mode
stays shut. Paper and live keep separate budgets.

## Trade journal and cost meter

`bot desk-journal` lists the desk's trades with the AI's reason, the model and how each ended. `bot desk` shows the
budget left, the AI calls, tokens and cost, and the backtest results. All of it is kept in the journal across restarts,
and the last trades return to the feed. Neither has a panel on the screen yet.

## Learning from closed trades

While auto trading is ON, each closed desk trade is reviewed once by the chosen model into a short lesson tied to how it
really ended. Up to five lessons are shown to the model before its next decision, and the feed names them. Reviews count in
the cost and free-limit meters. A lesson is only text in the prompt: it cannot raise risk, loosen a limit, touch the
survival budget, arm live or switch trading on.

This does not promise that the bot gets better. `bot desk` shows results in blocks of 10 closed trades, up and down, with
the number of trades; under 30 it says there is not enough to judge. The backtest gate tests the model without lessons.

## The backtest gate (needed before live)

`bot desk-backtest` replays recent bars from your broker through the chosen model, with the same Risk Engine. It runs in
the background; `bot desk` shows the result. To open live mode a run must have at least 20 trades, make money after fees,
fall no more than 10% from its peak, and have the AI answer at least 95% of the time. It counts for 30 days, for that
model and those instruments.

A model may already know prices from before its training data ends, so a test on those dates proves nothing. Tell the
desk the date for your model, from its maker's documentation; only later bars are used, and without it there is no run:

```yaml
  hamza:
    survival_budget: 500
    training_cutoffs: {gemini-3.5-flash-lite: "YYYY-MM-DD"}
```

A backtest makes up to 200 AI requests, which count against the free limit or your API bill. Passing does not predict
profit, and fills in a backtest are simpler than real ones.

## The screen

One screen at `/hamza`, for desktop and phone: equity, today's result, the share of the daily loss limit used and the AI
limit; the big ON/OFF switch and a separate Kill; positions; the trade feed, with the model behind each entry; and a chat.

- **Model picker.** Gemini free first, Claude once `anthropic_api_key` is added. It changes only while auto trading is OFF,
  and goes back to the configured `brain` after a restart.
- **Free-limit meter.** Counts the requests this bot sent to Gemini since midnight Pacific, trading and chat together.
  The limit is an estimate (`free_requests_per_day`, 500), and the count starts again if the bot restarts.
- **Chat.** It can answer questions and nothing else: it cannot trade, switch ON, arm or change limits. It sends your
  question, the open positions, the recent feed and market prices to the model, never balances. It stops at 100 questions
  a day, and earlier if the remaining free requests are needed for trading.

## The brain

To connect or switch a brain inside the app (your own key, Grok, OpenAI, a model on your computer, Claude Code),
see [your own AI key](own-keys.md). The settings below do the same from `config.yaml`.

| `brain` | Default model | Key (secret) | Looks every |
| --- | --- | --- | --- |
| `gemini` (default) | `gemini-3.5-flash-lite` | `gemini_api_key` | 10 minutes |
| `claude` | `claude-opus-5-6` | `anthropic_api_key` | 30 minutes |
| `claude_code` (off) | `claude-opus-5-6` | your Claude Code sign-in | 30 minutes |

Change `brain` (and optionally `model`, `every_minutes`) and restart. The feed names the model behind each decision.
If the key is missing, the quota is used up or the provider fails, no new trade is opened.

**Gemini's free tier.** Google does not publish its limits; they show in AI Studio for your own project. Third-party
measurements from late 2026 found about 500 requests a day for the Flash-Lite models and 20 a day for
`gemini-3.8-flash` (which would need `every_minutes: 90`). Google's terms say free-tier prompts and answers may be used to
improve its products and read by people. For trading decisions the desk sends only the symbol and market prices; chat sends more (see above). The terms also require a paid
tier if the software is offered to users in the EEA, Switzerland or the UK, and require users to be 18 or older.

## OpenRouter as the stand-in (fallback only)

Add the secret `openrouter_api_key` and Gemini gets a stand-in. It is never picked as the main brain and never used for
chat or lessons: it is asked for a trade only when Gemini fails or its quota is used up, once per look, with no retries.
While Gemini's quota is used up, Gemini is not called again until the limit starts again (midnight Pacific for a daily
limit, otherwise the wait Google gives, or an hour). If neither can answer there is no new trade, and the feed says so once.

- **Free by default** (`openrouter/free`). That router picks a free model at random, so the feed and journal record the
  model that really answered. Free accounts get about 50 requests a day, or 1,000 after buying 10 USD of credit.
- **Paid is opt-in:** set `openrouter_model` to a paid model and `openrouter_paid: true`. What it charges counts in the
  cost meter and the survival budget, and it is not asked once today's desk AI costs reach `daily_cost_cap_usd`.
- **Data:** free models may be run by providers that keep and train on prompts. A request carries the symbol, market
  prices and lessons from past trades. Your OpenRouter privacy settings can block such providers, which may leave no free
  model to use.
- **Terms:** OpenRouter gives no warranty for financial use, leaves you responsible for checking answers and safeguards,
  requires users to be 18 or older, and each model has its own terms.
- **With real money** the random router is never used. Set `openrouter_model` to one model, give its
  `training_cutoffs` date and pass `bot desk-backtest --stand-in`.

## Claude Code as the brain (off by default)

**Read this first.** Anthropic's consumer terms, which cover Pro, say not to rely on the services to buy or sell
securities, and their usage policy asks for a qualified person to review buy and sell recommendations before they are
used. Unattended trading on your plan may lead Anthropic to restrict the account. This is why it is off.

To offer it in the model picker, install Claude Code on the bot's machine, run `claude` once and sign in, then set
`claude_code: true` (or `brain: claude_code`) under `ai.hamza`. The bot only runs the program; it never reads your
sign-in. Each run has no tools, no MCP servers, no settings or memory files and an empty folder, and gets none of the
bot's secrets.

- It shares your plan's limits with your own use of Claude. The feed warns you when the plan says it is close or used up.
- The desk makes at most 100 runs a day (`claude_code_requests_per_day`).
- If it cannot answer, free Gemini is asked instead and the feed says so. With real money Gemini must have its own passing
  backtest. If neither can answer, there is no new trade.
- A backtest can use up to 200 runs, more than the daily cap and likely more than a Pro plan allows at once.

## Turning it on

Add the key for your brain as a secret, use `mode: paper`, turn on the dashboard, connect a broker that has a paper or test
account and list the instruments on it, then:

```yaml
ai:
  enabled: true
  hamza: {brain: gemini, instruments: ["BINANCE:BTC/USDT"], timeframe: 1h, account: binance-paper}
```

## Live mode (real money)

Add `live: true` and name the account:

```yaml
  hamza: {instruments: ["BINANCE:BTC/USDT"], account: binance-live, live: true, survival_budget: 500}
```

Live also needs a passing backtest of the chosen model (above).

The bot itself must be in live mode (with its usual 2FA and start-up checks). A person then arms the desk with an
authenticator code, which also switches it on. It stays armed across days. A restart, a mode change, any use of the kill
switch, the daily loss stop or the losses-in-a-row stop ends it, and a person has to arm it again.

**Approving each trade.** Arming does not let the desk spend by itself. Each real-money trade waits on the screen with
its entry, stop, target, money at risk and the AI's reason. It is sent only when you approve it with a fresh
authenticator code. **Skip** drops it, and it expires after 15 minutes, so check the screen. Nothing else is asked of
the AI while one waits. The Risk Engine looks at it again when you approve. Practice trades never wait.

The one exception is a license that carries the `ai_autonomy` feature, which the seller adds by hand
(`licensectl issue --live-autonomy`). With it, an armed desk sends real-money trades without asking about each one.

## AI cost

The free Gemini tier costs nothing. With `claude`, each look is a paid call: every 30 minutes is 48 a day, roughly 2 to
3 USD (an estimate, not measured), and the AI layer stops these looks at 80% of `daily_cost_cap_usd` (5 USD by default).

Nothing here promises a profit. You can lose money.
