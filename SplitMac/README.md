# Split（macOS / Apple Silicon ネイティブ版）— ビルドと開発

Apple Silicon Mac 専用の動画カット・編集アプリのソース。Python 不要・Xcode 不要（Swift ツールチェーンだけでビルドできる）。
使い方は `../README.md`、設計は `../ARCHITECTURE.md`、計画と検証結果は `../REBUILD_PLAN.md`、旧版との対応は `../MIGRATION.md`。

## 必要なもの

- Apple Silicon（M1 以降）/ macOS 15 以降
- Swift 6 ツールチェーン（Command Line Tools で可。Xcode があればそのまま使える）
- 外部の依存パッケージは無い（SwiftPM の依存も無し。リンクするのは macOS のシステムフレームワークだけ）
- FFmpeg（任意）: 実行時に MKV / WebM / AVI の読み込みと MP3 / WebM / MKV の書き出しにだけ使う

## ビルド・テスト（リリース手順）

```bash
cd SplitMac

./Scripts/test.sh                       # 全テスト（Swift Testing 163 件）
./Scripts/build_app.sh                  # dist/Split.app（arm64、ad-hoc 署名、最後に --selftest を実行）
./Scripts/build_app.sh --dmg            # dist/Split.dmg も作る
open dist/Split.app
```

| 変数（`build_app.sh`） | 用途 |
| --- | --- |
| `SIGN_IDENTITY="Developer ID Application: …"` | Hardened Runtime 付きで署名（`.dmg` も署名）。未指定なら ad-hoc |
| `SPLIT_BUNDLE_FFMPEG` / `SPLIT_BUNDLE_FFPROBE` | FFmpeg を `Contents/Resources/bin/` に同梱する（静的リンク版を推奨） |

配布用の notarization は `SIGN_IDENTITY=… ./Scripts/build_app.sh --dmg` の後に
`NOTARY_PROFILE=… ./Scripts/notarize.sh`（`notarytool submit --wait` → `stapler staple` → `spctl` で確認）。

**未確認**: Developer ID 署名・notarization・stapling（証明書が無い環境のため）、FFmpeg を同梱したビルドの署名と notarization、
Xcode での `xcodebuild build / test / archive`（`project.yml` を `xcodegen generate` で `Split.xcodeproj` にする想定）。
確認済みなのは Command Line Tools での `test.sh` と `build_app.sh --dmg`、ad-hoc の Hardened Runtime 署名での起動と自己診断まで。

## 表示言語（日本語 / English）

- 方式: Foundation 標準の `Localizable.strings`（`Resources/en.lproj`・`Resources/ja.lproj`）。`build_app.sh` が `.app` の
  `Contents/Resources` へ入れる。開発地域は `en`、対応言語は `en` / `ja`（`Info.plist` の `CFBundleLocalizations`）。
- キーは日本語の原文（ソースに書いた文字列そのもの）。日本語の表示には表を引かず原文が出る。英訳は `en.lproj/Localizable.strings`。
- SwiftUI の文字列リテラル（`Text("…")`・`Button("…")` など）はそのままキーになる。それ以外（状態表示・エラー・AppKit の
  メニューや警告・Core / Media の文）は `L10n.tr("…%@…", 値)`（`Sources/SplitCore/Localization.swift`）を通す。
  文字列補間ではなく書式（`%@` `%lld` `%.1f`、語順を変えるときは `%1$@`）で書く。
- プロジェクトに保存する列挙値（rawValue は日本語）は値を変えず、表示のときに `displayName` で訳す（`AppLocalization.swift`）。
- 言語の選択（設定 › 言語）はアプリ単位の `AppleLanguages`（macOS 標準の仕組み）に保存し、再起動で反映する。
- 点検: `SplitAppTests/LocalizationTests` がソースの日本語の文字列をすべて読み、英訳の有無・使われていない訳・書式の一致・
  英訳に日本語が残っていないことを確かめる。文字列を足したら英訳を足さないとテストが落ちる。
- `.xcstrings` は使っていない（Command Line Tools に `xcstringstool` が無くコンパイルできない）。Xcode 環境では Xcode の
  移行機能で `.strings` から `.xcstrings` へ移せる（未確認）。

## 見た目の定義

文字（SF Pro / 時刻・数値・技術情報は SF Mono）・余白・角丸・意味のある色・共通の部品（見出し・状態のカプセル・空の状態・シートの枠）は
`Sources/SplitApp/Design.swift` にまとめてある。文字・余白・角丸・意味のある色はここの名前を使う（タイムラインの AppKit 描画も同じ色と文字）。
部品ごとの寸法（タイムコード欄の幅・アイコンの大きさなど）とクロップ枠の黄色は、各ビューに個別の値として残している。

Liquid Glass（macOS 26 以降）は操作の層だけに使う: ツールバー（システムが自動で適用）・インスペクタのタブ（`.glass`、選択中はアクセント色）・
書き出しボタン（`.glassProminent`）・In / Out と追加のボタン（`.glass` を `GlassEffectContainer` でまとめる）・プレビューの上の小さな操作
（空の状態のボタン・クロップの案内）。プレビューの映像とタイムラインには使わない。配布の最低バージョン（macOS 15）は変えず、
`#available(macOS 26.0, *)` で分けて、それより前は標準のボタンと material にする（`Design.swift` の `controlGlass`・`glassButton`・
`GlassGroup`・`prominentButton`）。

### Command Line Tools だけの環境での注意

- `swift test` は `./Scripts/test.sh` から実行する。SwiftPM が Swift Testing のマクロプラグインを
  解決し損ねることがあり（`plugin for module 'TestingMacros' not found`）、スクリプトが明示的に読み込ませる。
- `swift build` と `swift test` で同じビルドフォルダを使うと上の問題が起きやすいので、アプリのビルドは
  `--scratch-path .build-app` / `.build-release` を使う（スクリプトはそうしている）。
- macOS 27 SDK の SwiftUI `@State` はマクロで、展開用プラグインは Xcode にしか無い。アプリでは同じ働きの
  `@ViewState`（`Sources/SplitApp/ViewState.swift`）を使っている。
- Metal シェーダーは実行時にソースからコンパイルする（`metal` コンパイラが無くても動く）。

## 構成

| ターゲット | 配布物に入るか | 内容 |
| --- | --- | --- |
| `SplitCore` | 入る | 編集モデル（flicks 整数時間・Clip・Timeline・Undo/Redo・カット計画・吸着・ズーム・命名・書き出し計画と方式判定・プロジェクト） |
| `SplitMedia` | 入る | メディアエンジン（Probe・サンプル索引・FrameServer・再生・プロキシ・波形・シーン・キャッシュ・書き出し・FFmpeg 限定利用・合成素材） |
| `SplitRender` | 入る | Metal 描画（CVPixelBuffer → テクスチャのゼロコピー、YCbCr→RGB、HDR/EDR、CAMetalLayer のビュー） |
| `Split`（`SplitApp`） | 入る | アプリ本体（SwiftUI + AppKit。タイムラインとプレビューは AppKit） |
| `split-bench` | 入らない | 性能計測（開発用） |
| `split-qa` | 入らない | 実素材の検証（開発用） |

`build_app.sh` がビルドするのは `--product Split` だけで、`.app` に入るのは実行ファイル・`Info.plist`・アイコンのみ。

## 利用者向けの機能と開発用の機能

| 区分 | 項目 | 説明 |
| --- | --- | --- |
| 利用者向け | `Split --selftest [動画]` | GUI なしの点検（README に記載） |
| 利用者向け | `SPLIT_PROXY=off` | プロキシを作らない（切り分け用） |
| 利用者向け | `SPLIT_FFMPEG` / `SPLIT_FFPROBE` | 使う FFmpeg を指定 |
| 開発用 | `SPLIT_PLAYBACK_STATS=1` | 再生中の表示統計（表示数・飛ばし・遅れ・メインスレッドの処理時間）を標準エラーと os_log へ 1 秒ごとに出す。UI には何も出ない。未設定なら統計の処理自体を作らない |
| 開発用 | `SPLIT_CACHE_DIR` | キャッシュの場所を変える（テストの隔離用。既定は `~/Library/Caches/app.split.Split`） |
| 開発用 | `split-bench` / `split-qa` | 計測・検証ツール（下記）。配布物には含めない |
| 開発用 | サニタイザービルド | `--sanitize address|thread` と `.build-asan` / `.build-tsan` などの専用フォルダ |

リリース版の UI に開発用の表示（FPS・統計・デバッグ用メニュー）は無い。ステータスバーに出るのは
読み込み状態・書き出し / プロキシ / シーン / 波形の進捗・「プロキシ表示」（プレビューにプロキシを使っている印）だけ。
ログは `os.Logger`（サブシステム `app.split`）で、Console.app からだけ見える。

## 開発者向け

```bash
swift run -c release --scratch-path .build-release split-bench                    # 性能計測（合成 4K60 HEVC 10bit）
swift run -c release --scratch-path .build-release split-bench a.mp4 b.mp4        # 実素材・連結タイムライン
swift run -c release --scratch-path .build-release split-qa 動画.mp4 ...          # 実素材の検証（正しさ・方式・出力の再解析）
swift run -c release --scratch-path .build-release split-qa --concat a.mp4 b.mp4  # 継ぎ目をまたぐ書き出し
swift run -c release --scratch-path .build-release split-qa --hdr-check 動画.mov   # 色変換を Core Image と比較
SPLIT_PLAYBACK_STATS=1 dist/Split.app/Contents/MacOS/Split                          # 再生中の表示統計
./Scripts/test.sh --sanitize address --scratch-path .build-test-asan                # テストを AddressSanitizer で
./Scripts/test.sh --sanitize thread  --scratch-path .build-test-tsan                # テストを ThreadSanitizer で
```

`split-qa` / `split-bench` の出力は一時フォルダ（`$TMPDIR`）にだけ書く。素材のファイルは読むだけ。
