# SplitWin（Windows 版）

Split の Windows ネイティブ版（WinUI 3 / .NET 10）。macOS 版（`../SplitMac`）と同じ編集モデルを
`../spec/SPEC-CORE.md` に沿って実装し、同じベクタ（`../spec/vectors`）で一致を確かめる。

## 構成

| プロジェクト | 内容 |
| --- | --- |
| `src/Split.Core` | 編集モデル（net10.0、BCL だけ）: 時刻・タイムコード・ファイル名・テンプレート・カット・吸着・タイムライン・書き出し方式・プロジェクトの読み込み |
| `src/Split.Media` | メディアの基盤（net10.0-windows）: ffmpeg / ffprobe を探す・Job Object に入れて安全に起動・素材の情報・キーフレームの索引 |
| `src/Split.Playback` | プレビューのフレームサーバー（IMFSourceReader + D3D11。原点の補正・正確なシーク・前後のフレームのキャッシュ）と、Media Foundation で開けない形式のプロキシへの切り替え |
| `src/Split.App` | アプリ本体（WinUI 3、パッケージ化しない・Windows App SDK を同梱。x64 / ARM64） |
| `tests/Split.Core.Tests` | xunit v3。`SpecVectorTests` が共通仕様のベクタ 384 件を 1 件ずつ確かめる |
| `tools/Split.PreviewBench` | プレビュー方式の計測（手順 4。配布物に含めない） |
| `tools/Split.MediaCheck` | 実際の素材での確認（フレームの絵を ffmpeg と比べる。[docs/MEDIA-CHECK.md](docs/MEDIA-CHECK.md)） |
| `tests/Split.Playback.Tests` | フレームサーバー（フレーム番号を書いた合成素材で、正確なシーク・コマ送り・キャッシュ・最新の要求だけ・MKV / WebM / AVI / ProRes） |
| `tests/Split.Media.Tests` | ffmpeg の探し方・引数・無応答の判定・ffprobe の読み取り（純粋な部分）と、ffmpeg の lavfi で作った合成素材での実行（ffmpeg が無ければ飛ばす） |

## ビルドと確認

```powershell
dotnet build SplitWin.slnx                    # 警告はエラー扱い
dotnet test --solution SplitWin.slnx          # 453 件（ベクタ 384 件を含む）
src\Split.App\bin\Debug\net10.0-windows10.0.26100.0\win-x64\Split.exe --smoke-test   # 起動の確認（終了コード 0）
```

起動の確認に失敗したときは `%TEMP%\Split\smoke-test.log` に理由が残る。

確認用に、ファイルを開いて操作の台本を実行し、結果を `%TEMP%\Split\ui-script.log` に書ける（キーやボタンと同じ処理を呼ぶ）:

```powershell
Split.exe 動画.mp4 --ui-script "i,right:45,o,a,right:30,cut,play:1500,save:C:\temp\p.splitproj,tab:project"
```

## 進み具合

| 手順 | 内容 | 状態 |
| --- | --- | --- |
| 1 | WinUI 3 の土台（Mica・48px の帯・空の状態・日英の文字列・起動の確認） | 済 |
| 2 | Split.Core をテスト先行で実装し、共通仕様のベクタ 384 件と照合 | 済 |
| 3 | Split.Media の基盤（ffmpeg の安全な起動・Probe・キーフレームの索引） | 済 |
| 4 | プレビュー方式の実験（MediaPlayerElement / IMFSourceReader） | 済（[docs/PREVIEW-EXPERIMENT.md](docs/PREVIEW-EXPERIMENT.md)） |
| 5 | アプリの外枠（操作・インスペクタ・空の状態・ドラッグ＆ドロップ・ショートカット・.splitproj の保存と Windows のパス） | 済 |
| 6〜9 | タイムライン・書き出し・Windows との連携・配布 | 未 |

動画を開いて、再生・コマ送り・In / Out・クリップの追加・再生ヘッドでのカット・取り消し / やり直し・プロジェクトの保存と読み込みができる。
書き出し・クロップ（手順 7）・タイムラインの作り込み（手順 6）・連続タイムライン（フォルダ）はまだ。

### キーボード

| キー | 動作 |
| --- | --- |
| Space | 再生 / 一時停止（止めると、そのフレームをフレームサーバーで出し直す） |
| ← / →（Shift で 1 秒） | 1 フレーム戻る / 進む |
| Home / End | 先頭 / 最後のフレーム |
| I / O | In / Out（キーフレームに吸着が ON ならキーフレームへ） |
| A | In〜Out をクリップに追加 |
| Ctrl+B | 再生ヘッドの位置でカット |
| Ctrl+Z / Ctrl+Y（Ctrl+Shift+Z） | 取り消す / やり直す |
| Ctrl+O / Ctrl+S / Ctrl+Shift+S | 開く / プロジェクトを保存 / 別名で保存 |

## ffmpeg

同梱しない。利用者に `winget install --id Gyan.FFmpeg -e` で入れてもらう。見つからなければ、起動時にウィンドウの上へ案内（コマンドとコピーのボタン）を出す（書き出しの前の案内は手順 7 で足す）。
探す順は `SPLIT_FFMPEG` / `SPLIT_FFPROBE`（絶対パスのみ）→ winget のリンク → winget のパッケージ（`Gyan.FFmpeg*` / `BtbN.FFmpeg*`、新しい版から）→ PATH（相対パス・カレントディレクトリ・アプリのフォルダは除く）。
