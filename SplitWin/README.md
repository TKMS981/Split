# SplitWin（Windows 版）

Split の Windows ネイティブ版（WinUI 3 / .NET 10）。macOS 版（`../SplitMac`）と同じ編集モデルを
`../spec/SPEC-CORE.md` に沿って実装し、同じベクタ（`../spec/vectors`）で一致を確かめる。

## 構成

| プロジェクト | 内容 |
| --- | --- |
| `src/Split.Core` | 編集モデル（net10.0、BCL だけ）: 時刻・タイムコード・ファイル名・テンプレート・カット・吸着・タイムライン・書き出し方式・プロジェクトの読み込み |
| `src/Split.App` | アプリ本体（WinUI 3、パッケージ化しない・Windows App SDK を同梱。x64 / ARM64） |
| `tests/Split.Core.Tests` | xunit v3。`SpecVectorTests` が共通仕様のベクタ 384 件を 1 件ずつ確かめる |

## ビルドと確認

```powershell
dotnet build SplitWin.slnx                    # 警告はエラー扱い
dotnet test --solution SplitWin.slnx          # 386 件（ベクタ 384 件 + 件数・ファイルの確認）
src\Split.App\bin\Debug\net10.0-windows10.0.26100.0\win-x64\Split.exe --smoke-test   # 起動の確認（終了コード 0）
```

起動の確認に失敗したときは `%TEMP%\Split\smoke-test.log` に理由が残る。

## 進み具合

| 手順 | 内容 | 状態 |
| --- | --- | --- |
| 1 | WinUI 3 の土台（Mica・48px の帯・空の状態・日英の文字列・起動の確認） | 済 |
| 2 | Split.Core をテスト先行で実装し、共通仕様のベクタ 384 件と照合 | 済 |
| 3 | Split.Media の基盤（ffmpeg の安全な起動・Probe・キーフレームの索引） | 未 |
| 4 | プレビュー方式の実験（MediaPlayerElement / IMFSourceReader） | 未 |
| 5 | アプリの外枠（操作・インスペクタ・ドラッグ＆ドロップ・ショートカット） | 未 |
| 6〜9 | タイムライン・書き出し・Windows との連携・配布 | 未 |

まだ動画は開けない（手順 3 以降）。プロジェクトの書き出し（§7.1）とパスの扱い（§7.3）は手順 5 で足す。
