# Split ネイティブ版アーキテクチャ

対象: Apple Silicon（M1 以降）/ macOS 15 以降。Swift 6、SwiftPM。
コードは `SplitMac/` 以下。旧 Python 版のコードは撤去済み（git の履歴、コミット `5e8df66` まで。MIGRATION.md §6）。

---

## 1. 全体構成

```
┌──────────────────────────── SplitApp（実行ファイル）─────────────────────────────┐
│ SwiftUI: App / Commands / Toolbar / Sidebar(クリップ一覧) / Inspector(書き出し)   │
│ AppKit : TimelineView(CALayer) / PreviewView(CAMetalLayer) / D&D / NSOpenPanel    │
│ ViewModel: EditorModel (@MainActor, @Observable) ── 状態は SplitCore の値型       │
└───────────────┬──────────────────────────────┬───────────────────────────────────┘
                │ async/await                  │ CVPixelBuffer
┌───────────────▼──────────────┐  ┌────────────▼─────────────┐
│ SplitMedia                   │  │ SplitRender              │
│  MediaProbe / SampleIndex    │  │  VideoRenderer (Metal)   │
│  FrameServer (actor)         │──▶  MetalVideoView          │
│  PlaybackEngine              │  │  YUV→RGB / EDR / HDR     │
│  ProxyService / Waveform     │  └──────────────────────────┘
│  SceneDetector / Thumbnails  │
│  CacheStore / ExportEngine   │
│  FFmpegTool (限定用途)        │
└───────────────┬──────────────┘
                │ 値型のみ
┌───────────────▼──────────────────────────────────────────────┐
│ SplitCore（Foundation のみ・副作用なし・完全にテスト可能）       │
│  MediaTime / TimeRange / Timecode                             │
│  Project → MediaAsset → Timeline → Clip → SourceRange         │
│  EditState / EditOperation / EditHistory(Undo/Redo)           │
│  CutPlanner / SnapEngine / TimelineViewport / Ruler           │
│  NameTemplate / FileNaming / ExportSelection / ExportPlan     │
│  ProjectDocument(Codable, 旧 .splitproj 読込)                  │
└──────────────────────────────────────────────────────────────┘
```

依存は上から下への一方向のみ。`SplitCore` は AVFoundation に依存しない。
`SplitMedia` は UI を知らない。`SplitRender` は `CVPixelBuffer` を受け取って描くだけ。

### SwiftPM ターゲット

| ターゲット | 種類 | 依存 |
| --- | --- | --- |
| `SplitCore` | library | Foundation |
| `SplitMedia` | library | SplitCore, AVFoundation, VideoToolbox, CoreMedia, CoreVideo, Accelerate, ImageIO |
| `SplitRender` | library | SplitCore, Metal, QuartzCore, CoreVideo |
| `SplitApp` | executable（`Split`） | 上記すべて, SwiftUI, AppKit |
| `split-bench` | executable（開発用、配布物に含めない） | SplitCore, SplitMedia |
| `split-qa` | executable（開発用、配布物に含めない） | SplitCore, SplitMedia, SplitRender |
| `SplitCoreTests` / `SplitMediaTests` / `SplitRenderTests` / `SplitAppTests` | Swift Testing（163 件） | |

外部パッケージへの依存は無い。`Scripts/build_app.sh` は `--product Split` だけをビルドし、`.app` には実行ファイル・`Info.plist`・アイコンだけを入れる。

---

## 2. 時間の表現

- `MediaTime` は **Int64 の flicks**（1 flick = 1/705,600,000 秒）。
  24/25/30/48/50/60/90/120fps、29.97/59.94（1001/30000 等）、44.1k/48k/8k Hz の
  すべての 1 単位が整数で表せる。Int64 で約 4 億年まで表現可能。
- `CMTime` との相互変換: `CMTime(value: flicks, timescale: 705_600_000)`（timescale は Int32 に収まる）。
  任意 timescale の `CMTime` は `CMTimeConvertScale(..., .roundHalfAwayFromZero)` で変換する。
- UI 表示・プロジェクト保存・旧版互換のときだけ秒（Double）に変換する。
- 比較・吸着・境界判定はすべて整数で行い、旧版の `1e-4` 等の許容値を排除する。

---

## 3. 編集モデル（非破壊）

```
Project
 ├─ assets: [MediaAsset]            元ファイル（URL, bookmark, Fingerprint, MediaInfo）
 ├─ timeline: Timeline              assets を順に連結した 1 本の時間軸
 │    └─ parts: [TimelinePart]      (assetID, timelineStart, duration)
 ├─ edit: EditState                 ← Undo/Redo の単位（値型スナップショット）
 │    ├─ clips: [Clip]              (id, range: TimeRange[timeline], name, note, seq, enabled)
 │    ├─ inPoint / outPoint
 │    └─ nextSeq
 └─ exportSettings / viewSettings
```

- Clip は **タイムライン時間の範囲参照** であり、動画データを複製しない。
- `Timeline.sourceRanges(for: TimeRange) -> [SourceRange]` が、連結タイムライン上の範囲を
  元ファイル単位の `SourceRange(assetID, range)` に割り戻す（旧 `Playlist.segments`）。
  書き出し・解析・プロキシはすべてこの割り戻し結果を使う。
- 編集操作は `EditOperation`（enum）として表し、`EditState.apply(_:) -> EditResult` で純粋に適用する。
  UI は操作を送るだけで、状態の更新と履歴記録は `EditorModel` が一元的に行う。
- `EditHistory` は `EditState` のスナップショットを undo/redo スタックに積む（上限 200、
  1 スナップショットは数 KB）。操作には表示名を付け、メニューに「取り消す: カット」のように出す。
  旧版の「カット後にリストを変えると取り消し不能」という制限は無くなる。

### カット計画（旧 `plan_cut` と同一規則）

1. 位置 t を内側に含む登録済みクリップがあれば、その全部を t で分割（[low, high] = 重なりの共通部分）。
2. 無ければ、In/Out（t を含まなければタイムライン全体）のうち、t の前後で最も近いクリップ端に
   挟まれた未登録区間を分割し 2 件追加。
3. 両側に `minClipDuration`（0.05 秒）以上残らなければ不可。
4. 吸着は `[low + min, high - min]` の内側に限定（範囲外の KF へ飛んで別区間を切らない）。

---

## 4. メディアエンジン

### 4.1 MediaProbe
`AVURLAsset` を `load(.tracks, .duration, ...)` で非同期に読み、`MediaInfo`
（寸法・回転・公称/実 fps・VFR 判定・コーデック・ビット深度・色空間（primaries/transfer/matrix）・
HDR 種別・音声 ch/rate）を作る。AVFoundation が開けない形式は `FFmpegTool.probe` に切り替え、
`MediaInfo.requiresTranscodeForPreview = true` を立てる。

### 4.2 SampleIndex（サンプルテーブル）
`AVSampleCursor` で映像トラックを **デコード順に 1 回だけ** 走査し、各サンプルの
PTS / DTS / 長さ / sync フラグ / ファイル内オフセット・サイズを連続配列（SoA）で保持する。
1 時間 60fps = 216,000 サンプルで約 7MB。結果は `CacheStore` に保存し再利用する。
- `keyframes`: sync サンプルの PTS（昇順）→ KF 吸着・無劣化判定
- `syncSample(atOrBefore:)`: 二分探索
- `decodeRun(for pts:)`: 直前の sync からその PTS を表示するのに必要な最小のデコード順サンプル列

### 4.3 FrameServer（actor、ソース 1 本につき 1 つ）

```
 要求 (pts, generation) ──▶ [最新要求スロット] ──▶ デコードループ
                                 ↑ 上書き（古い要求は捨てる）
 デコードループ:
   1. FrameCache を引く → ヒットなら即返す
   2. SampleIndex.decodeRun(pts) を得る
   3. 常駐 VTDecompressionSession が直前に出したフレームから続けられるなら差分だけ投入
   4. サンプルを pread で読み CMSampleBuffer 化 → VTDecompressionSessionDecodeFrame
      （_EnableAsynchronousDecompression、出力は IOSurface/Metal 互換 NV12 or P010）
   5. サンプル投入の合間に generation を確認し、新しい要求が来ていれば中断
   6. 目的 PTS のフレームだけを返し、途中フレームは FrameCache に入れる（前後スクラブ用）
```

- 再生中は `PlaybackEngine` の `VideoPipeline`（専用スレッド）がデコード順に先読みし、表示順へ並べ直して
  小さなリング（4K は 6 枚、それ以下は 12 枚）へ溜める。リングが一杯なら `NSCondition` で待つ（busy wait しない）。
- AVSampleCursor の格納位置が取れない場合は `ReaderDecoder`（AVAssetReader）へフォールバック。
- `FrameCache`: キーは `(sourceKey, pts)`、値は `CVPixelBuffer`。上限はバイト数（既定 512MB、
  RAM の 1/16 を上限）。`DispatchSource.makeMemoryPressureSource` の warning で半分、critical で全解放。

### 4.4 プロキシ
- 対象: 画素数が 1920×1080 を超える素材と、AVFoundation で開けない素材（MKV 等。FFmpeg で作る）。
- 作り方: AVAssetReaderVideoCompositionOutput（GPU で縮小）→ AVAssetWriter（HW エンコード）。720p 以下、
  キーフレーム間隔 0.25 秒以下（切り捨て）、B フレーム無し。SDR は H.264、**HDR は HEVC Main10 で PQ / HLG のまま**
  （停止中＝元ファイルと、再生中＝プロキシで色が変わらないように）。
- **映像が実際にある範囲から作る**: 先頭が空の編集で 0.01 秒から始まる素材（DJI）を 0 秒から作ると、元に無い黒いフレームが入る。
- 表示の切り替え: プロキシができたら同じ時刻のフレームを要求し直す（再生は止めない）。停止中は少し待ってから
  元ファイルのフレームで描き直す（元画質で確認できる）。
- 時間軸は元と同じ（尺を検証し、合わなければ使わない）。解析（KF・波形・書き出し・クロップ座標）は
  プロキシを経由せず常に元ファイルを参照する。

### 4.5 PlaybackEngine
- マスタークロック: `AVSampleBufferRenderSynchronizer`。
  音声は `AVSampleBufferAudioRenderer` に AVAssetReader の PCM を供給（音声が無ければ同期子の時計だけを使う）。
- 映像: ディスプレイリンク（`NSView.displayLink`、macOS 14+）のコールバックで
  `synchronizer.currentTime()` 以下で最新の先読みフレームを選び Metal へ渡す。
  再生していないときはディスプレイリンクを止める（ポーリング無し）。
- シーク: rate 0 → audio renderer flush → 新位置から reader 再構築 → setRate(1, time:)。
- 連結タイムラインは、パートの境界で次パートの reader / デコーダーを事前に準備して継ぎ目を作らない。
- ウィンドウ非表示・最小化（`NSWindow.occlusionState`）では描画を止め、音声は継続。

---

## 5. 描画（SplitRender）

```
VTDecompressionSession ─▶ CVPixelBuffer(IOSurface, NV12/P010)
        ─▶ CVMetalTextureCacheCreateTextureFromImage (ゼロコピー, plane 0: Y, plane 1: CbCr)
        ─▶ フラグメントシェーダ: YCbCr→RGB（行列・レンジ・ビット深度は attachment から）
              SDR: bgra8Unorm。レイヤーの色空間はフレームの属性から CoreVideo が作るもの
                   （BT.709 は kCGColorSpaceCoreMedia709 = AVFoundation と同じ解釈）
              HDR(PQ/HLG): rgba16Float + BT.2100 PQ / HLG の色空間 + wantsExtendedDynamicRangeContent（EDR）
        ─▶ CAMetalLayer drawable（presentsWithTransaction=false、maximumDrawableCount=3）
```

- 描画は **新しいフレームが来たとき・リサイズ・設定変更のときだけ**。静止中の GPU 使用は 0。
- `drawableSize` は `bounds × backingScaleFactor`。アスペクト比を保ったレターボックスを頂点で計算。
- クロップ指定のオーバーレイ（暗幕・枠・ハンドル）は別の CAShapeLayer で描き、動画の再描画を伴わない。
- シェーダは実行時コンパイル（Xcode の `metal` が無い環境向け）。Xcode 環境では `.metallib` を同梱可能。
- `CVMetalTexture` は GPU の完了まで保持する。解放時に元の `CVMetalTextureCache` を参照するため、キャッシュも一緒に
  保持する不変の入れ物（`TextureLease`、let のみ）を完了ハンドラに渡す（テクスチャが先に解放される）。
- 「同じフレームなら描かない」の判定は、受け取ったフレームではなく**実際に描いた**フレームと比べる
  （ウィンドウが見えない間に受け取ったフレームを取りこぼさない）。
- 色変換は Core Image（Apple の基準）と数値で比較して確認している（`split-qa --hdr-check`）。

---

## 6. タイムライン

`TimelineView: NSView`（layer-backed）。**表示範囲の要素だけ**を描き、要素数は画面幅に比例する。

| 層 | 実装 | 更新契機 |
| --- | --- | --- |
| ルーラー・フィルムストリップ・In/Out・ファイル境界・シーン線・クリップ・キーフレーム・波形 | `draw(_:)`（Core Graphics）。キーフレーム・シーンは二分探索で可視範囲だけ取り出し、3pt 未満は間引く。波形はピラミッドから表示幅ぶんの列だけ読んで 2 本のパス（In/Out の内外）にまとめる | 編集状態・解析結果・表示範囲・サイズの変更時だけ |
| 再生ヘッド | 単独の CALayer（暗黙アニメーション無効）の position だけを変える | 再生位置（毎フレーム。本体は描き直さない） |
| カッター線・吸着前の点線・時刻ラベル | 単独の CALayer / CAShapeLayer / CATextLayer | マウス移動 |

`TimelineViewport`（SplitCore）が座標変換・ズーム（最小 0.25 秒、1.25 倍/段、アンカー固定）・
パン・再生ヘッド追従・目盛り刻み選択を担当し、View は描くだけ。

---

## 7. キャッシュ（CacheStore）

```
~/Library/Caches/<bundle id>/
  proxy/<key>.mp4          (上限 20GB)
  waveform/<key>.wave      (上限 512MB)
  index/<key>.sidx         キーフレーム/サンプル索引 (上限 512MB)
  scenes/<key>.json        (上限 64MB)
  thumbs/<key>.thumbs      (上限 2GB)
```

- **キー** = SHA-256(形式版 + 種別パラメータ + 各元ファイルの Fingerprint)。
  `Fingerprint` = 正規化パス + ファイルサイズ + 更新日時(ns) + inode + 先頭/末尾 64KB のハッシュ。
  元ファイルが変われば別キーになり、古いエントリは使われずに LRU で消える。
- 書き込みは一時ファイル → `fsync` → `rename` の原子的置換。作りかけ（`*.partial-*`）は使われない。
  書き込み中の作りかけは記録しておき、中止・終了時に削除する。強制終了で残ったものは起動時に掃除する（10 分以上前のもの）。
- 読み込み時に形式版・ヘッダ・checksum（プロキシは尺と再生可否）を検証し、壊れていれば削除して再生成。
- LRU はファイルの更新日時で管理する（使うたびに更新）。目録ファイルを持たないので目録の破損が起きない。
  種別ごとの上限を超えたら古い順に消し、使用中（`retain` 中）のキーは削除しない。1 日以上前の作りかけも掃除する。
- 明示的な無効化 API（ソース単位 / 種別単位 / 全消去）。

---

## 8. 書き出し

### 8.1 方式の判定（ExportPlanner、純粋関数）

区間ごとに以下を判定し、計画 `ExportPlan` に **実際の方式と実際の開始・終了時刻** を記録する。

| 条件 | 方式 | 表示 |
| --- | --- | --- |
| 再エンコード必須の設定（縮小・クロップ・GIF・音声のみ MP3 など） | 再エンコード | 「再エンコード（理由）」 |
| 無劣化指定 かつ 開始が KF 上 かつ コンテナ互換 | passthrough | 「無劣化（フレーム一致）」 |
| 無劣化指定 かつ 開始が KF 上でない かつ「KF 丸めを許可」 | 直前 KF から passthrough | 「無劣化（開始を −0.xxx 秒 KF へ丸め）」 |
| 無劣化指定 かつ 開始が KF 上でない かつ「正確さ優先」 | 再エンコード | 「再エンコード（開始が KF 外のため）」 |
| 無劣化指定だがコーデック/コンテナ非互換 | 再エンコード | 「再エンコード（コンテナ非互換）」 |

「無劣化」と表示して実際には再エンコードすることは構造上起こらない（表示は計画から生成するため）。
passthrough が実行時に失敗して再エンコードでやり直した場合は、結果に明示的に記録して表示する。

### 8.2 実行（ExportEngine）

区間の並びは `AVMutableComposition` に並べる（データは複製しない。連結タイムラインをまたぐ区間・結合書き出しも同じ）。

| 方式 | 実装 |
| --- | --- |
| 無劣化（MP4/MOV/M4V） | コンポジション → `AVAssetExportSession(Passthrough)`。開始は計画どおりキーフレーム上なので先頭に余分なサンプルは入らない |
| 再エンコード H.264/HEVC | `AVAssetReaderVideoCompositionOutput`（クロップ・縮小を GPU のコンポジターで）→ `AVAssetWriter`（VideoToolbox、HW 必須指定。失敗時のみソフトで 1 回やり直し、結果に記録）。HDR 素材は HEVC Main10 で色情報を保持 |
| 音声のみ AAC / WAV | `AVAssetReaderAudioMixOutput` → `AVAssetWriter`（m4a / wav） |
| GIF | 12fps・幅 480 のコンポジション出力 → `CGImageDestination`（ImageIO） |
| MP3 / WebM / MKV 出力 | AVFoundation で WAV / MOV を作り（方式は計画どおり）、FFmpeg で変換・コンテナ入れ替え |
| AVFoundation で開けない入力 | FFmpeg で区間ごとに切り出し、concat demuxer で連結 |

- 無劣化コピーが実行時に失敗した場合は、指定どおりの範囲で再エンコードしてやり直し、
  `passthroughFallback` イベントと結果の `method` に「無劣化コピーに失敗したため再エンコード」と残す。
- 進捗は `AsyncStream<ExportEvent>`。キャンセルは Task のキャンセルを `CancellationFlag` に移し、サンプルを流す
  ポンプ（dispatch キュー上で動くので `Task.isCancelled` は使えない）が自分で止まってから `AVAssetReader.cancelReading()` と
  `AVAssetWriter.cancelWriting()` を呼ぶ。`cancelReading()` を `copyNextSampleBuffer()` と並行して呼ぶと MediaToolbox の中で
  落ちる（AddressSanitizer で検出した）。作りかけのファイルは消す。
- 保存先の失敗（権限・空き容量・読み取り専用ボリューム）は方式を変えてもやり直さず、そのまま原因を表示する。
  開始前に保存先へ書けるかを確かめる。
- 書き出し中は `ProcessInfo.beginActivity(.idleSystemSleepDisabled)`、Dock タイルに進捗、完了/失敗を `UserNotifications` で通知。
- 出力名は `FileNaming`（テンプレート展開 → 衝突回避 `_1`, `_2`…、同一バッチ内の予約も考慮）。

## 9. 並行性モデル

| 実行場所 | 担当 |
| --- | --- |
| `@MainActor` | UI、`EditorModel`、編集操作の適用、履歴 |
| `actor FrameServer`（ソース毎） | サンプル読み・VT セッション・フレームキャッシュ |
| `PlaybackEngine`（専用シリアルキュー + 同期子） | 先読みデコード・音声供給 |
| `Task.detached(priority: .utility/.background)` | プロキシ・波形・シーン・KF 索引・サムネイル |
| `ExportEngine`（`Task`, `.userInitiated`） | 書き出し |

- UI スレッドでのファイル I/O・デコード・同期待ちは禁止。
- 解析系はすべてキャンセル可能で、文書を閉じる・別のファイルを開くと世代ごと中止する。
- 進捗通知は 4Hz 程度に間引いた `AsyncStream` で受け、UI は `@Observable` の値を更新するだけ。
- Timer によるポーリングは使わない。時間駆動はディスプレイリンク（再生中のみ）と OS のイベントのみ。

---

## 10. UI の更新方針（実測で決めたこと）

- 再生中に毎フレーム変わる値（再生位置）は **SwiftUI の観測対象にしない**。再生ヘッドは `CALayer` の position、
  時刻表示は `CATextLayer` の文字列を直接書き換える。`EditorModel.position` は再生中は時計から読む計算プロパティ。
  （30Hz で `Text` を更新していたときは、ウィンドウ全体のレイアウトが毎フレーム走り再生中の CPU が 48% だった。現在 13%）
- `@Observable` のプロパティに mutating メソッドを呼ぶと、値が変わらなくても変更として通知される。
  `TimelineViewport` は写しで変更し、実際に変わったときだけ書き戻す。
- タイムラインの再描画は、編集状態・解析結果・表示範囲が変わったときだけ（`TimelineRepresentable.updateNSView`）。
- macOS 27 SDK の `@State` はマクロで、Command Line Tools には展開用プラグインが無い。同じ働きの `@ViewState`
  （`State` を包む DynamicProperty）を使う。
- `NSView.layout()` の中で `@Observable` の値を書き換えない（SwiftUI がそのレイアウト中に制約の更新を求め、AppKit が
  例外で止まる）。タイムラインの表示幅は `RunLoop.main.perform` でレイアウトの後に 1 回だけ書く。

## 11. 計測とテスト

- `OSSignposter`（subsystem `app.split`, category Points of Interest）の区間: `decode`（FrameServer のデコード）、
  `proxy`（プロキシ作成）、`scenes`（シーン検出）。Instruments の Points of Interest で見られる（Instruments での確認は未実施）。
  再生中の描画・タイムラインの時間は `SPLIT_PLAYBACK_STATS=1` で測る。
- `split-bench`: 合成素材（4K60 H.264 / 4K60 HEVC / 1080p30 / 連結 3 本）または指定素材で
  seek・scrub・timeline・waveform・proxy の各指標を同一条件で計測し JSON 出力。
- テスト（Swift Testing）: SplitCore はファイル I/O 無しで高速に全観点、SplitMedia は
  テストが合成した素材（AVAssetWriter 生成: H.264/HEVC/4K/60fps/VFR/音声あり/無し）で実デコード・実書き出しを検証。
- `Split --selftest [動画]`: 環境（GPU 名・HW デコード/エンコード可否・FFmpeg 有無）と
  プロキシ・波形・シーン・書き出しまでを GUI 無しで点検。

### 検証用の道具（配布物には含めない）

| 道具 | 内容 |
| --- | --- |
| `split-qa 動画…` | 実素材の検証: 初回表示・シーク・コマ送り・高速スクラブの時間、デコード結果と AVFoundation の厳密デコードの一致、プロキシの時間軸と HDR 種別、再生、書き出し 3 方式の判定と出力ファイルの再解析（圧縮サンプルのバイト一致・先頭フレーム・尺・コーデック・HDR） |
| `split-qa --concat 動画…` | 連続撮影の分割ファイルの継ぎ目をまたぐ無劣化書き出し |
| `split-qa --hdr-check 動画…` | 表示経路の色変換を Core Image と数値で比較 |
| `SPLIT_PLAYBACK_STATS=1` | 再生中の表示フレーム数・飛ばした枚数・メインスレッドの処理時間・時計との遅れを 1 秒ごとに出力 |
| サニタイザー | `swift build -Xswiftc -sanitize=address|thread` のアプリを UI から酷使する（REBUILD_PLAN.md §6.1） |

## 12. UI 層（見た目・表示言語・書き出しの後）

### 12.0 画面の構成（UI 2.0）

- `ContentView`: 上段に「プレビュー（主役） | 右のインスペクタ」、その下にウィンドウ幅いっぱいの再生コントロール・
  タイムライン・ステータス。プレビューの左には何も置かない（以前の左のクリップ一覧のサイドバーは廃止）。
- インスペクタ（`InspectorPanel`）はタブ `InspectorTab`（クリップ・書き出し・クロップ・プロジェクト）で中身を切り替える。
  中身は既存のビュー（`ClipListView`・`ExportInspector`）と、クロップ・プロジェクトの小さなビュー。開いているタブは
  `UserDefaults` に保存する。幅はウィンドウの 27%（300〜400pt）で、最小のウィンドウ（960pt）でもプレビューに 420pt 以上残す。
- 書き出しボタンの有効 / 無効は `EditorModel.canStartExport`（動画あり・書き出し中でない・キーフレームの解析済み）に
  まとめ、ツールバー・書き出しタブ・メニューで同じ条件を使う。
- Liquid Glass（macOS 26 以降）は操作の層だけ: ツールバーとインスペクタのタブ（標準の部品。タブは分段コントロール）・書き出しボタン・In / Out と追加のボタン・
  プレビューの上の小さな操作。映像とタイムラインはコンテンツの層として使わない。macOS 15 では標準のボタンと material。

### 12.1 見た目の定義（`SplitApp/Design.swift`）

| 定義 | 内容 |
| --- | --- |
| `Typography` | 大見出し（22pt）・見出し（15pt）・区分見出し（11pt）・本文（13pt）・補足（11pt）・注記（10pt）・ボタン・時刻（SF Mono 13pt）・数値（SF Mono 11pt）・技術情報（SF Mono 11pt）。本文は SF Pro で、日本語はシステムがヒラギノ系に切り替える |
| `AppKitTypography` | タイムライン・時刻表示（AppKit）の同じ階層の `NSFont` |
| `Spacing` / `Radius` | 余白 2〜28pt、角丸 4 / 8 / 12pt |
| `Palette` | 意味のある色。In 緑・Out 橙・シーン紫・クリップ黄（対象外は灰）・再生ヘッド赤・カッターピンク・選択はアクセント色・成功 / 警告 / 失敗。タイムライン（AppKit）と SwiftUI で同じ対応 |
| ウィンドウの背景 | 不透明（システムの標準）。ウィンドウ全体を半透明にする `containerBackground(.ultraThinMaterial, for: .window)` を試したが、ライトモードで波形や対象外のクリップ・インスペクタの文字のコントラストが落ち、デスクトップの内容で見え方が変わるため採用しない |
| 部品 | `SectionHeader`・`StatusBadge`・`EmptyStateView`・`SheetLayout`・`prominentButton()`（macOS 26 以降は Liquid Glass の強調、それより前は従来の強調） |

色はシステムの意味色を基本にしてライト / ダークの両方で読めるようにし、黒いプレビューの上に出す案内は常に暗い配色で描く。

### 12.2 表示言語

- Foundation 標準の `Localizable.strings`。キーは日本語の原文。開発地域は `en`（日本語・英語以外の環境では英語）。
- SwiftUI のリテラルは `LocalizedStringKey` として表を引く。それ以外は `L10n.tr`（SplitCore。`Bundle.main` の表を引いて
  `String(format:)` で埋める）。テストの実行ファイルには表が無いので、Core / Media の出力は常に原文になり、既存のテストに影響しない。
- 保存する列挙値（`EditMode`・`ExportSettings.*` など、rawValue が日本語）は値を変えず、表示のときに `displayName` で訳す。
- 書き出しの「保存先に書けない」の判定は文言に頼らず、専用の `ExportEngine.Failure.destination` で行う（言語によって判定が変わらない）。
- 言語の選択はアプリ単位の `AppleLanguages`。反映は再起動（メニュー・標準パネル・`NSAlert` を含めて一度に切り替えるため）。
  再起動は `NSWorkspace` で新しいインスタンスを起動し、開いているプロジェクト（無ければ動画）を渡してから終了する。

### 12.3 書き出し方式の見通し（インスペクタ）

`EditorModel.exportPreview()` が「書き出せない（理由）」「キーフレームの解析中」「方式の一覧」のどれかを返す。
キーフレームは読み込みの後に非同期で揃う（`MediaDocument.prepareOriginals`）ので、観測される `keyframesReady` で
「まだ解析中（空）」と「解析したが情報が無い（空）」を区別する。見通しはこの状態と文書の版数を読むので、解析が終わると
インスペクタが描き直されて方式が更新される（時間で描き直すことはしない）。解析が終わる前は書き出しを始めない。

### 12.4 書き出しの後と中止

- 完了画面（`ExportResultSheet`）は成功・失敗のとき出し、中止のときは出さない。成功したファイルがあれば
  「共有…」（SwiftUI `ShareLink`。macOS 標準の共有メニューで、AirDrop などは環境に応じて出る）と「Finder で表示」
  （`NSWorkspace.activateFileViewerSelecting`）を出す。共有メニューは押したときだけ開く。サンドボックスではないので
  追加の entitlement は不要。
- 中止は書き出しの受け手のタスクを止める。`AsyncStream` は受け手が止まった時点で終わり完了の知らせは届かないので、
  `EditorModel` がループを抜けた後に中止として状態を戻す（エンジンは中止を受けて作りかけのファイルを消してから終わる）。

### 12.5 プロジェクトの保存先

`projectURL`（⌘S の上書き先）はプロジェクトを開いたとき・別名で保存したときに決まり、プロジェクト以外（動画・フォルダ）を
開いたときに外れる（次の ⌘S は保存パネルを出す）。

## 13. 外部入力の扱い（安全性）

| 入力 | 方針 |
| --- | --- |
| FFmpeg / ffprobe の起動 | `Process` で直接起動（シェルを介さない）。実行ファイルは絶対パスの通常ファイルだけ（`SPLIT_FFMPEG` / `SPLIT_FFPROBE` / PATH の相対パスや `.` は無視）。名前は `ffmpeg` / `ffprobe` のみ |
| FFmpeg へ渡すパス | `FFmpegTool.fileArgument`（`file:` 付き）と `inputArguments`（`-protocol_whitelist file`）。`-` で始まる名前・`http:` などのプロトコル名・細工した素材内の HLS / concat 参照からネットワークを開かせない |
| concat demuxer の一覧 | 自分で作った一時ファイルのみ。`'` はエスケープし、改行を含むパスは拒む |
| `.splitproj`（旧 Python 版を含む） | 通常のファイルだけを読む（フォルダ・名前付きパイプは中身を読む前に断る）。32MB を超えるものは読まない。保存先 `output_dir` は実在する絶対パスのフォルダだけ（無ければ元の動画と同じフォルダ）で、元の動画のフォルダ以外なら**最初の書き出しの前に場所を見せて確かめる**（リンクは指す先で見せる。確かめるまで書き出さない）。時刻は ±100 年、通し番号は 10 億まで、名前・メモは 1000 文字まで（範囲外の時刻は読まず、真偽値は数として読まない）。`format` が整数でなければ不正とする。開いた後、動画の外を指すクリップは動画の長さに詰め、短くなりすぎたものは除いて知らせる。`overwrite`（上書き）とエンコーダーの選択は保存しないので、受け取ったプロジェクトで上書きが有効になることは無い。相対パスはカレントディレクトリでなくプロジェクトのフォルダから解決。切り抜きは 0〜1 の範囲内のみ（巨大値は Int 変換で落ちるため）。名前テンプレートは 1024 文字まで、書式の幅・精度は 255 まで |
| キャッシュ | キーは 64 桁の 16 進のみをファイル名に使い、それ以外は SHA-256 にする（フォルダの外を指せない）。フォルダは 0700。`SPLIT_CACHE_DIR` は絶対パスのみ |
| 書き出し先 | 書き出し前の削除・中止時の後始末はファイルだけを消す（同名のフォルダは消さない）。ファイル名はテンプレートの展開後に `FileNameSanitizer` で `/` などを除く（加えて NFC にそろえ、文字の向きを変える制御文字・ゼロ幅の文字を除き、UTF-8 で 200 バイトに収め、Windows の予約名を避ける）。同じバッチの名前の衝突は大文字・小文字と正規化の違いを無視して比べ、`_999` まで埋まっても上書きしない |
| 時刻の計算 | `MediaTime` の演算・CMTime との変換は Int64 をあふれるときに上限・下限に止める（素材やプロジェクトの巨大な値で落ちない）。timescale が 0 以下の CMTime は 0。fps は 0.01〜10000 の範囲だけ受け付ける。入力欄のタイムコードは全角も受け付け、時は 6 桁まで |
| 素材の情報 | 寸法は 0〜65536 に収め、NaN・無限大は 0（AVFoundation・ffprobe とも）。回転角が求まらなければ 0 |
