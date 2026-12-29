#!/usr/bin/env bash
set -euo pipefail
ROOT="$GITHUB_WORKSPACE"
mkdir -p "$ROOT/mobile-results/evidence"
cd "$ROOT/source"
test "$(git rev-parse HEAD)" = "$TEST_COMMIT"
if [ -f pubspec.yaml ]; then
  flutter pub get
  flutter build apk --debug
  APK=build/app/outputs/flutter-apk/app-debug.apk
else
  if [ -f package.json ]; then
    if [ -f package-lock.json ]; then npm ci --no-audit --no-fund; else npm install --no-audit --no-fund; fi
  fi
  if [ -f capacitor.config.json ] || [ -f capacitor.config.ts ]; then
    [ -d android ] || npx cap add android
    npx cap sync android
    if [ -f scripts/configure_android_system_bars.py ]; then python3 scripts/configure_android_system_bars.py; fi
  fi
  if [ -f android/gradlew ]; then cd android
  elif [ -f apps/android/gradlew ]; then cd apps/android
  fi
  if command -v gradle >/dev/null 2>&1 && [ ! -f ./gradlew ]; then gradle --no-daemon assembleDebug; else bash ./gradlew --no-daemon assembleDebug; fi
  APK="$(find . -path '*/outputs/apk/debug/*.apk' -print -quit)"
fi
test -s "$APK"
cp "$APK" "$ROOT/mobile-results/app.apk"
