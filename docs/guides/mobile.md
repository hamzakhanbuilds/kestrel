# Phone app (Android and iOS)

The bot runs on your computer or server, never on the phone. A phone cannot run it: iOS and Android pause or stop background apps, and
the bot has to stay connected to your broker all day to keep your stops and orders in order. So the phone app is a **remote
control**. It is the bot's dashboard installed on your home screen, and it talks to *your own* bot.

> Trading involves risk, including the loss of all the money you put in. Nothing here is advice.

## What you can do from the phone

Everything the dashboard offers: mode and kill-switch state, equity and P&L, open positions and their stops, risk-limit use, the
promotion pipeline, reports, and the **kill switch** (freeze or flatten). Signing in needs your password and a code from your
authenticator app; dangerous actions (re-arming, going live, changing limits) ask for a fresh code again, exactly as on a computer.

## What you cannot do

- **Nothing works offline.** The app shows a notice instead. Open positions keep their protective stops and the bot keeps running on
  its own machine.
- The phone never holds your broker password, API keys or licence. They stay on the machine the bot runs on.
- Nothing is cached except the app's own screens. Balances, positions and the kill-switch state always come live from your bot.

## Install it

You need the bot running (see [install](install.md)) and a way for the phone to reach its dashboard over **HTTPS with a certificate your
phone trusts**. The dashboard's built-in self-signed certificate is fine on the computer itself, but phones refuse to install an
app from it. Two good ways:

1. **Tailscale (recommended).** Install Tailscale on the bot's machine and on the phone, then on the machine run
   `tailscale serve --bg --https=443 https://localhost:8443`. You get an address like `https://your-machine.your-tailnet.ts.net`
   with a real certificate that only your own devices can reach. Nothing is exposed to the internet.
2. **Your own domain** behind a reverse proxy (Caddy or nginx) with a Let's Encrypt certificate, with the dashboard's
   `ip_allowlist` and `trusted_proxies` set. Only do this if you know how to keep a public login page safe.

Then, on the phone:

- **iPhone or iPad:** open the address in **Safari** → Share → **Add to Home Screen**.
- **Android:** open it in **Chrome** → menu → **Install app** (or *Add to Home screen*).

Open the new icon, sign in, and you are in the dashboard, full screen.

## For sellers

This is a web app installed from each customer's own bot, so there is no app store listing, no review and no store fee, and each
customer's phone connects only to their own installation. A native app in the Apple or Google store is a separate project: both stores
have rules for financial and trading apps, and Apple rejects apps that are only a wrapped website. The installable app above is the
route that needs neither. Keep the marketing wording rules in the [disclaimer](../disclaimer.md): no promised returns.
