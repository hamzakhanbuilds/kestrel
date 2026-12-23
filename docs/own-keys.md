# Use your own AI key and any model

The desk (`/hamza`) can be run on your own key with the model you choose. Kestrel supplies no AI key, and your key never
leaves your machine except to the service you pick.

## Set it up

1. Connect a practice account for your broker first (Connect a broker on the dashboard, or `bot setup`).
2. Sign in to the dashboard and open `/brain`.
3. Pick the service, type the model's name as the service writes it, paste your key and enter your authenticator code.
   **Test** sends one small request. Nothing is saved.
4. Choose the account and instruments, read the note about the service's terms, tick the box and save.
5. Restart the bot. Then open `/hamza` and switch auto trading ON when you want it.

| Service | Model | Secret name |
| --- | --- | --- |
| Google Gemini | `gemini-3.5-flash-lite` or another Gemini model | `gemini_api_key` |
| Anthropic Claude | `claude-opus-5-6` or another Claude model | `anthropic_api_key` |
| OpenAI | any chat model your key can use | `openai_api_key` |
| OpenRouter | any model in its list | `openrouter_api_key` |
| Other OpenAI-compatible | whatever the service or your local server offers | `custom_ai_api_key` (optional) |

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
- **Claude:** a qualified person must review a buy or sell recommendation before it is acted on. A desk that trades real
  money on its own does not do that.
- **OpenAI:** no automating high-stakes financial actions without human review.
- **OpenRouter:** no warranty for financial use; each model also has its maker's terms.

A model's idea is not advice from a licensed person. Nothing here promises a profit. You can lose money.
