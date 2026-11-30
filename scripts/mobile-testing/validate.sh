#!/usr/bin/env bash
set -euo pipefail
# This lane cannot be used to publish private source or credentials. Public
# application repositories only; the checkout receives no cross-repo PAT.
[[ "$TEST_REPOSITORY" =~ ^hsdarestani/[A-Za-z0-9_.-]+$ ]]
[[ "$TEST_COMMIT" =~ ^[a-f0-9]{40}$ ]]
[[ "$TEST_SCHEME" =~ ^[A-Za-z0-9_.\ -]{1,80}$ ]]
case "$TEST_DEVICE:$TEST_RUNTIME" in
  "iPhone 16":latest|"iPhone 16 Pro":latest|"iPhone 16 Pro Max":latest) ;;
  "iPhone 16":18.5|"iPhone 16 Pro":18.5|"iPhone 16 Pro Max":18.5) ;;
  "iPhone 16":26|"iPhone 16 Pro":26|"iPhone 16 Pro Max":26) ;;
  pixel_6:34|pixel_6:35|pixel_6:36|pixel_7:34|pixel_7:35|pixel_7:36|pixel_8:34|pixel_8:35|pixel_8:36) ;;
  *) echo "Unsupported device/runtime"; exit 1 ;;
esac
curl -fsS --retry 2 --max-time 20 -H "Authorization: Bearer ${GH_TOKEN:?}" "https://api.github.com/repos/$TEST_REPOSITORY" | python3 -c 'import json,sys; assert json.load(sys.stdin)["private"] is False'
