# SplitWin（Windows 版）

Split の Windows ネイティブ版（WinUI 3 / .NET 10）。macOS 版（`../SplitMac`）と同じ編集モデルを
`../spec/SPEC-CORE.md` に沿って実装し、同じベクタ（`../spec/vectors`）で一致を確かめる。

## 構成

| プロジェクト | 内容 |
| --- | --- |
| `src/Split.Core` | 編集モデル（net10.0、BCL だけ）: 時刻・タイムコード・ファイル名・テンプレート・カット・吸着・タイムライン・書き出し方式・プロジェクトの読み込み |
| `src/Split.Media` | メディアの基盤（net10.0-windows）: ffmpeg / ffprobe を探す・Job Object に入れて安全に起動・素材の情報・キーフレームの索引 |
| `src/Split.App` | アプリ本体（WinUI 3、パッケージ化しない・Windows App SDK を同梱。x64 / ARM64） |
| `tests/Split.Core.Tests` | xunit v3。`SpecVectorTests` が共通仕様のベクタ 384 件を 1 件ずつ確かめる |
| `tools/Split.PreviewBench` | プレビュー方式の計測（手順 4。配布物に含めない） |
| `tests/Split.Media.Tests` | ffmpeg の探し方・引数・無応答の判定・ffprobe の読み取り（純粋な部分）と、ffmpeg の lavfi で作った合成素材での実行（ffmpeg が無ければ飛ばす） |

## ビルドと確認

```powershell
dotnet build SplitWin.slnx                    # 警告はエラー扱い
dotnet test --solution SplitWin.slnx          # 409 件（ベクタ 384 件・Core 2 件・Media 23 件）
src\Split.App\bin\Debug\net10.0-windows10.0.26100.0\win-x64\Split.exe --smoke-test   # 起動の確認（終了コード 0）
```

起動の確認に失敗したときは `%TEMP%\Split\smoke-test.log` に理由が残る。

## 進み具合

| 手順 | 内容 | 状態 |
| --- | --- | --- |
| 1 | WinUI 3 の土台（Mica・48px の帯・空の状態・日英の文字列・起動の確認） | 済 |
| 2 | Split.Core をテスト先行で実装し、共通仕様のベクタ 384 件と照合 | 済 |
| 3 | Split.Media の基盤（ffmpeg の安全な起動・Probe・キーフレームの索引） | 済 |
| 4 | プレビュー方式の実験（MediaPlayerElement / IMFSourceReader） | 済（[docs/PREVIEW-EXPERIMENT.md](docs/PREVIEW-EXPERIMENT.md)） |
| 5 | アプリの外枠（操作・インスペクタ・ドラッグ＆ドロップ・ショートカット） | 未 |
| 6〜9 | タイムライン・書き出し・Windows との連携・配布 | 未 |

まだ動画は開けない（手順 3 以降）。プロジェクトの書き出し（§7.1）とパスの扱い（§7.3）は手順 5 で足す。

## ffmpeg

同梱しない。利用者に `winget install --id Gyan.FFmpeg -e` で入れてもらう。見つからなければ、起動時にウィンドウの上へ案内（コマンドとコピーのボタン）を出す（書き出しの前の案内は手順 7 で足す）。
探す順は `SPLIT_FFMPEG` / `SPLIT_FFPROBE`（絶対パスのみ）→ winget のリンク → winget のパッケージ（`Gyan.FFmpeg*` / `BtbN.FFmpeg*`、新しい版から）→ PATH（相対パス・カレントディレクトリ・アプリのフォルダは除く）。
