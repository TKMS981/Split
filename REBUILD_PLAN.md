# Split 再開発計画（Apple Silicon macOS ネイティブ）

本書は既存 Python 版 Split（`split_app/`, 約 17,600 行。リリース準備で撤去済み、git の履歴に残る）を解析した結果と、
Swift による全面再設計・再実装の段階計画をまとめる。
設計の詳細は `ARCHITECTURE.md`、旧版からの対応関係は `MIGRATION.md` を参照。

---

## 1. 既存実装の解析結果

### 1.1 構成と規模

| モジュール | 行数 | 役割 | 新実装での扱い |
| --- | ---: | --- | --- |
| `ui/app.py` | 3925 | メインウィンドウ・メニュー・ショートカット・全機能の結線 | SwiftUI + AppKit で再設計（責務を ViewModel / Command に分割） |
| `ffmpeg_tools.py` | 1394 | ffmpeg/ffprobe 探索・probe・コマンド生成・HW エンコーダー検出 | AVFoundation/VideoToolbox に置換。FFmpeg は MP3/WebM/MKV/AVI 等に限定 |
| `ui/timeline.py` | 1135 | Tk Canvas のタイムライン（ズーム・波形・KF・シーン・カッター） | AppKit `NSView` + Core Animation。表示範囲だけを描く |
| `video_source.py` | 939 | OpenCV / ffmpeg パイプからのフレーム供給 | `FrameServer`（サンプルテーブル直読み + VTDecompressionSession） |
| `player.py` | 819 | デコードスレッド・A/V 同期・差分描画 | `PlaybackEngine`（AVSampleBufferRenderSynchronizer をマスタークロックに） |
| `exporter.py` | 681 | 書き出し（区間単位・結合・GPU→CPU フォールバック） | `ExportEngine`（AVAssetReader/Writer の passthrough / HW 再エンコード） |
| `analysis.py` | 673 | キーフレーム・サムネイル・シーン検出 | `KeyframeIndex` / `ThumbnailService` / `SceneDetector`（Accelerate） |
| `audio.py` | 629 | ffmpeg→miniaudio の音声プレビュー・フェード | `AVSampleBufferAudioRenderer`（OS がフェード無しで正確に同期） |
| `waveform.py` | 577 | 波形ピラミッド（5ms・4 本ずつ・numpy） | `WaveformPyramid`（同アルゴリズム、vDSP、バイナリキャッシュ） |
| `config.py` | 556 | 定数・設定・自己修復 | `Settings`（UserDefaults + Codable）・`Constants` |
| `playlist.py` | 405 | 複数ファイルの連続タイムライン（concat） | `Timeline`（複数 `MediaAsset` の連結を一次的にモデル化） |
| `clips.py` | 432 | Clip・ClipList・カット計画・命名テンプレート | `SplitCore`（値型・Undo 対応）に移植しつつ再設計 |
| `project.py` | 259 | `.splitproj` 保存/読込 | `ProjectDocument`（Codable JSON、旧形式の読込に対応） |
| `proxy.py` | 246 | 720p プロキシ・LRU 20GB | `ProxyService`（VT HW デコード→縮小→HW エンコード）+ `CacheStore` |
| その他 | ~1,400 | watchdog・single instance・power・notifier・taskbar・logger | macOS 標準機能へ置換（後述） |

### 1.2 仕様・挙動として維持すべき点（抜粋）

- **プロキシはプレビュー専用**。音声・キーフレーム・波形・クロップ座標・書き出しの基準は常に元ファイル。
  プロキシ尺が元と ±max(1s, 1%) を超えてずれたら破棄。
- プロキシ生成条件: 画素数 > 1920×1080。出力 ≤1280×720、GOP 0.25 秒、B フレーム無し。キャッシュ上限 20GB、LRU。
- 波形ピラミッド: 最下段 200 本/秒（5ms）、1 段ごとに 4 本の最大値、最上段 ≤2048 本、値は UInt8。
  `level_for(sec/列)` は対数 1 回、`columns()` は表示列数のみに比例。途中経過は確定本数だけ伸ばす。
- タイムライン: 最小表示幅 0.25 秒、ズーム 1.25 倍/段、アンカー位置固定、パン、再生ヘッド追従（ページ送り）。
  シーン線は 6px 以内でクリック吸着。キーフレームは 3px 未満の密集を間引く。
- カッター: `plan_cut` の規則（登録済みクリップ内なら全重複クリップを分割、外なら In/Out（含まなければ全体）のうち
  隣接クリップに挟まれた未登録区間を分割して 2 件追加）。両側 0.05 秒未満は不可。
  KF 吸着は「分割対象区間の内側」かつ ±5 秒以内に限定。シーン線吸着時は KF 吸着しない。
  単一モードでカットすると複数一括モードへ自動移行。取り消しは最大 50 回。
- クリップ: name / note / seq（追加順）/ enabled。分割時は name・note・enabled を両方へ継承、後半は新しい seq。
- 書き出し対象: 有効なクリップのみ（選択中・In/Out 範囲のスコープあり）。`{index}` は一覧の番号のまま。
- 命名テンプレート: `{stem} {index} {start_tc} {end_tc} {duration} {name} {note} {date} {time}`、`{index:02d}` 書式。
  不正テンプレートは既定 `{stem}_{index:02d}` にフォールバック。重複は `_1`, `_2`… を付与（同一バッチ内も考慮）。
- 結合書き出しは `_merged` 接尾辞、範囲は書き出す対象クリップのみから決定。
- 連続タイムライン（フォルダ）: 書き出しは元ファイル単位の区間へ割り戻す（ファイルをまたいでも無劣化可）。
- 出力: 映像+音声 / 映像のみ / 音声のみ（MP3・AAC・WAV）、元の解像度 / 720p / 480p / GIF（12fps・幅 480）、
  クロップ（割合で保持、偶数丸め、再エンコード必須）。
- シーン検出: 閾値 0.4、0.5 秒未満の近接はまとめる、先頭・末尾付近は除外。`[` `]` 移動、Shift+S でクリップ化。

### 1.3 旧版の構造的な限界（作り直す理由）

1. **フレームが CPU を往復する**: ffmpeg/OpenCV → NumPy → PIL → Tk PhotoImage。
   差分描画や縮小方法の切替は、この往復のコストを減らすための回避策だった。
   新版は `CVPixelBuffer(IOSurface)` → `MTLTexture` のゼロコピーで、回避策そのものが不要。
2. **シークのたびにプロセス/デコーダーを作り直す**（ffmpeg 再起動・OpenCV の set）。
   新版は常駐 `VTDecompressionSession` にサンプルを直接投入する。
3. **ポーリングループ**（3ms/40ms の `after()`、キュー `poll_event()`）。
   新版はディスプレイリンク + async/await のイベント駆動。
4. **時間を float 秒で保持**。フレーム境界の比較に誤差許容（1e-4 等）が散在。
   新版は整数の flicks（1/705,600,000 秒）で、29.97/59.94/音声レートも厳密に表現。
5. **「無劣化カット」が実際には直前キーフレームへ丸めていた**（`-ss` + `-c copy`）。
   新版は計画段階で「完全一致の無劣化 / キーフレームへ丸めた無劣化 / 再エンコード」を判定し、
   UI とログに実際の方式と実際の開始位置を表示する。
6. Undo はカット専用で、カット後にリストを触ると履歴が消える。
   新版は編集状態全体を値型スナップショットで持ち、全操作を Undo/Redo できる。

---

## 2. 開発環境の制約（本マシン）

- Apple M5 / macOS 27.0.1 / **Command Line Tools のみ（Xcode.app 未インストール）**、Swift 6.4。
- そのため `xcodebuild` は現時点で実行できない。ビルドは **Swift Package Manager** を正とする:
  - `swift build` / `swift test` / `swift run split-bench`
  - `.app` / `.dmg` は `SplitMac/Scripts/build_app.sh` が SwiftPM の成果物から組み立てる（ad-hoc 署名）。
- Xcode を導入すれば、同じ `Package.swift` を Xcode で開き `xcodebuild -scheme Split build/test` が使える。
  `xcodebuild archive` と notarization 用には `SplitMac/project.yml`（XcodeGen）からアプリプロジェクトを生成する手順を用意する（フェーズ 7）。
- Metal シェーダーは Xcode の `metal` コンパイラが無いため、**実行時に `makeLibrary(source:)` でコンパイル**する
  （初回のみ数 ms。Xcode 導入後は `.metallib` 事前コンパイルへ切替可能な構造にする）。
- Instruments も Xcode 同梱のため現時点では使えない。代替として `os_signpost` を全主要経路に入れておき、
  `split-bench` で同一条件の数値計測を行う。Xcode 導入後に Instruments（Time Profiler / Allocations / Metal System Trace / Energy）で同じ signpost を確認する。

---

## 3. 段階計画

各フェーズの完了条件は **Build 成功 → Test 全通過 → Benchmark 記録 → 問題修正** の 4 点。
常に `swift build && swift test` が通る状態を保つ。

### フェーズ 0: 解析と設計（本書・ARCHITECTURE.md・MIGRATION.md）

### フェーズ 1: SplitCore（純粋な編集モデル）
- `MediaTime`（flicks）/ `TimeRange` / タイムコード整形・解析
- `Project → MediaAsset → Timeline → Clip → SourceRange` のデータモデル
- 編集操作（追加・削除・移動・分割・カット計画・有効/無効・名前・メモ・並べ替え・一括リネーム）
- `EditHistory`（値型スナップショット、Undo/Redo、上限）
- `SnapEngine`（KF・シーン・In/Out・クリップ端、範囲制約付き）
- `TimelineViewport`（ズーム・パン・座標変換・目盛り選択・追従）
- 命名テンプレート・ファイル名衝突回避・書き出し対象選択・書き出し計画（区間割り戻し）
- `ProjectDocument`（Codable、旧 `.splitproj` 読込）
- テスト: 旧 `test_cut` / `test_export_scope` / `test_timeline_zoom` の全観点 + Undo/Redo + 時間変換

### フェーズ 2: SplitMedia 基盤
- `MediaProbe`（AVURLAsset の非同期ロード、トラック・fps・色空間・HDR・VFR 判定）
- `SampleIndex`（AVSampleCursor でサンプルテーブルを走査: PTS/DTS/sync/格納位置）→ `KeyframeIndex`
- `CacheStore`（種類別 LRU・容量上限・フィンガープリント・破損検出・原子的書き込み）
- テスト用メディア生成器（AVAssetWriter で H.264/HEVC/4K/60fps/VFR/音声あり を合成）

### フェーズ 3: デコード / フレーム供給
- `FrameServer`: サンプル直読み（pread）+ 常駐 `VTDecompressionSession`（HW）、最新要求優先・キャンセル
- `FrameCache`（バイト上限 LRU、メモリプレッシャー連動）
- AVAssetReader フォールバック経路
- ベンチ: 単発シーク / 連続スクラブ / 連結タイムラインシーク（旧 309→47ms / 2363→54ms と同条件で比較）

### フェーズ 4: 解析サービス
- `WaveformPyramid` + `WaveformBuilder`（AVAssetReader LPCM 8kHz mono + vDSP）
- `ProxyService`（VT デコード→VTPixelTransfer 縮小→H.264 HW エンコード、GOP 0.25s、B 無し）
- `SceneDetector`（縮小輝度の MAFD、ffmpeg `scene` と同等の指標、vDSP）
- `ThumbnailService`（フィルムストリップ）
- すべて `Task` + キャンセル + 低 QoS、結果は `CacheStore` へ

### フェーズ 5: Metal 描画と再生
- `VideoRenderer`（CVMetalTextureCache、NV12/P010/BGRA、BT.601/709/2020、video/full range、PQ/HLG→EDR）
- `MetalVideoView`（CAMetalLayer、要求時のみ描画、Retina の drawableSize 追従、遮蔽時停止）
- `PlaybackEngine`（AVSampleBufferRenderSynchronizer + AudioRenderer、映像は先読みデコード、ディスプレイリンク駆動）

### フェーズ 6: アプリ UI
- SwiftUI `App` / `WindowGroup` / Commands（メニューバー・⌘ショートカット）/ Toolbar / Sidebar（クリップ一覧）/ Inspector（書き出し設定）
- AppKit `TimelineView`（CALayer 分割: 静的層・波形層・マーカー層・再生ヘッド層・カッター層）
- ドラッグ&ドロップ・ネイティブファイルピッカー・ダークモード・アクセシビリティ
- カッターモード・連続カット・KF/シーン吸着・In/Out・ループ・確認再生

### フェーズ 7: 書き出し
- `ExportPlanner`（区間ごとの方式判定: 完全一致 passthrough / KF 丸め passthrough / 再エンコード）
- `ExportEngine`（AVAssetReader→Writer の passthrough、HW H.264/HEVC 再エンコード、クロップ・縮小、
  WAV/AAC、GIF（ImageIO）、MP3/WebM/MKV は FFmpeg）
- 進捗・キャンセル・スリープ防止（`ProcessInfo.beginActivity`）・Dock 進捗・通知
- 自己診断 `Split --selftest [動画]`

### フェーズ 8: 配布・計測
- `build_app.sh`（.app 組み立て、Info.plist、アイコン、ad-hoc 署名、`--dmg` で .dmg）、`notarize.sh`
- XcodeGen `project.yml`（archive / notarization 用）
- 長尺・4K60・HEVC 10bit の実素材ベンチを README へ記録

---

## 4. 性能目標と計測方法

| 指標 | 旧版（M5 実測） | 新版の目標 | 計測 |
| --- | --- | --- | --- |
| 単発シーク（4K60 HEVC、プロキシ使用、表示まで） | 309ms → 47ms | ≤ 20ms | `split-bench seek` |
| 連結タイムラインのシーク | 2363ms → 54ms | ≤ 25ms | `split-bench seek --concat` |
| スクラブ中の表示遅延（最新要求優先） | 未計測 | p95 ≤ 1 フレーム周期 + デコード 1 回 | `split-bench scrub` |
| 波形描画（1400 列） | 0.02ms | ≤ 0.02ms | `split-bench waveform` |
| 一時停止中 CPU | 約 3% | ≈ 0%（描画・デコード停止） | Activity Monitor / `top` |
| 1080p30 再生 CPU | 44% | ≤ 10%（HW デコード + ゼロコピー描画） | `top -pid` |

数値は「同一素材・同一マシン・同一手順」で比較する。素材は `split-bench` が生成する合成動画と、
ユーザーが渡す実素材（DJI 4K60 HEVC 10bit 等）の 2 系統。

---

## 5. リスクと対策

| リスク | 対策 |
| --- | --- |
| AVSampleCursor の格納位置が取れない形式（断片化 MP4 等） | AVAssetReader 経路へ自動フォールバック（性能は落ちるが正しさは同じ） |
| AVFoundation が開けない形式（MKV/WebM/AVI） | FFmpeg でプレビュー用プロキシ（全面 H.264）を作成して表示。解析・書き出しは FFmpeg 経路 |
| Xcode 不在で `xcodebuild` を検証できない | SwiftPM を正とし、Xcode 導入後の手順を文書化。CI で検証する前提 |
| Swift 6 厳格並行性と AVFoundation 非 Sendable 型 | 型ごとに所有アクターを決め、境界だけ `@unchecked Sendable` の薄いラッパーにする |
| HDR の表示差 | EDR 対応ディスプレイでのみ拡張範囲、それ以外は SDR トーンマップ。書き出しは常に元のメタデータを保持 |

---

## 6. 進捗と検証結果（2026-10-16 時点、リリース前検証の後）

| フェーズ | 状態 | 備考 |
| --- | --- | --- |
| 0〜7 | 完了 | 実装・単体テスト・実機確認まで |
| 8 配布・計測 | 一部（リリース候補） | `.app` / `.dmg`・Hardened Runtime 署名での動作・`split-bench` / `split-qa` は確認済み。`xcodebuild build/test/archive`（`project.yml`）と notarization は **未検証**（Xcode 未導入・Developer ID 証明書なし） |

### 6.1 検証の方法

| 種類 | 方法 | 結果 |
| --- | --- | --- |
| 単体・結合テスト | `./Scripts/test.sh`（Swift Testing 163 件: Core 78 / Media 51 / Render 7 / App 27。§6.7 で 14 件、§6.8 で 8 件追加） | すべて通過 |
| 実素材の検証 | `split-qa`（下表の 11 本）。デコード結果を AVFoundation の厳密デコード（許容 0）と比較、プロキシの時間軸、再生、書き出し 3 方式を出力ファイルの再解析で確認 | 131 項目すべて合格 |
| 自己診断 | `Split --selftest`（合成素材）/ `--selftest 動画`（AVFoundation 経路・FFmpeg 経路） | 合格 |
| UI の実操作 | 実際の画面をキー入力・マウスで操作しスクリーンショットで確認（クロップ・フォルダ読み込み・ファイル選択・カット・Undo/Redo・書き出し・保存→終了→再読込・エラー表示） | 合格（途中で見つけた問題は修正済み） |
| メモリ安全・競合 | AddressSanitizer / ThreadSanitizer でビルドしたアプリを UI から 150 秒ずつ酷使（再生/停止連打・高速スクラブ・シーク連打・ウィンドウサイズ変更・動画切替・カッター・⌘Z） | 最終版で報告 0 件（抑制なし） |
| メモリ増加 | リリース版で 3 分間の酷使（671 操作・59 回の動画切替） | RSS 200〜255MB で推移、スレッド数・ファイル記述子も増えない |
| HDR | XDR ディスプレイで EDR の割り当て（1.2 → 16）を確認、表示経路の色変換を Core Image（Apple の基準）と数値比較 | PQ / HLG とも平均差 0.003（0〜1）。SDR は QuickTime と画面上で一致 |

### 6.2 実素材

| 素材 | 内容 |
| --- | --- |
| DJI（7 本） | 3840x2160 59.94fps HEVC Main10、最長 4 分（1.9GB）、連続撮影の分割ファイル、映像が 0.01 秒から始まる |
| iPhone（4 本） | 3840x2160 / 1920x1080 HEVC 8bit、可変フレームレート、回転 90° を含む |
| H.264 | 1920x1080 60fps / 24fps、18 分 54 秒の長尺（94kbps、24kHz モノラル音声） |
| 派生素材 | DJI から作った 4K30 H.264、HDR（PQ / HLG、BT.2020、HEVC Main10）、MKV |

### 6.3 実測した性能（Apple M5、リリース版）

時間は「要求 → デコード済みフレーム（IOSurface）」、再生の値はアプリ内の統計（`SPLIT_PLAYBACK_STATS=1`）。

| 指標 | 旧版 | 新版（実素材） |
| --- | --- | --- |
| ランダムシーク 4K60 HEVC 10bit（元ファイル） | 約 309ms | p50 41〜65ms / p95 85ms |
| ランダムシーク（プロキシ） | 約 47ms | p50 1.8〜2.5ms / p95 3.5ms |
| 連結タイムライン 3 本のシーク | 約 2363ms → 54ms（プロキシ） | p50 45ms / p95 88ms（元ファイル）、プロキシ使用時は約 2ms |
| コマ送り → / ← | — | p50 3〜4ms / 0ms（キャッシュ） |
| 高速スクラブ（2ms 間隔で 150 要求）の最後の要求 | — | 7〜45ms で正しいフレーム |
| 初回表示（調べる + 索引 + 1 枚目） | — | 10〜61ms |
| プロキシ作成（4K60 HEVC 10bit） | 7.5 倍速（CPU） | 8.6〜9.1 倍速（HW デコード + GPU 縮小 + HW エンコード） |
| 再生（60fps 素材） | — | 60fps、飛ばし 0〜1 枚/秒、時計とのずれ 10ms 以下、メインスレッドの処理 1 フレーム 0.4〜1.2ms |
| CPU 停止中 | 約 3% | 0.0% |
| CPU 再生中 4K60 HEVC 10bit（プロキシ / 元ファイル） | 44%（4K×3 連結） | 13.2% / 14.0% |
| CPU 再生中 1080p60 H.264 / HDR PQ 4K60 | 65% / — | 8.1% / 9.2% |
| メモリ（再生中） | 325〜360MB | 187〜205MB |
| 波形描画（1 時間、1400 列） | 0.02ms | 0.01ms |

GPU 使用率は `ioreg` の値がシステム全体（Split を止めても約 50%）のため、Split 単独の値は測れていない（Instruments が必要）。

### 6.4 検証で見つけて直した問題

| 問題 | 原因 | 修正 |
| --- | --- | --- |
| 動画の切替を繰り返すとまれに落ちる（ASan: MediaToolbox 内の NULL 参照、クラッシュレポート: copyNextSampleBuffer 内の過剰解放） | プロキシ作成・書き出しの中止で `AVAssetReader.cancelReading()` を別スレッドから `copyNextSampleBuffer()` と並行して呼んでいた。さらにポンプは dispatch キュー上で `Task.isCancelled` を見ていたため中止が伝わっていなかった | 中止は `CancellationFlag` で渡し、ポンプが止まってから `cancelReading()` を呼ぶ |
| HDR 素材の再生・スクラブ中だけ色と明るさが変わる | プロキシが SDR 8bit だった | HDR 素材のプロキシは HEVC Main10 で PQ / HLG のまま作る |
| SDR の映像が QuickTime より暗い | レイヤーを一般の ITU-R 709 として扱っていた（動画は CoreMedia の解釈 `kCGColorSpaceCoreMedia709`） | フレームの属性から CoreVideo が作る色空間を使う |
| DJI の素材でプロキシの先頭が黒い（フォルダ読み込み直後に黒い画面） | 映像が 0.01 秒から始まる素材で、プロキシを 0 秒から作っていた | 最初のフレームが現れる位置から作る。最初のフレームより前は最初のフレームを表示 |
| HDR の再エンコードで「H.264」と表示しつつ HEVC で書いていた | 表示が設定値から作られていた | 実際のコーデックを表示（HEVC Main10、HDR を保持） |
| 24kHz モノラル音声の素材で再エンコードが失敗 | AAC を常に 192kbps で指定 | レートとチャンネルに応じたビットレート |
| 読み取り専用・容量不足の保存先で「無劣化コピーに失敗したため再エンコード」と表示 | 保存先の失敗でも再エンコードでやり直していた | 保存先の失敗はやり直さず原因を表示。開始前に書き込み可否を確認 |
| 再生中にメインスレッドが 1 フレームあたり最大 8ms 止まる | 時刻表示・再生ヘッドの更新で明示的な CATransaction を commit していた | 明示的な commit をやめ、時刻表示は 30Hz に間引く |
| 狭いウィンドウで再生コントロールがはみ出し、左右が切れる | 最小幅の計算漏れ | 幅に応じて入力欄・音量を省く。最小ウィンドウ幅を 1120pt に |
| プロキシ作成中に終了すると作りかけ（25MB）が残る | 終了時に片付けていなかった | 終了時に書き込み中のものを削除、起動時に古い作りかけを掃除 |
| MKV などでフィルムストリップと波形が空 | AVFoundation で読めない形式を扱っていなかった | サムネイルはプロキシから、波形は FFmpeg で取得 |
| 読み込み失敗の理由が分からない | 一律のメッセージ | 「見つかりません / 読み取りの権限がありません / 壊れているか対応していない形式」 |
| ファイル名テンプレートの変数一覧が無い（旧版の「変数…」） | 移植漏れ | インスペクタに「変数…」を追加 |

### 6.5 未確認・残課題

確認できていないものを「済」とは書かない。以下はリリース候補の時点で**未確認**。

| 項目 | 状態・理由 |
| --- | --- |
| Xcode での Archive（`xcodebuild build / test / archive`、`project.yml`） | 未確認。Xcode が無い（Command Line Tools のみ）。`project.yml` は XcodeGen で生成する想定のまま一度も生成していない |
| Developer ID による署名 | 未確認。キーチェーンに署名用の ID が 0 件。確認済みなのは ad-hoc 署名と、ad-hoc での Hardened Runtime 署名での起動・自己診断まで |
| notarization / stapling | 未確認。`notarytool` / `stapler` は Command Line Tools にあるが、証明書と Apple ID の認証情報が無い（`Scripts/notarize.sh` は一度も実行していない） |
| FFmpeg を同梱したビルド（`SPLIT_BUNDLE_FFMPEG`） | 未確認。同梱した FFmpeg の署名・notarization も含めて試していない（Homebrew の FFmpeg を探す経路は確認済み） |
| Dolby Vision の素材 | 未確認。素材が無い |
| EDR に対応していない外部ディスプレイでの HDR 表示 | 未確認。内蔵の XDR ディスプレイでしか確認していない |
| 実写の HDR 素材 | 未確認。SDR の実写から AVFoundation で色変換して作った PQ / HLG で確認した |
| Split 単独の GPU 使用率 | 未確認。`ioreg` の値はシステム全体（Split を止めても約 50%）。Instruments（Metal System Trace）が必要 |
| Instruments（Time Profiler / Allocations / Metal / Energy） | 未確認。Xcode に同梱のため使えない。signpost は `decode` / `proxy` / `scenes` の 3 区間だけ入っている（計画の「全主要経路」には届いていない） |

機能の差（受け入れ済み）:

- 旧版にあった「描画 FPS の表示」は、開発用の `SPLIT_PLAYBACK_STATS=1` に置き換えた（UI には無い）
- テーマ（Dark / Light）のアプリ単位の切替は未実装（システムの外観に追従）

### 6.6 リリース準備（2026-10-16）

新しい機能・リファクタリングは入れず、検証済みの状態を固定する工程。

| 項目 | 結果 |
| --- | --- |
| テスト（`./Scripts/test.sh`） | 141 件すべて通過（Core 78 / Media 51 / Render 7 / App 5）。旧版の撤去の前と後に実行 |
| `./Scripts/build_app.sh --dmg` | 成功（arm64、ad-hoc 署名、`codesign --verify --strict` 合格、組み込みの `--selftest` 合格）。撤去の前と後に実行 |
| 旧 Python 版の撤去 | MIGRATION.md §6 の通り。旧版の配布物（`build/dist/`）は notarization まで残す |
| Python 系の依存が残っていないこと | ソース・スクリプト・`Package.swift`・`project.yml`・`Info.plist` に Python / Tkinter / OpenCV / Pillow / PyInstaller への参照なし（残っているのは旧形式プロジェクトの読込に関するコメントとテストだけ）。`.app` がリンクするのはシステムフレームワークと Swift ランタイムだけ。`.app` / `.dmg` の中身は実行ファイル・`Info.plist`・`PkgInfo`・アイコン・署名のみ |
| リリース版 UI の開発用表示 | 無し。統計は `SPLIT_PLAYBACK_STATS=1` のときだけ作られ、出力先は標準エラーと os_log。`print` は `--selftest` の出力だけ |
| 利用者向けと開発用の区別 | `SplitMac/README.md`「利用者向けの機能と開発用の機能」に表で記載。開発用のツール（`split-bench` / `split-qa`）は配布物に入らない |

### 6.7 UI の刷新・共有・日本語 / English（2026-10-16）

機能の基盤（デコード・Metal 描画・プロキシ・解析・書き出しエンジン）は変えず、UI と macOS との統合だけを更新した。

| 項目 | 内容 |
| --- | --- |
| 書き出しの後 | 完了画面に「共有…」（SwiftUI `ShareLink`、macOS 標準の共有）・「Finder で表示」・「完了」。失敗だけのときは共有と Finder 表示を出さない。中止では完了画面を出さない |
| 表示言語 | Foundation 標準の `Localizable.strings`（405 キー、キーは日本語の原文）。設定 › 言語（システムに合わせる / 日本語 / English）、再起動で反映 |
| 見た目 | `Design.swift` に文字（SF Pro / SF Mono）・余白・角丸・意味のある色・共通部品。インスペクタの書き出しボタンを下端に固定、方式の見通しをアイコン付きの一覧に、タイムラインの色分け（シーンを紫にして Out の橙と区別、In / Out の括弧、シーンの三角の目印）、空の状態・設定画面の整理 |
| テスト | 141 件（既存、変更なし）+ 14 件（翻訳の点検 7・書き出しの中止 1・方式の見通し 5・プロジェクトの保存先 1）= 155 件すべて通過 |
| ビルド | `build_app.sh --dmg` 成功（arm64・ad-hoc 署名・`codesign --verify --strict` 合格・自己診断合格）、ad-hoc の Hardened Runtime 署名でも自己診断合格、`hdiutil verify` 合格 |

#### 見つけて直した問題

| 問題 | 原因 | 修正 |
| --- | --- | --- |
| 書き出しを中止すると「中止しています…」のまま戻らず、再起動するまで書き出せない（今回の作業より前からあった） | 中止で受け手のタスクを止めると `AsyncStream` がその場で終わり、完了の知らせが届かなかった | 受け手のループを抜けたら中止として状態を戻す（`EditorModel`。エンジンは変更なし）。テストを追加 |
| プロジェクトを開いた後に別の動画を開いて ⌘S すると、前のプロジェクトをその動画の内容で上書きする（今回の作業より前からあった） | 動画・フォルダを開いても `projectURL` が残っていた | プロジェクト以外を開いたら `projectURL` を外す。テストを追加 |
| インスペクタの「書き出し方式の見通し」が、キーフレームの解析前の結果（「キーフレーム情報なし」で再エンコード）のまま更新されない | 見通しが観測されない文書のデータから計算されていて、解析の完了がインスペクタに伝わらなかった。「解析中の空」と「情報が無い空」の区別も無かった | 観測される `keyframesReady` を追加し、見通しを「解析中」「書き出せない（理由）」「方式の一覧」で返す。解析前は書き出しを始めない。テストを追加 |
| インスペクタの書き出しボタン・クロップの指定が、動画を読み込んでも無効のまま | 文書が観測の対象外で、読み込みの完了がインスペクタに伝わらなかった | インスペクタで文書の版数を読む |
| シーンの切り替わりの線がサムネイルの色によって見えない | 1.5pt の線だけだった | 目盛りの下端に三角の目印を追加 |

#### 画面で確認したもの

- 日本語 / English、ライト / ダークで: メイン画面・プレビュー（空の状態を含む）・タイムライン・インスペクタ・設定・ツールバー・
  メニュー（ファイル / 編集 / 表示 / 再生 / タイムライン）・右クリックメニュー（タイムライン・クリップ一覧）・警告（見つからないファイル）・
  フォルダ読み込みのシート・ファイル名の変数・書き出しの完了（成功・失敗。一部失敗の画面は今回は未確認）・エラー表示
- 共有: 「共有…」で標準の共有メニュー（AirDrop・メール・メッセージ・写真）、AirDrop の画面まで（送信はしていない）。「Finder で表示」で書き出したファイルが選ばれた Finder
- 言語の切り替え: 設定で日本語を選ぶ → 「今すぐ再起動」で日本語になり、開いていたプロジェクトが開き直される
- プロジェクト: 開く → 編集 → 別名で保存（元は変わらない）→ ⌘S は新しい方へ → 別名で既存のプロジェクトへ上書き（置き換えの確認が出る、
  もう一方は変わらない）→ 別の動画を開いて保存すると保存パネルが出る（前のプロジェクトを上書きしない）
- 既存の機能: 読み込み・再生 / 停止・シーク（タイムラインのクリック）・コマ送り・カット（キーフレーム吸着）・カッターのシーン吸着・
  シーン検出と前後のシーンへの移動・Undo / Redo・クロップ・クリップの有効 / 無効・一括書き出し（無劣化・再エンコード）・保存先エラー・
  書き出しの中止と再実行（出力の尺を ffprobe で確認）

#### 未確認

- 「解析中」の表示そのもの（解析は数十 ms で終わるため画面では捉えていない。状態の移り変わりはテストで確認）
- VoiceOver での読み上げ（アクセシビリティのラベルは付けたが、読み上げは試していない）
- 日本語・英語以外のシステム言語（英語になる設計だが、実際の環境では試していない）
- §6.5 の未確認項目（Xcode Archive・Developer ID・notarization・Dolby Vision・EDR 非対応の外部ディスプレイ・実写の HDR・Instruments・Split 単独の GPU 使用率）は変わらず未確認

### 6.8 UI 2.0（右のインスペクタ・Liquid Glass、2026-10-16）

動画エンジン・書き出し・プロジェクト・翻訳の仕組みは変えず、画面の組み立てと操作の層だけを更新した。

| 項目 | 内容 |
| --- | --- |
| 画面の構成 | 左のクリップ一覧（サイドバー）を廃止。上段「プレビュー | 右のインスペクタ」、下段にウィンドウ幅いっぱいの再生コントロール・タイムライン。インスペクタはタブ（クリップ・書き出し・クロップ・プロジェクト）。開いているタブは次回の起動でも同じ |
| 新しいタブ | クロップ（範囲の指定・解除・現在の範囲・再エンコードの注意）、プロジェクト（ファイル・保存の状態・保存 / 別名で保存・素材の情報・書き出しの対象）。動画が無いときは説明の空の状態 |
| ツールバー | 開く・取り消す / やり直す（追加）・単一 / 複数一括・カッター・KF 吸着・書き出し・インスペクタ。言語の切り替えは置かない（設定 › 言語のまま） |
| Liquid Glass | macOS 26 以降: ツールバー（システム）・インスペクタのタブ・書き出しボタン・In / Out と追加・プレビューの上の小さな操作。映像とタイムラインには使わない。macOS 15 は標準のボタンと material |
| テスト | 155 件（既存、変更なし）+ 8 件（タブの既定・切り替え・保存、言語設定の保存と読み出し、書き出しボタンの条件、プロジェクトタブの状態、インスペクタの幅）= 163 件すべて通過 |
| ビルド | `build_app.sh --dmg` 成功（arm64・ad-hoc・`codesign --verify --strict`・自己診断・Hardened Runtime の自己診断・`hdiutil verify`） |

#### 既存の機能で変えたもの

| 何を | なぜ |
| --- | --- |
| 書き出しボタンの有効条件に「キーフレームの解析済み」を追加（`canStartExport`） | 解析前に押すと書き出しが始まらずエラー表示になっていた（§6.7 で書き出し開始を止めたため）。押せない状態として見せる方が分かりやすい |
| 時刻表示（`PositionLabelView`）の最初の表示を間引かない | 30Hz の間引きの基準時刻が作った瞬間だったため最初の文字が捨てられ、動画を開くまで時刻が表示されていなかった（今回より前からあった不具合） |
| `AppLanguage` の読み書きで保存先を差し替えられるようにした | テストで本物の設定を書き換えずに確かめるため（動きは同じ） |

#### 画面で確認したもの

- 日本語 / English、ライト / ダーク: 動画あり・なしのメイン画面、4 つのタブ（動画なしの空の状態を含む）、設定
- ウィンドウの大きさ: 最小（960×692）・横長・縦長・画面いっぱい（Fill）。プレビューの左にサイドバーが無いこと、インスペクタが 300pt より細くならないこと、タイムラインの高さが保たれること
- 操作: ツールバーの取り消す / やり直す、カッター（キーフレーム吸着）、クロップタブからの範囲指定と解除、プロジェクトタブの保存（ファイルの更新と「保存済み」）、書き出しタブの書き出しボタン → 完了画面（共有… / Finder で表示 / 完了）
- タブを切り替えても文字の大きさがずれない（選択中は同じ Glass ボタンをアクセント色で色付け）
- 書き出しの失敗（保存先に書けない: 共有と Finder 表示は出ない）・中止（完了画面を出さず作りかけも残らない）・再実行（3 本とも完成）、
  プロジェクトタブの「別名で保存…」（新しいファイルができ、タブの表示がそのファイルになる。元のプロジェクトは変わらない）

#### 未確認

- 「透明度を下げる」「視差効果を減らす」を有効にしたときの表示（システムの設定をこの環境から書き換えられなかった）
- VoiceOver での読み上げ・キーボードだけでのタブ移動（ラベルは付けたが、実際には試していない）
- macOS 15 での表示（Liquid Glass を使わない側の見た目。開発環境が macOS 27 のため）

### 6.9 見た目の調整（ウィンドウの半透明化の検討、2026-10-18）

UI 2.0 の構成と操作はそのままに、背景・境界・状態の見せ方だけを整えた（変更は `SplitApp` の 3 ファイルと英訳 1 件の削除）。

| 項目 | 内容 |
| --- | --- |
| ウィンドウ全体の半透明化 | 不採用。`containerBackground(.ultraThinMaterial, for: .window)` でウィンドウの後ろ（デスクトップ）を透かす版を作って比べた。ダークでは成り立つが、ライトモードで波形がほぼ見えなくなり、書き出しの対象外のクリップとインスペクタの文字のコントラストが落ちた。見え方が利用者のデスクトップで変わるので、映像と編集面を安定して見せる目的に合わない |
| インスペクタのタブ | 独自の Glass ボタン（選択中はアクセント色で塗りつぶし）から、システム標準の分段コントロールへ。macOS 26 以降はシステムが Liquid Glass で描き、macOS 15 も同じ部品。選択の表示が強すぎない |
| 下段 | 再生コントロールとタイムラインを同じ背景の 1 つの編集面にし、間の線をなくした |
| 動画が無いとき | タイムラインの「動画が読み込まれていません」とステータスバーの案内をやめ、案内はプレビューの 1 か所だけに（タイムラインは空のトラックを薄く描く）。エラーと読み込み中はステータスバーに出す |
| 書き出しの対象外のクリップ | 灰色に加えて点線の枠（色だけに頼らない） |

確認: テスト 163 件すべて通過。動画あり / なし × ライト / ダーク、4 タブ（ライト）、最小（960×692）・横長・縦長、日本語 / English。
未確認: 透明度を下げる・コントラストを上げる（設定をこの環境から変えられない）、macOS 15 での表示、VoiceOver。
