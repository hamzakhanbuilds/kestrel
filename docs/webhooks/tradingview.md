# TradingView alerts

`bot/webhooks/tradingview.py` receives TradingView alerts and turns them into **signals**. It never
places orders: a signal goes to the same Risk Engine as every other signal and can be refused.

## What TradingView gives us (from its documentation)

POST only; JSON if the alert text is valid JSON, otherwise text/plain; ports 80/443 only; the request is
cancelled after **3 seconds**; alerts originate from 52.89.214.238, 34.212.75.30, 54.218.53.128 and
52.32.178.7; two-factor authentication must be on for the account. The documentation offers **no custom
headers and no request signing**, so the receiver cannot rely on a signature from TradingView itself.

## Authentication modes

| Mode | How | Use when |
|---|---|---|
| `hmac` (preferred) | Your own relay/script signs `"<timestamp>.<body>"` with HMAC-SHA256 and sends `X-Timestamp` and `X-Signature: sha256=<hex>` | You can put a small relay between TradingView and the bot |
| `passphrase` | The secret is a `passphrase` field in the alert JSON, compared in constant time | Native TradingView alerts. Weaker: anyone who can read the request body can reuse the secret, so keep TLS on and the IP allowlist enabled |

Both modes also require, inside the signed/authenticated body: `id` (unique per alert), `ts` (ISO-8601
with timezone, or epoch seconds), `strategy` and `symbol` (both on your allowlists), `action`
(`buy`/`sell`/`exit`) and, for `buy`/`sell`, a positive `stop` (optionally `target`).

Example alert message:

```json
{"id":"{{strategy.order.id}}-{{timenow}}","ts":"{{timenow}}","strategy":"breakout","symbol":"{{ticker}}",
 "action":"buy","stop":"180.50","passphrase":"<your secret>"}
```

(Whether a given placeholder is available depends on the alert type; check TradingView's current
placeholder list. If `ts` or `id` cannot be filled by TradingView, use the HMAC relay.)

## Protections

* Alerts older than 60 s, from the future, naive (no timezone), or stamped before the process started are refused.
* A repeated `id` is refused (409). The id cache keeps at least twice the allowed skew.
* Unknown symbol, strategy or action: refused. Missing/zero/negative stop: refused.
* Authentication failures all return the same 401 body.
* Body limit 4 KB, 30 alerts/minute, source-IP allowlist (empty list disables it for relay setups).
* Secrets and bodies are never logged.
* Handling is pure and non-blocking so the 3-second deadline holds; the sink must only enqueue.

## Run it

`asgi_app(receiver, clock)` is a dependency-free ASGI application; serve it with any ASGI server behind a
TLS-terminating proxy on 443. Provide the secret from the OS keychain, not from a file.

## Limits

Not tested against real TradingView traffic (no account was used). Delivery is not guaranteed by
TradingView ("webhooks may occasionally fail"), so a missed alert means a missed entry; a missed *exit*
alert is why every entry carries a stop.
