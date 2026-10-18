# Python 版 → ネイティブ版 移行ガイド

旧版（`split_app/`、Python + Tkinter + OpenCV + FFmpeg）を **仕様・挙動の基準** として、
ネイティブ版（`SplitMac/`、Swift）へどう対応させたかをまとめる。
実装方法は引き継がない。挙動は引き継ぐ。
旧版のコードは撤去済み（§6）。参照するときは git の履歴（コミット `5e8df66` まで）を使う。

---

## 1. 機能対応表

| 機能 | 旧版の実装 | ネイティブ版 | 状態 |
| --- | --- | --- | --- |
| 4K 向け 720p プロキシ・LRU 20GB | `proxy.py`（ffmpeg libx264 veryfast） | `ProxyService` + `CacheStore`（VT HW デコード→縮小→HW H.264） | 実装 |
| 高速シーク / コマ送り | OpenCV `set(POS_MSEC)` / ffmpeg 再起動 | `FrameServer`（サンプル直読み + 常駐 VT セッション） | 実装 |
| Waveform Pyramid | `waveform.py`（numpy） | `WaveformPyramid`（同一アルゴリズム、vDSP） | 実装 |
| タイムラインのズーム・スクロール | `ui/timeline.py`（Tk Canvas） | `TimelineViewport`（Core）+ `TimelineView`（AppKit） | 実装 |
| キーフレーム解析 | `ffprobe -show_packets` の flags | `SampleIndex`（AVSampleCursor の sync 情報） | 実装 |
| シーンチェンジ検出 | ffmpeg `select=gt(scene,0.4)` | `SceneDetector`（縮小輝度 MAFD、vDSP、同等の指標と閾値） | 実装 |
| Cutter Mode・連続カット | `plan_cut` / `ClipList.apply_cut` | `CutPlanner` / `EditOperation.cut` | 実装 |
| KF / シーン吸着 | `nearest_keyframe` / `scene_near(6px)` | `SnapEngine` | 実装 |
| 複数クリップ・In/Out・有効/無効 | `ClipList` | `EditState` | 実装 |
| Undo / Redo | カットのみ 50 回、Redo 無し | 全編集操作の Undo/Redo（200 回） | **拡張** |
| 無劣化カット | `-ss` + `-c copy`（実際は直前 KF へ丸め） | 方式を事前判定し実際の方式を表示 | **是正** |
| 必要時の再エンコード | libx264 / 各社 HW | VideoToolbox H.264/HEVC（HW） | 実装 |
| ハードウェアエンコード | ffmpeg エンコーダーの試し書き検出 | `VTCopyVideoEncoderList` で HW 可否を取得 | 実装 |
| ファイル名重複回避 | `unique_path` | `FileNaming.uniqueURL`（同一バッチ予約込み） | 実装 |
| 描画 FPS の表示（⚙ 設定） | ステータスバーに実測 FPS | 開発用の `SPLIT_PLAYBACK_STATS=1`（表示数・飛ばし・遅れを 1 秒ごとに出力）。UI には無い | **置換（UI なし）** |
| 命名テンプレート | `str.format` | `NameTemplate`（同じ変数・`{index:02d}` 書式） | 実装 |
| 結合書き出し（`_merged`） | concat filter / concat demuxer | 1 つの AVAssetWriter へ連続追記 | 実装 |
| フォルダ連結タイムライン | concat demuxer + `.splitconcat` | `Timeline`（複数 `MediaAsset` の連結をモデル化） | 実装 |
| フィルムストリップ | ffmpeg 1 枚ずつ / PIL 合成 | `ThumbnailStore`（VT で縮小デコード。AVFoundation で読めない形式はプロキシから） | 実装 |
| 音声プレビュー | ffmpeg → miniaudio、手書きフェード | `AVSampleBufferAudioRenderer` + 同期子 | 実装 |
| 差分描画 | 行単位差分 → Tk photo copy | 不要（GPU ゼロコピーで全面描画が数十 µs） | **廃止（不要化）** |
| GPU プレビュー（VideoToolbox） | ffmpeg `scale_vt` → NV12 → OpenCV | 標準経路そのものが VT + Metal | 統合 |
| 省電力（pacing） | after() 間隔の動的変更 | ディスプレイリンクは再生中のみ、静止時は描画 0 | 実装 |
| クロップ | 割合で保持、ffmpeg `crop` | 割合で保持、`VTPixelTransferSession` の切り抜き | 実装 |
| 解像度プリセット / GIF | ffmpeg scale / palettegen | VT 縮小 / ImageIO GIF | 実装 |
| 音声のみ（MP3/AAC/WAV） | ffmpeg | AAC・WAV は AVFoundation、MP3 のみ FFmpeg | 実装 |
| WebM 出力・MKV/AVI 入力 | ffmpeg | FFmpeg（限定用途） | 実装 |
| プロジェクト保存 `.splitproj` | JSON（秒・float） | JSON（flicks 整数 + 秒併記）。**旧形式の読込に対応** | 実装 |
| 自己診断 `--selftest` | `main.py --selftest` | `Split --selftest [動画]` | 実装 |
| 表示言語 | 日本語のみ | 日本語 / English（設定 › 言語、既定は macOS の言語設定。`Localizable.strings`） | **拡張** |
| 書き出し後の操作 | 「出力フォルダを開く」 | 完了画面に「共有…」（macOS 標準の共有。AirDrop など）・「Finder で表示」・「完了」 | **拡張** |
| 単体テスト 90 件 | unittest | Swift Testing 163 件（Core / Media / Render / App。翻訳の点検を含む）+ 実素材検証 `split-qa` + サニタイザーでの UI 酷使 | 実装 |

## 2. macOS 標準機能へ置き換えたもの

| 旧版の自前実装 | ネイティブ版 |
| --- | --- |
| `single_instance.py`（ファイルロック + TCP ポート） | LaunchServices が同一バンドルの二重起動を自動で防ぐ。ファイルは `application(_:open:)` で既存プロセスへ渡る |
| `power.py`（`caffeinate` を起動） | `ProcessInfo.beginActivity(options: .idleSystemSleepDisabled)` |
| `ui/taskbar.py`（Dock 進捗） | `NSDockTile.contentView` に進捗バー |
| `notifier.py`（`osascript`、通知元が「スクリプトエディタ」） | `UserNotifications`（通知元が Split になる） |
| `watchdog.py`（ffmpeg の死活監視） | AVFoundation 経路では不要。FFmpeg 経路のみ `FFmpegTool` が進捗タイムアウトを監視 |
| `logger.py` / `crash_report.log` | `os.Logger`（Console.app で閲覧）+ macOS 標準のクラッシュレポート |
| `config.py` の設定自己修復（.bak / corrupt 退避） | `UserDefaults`（型付き読み出し、不正値は既定値へ）。プロジェクト保存は原子的書き込み |
| テーマ切替（Dark/Light/System） | macOS の外観設定に追従（アプリ単位の切替は**未実装**） |
| `gc.freeze()` / PhotoImage 解放などのメモリ対策 | 不要（ARC + 上限付きキャッシュ + メモリプレッシャー連動） |

## 3. 意図的な挙動の変更

1. **無劣化カットの扱い**: 旧版は無劣化指定でも開始位置を黙って直前 KF に丸めていた。
   新版は書き出し前に方式を判定し、「フレーム一致の無劣化」「KF へ丸めた無劣化（ずれ量表示）」
   「再エンコード（理由）」を区別して表示する。既定は「KF 外なら KF に丸めて無劣化」
   （旧版と同じ出力）で、設定で「正確さ優先（KF 外は再エンコード）」に切り替えられる。
2. **Undo/Redo**: カット専用 → 全編集操作。カット後にリストを変えても履歴は消えない。
3. **時間の精度**: float 秒 → 整数 flicks。In/Out やカット位置はフレーム境界に正確に乗る。
4. **再生開始の待ち**: 旧版は音声デバイス起動待ち 150ms を映像に合わせていた。新版は同期子が
   両者を同時に開始するため待ちは発生しない。
5. **エンコーダーの選択肢**: NVIDIA/Intel/AMD の選択肢は Apple Silicon 専用化に伴い廃止。
   「自動（ハードウェア）」「ソフトウェア」と、H.264 / HEVC のコーデック選択に整理。
6. **色の扱い**: SDR の映像は AVFoundation と同じ解釈（BT.709 は `kCGColorSpaceCoreMedia709`）で表示する
   （QuickTime と画面上で一致を確認）。HDR（PQ / HLG）は EDR で表示し、プロキシも HDR のまま作る。
7. **フォルダ連結の不一致警告**: 旧版は再生が乱れる可能性を警告するだけだった。新版はパートごとに
   デコーダーを切り替えるため、解像度・コーデックが異なるファイルも連続再生できる
   （無劣化の結合書き出しだけは形式が揃っている必要があり、揃わなければ再エンコードと表示する）。
8. **表示言語**: 旧版は常に日本語だった。新版は macOS の言語設定に従い、英語が先の環境では英語で表示する。
   日本語で使い続けるには 設定 › 言語 で「日本語」を選ぶ（再起動で反映）。プロジェクトファイルに保存する値（方式名などの列挙値）は
   日本語の原文のまま変えていないので、言語を変えても旧版・新版のプロジェクトはそのまま開ける。

## 4. 廃止したもの

- Windows / Linux / Intel Mac 対応、`build_windows.bat`、`.ico`
- PyInstaller（`build/Split.spec`, `build_macos.sh`）、`.venv`、`requirements.txt`、`check_env.py`
  （Tk バージョン確認など Python 環境固有の点検）
- OpenCV / Pillow / NumPy / miniaudio / tkinterdnd2 / CustomTkinter
- 環境変数 `SPLIT_HWACCEL`（常に VT）、`SPLIT_GPU_PREVIEW`（常に GPU）、`SPLIT_MULTI_INSTANCE`
  （残すもの: 利用者向けの `SPLIT_PROXY=off`・`SPLIT_FFMPEG` / `SPLIT_FFPROBE`、開発用の `SPLIT_CACHE_DIR`（テスト隔離）・`SPLIT_PLAYBACK_STATS`）

## 5. データの互換性

| データ | 互換性 |
| --- | --- |
| `.splitproj` | 旧形式（`format` 1、秒の float）を読み込める。保存は新形式（`format` 2）。旧版で新形式は開けない |
| 設定 `settings.json` | 引き継がない（初回起動時に既定値）。必要な項目は少数で、UI から再設定できる |
| プロキシ / 波形 / シーンのキャッシュ | 形式が異なるため再生成（旧キャッシュは `~/Library/Application Support/Split` 等に残るので手動削除可） |

## 6. 旧コード（Python 版）の撤去

### 撤去の条件と確認結果（2026-10-16）

| 条件 | 状態 |
| --- | --- |
| ネイティブ版の全テストが通る（`./Scripts/test.sh`） | 済（141 件、撤去の直前と直後に実行） |
| `Split --selftest` が合格（AVFoundation 経路・FFmpeg 経路） | 済（`build_app.sh --dmg` の中でも実行） |
| 実素材での検証（`split-qa`: 4K30/4K60、H.264/HEVC、長尺、音声、VFR、HDR、連結） | 済（11 本・131 項目） |
| 旧版の機能が新版にある（§1） | 済。ただし「描画 FPS の表示」は開発用の環境変数に置換、「テーマのアプリ単位の切替」は未実装（システムに追従）。この 2 点は受け入れた |
| 主要な操作を実際の画面で確認 | 済（REBUILD_PLAN.md §6.1） |
| ビルドと実行の経路に Python 系の依存が無い | 済（ソース・スクリプト・`Package.swift`・`project.yml` に参照なし。`.app` がリンクするのはシステムフレームワークだけ。`.app` / `.dmg` に Python のファイルなし） |
| 配布できる状態（Developer ID 署名・notarization 済みの `.dmg`） | **未**（証明書と Xcode が無い環境のため） |

### 撤去したもの

| 対象 | 扱い |
| --- | --- |
| `split_app/`・`tests/`・`tools/`・`main.py`・`check_env.py`・`requirements.txt` | 削除（git の履歴に残る） |
| `build/Split.spec`・`build/build_macos.sh`・`build/build_windows.bat`（PyInstaller） | 削除（git の履歴に残る） |
| `assets/icon.ico`（Windows 用）・`assets/icon.icns`（`SplitMac/Resources/Split.icns` と同一） | 削除（git の履歴に残る） |
| `.venv/`・`__pycache__/`・`build/work/`（PyInstaller の中間物）・`tools/.perf_test_config/` | 削除（git 管理外の生成物） |
| ルートの `README.md` | ネイティブ版の利用者向けの内容に置き換え（ビルドは `SplitMac/README.md`） |

### 残したもの

| 対象 | 理由 |
| --- | --- |
| `build/dist/Split.app`・`build/dist/Split.dmg`（旧版の配布物、git 管理外） | 利用者へ配布済みの旧版は、ネイティブ版を Developer ID で署名し notarization を通してから置き換える。それまでは残す。置き換えたら `build/` ごと削除してよい |
| `assets/icon.png`（1024px の原画） | アイコンの元画像。`.icns` を作り直すときに使う（`assets/README.md`） |
| 旧版の実測値（シーク 309→47ms 等） | 比較の基準として REBUILD_PLAN.md に残す |
