# assets

アプリのアイコンを置くフォルダです。`build/Split.spec` が自動で使用します。

| ファイル | 用途 |
| --- | --- |
| `icon.png` | 原寸 (1024x1024)。他の形式のもとになる画像 |
| `icon.ico` | Windows の `.exe` 本体と、実行中ウィンドウ / タスクバー |
| `icon.icns` | macOS の `.app` / `.dmg` |

Windows ではアイコンが 2 か所で使われます。

- **実行ファイルの見た目**（エクスプローラ・ショートカット）…… `.exe` に埋め込み
- **実行中ウィンドウとタスクバー**…… アプリが起動時に `icon.ico` を読み込んで設定

そのため `Split.spec` は、アイコンを EXE へ埋め込むだけでなく `assets/` として
同梱もします。設定しない場合は CustomTkinter のロゴが表示されてしまいます。

## 作り直す

意匠（アクセントブルーの角丸タイル＋切り離された再生マーク）はスクリプトで
生成しているので、色や形を変えたいときは `tools/make_icon.py` を編集して
実行し直してください。

```bash
python tools/make_icon.py      # icon.png / icon.ico / icon.icns を再生成
```

`.icns` は Pillow が対応していない環境では作られません。その場合は macOS 側で
`icon.png` から変換してください。

```bash
mkdir icon.iconset
sips -z 16 16     icon.png --out icon.iconset/icon_16x16.png
sips -z 32 32     icon.png --out icon.iconset/icon_16x16@2x.png
sips -z 128 128   icon.png --out icon.iconset/icon_128x128.png
sips -z 256 256   icon.png --out icon.iconset/icon_128x128@2x.png
sips -z 512 512   icon.png --out icon.iconset/icon_512x512.png
sips -z 1024 1024 icon.png --out icon.iconset/icon_512x512@2x.png
iconutil -c icns icon.iconset -o icon.icns
```
