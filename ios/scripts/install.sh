#!/bin/bash
# Builds Kestrel and installs it on your iPhone with your own Apple account. Run it again each week.
# First time: sign in to Xcode (Settings > Accounts) yourself, plug the iPhone in and unlock it.
# Usage: ios/scripts/install.sh [TEAM_ID]
set -euo pipefail
cd "$(dirname "$0")/.."

fail() { echo "STOPPED: $*" >&2; exit 1; }
command -v xcodegen >/dev/null || fail "xcodegen is not installed (brew install xcodegen)."

if ! grep -q DEVELOPMENT_TEAM Local.xcconfig 2>/dev/null; then
  team="${1:-$(defaults read com.apple.dt.Xcode IDEProvisioningTeams 2>/dev/null | sed -n 's/.*teamID = "\{0,1\}\([A-Z0-9]\{10\}\).*/\1/p' | head -1)}"
  [ -n "$team" ] || fail "No Apple team found. Sign in to Xcode > Settings > Accounts with your Apple account, then run this again."
  # a free account needs a bundle id nobody else has registered
  printf 'DEVELOPMENT_TEAM = %s\nPRODUCT_BUNDLE_IDENTIFIER = dev.kestrel.desk.%s\n' "$team" "$(echo "$team" | tr 'A-Z' 'a-z')" > Local.xcconfig
fi
bundle="$(sed -n 's/^PRODUCT_BUNDLE_IDENTIFIER = //p' Local.xcconfig)"

list="$(mktemp)"
trap 'rm -f "$list"' EXIT
xcrun devicectl list devices --json-output "$list" >/dev/null
device="$(python3 -I - "$list" <<'PY'
import json, sys
for d in json.load(open(sys.argv[1]))["result"]["devices"]:
    if d.get("hardwareProperties", {}).get("deviceType") == "iPhone" and d.get("connectionProperties", {}).get("pairingState") == "paired":
        print(d["hardwareProperties"]["udid"]); break
PY
)"
[ -n "$device" ] || fail "No paired iPhone found. Plug it in, unlock it and tap Trust."

# Xcode reuses a cached profile until it runs out. Removing this app's own cached profile gets a fresh 7 days.
for profile in "$HOME/Library/Developer/Xcode/UserData/Provisioning Profiles/"*.mobileprovision; do
  [ -e "$profile" ] || continue
  if security cms -D -i "$profile" 2>/dev/null | grep -q "\.${bundle}</string>"; then rm "$profile"; fi
done

xcodegen generate -q
xcodebuild -project Kestrel.xcodeproj -scheme Kestrel -configuration Release -destination "id=$device" \
  -derivedDataPath build -allowProvisioningUpdates -allowProvisioningDeviceRegistration -quiet build
app="build/Build/Products/Release-iphoneos/Kestrel.app"
xcrun devicectl device install app --device "$device" "$app"

expiry="$(security cms -D -i "$app/embedded.mobileprovision" 2>/dev/null | plutil -extract ExpirationDate raw - 2>/dev/null || true)"
echo
echo "Installed. This copy stops opening at ${expiry:-an unknown time} (UTC). Run this script again before then."
echo "First install only: on the iPhone, Settings > General > VPN & Device Management > trust your Apple ID."
