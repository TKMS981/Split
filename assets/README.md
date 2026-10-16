# assets

アプリアイコンの原画（`icon.png`、1024x1024）。ネイティブ版が使う `.icns` は `SplitMac/Resources/Split.icns` にある。

意匠を変えたときは、`icon.png` から `.icns` を作り直して `SplitMac/Resources/Split.icns` を置き換える（macOS 標準の `sips` / `iconutil` だけで作れる）。

```bash
mkdir icon.iconset
for s in 16 32 128 256 512; do
  sips -z $s $s           icon.png --out icon.iconset/icon_${s}x${s}.png
  sips -z $((s*2)) $((s*2)) icon.png --out icon.iconset/icon_${s}x${s}@2x.png
done
iconutil -c icns icon.iconset -o ../SplitMac/Resources/Split.icns
rm -r icon.iconset
```

旧 Python 版で使っていた `icon.ico`（Windows 用）と生成スクリプト `tools/make_icon.py` は撤去した（git の履歴に残る）。
