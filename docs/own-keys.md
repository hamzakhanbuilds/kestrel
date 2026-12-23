# Use your own AI key and any model

The desk (`/hamza`) can be run with the AI brain you choose. Kestrel supplies no AI key, and your key never leaves your
machine except to the service you pick.

## Set it up

No Terminal and no config file is needed.

1. Create your account or sign in. While no brain is set up, **Choose your AI brain** opens by itself; you can skip it.
   Later, open it from **Connect or switch AI brain** at the bottom of `/hamza`, or go to `/brain`.
2. Press **Connect** beside a service, paste your key, read the note about its terms, tick the box, enter your
   authenticator code and press **Test and use**. One small request is sent. Nothing is saved unless it works.
3. That brain is used straight away. No restart.

Switch back to a brain you connected before with **Use**. Brains can only be changed while the desk is OFF, and changing
one never switches the desk on, arms live trading or changes a Risk Engine limit.

The model, its price, the account and the instruments are under **Model, cost and what it trades**. A brain can be
connected before any broker. Then connect a practice account (Connect a broker on the dashboard, or `bot setup`), sign
in again and press **Use** beside the brain to start it on that account.

| Service | Suggested model | Secret name |
| --- | --- | --- |
| Google Gemini | `gemini-3.5-flash-lite` | `gemini_api_key` |
| Anthropic Claude | `claude-opus-5-6` | `anthropic_api_key` |
| OpenAI | `gpt-6-luna` | `openai_api_key` |
| Grok (xAI) | `grok-4.7` | `xai_api_key` |
| OpenRouter | `openrouter/free`, or any model in its list | `openrouter_api_key` |
| Model on this computer | any model installed in Ollama or LM Studio | none |
| Another service | whatever an OpenAI-compatible service offers | `custom_ai_api_key` (optional) |
| Claude Code | `claude-opus-5-6` | none: uses the Claude Code sign-in on this computer |

A model name can change; write it as your service writes it.

Claude needs the `ai` extra (`uv sync --extra ai`; the Docker image and installers that include extras have it).

The key goes to your computer's keychain, or to an owner-only secrets file on a server, never to `config.yaml`. If an
environment variable or Docker secret already has the same name, it wins, and the screen says so instead of saving.

For another service, the address must be `https://`. Plain `http://` is accepted only for this computer or your own
network, for example `http://localhost:11434/v1` for a local model server.

## What it costs

The screen asks for the model's price per million tokens, from your service's price page. Those numbers drive the daily
AI cost cap, the cost meter and the survival budget. Without a price the desk assumes 5 USD in and 25 USD out, so it
stops early rather than late. Enter 0 for a model that is free to you. OpenRouter reports its own cost. Your service's
bill is what counts.

## The same safety rules, whatever the model

- Saving a model never changes the mode, never turns on live trading and never switches the desk on.
- The Risk Engine sizes every trade and can veto it. The model cannot.
- The desk starts OFF. Start on a practice account.
- Live trading needs what it needs for any model: `live: true` set by you in `config.yaml`, a survival budget, a passing
  backtest of that model and arming with your authenticator code. See [The desk](hamza-desk.md).

## Your service's terms

You use your own key, so the service's terms bind you. Read them; these notes are a summary read on 2026-12-23.

- **Gemini:** for professional or business use, not consumer use; not to be relied on for financial advice; 18 or older;
  only the paid tier in the EEA, Switzerland and the UK.
- **Claude Code:** Anthropic's consumer terms say not to rely on Claude to buy or sell securities, and not to use it
  through a bot or script without an API key unless Anthropic permits it. Your account may be limited or closed.
- **Grok:** xAI's use policy bars high-stakes automated decisions affecting a person's legal or material rights.
- **Claude:** a qualified person must review a buy or sell recommendation before it is acted on. A desk that trades real
  money on its own does not do that.
- **OpenAI:** no automating high-stakes financial actions without human review.
- **OpenRouter:** no warranty for financial use; each model also has its maker's terms.

A model's idea is not advice from a licensed person. Nothing here promises a profit. You can lose money.
