#!/usr/bin/env bash
# macOS 用に Split.app と Split.dmg を作る。
#   ./build/build_macos.sh
set -euo pipefail

cd "$(dirname "$0")/.."
PYTHON="${PYTHON:-python3}"

echo "==> 依存関係を確認"
"$PYTHON" -m pip install --quiet --upgrade pyinstaller
"$PYTHON" -m pip install --quiet -r requirements.txt

echo "==> 以前の成果物を削除"
rm -rf build/dist build/work

echo "==> PyInstaller を実行"
"$PYTHON" -m PyInstaller --noconfirm --clean \
    --distpath build/dist --workpath build/work \
    build/Split.spec

if [ ! -d build/dist/Split.app ]; then
    echo "!! Split.app が生成されませんでした" >&2
    exit 1
fi

echo "==> DMG を作成 (Applications へのドラッグでインストールできる形式)"
rm -f build/dist/Split.dmg
STAGING=build/work/dmg
rm -rf "$STAGING"
mkdir -p "$STAGING"
cp -R build/dist/Split.app "$STAGING/Split.app"
ln -s /Applications "$STAGING/Applications"
hdiutil create -volname "Split" -srcfolder "$STAGING" \
    -ov -format UDZO build/dist/Split.dmg >/dev/null
rm -rf "$STAGING"

echo
echo "完了:"
echo "  build/dist/Split.app"
echo "  build/dist/Split.dmg"
echo
echo "インストール: Split.dmg を開き、Split を Applications へドラッグ"
echo
echo "※ 未署名のため、別の Mac へ配布した場合は初回のみ"
echo "   右クリック →「開く」→「開く」で起動してください。"
