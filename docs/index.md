# Trading Bot

A multi-market trading bot that runs on **your** computer or server and trades **your** broker account. Every order passes through a
deterministic Risk Engine that you configure; every position has a protective stop; the bot is in **LIVE mode by default** and
refuses to trade live until its pre-flight checks pass.

> **Trading involves risk, including the loss of all the money you put in.** Past results do not predict future results. Nothing in
> this documentation or in the product is investment advice, and no return is promised or implied. You are responsible for your
> trades, your account and your compliance with the rules where you live. Read the [disclaimer](disclaimer.md).

## Start here

1. [Install the bot](guides/install.md) (Docker, one command) on a [VPS](guides/vps.md) or a [small PC / Mac mini](guides/small-pc.md).
2. Follow the **quick-start for your broker**:
   [Zerodha](quickstart/zerodha.md) · [Upstox](quickstart/upstox.md) · [Angel One](quickstart/angelone.md) · [Dhan](quickstart/dhan.md) ·
   [Fyers](quickstart/fyers.md) · [ICICI Direct Breeze](quickstart/breeze.md) · [Kotak Neo](quickstart/kotakneo.md) ·
   [Alpaca](quickstart/alpaca.md) · [Tradier](quickstart/tradier.md) · [Schwab](quickstart/schwab.md) ·
   [Interactive Brokers](quickstart/ibkr.md) · [Tradovate](quickstart/tradovate.md) · [OANDA](quickstart/oanda.md) ·
   [Saxo](quickstart/saxo.md) · [cTrader](quickstart/ctrader.md) · [MetaTrader 5](quickstart/mt5.md) ·
   [Crypto (CCXT)](quickstart/ccxt.md) · [Paper only](quickstart/paper.md) · [Practice crypto futures](quickstart/perps_practice.md)
3. Read the [risk guide](guides/risk-guide.md) before you choose a profile.
4. Run in PAPER, then validate at minimum size ([live validation](live-validation.md)) before you scale.

## Guides

| | |
|---|---|
| [Risk guide](guides/risk-guide.md) | What the limits mean and what the bot does when one is hit |
| [Strategy guides](strategies/README.md) | What each strategy does, its weaknesses and its parameters |
| [Compliance](compliance.md) | India (SEBI retail algo framework), US, EU/UK and restricted markets |
| [Updates and rollback](guides/updates.md) | Signed releases; never applied while positions are open |
| [Troubleshooting](guides/troubleshooting.md) · [FAQ](guides/faq.md) | When something does not work |
| [Transparency](transparency/README.md) | How results are published, and what they do and do not mean |
| [Video script outlines](guides/video-scripts.md) | For the seller's training videos |
