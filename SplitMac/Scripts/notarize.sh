#!/bin/bash
# 署名済みの dist/Split.dmg を notarization して staple する。
#   SIGN_IDENTITY="Developer ID Application: …" ./Scripts/build_app.sh --dmg
#   NOTARY_PROFILE=split ./Scripts/notarize.sh
# 事前に `xcrun notarytool store-credentials split …` で認証情報を保存しておく。
set -euo pipefail
cd "$(dirname "$0")/.."
PROFILE="${NOTARY_PROFILE:?NOTARY_PROFILE を指定してください}"
xcrun notarytool submit dist/Split.dmg --keychain-profile "$PROFILE" --wait
xcrun stapler staple dist/Split.dmg
spctl --assess --type open --context context:primary-signature -v dist/Split.dmg
