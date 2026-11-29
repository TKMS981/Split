# feature/hardening: Mac での確認項目

このブランチの変更は Windows 機で書いたもので、**コンパイルもテストの実行もしていない**。
Mac で次の順に確かめ、終わった項目に印を付ける。全部通ったらこのファイルは消してよい。

コミット:

1. `SplitCore: harden time math, ...`: 境界値・異常系のテストと計算・読み込みの修正
2. `SplitApp: distill the open-to-export path ...`: UI の distill / clarify / harden
3. `Security: confirm project output folder ...`: 受け取ったプロジェクトの保存先の確認と、素材の数値の検査

## 1. ビルドとテスト

```sh
cd SplitMac
swift build                 # まずコンパイルが通るか
Scripts/test.sh             # 全テスト（既存 163 件 + 追加分）
```

- [ ] `swift build` が警告の増加なく通る
- [ ] `SpecVectorTests` が通る。合わない件があれば、出力の `ファイル名#番号` を `spec/vectors` で見て、Swift と `spec/tools/reference.py` のどちらが `spec/SPEC-CORE.md` に合っているかを確かめる（参照実装の誤りならベクタを作り直す）
- [ ] `Scripts/test.sh` がすべて通る。追加したテストは次の 3 つ
  - `Tests/SplitCoreTests/EdgeCaseTests.swift`（7 スイート: 時間の計算・タイムコード・ファイル名・出力ファイル名の衝突・編集状態とカット・プロジェクトファイル）
  - `Tests/SplitAppTests/ProjectSafetyTests.swift`（受け取ったプロジェクト）
  - `Tests/SplitCoreTests/SpecVectorTests.swift`（共通仕様のベクタ `spec/vectors/*.json` 384 件。Windows 版も同じファイルで確かめる）
  - `LocalizationTests` は既存のまま。新しい日本語の文言はすべて `en.lproj` に足してある（同じ規則のスクリプトで確認済み）

### コンパイルで引っかかるおそれがある箇所（Windows では確かめられなかった）

| 箇所 | 内容 | 通らなかったときの直し方 |
| --- | --- | --- |
| `SplitCore/MediaTime.swift` | `Int128`（Swift 6 の標準ライブラリ。macOS 15 以降。Package の下限は macOS 15） | `multipliedFullWidth` / `dividingFullWidth` と、あふれの事前判定に戻す |
| `SplitCore/MediaTime.swift` | `Int128.multipliedReportingOverflow(by:)`、`Int128.magnitude`（`UInt128`） | 同上 |
| `SplitApp/ContentView.swift` `TimecodeField` | `AccessibilityNotification.Announcement(message).post()`（macOS 14 以降） | `NSAccessibility.post(element: NSApp.mainWindow as Any, notification: .announcementRequested, userInfo: [.announcement: message])` |
| `SplitApp/ContentView.swift` `StatusBar` | ViewBuilder の中の `let visible = ...` | `body` の先頭（`return` の前）へ出す |
| `SplitApp/SidePanels.swift` `ExportInspector` | `Form` の中の `switch preview`（`case .unavailable: EmptyView()`） | `if case` に書き換える |
| `SplitApp/Design.swift` `EmptyStateView` | memberwise init に `verbatimMessage` を追加（既定値 nil） | 明示的な `init` を書く |
| `Tests/SplitCoreTests/SpecVectorTests.swift` | `catch .unknownVariable(let name)`（型付きの throws）、`ExportSettings.PixelRect` の memberwise init（`@testable` で見える想定） | `catch let failure as NameTemplate.Failure` に書き換える / 値を比べる形にする |
| `Tests/SplitCoreTests/EdgeCaseTests.swift` | `mkfifo`（Darwin。Foundation 経由で見える想定） | `import Darwin` を足す |

## 2. 動作の確認（実際の画面で）

### 入力の誤り
- [ ] In / Out の時刻欄に `abc` を打って Return → 枠が赤くなり、ビープが鳴り、ツールチップに「時刻として読めません。例: …」。打った文字は残る
- [ ] そのまま 1 文字消す → 赤い枠が消える
- [ ] 誤った値のまま別の場所をクリック → 元の値に戻り、赤い枠も消える
- [ ] `9999999:00:00` → 「時間が長すぎます（999999 時間まで）。」。アプリは落ちない（修正前は落ちた）
- [ ] 全角で `１：３０` → 1 分 30 秒として入る
- [ ] 動画より長い時刻（例: `99:00:00`）→ 動画の終わりに収まる
- [ ] VoiceOver を有効にして誤った値で確定 → 理由が読み上げられる
- [ ] 一括リネームのシートで `{oops}` を打つ → 「名前を付け直す」が押せない

### 空の状態・開けなかったとき
- [ ] 起動直後のプレビュー: 見出し「動画をここへドロップ」、説明 1 行、「動画を開く…」「フォルダを開く…」
- [ ] 動画の入っていないフォルダをドロップ → プレビューに「開けませんでした」と理由、開くボタン。ステータスバーには同じ文を出さない
- [ ] 壊れたファイル（例: 中身が空の `.mp4`）を開く → 同上
- [ ] 存在しない `.splitproj`（最近使った項目から消えたものなど）を開く → 同上
- [ ] 続けて正しい動画を開く → エラーの表示が消える
- [ ] 動画が無いときの「書き出し」タブ: 空の状態だけが出て、設定の一覧は出ない
- [ ] 動画が無いときの「クリップ」タブ: 「動画が開かれていません」
- [ ] 動画はあってクリップが無いとき: 「クリップはまだありません」と追加の手順

### 書き出しまでの動線
- [ ] 単一モードで In / Out を決める前: 書き出しボタンが押せず、ボタンのすぐ上に「In/Out を指定してください。」
- [ ] 複数一括ですべてのチェックを外す → ボタンの上に理由、ボタンは押せない。「書き出し方式の見通し」の区分は出ない
- [ ] キーフレームの解析中: 見通しの区分に「キーフレームを解析中…」、ボタンは押せない
- [ ] ツールバーの「キーフレームに吸着」: 表示が「アイコンとテキスト」の設定でもツールバーが窮屈にならない（ラベルが長くなった）
- [ ] 英語表示（設定 › 言語 › English）でも上の各文言が切れずに読める（特にボタンの上の理由と空の状態）

### 受け取ったプロジェクト（C6）
- [ ] 別の Mac（または別のフォルダ）を保存先にしたプロジェクトを開く → 書き出しタブの保存先の下に「プロジェクトに保存されていた場所です。…」
- [ ] 書き出しを押す → 「プロジェクトに保存されていた場所に書き出しますか？」と、場所のフルパス
  - [ ] 「この場所に書き出す」→ 書き出しが始まり、以後は聞かれない
  - [ ] 「別の場所を選ぶ…」→ パネルが元の動画のフォルダで開き、選ぶと続けて書き出す。パネルのボタンは「このフォルダに保存」
  - [ ] 「キャンセル」→ 何も書き出さず、次の書き出しでまた聞かれる
- [ ] 保存先が元の動画と同じフォルダのプロジェクト → 聞かれない
- [ ] 長い GIF の確認と重なるとき: 先に保存先、次に GIF の確認が出る
- [ ] 保存先がシンボリックリンクのとき → 確認にはリンクの指す先が出る

### プロジェクトの読み込み
- [ ] 2 秒の動画に、10〜20 秒のクリップを含むプロジェクトを開く → そのクリップは除かれ、ステータスバーに「動画の長さに合わないクリップを調整しました（除外 1 件・短縮 0 件）。…」、タイトルに「編集済み」
- [ ] 名前付きパイプを `.splitproj` として開く（`mkfifo /tmp/p.splitproj` → 開く）→ 止まらずに「プロジェクトとして開けるのは通常のファイルだけです…」
- [ ] 動画ファイルの拡張子を `.splitproj` に変えて開く → 32MB を超えていれば「プロジェクトファイルが大きすぎます…」

### ファイル名
- [ ] クリップに `Opening` と `opening` と名前を付けて一括で書き出す → `Opening.mp4` と `opening_1.mp4` の 2 本（修正前は後の 1 本が前の 1 本を上書きした）
- [ ] 日本語 200 文字の名前のクリップを書き出す → 書き出せる（名前は 66 文字に切られる）
- [ ] 名前に `CON` → `CON_.mp4`

## 3. 確かめていないこと（必要なら別途）

- 実機での表示（ライト / ダーク、macOS 15 と 26 以降の Liquid Glass）。コードの変更は既存の部品（`EmptyStateView`・`Label`・標準の alert）だけで、新しい見た目は足していない
- `split-qa` での実素材の検証（計算の変更は丸め方を含めて従来と同じ値になるはずだが、テスト以外では確かめていない）
