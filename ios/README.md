# Kestrel for iPhone

A native SwiftUI remote control for the Hamza desk (`/hamza`). The bot keeps running on the Mac; the app signs in to
its dashboard with the same user, password and authenticator code, and the server's rules apply unchanged.

- Equity, today's result, risk and AI use; the ON/OFF switch (arming live needs a code); Kill (freeze or close everything).
- Trades, positions, chat, and the record: survival budget, AI cost, backtest gate, learning and trade journal.
- Only the session cookie and CSRF token are stored, in the Keychain, on this phone only.

## Connect the phone to the Mac

The dashboard is not exposed to the internet. With Tailscale on the Mac and the iPhone, serve it inside your tailnet only
(never `funnel`):

    tailscale serve --bg --https=8444 https+insecure://127.0.0.1:8443

In the app, enter the Mac's tailnet name with `:8444`. The Mac must be awake and the bot running with the desk turned on.
Sessions end after 15 minutes away or 8 hours, so you sign in again with a new code.

## Install, and reinstall each week

Free Apple signing lasts 7 days. Sign in to Xcode > Settings > Accounts with your Apple account, plug in the iPhone, and run:

    ios/scripts/install.sh

The app shows when it expires and reminds you the day before. An expired app does not affect the bot: ON, OFF and Kill
stay on the Mac's `/hamza` screen. A paid Apple Developer account needs only its team id in `Local.xcconfig` (lasts up to
a year); no code changes.

## Test

    python -m pytest ios/dev/demo_server.py -s -p no:cacheprovider   # simulated brokers, scripted AI, port 8799
    cd ios && KESTREL_DEMO=http://127.0.0.1:8799 swift test
