#!/usr/bin/env bash
# Run on a booted emulator, from the repository root, with Kestrel answering on https://127.0.0.1:8443.
set -euo pipefail
out=android-results
apk=mobile/android/app/build/outputs/apk
mkdir -p "$out"

# 1. The tests (debug build, which also trusts the throwaway CI certificate).
adb install -r "$apk/debug/app-debug.apk"
adb install -r "$apk/androidTest/debug/app-debug-androidTest.apk"
adb logcat -c
adb shell am instrument -w com.kestrel.remote.test/androidx.test.runner.AndroidJUnitRunner | tee "$out/instrumentation.txt"
if ! grep -q "^OK (" "$out/instrumentation.txt"; then
  # Say why in the job log itself: "Process crashed" alone names no cause.
  adb logcat -d -b crash | tail -n 80
  adb logcat -d | grep -E "AndroidRuntime|TestRunner|chromium|libc +:|DEBUG +:|lowmemorykiller|com\.kestrel" | tail -n 150
  exit 1
fi
adb exec-out run-as com.kestrel.remote cat files/desk.png > "$out/android-desk.png"
adb uninstall com.kestrel.remote

# 2. The APK people install: it starts, shows the address screen and does not trust the CI certificate.
adb install "$apk/release/app-release.apk"
adb logcat -c
adb shell am start -W -n com.kestrel.remote/.MainActivity
sleep 5
adb exec-out screencap -p > "$out/android-first-start.png"
adb shell uiautomator dump /sdcard/ui.xml
adb shell cat /sdcard/ui.xml | grep -q "Connect"
if adb logcat -d | grep -q "FATAL EXCEPTION"; then adb logcat -d; exit 1; fi
adb uninstall com.kestrel.remote
