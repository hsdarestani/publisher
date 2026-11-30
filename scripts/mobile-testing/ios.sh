#!/usr/bin/env bash
set -euo pipefail
ROOT="$GITHUB_WORKSPACE"
RESULT="$ROOT/mobile-results"
export RESULT
mkdir -p "$RESULT/evidence"
cd "$ROOT/source"
test "$(git rev-parse HEAD)" = "$TEST_COMMIT"
test "$(uname -m)" = arm64
DERIVED="$RUNNER_TEMP/mobile-ios-derived"
TEST_ARGS=(-parallel-testing-enabled NO)
BUILD_ARGS=(CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO ENABLE_DEBUG_DYLIB=NO)
# Use the existing A+ Esthetic native calendar QA deployment target.
# Do not lower other applications' project-defined minimum OS.
if [ "$TEST_REPOSITORY" = "hsdarestani/a_esthetic" ]; then
  BUILD_ARGS+=(IPHONEOS_DEPLOYMENT_TARGET=16.0)
fi
if [ -f pubspec.yaml ]; then
  flutter pub get
  flutter build ios --simulator --debug
  APP="$(find build/ios/iphonesimulator -maxdepth 1 -name '*.app' -print -quit)"
  CONTAINER=(-workspace ios/Runner.xcworkspace)
  SCHEME=Runner
  TEST_SCHEME=Runner
else
  if [ -f package.json ]; then
    # Simulator smoke does not generate store icons. Avoid the unused sharp
    # binary download in A+ Esthetic's Capacitor asset-generation dev tool.
    # Only the disposable test checkout is changed.
    if [ "$TEST_REPOSITORY" = "hsdarestani/a_esthetic" ]; then
      npm pkg delete 'devDependencies.@capacitor/assets'
      npm install --no-audit --no-fund
    elif [ -f package-lock.json ]; then
      npm ci --no-audit --no-fund
    else
      npm install --no-audit --no-fund
    fi
  fi
  if [ -f capacitor.config.json ] || [ -f capacitor.config.ts ]; then
    [ -d ios ] || npx cap add ios
    npx cap sync ios
  elif [ -f ios/Podfile ]; then
    (cd ios && pod install)
  fi
  PROJECT="$(find ios -maxdepth 4 -type d -name '*.xcodeproj' -not -path '*/Pods/*' -print -quit)"
  WORKSPACE="$(find ios -maxdepth 4 -type d -name '*.xcworkspace' -not -path '*/Pods/*' -not -path '*.xcodeproj/*' -print -quit)"
  if [ -n "$WORKSPACE" ]; then CONTAINER=(-workspace "$WORKSPACE"); else CONTAINER=(-project "$PROJECT"); fi
  SCHEME="$TEST_SCHEME"
  # A+ Esthetic's own disposable XCUITest target uses synthetic fixture data.
  if [ "$TEST_SUITE" = true ] && [ -f scripts/add_native_calendar_ui_test.rb ] && [ -f scripts/test_native_staff_controller.mjs ]; then
    APLUS_NATIVE_QA_FIXTURES=qa-fixtures node scripts/test_native_staff_controller.mjs
    ruby -e 'require "xcodeproj"' || gem install xcodeproj --no-document
    ruby scripts/add_native_calendar_ui_test.rb
    SCHEME=App
    TEST_ARGS+=(-only-testing:NativeCalendarUITests/NativeCalendarSwipeUITest/testDayScrollKeepsRulerAndGridTogether)
    TEST_SCHEME=NativeCalendarSwipeQA
  fi
  xcodebuild "${CONTAINER[@]}" -scheme "$SCHEME" -configuration Debug -sdk iphonesimulator \
    -destination 'generic/platform=iOS Simulator' -derivedDataPath "$DERIVED" \
    ARCHS=arm64 ONLY_ACTIVE_ARCH=NO "${BUILD_ARGS[@]}" build
  APP="$(find "$DERIVED/Build/Products/Debug-iphonesimulator" -maxdepth 1 -name '*.app' -print -quit)"
fi
test -d "$APP"
APP="$(cd "$(dirname "$APP")" && pwd)/$(basename "$APP")"
BUNDLE=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$APP/Info.plist")
EXEC=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleExecutable' "$APP/Info.plist")
ditto -c -k --sequesterRsrc --keepParent "$APP" "$RESULT/app.zip"
lipo "$APP/$EXEC" -verify_arch arm64
RUNTIME="$(xcrun simctl list runtimes -j | python3 -c 'import json,os,sys
items=[r for r in json.load(sys.stdin)["runtimes"] if r["isAvailable"] and "SimRuntime.iOS" in r["identifier"]]
requested=os.environ["TEST_RUNTIME"]
items=[r for r in items if requested=="latest" or r["version"]==requested or r["version"].startswith(requested+".")]
if not items: sys.exit("Requested iOS runtime is not installed")
print(max(items,key=lambda r: tuple(map(int,r["version"].split("."))))["identifier"])')"
DEVICE="$(xcrun simctl list devicetypes -j | python3 -c 'import json,os,sys
print(next(d["identifier"] for d in json.load(sys.stdin)["devicetypes"] if d["name"]==os.environ["TEST_DEVICE"]))')"
UDID="$(xcrun simctl create 'Publisher smoke test' "$DEVICE" "$RUNTIME")"
RECORD=""
cleanup() {
  if [ -n "$RECORD" ]; then kill -INT "$RECORD" 2>/dev/null || true; wait "$RECORD" 2>/dev/null || true; fi
  xcrun simctl io "$UDID" screenshot "$RESULT/evidence/last-screen.png" >/dev/null 2>&1 || true
  xcrun simctl spawn "$UDID" log show --last 2m --style compact --predicate "process == '$EXEC'" > "$RESULT/evidence/application.log" 2>/dev/null || true
  mkdir -p "$RESULT/evidence/crashes"
  find "$HOME/Library/Logs/DiagnosticReports" -maxdepth 1 -name "$EXEC-*.ips" -exec cp {} "$RESULT/evidence/crashes/" \; 2>/dev/null || true
  xcrun simctl shutdown "$UDID" >/dev/null 2>&1 || true
  xcrun simctl delete "$UDID" >/dev/null 2>&1 || true
}
trap cleanup EXIT
xcrun simctl boot "$UDID"
xcrun simctl bootstatus "$UDID" -b
xcrun simctl install "$UDID" "$APP"
xcrun simctl io "$UDID" recordVideo "$RESULT/evidence/launch.mp4" >/dev/null 2>&1 &
RECORD=$!
xcrun simctl launch "$UDID" "$BUNDLE" | tee "$RESULT/evidence/launch.txt"
sleep 8
kill -INT "$RECORD" 2>/dev/null || true
wait "$RECORD" || true
RECORD=""
xcrun simctl io "$UDID" screenshot "$RESULT/evidence/screenshot.png"
test -s "$RESULT/evidence/screenshot.png"
test -s "$RESULT/evidence/launch.mp4"
PID="$(awk -F ': ' 'END {print $NF}' "$RESULT/evidence/launch.txt")"
[[ "$PID" =~ ^[0-9]+$ ]]
kill -0 "$PID"
printf 'PASS: build, arm64, boot, install, launch, screenshot\ncommit=%s\nruntime=%s\ndevice=%s\n' "$TEST_COMMIT" "$RUNTIME" "$TEST_DEVICE" > "$RESULT/evidence/result.txt"
if [ "$TEST_SUITE" = true ]; then
  xcodebuild "${CONTAINER[@]}" -scheme "${TEST_SCHEME:-$SCHEME}" -destination "platform=iOS Simulator,id=$UDID" \
    -derivedDataPath "$DERIVED" -resultBundlePath "$RESULT/evidence/tests.xcresult" \
    "${BUILD_ARGS[@]}" "${TEST_ARGS[@]}" test
fi
echo 'iOS simulator smoke succeeded.' >> "$GITHUB_STEP_SUMMARY"
