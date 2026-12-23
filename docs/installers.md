# Windows installer and Android app

Both are built and tested by the **Installers** workflow. Open its latest green run on GitHub (Actions → Installers); the files
are under **Artifacts** at the bottom of the run page. You need to be signed in to GitHub, and GitHub keeps them for 90 days.

## Windows

1. Download `Kestrel-Windows-installer`, unzip it and run `Kestrel-Setup-<version>.exe`. It is not code-signed, so Windows shows
   "Windows protected your PC": choose **More info**, then **Run anyway**. No administrator rights are needed.
2. Start **Kestrel** from the Start menu. It opens in its own window. The first time, the window asks you to create an account:
   a user name, a password and a code to scan with an authenticator app. A fresh install is in **PAPER** mode.
3. Keep the black window open while Kestrel runs; closing it stops the bot. Stops already at your broker stay in force.

Your data is in `%LOCALAPPDATA%\Kestrel`. Uninstalling leaves it there.

Start menu: **STOP trading** (kill switch), **Share my trades**, **Stop sharing**, **Tester monitor**, **invite a tester**.
Testers and Hamza follow [beta-monitoring.md](beta-monitoring.md); use these shortcuts in place of the `uv run` commands.
For other commands run `kestrel.exe` from `%LOCALAPPDATA%\Programs\Kestrel`, for example `kestrel.exe fingerprint`.

To set up an AI brain or a broker, edit `config.yaml` in the data folder ([hamza-desk.md](hamza-desk.md)) or run
`kestrel.exe setup`.

## Android

The app is a remote control: Kestrel keeps running on a computer, and the phone holds no keys.

1. On the computer, make the dashboard reachable for your own devices only: install Tailscale on it and on the phone, then run
   `tailscale serve --bg --https=8444 https+insecure://127.0.0.1:8443`. Use `serve`, never `funnel`, for the dashboard.
2. Download `Kestrel-Android-apk`, unzip it, open `Kestrel-Android.apk` on the phone and allow installing from that source.
3. Enter the address Tailscale printed (`https://<computer>.<tailnet>.ts.net:8444`) and sign in.

The APK is signed with a throwaway key from the build machine, so to update it, uninstall the old one first.

## Testers who trade live

The builds hold no license key, so they **refuse live mode**. Paper works.

To allow licensed live testers, once: make your key as in [beta-monitoring.md](beta-monitoring.md) (on the Mac), commit
`bot/licensing/public_keys.json` (the public key only, never `seller.pem`), and let the Installers workflow run again. Then
issue each tester a license for their computer (`kestrel.exe fingerprint`) and have them save it as
`%LOCALAPPDATA%\Kestrel\data\license.key`. The APK needs no rebuild.
