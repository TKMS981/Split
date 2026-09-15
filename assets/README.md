# assets

アイコンを置くフォルダです。ここにファイルを置くと `build/Split.spec` が自動で使用します。

| ファイル | 用途 |
| --- | --- |
| `icon.icns` | macOS の `.app` / `.dmg` 用 |
| `icon.ico`  | Windows の `.exe` 用 |

ファイルが無い場合はデフォルトアイコンでビルドされます（ビルド自体は成功します）。

## 作り方の例（1024x1024 の PNG から）

```bash
# macOS (.icns)
mkdir icon.iconset
sips -z 16 16     icon.png --out icon.iconset/icon_16x16.png
sips -z 32 32     icon.png --out icon.iconset/icon_16x16@2x.png
sips -z 128 128   icon.png --out icon.iconset/icon_128x128.png
sips -z 256 256   icon.png --out icon.iconset/icon_128x128@2x.png
sips -z 512 512   icon.png --out icon.iconset/icon_512x512.png
sips -z 1024 1024 icon.png --out icon.iconset/icon_512x512@2x.png
iconutil -c icns icon.iconset -o icon.icns

# Windows (.ico) ※ Pillow を使用
python3 -c "from PIL import Image; Image.open('icon.png').save('icon.ico', sizes=[(16,16),(32,32),(48,48),(256,256)])"
```
