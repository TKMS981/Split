#!/bin/bash
# Split.app（と Split.dmg）を作る。Python も Xcode も不要（Swift のツールチェーンだけで足りる）。
#
#   ./Scripts/build_app.sh            → dist/Split.app
#   ./Scripts/build_app.sh --dmg      → dist/Split.app と dist/Split.dmg
#
# 署名: 既定は ad-hoc。配布用には SIGN_IDENTITY="Developer ID Application: …" を渡すと
# Hardened Runtime 付きで署名する（notarization は Scripts/notarize.sh）。
set -euo pipefail
cd "$(dirname "$0")/.."

ROOT="$(pwd)"
DIST="$ROOT/dist"
APP="$DIST/Split.app"
BUILD="$ROOT/.build-release"
IDENTITY="${SIGN_IDENTITY:--}"

echo "==> swift build (release, arm64)"
swift build -c release --arch arm64 --scratch-path "$BUILD" --product Split

BIN="$BUILD/arm64-apple-macosx/release/Split"
[[ -x "$BIN" ]] || BIN="$BUILD/release/Split"

echo "==> Split.app を組み立て"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN" "$APP/Contents/MacOS/Split"
BUILD_NUMBER="$(git -C "$ROOT" rev-list --count HEAD 2>/dev/null || echo 1)"
sed "s/__BUILD__/$BUILD_NUMBER/" Resources/Info.plist > "$APP/Contents/Info.plist"
cp Resources/Split.icns "$APP/Contents/Resources/Split.icns"
# 表示言語の翻訳（en / ja の .lproj。Foundation 標準の Localizable.strings と InfoPlist.strings）
for lproj in Resources/*.lproj; do cp -R "$lproj" "$APP/Contents/Resources/"; done
printf 'APPL????' > "$APP/Contents/PkgInfo"

# SwiftPM のリソースバンドル（あれば）
find "$BUILD/arm64-apple-macosx/release" -maxdepth 1 -name '*.bundle' -exec cp -R {} "$APP/Contents/Resources/" \; 2>/dev/null || true

# FFmpeg を同梱したい場合は SPLIT_BUNDLE_FFMPEG=/path/to/ffmpeg を渡す（静的リンク版を推奨）
if [[ -n "${SPLIT_BUNDLE_FFMPEG:-}" ]]; then
    mkdir -p "$APP/Contents/Resources/bin"
    cp "$SPLIT_BUNDLE_FFMPEG" "$APP/Contents/Resources/bin/ffmpeg"
    [[ -n "${SPLIT_BUNDLE_FFPROBE:-}" ]] && cp "$SPLIT_BUNDLE_FFPROBE" "$APP/Contents/Resources/bin/ffprobe"
fi

echo "==> 署名 ($IDENTITY)"
if [[ "$IDENTITY" == "-" ]]; then
    codesign --force --deep --sign - "$APP"
else
    codesign --force --deep --options runtime --timestamp --entitlements Resources/Split.entitlements --sign "$IDENTITY" "$APP"
fi
codesign --verify --strict "$APP"

echo "==> 自己診断"
"$APP/Contents/MacOS/Split" --selftest | tail -1

if [[ "${1:-}" == "--dmg" ]]; then
    echo "==> Split.dmg"
    STAGE="$(mktemp -d)"
    cp -R "$APP" "$STAGE/"
    ln -s /Applications "$STAGE/Applications"
    rm -f "$DIST/Split.dmg"
    hdiutil create -volname Split -srcfolder "$STAGE" -ov -format UDZO "$DIST/Split.dmg" >/dev/null
    rm -rf "$STAGE"
    [[ "$IDENTITY" != "-" ]] && codesign --sign "$IDENTITY" --timestamp "$DIST/Split.dmg"
    echo "dist/Split.dmg"
fi
echo "dist/Split.app"
