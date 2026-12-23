# Sign in with Google

One extra way into the dashboard, for one Google account. It is off until you set it up. Your password and authenticator sign-in
keeps working, so you can still get in if Google is down or the setup is wrong.

It does not replace the authenticator code: going live, resetting the survival budget, re-arming and changing limits still ask
for it. Switching the Hamza desk ON or OFF never asked for a code, and still does not, so turn on
[2-Step Verification](https://myaccount.google.com/signinoptions/twosv) on the Google account you link.

## Before you start

* A dashboard user: `bot auth <name>`, if you have not made one.
* The `https` address you open Kestrel at, the same one every time, such as `https://your-mac.your-tailnet.ts.net:8444`
  (Tailscale's private address; see [mobile](guides/mobile.md)). `localhost` in another tab will not work for Google sign-in.

## 1. In Google Cloud (about ten minutes, free)

1. Open <https://console.cloud.google.com>, sign in, and make a new project called `Kestrel`.
2. Search for **Google Auth Platform** and press **Get started**. App name `Kestrel`, your e-mail as the support address,
   audience **External**, your e-mail as the contact, then **Create**.
3. Open **Audience**. Leave the app in **Testing**, and under **Test users** add the one Google address that will sign in.
4. Open **Clients**, **Create client**, type **Web application**, name `Kestrel`.
5. Under **Authorized redirect URIs** add your address followed by `/api/auth/google/callback`, for example
   `https://your-mac.your-tailnet.ts.net:8444/api/auth/google/callback`. It must match exactly.
6. Press **Create**. Copy the **client ID** and the **client secret** now: Google shows the secret only once.
   Do not paste the secret into a chat, an e-mail or a file in the project.

## 2. On the Mac that runs Kestrel

Add this to `config.yaml`, under `dashboard:`:

```yaml
dashboard:
  google:
    enabled: true
    client_id: "1234-abc.apps.googleusercontent.com"
    public_url: "https://your-mac.your-tailnet.ts.net:8444"
```

Then, in the Kestrel folder:

```sh
bot google secret         # paste the client secret; nothing shows as you paste
bot google link <name>    # asks for the Google address and your authenticator code
```

Restart Kestrel and open `<your address>/api/auth/google/start`. Google can take from five minutes to a few hours to accept a new
redirect address. There is no button on the sign-in screen yet.

To remove it: `bot google unlink` and restart. If the secret leaks, make a new one on the same client page, delete the old one
and run `bot google secret` again.

## How it decides who you are

The first sign-in with the linked address records Google's permanent id for that account. After that only that id is accepted,
even if another account later has the same address. The first sign-in needs a `@gmail.com` or Google Workspace address. Every
success and refusal is written to the journal.

## For the iPhone and Mac apps

Google refuses to show its sign-in page inside an app's own web view, so an app uses the system browser
(`ASWebAuthenticationSession` on iPhone; the default browser plus the `kestrel://` deep link on the Mac).

1. `GET /api/auth/google/status` returns `{"enabled": true}` when there is something to offer.
2. Make a random `verifier` of 43 to 128 URL-safe characters and keep it in memory.
3. Open `<public_url>/api/auth/google/start?app=1&challenge=<base64url(SHA-256(verifier)), no padding>` in the system browser.
4. Catch `kestrel://signin?code=...`.
5. From the app's web view (so the cookie lands there), `POST /api/auth/google/app` with `{"code": "...", "verifier": "..."}`
   within 60 seconds. The answer and the cookie are the same as `/api/login`'s: keep `csrf` for later writes.

A code works once, and only with its verifier.
