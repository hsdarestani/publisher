#!/usr/bin/env bash
set -euo pipefail
ROOT="$GITHUB_WORKSPACE"
RESULT="$ROOT/mobile-results"
ADB=adb
AAPT="$(find "${ANDROID_HOME:?}/build-tools" -name aapt -print | sort | tail -1)"
BUNDLE="$("$AAPT" dump badging "$RESULT/app.apk" | sed -n "s/^package: name='\([^']*\)'.*/\1/p")"
ACTIVITY="$("$AAPT" dump badging "$RESULT/app.apk" | sed -n "s/^launchable-activity: name='\([^']*\)'.*/\1/p")"
test -n "$BUNDLE" && test -n "$ACTIVITY"
adb wait-for-device
adb install -r "$RESULT/app.apk"
adb logcat -c
cleanup() {
  adb exec-out screencap -p > "$RESULT/evidence/screenshot.png" || true
  adb logcat -d -s AndroidRuntime ActivityManager ActivityTaskManager > "$RESULT/evidence/application.log" || true
  adb logcat -d -b crash > "$RESULT/evidence/crash.log" || true
  adb shell am force-stop "$BUNDLE" || true
}
trap cleanup EXIT
adb shell screenrecord --time-limit 12 /sdcard/publisher-launch.mp4 &
RECORD=$!
adb shell am start -W -n "$BUNDLE/$ACTIVITY" | tee "$RESULT/evidence/launch.txt"
grep -q 'Status: ok' "$RESULT/evidence/launch.txt"
sleep 6
adb shell pidof "$BUNDLE"
adb exec-out screencap -p > "$RESULT/evidence/screenshot.png"
adb shell uiautomator dump /sdcard/publisher-window.xml
adb pull /sdcard/publisher-window.xml "$RESULT/evidence/window.xml"
wait "$RECORD"
adb pull /sdcard/publisher-launch.mp4 "$RESULT/evidence/launch.mp4"
test -s "$RESULT/evidence/screenshot.png"
test -s "$RESULT/evidence/launch.mp4"
printf 'PASS: build, boot, install, launch, screenshot, UI hierarchy\ncommit=%s\ndevice=%s\napi=%s\n' "$TEST_COMMIT" "$TEST_DEVICE" "$TEST_RUNTIME" > "$RESULT/evidence/result.txt"
if [ "$TEST_SUITE" = true ]; then
  cd "$ROOT/source"
  if [ -f android/gradlew ]; then cd android; fi
  bash ./gradlew --no-daemon connectedDebugAndroidTest
  find . -path '*/outputs/androidTest-results/connected/*' -type f -name '*.xml' -exec cp {} "$RESULT/evidence/" \;
fi
echo 'Android emulator smoke succeeded.' >> "$GITHUB_STEP_SUMMARY"
