"""アプリ全体で共有する定数と、ユーザー設定の保存/読み込み。"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

APP_NAME = "Split"
APP_VERSION = "1.0.0"
APP_SLUG = "split"

# 対応する入力コンテナ
SUPPORTED_EXTENSIONS = (".mp4", ".mov", ".avi", ".mkv", ".webm")

OPEN_FILETYPES = [
    ("動画ファイル", " ".join("*" + ext for ext in SUPPORTED_EXTENSIONS)),
    ("すべてのファイル", "*.*"),
]

# 書き出しコンテナの選択肢 ("元と同じ" は入力の拡張子を引き継ぐ)
SAME_AS_SOURCE = "元と同じ"
OUTPUT_CONTAINERS = (SAME_AS_SOURCE, ".mp4", ".mov", ".mkv", ".webm")

# テーマ ------------------------------------------------------------------
THEME_SYSTEM = "System"
THEME_DARK = "Dark"
THEME_LIGHT = "Light"
THEMES = (THEME_SYSTEM, THEME_DARK, THEME_LIGHT)

# 配色。値は (ライトモード, ダークモード) のタプル。
# CustomTkinter のウィジェットはこのタプルをそのまま渡すと自動で切り替わる。
# tk.Canvas など自前描画の部分は theme.color() で単色に解決して使う。
#
# macOS のシステムカラーを下敷きにした階層構造で、面の重なりを明度差で示す。
#
#   bg (最背面) < panel (パネル面) < panel_alt (段差のある面) < field (入力面)
#
# 明度差は小さく保ち、輪郭は border の控えめなスモーキーグレーで示す。
# hover 系は「ダークでは明るく・ライトでは暗く」変化させ、押下感を自然にする。
COLORS = {
    # --- 面の階層 ---
    "bg":           ("#f1f2f6", "#121317"),
    "panel":        ("#ffffff", "#1c1d23"),
    "panel_alt":    ("#e9ebf1", "#23252c"),
    "field":        ("#ffffff", "#2a2c34"),
    "hover":        ("#e3e6ed", "#2f313a"),
    "border":       ("#d6dae3", "#33353f"),

    # --- 文字 ---
    "text":         ("#14161b", "#f2f3f7"),
    "text_dim":     ("#6d7380", "#9aa0ae"),

    # --- アクセント (macOS システムブルー) ---
    "accent":       ("#007aff", "#0a84ff"),
    "accent_hover": ("#0063d1", "#3d9bff"),

    # --- In / Out / クリップ ---
    # ライト側は文字色としても使うため暗め、ダーク側は macOS の
    # システムグリーン / レッド / オレンジをそのまま使う。
    "in":           ("#18874a", "#30d158"),
    "in_hover":     ("#12703c", "#5cdc7b"),
    "out":          ("#d93a30", "#ff453a"),
    "out_hover":    ("#c0322a", "#ff6b61"),
    "clip":         ("#e89000", "#ff9f0a"),
    "clip_hover":   ("#cf8000", "#ffb340"),
    "danger":       ("#d93a30", "#ff453a"),
    "danger_hover": ("#c0322a", "#ff6b61"),

    # --- クロップ枠 (macOS システムティール) ---
    "crop":         ("#1f9aa8", "#40c8e0"),
    "crop_shade":   ("#14161b", "#000000"),

    # --- タイムライン ---
    "range":        ("#cfe3ff", "#12395f"),
    "playhead":     ("#14161b", "#ffffff"),
    "track":        ("#dbdfe8", "#2a2c34"),
    "keyframe":     ("#a8aebc", "#585c6a"),
    "preview_bg":   ("#14161b", "#08090c"),

    # --- 音声波形 ---
    # 波形レーンの下地と、In/Out 範囲の外/内で使い分ける 2 色。
    "wave_bg":      ("#e6e9f0", "#17181d"),
    "wave":         ("#b0b7c4", "#4c5160"),
    "wave_active":  ("#007aff", "#0a84ff"),
    "scene":        ("#d9480f", "#ff922b"),
    # カットモードの切断プレビュー線 (In/Out の赤・シーンの橙と見分けるマゼンタ)
    "cut":          ("#c2255c", "#f06595"),
}

# 色付きボタンの上に載せる文字色。
# 背景 (in / out / clip) がモードで明るさを変えるので、こちらもタプルで持つ。
# ライトは暗い背景に白、ダークは明るい背景に黒を載せてコントラストを稼ぐ。
ON_ACCENT_TEXT = "#ffffff"
ON_IN_TEXT = ("#ffffff", "#06220f")
ON_OUT_TEXT = ("#ffffff", "#2b0b08")
# クリップのオレンジは両モードとも明るいので、文字は濃い色で固定する。
ON_CLIP_TEXT = ("#2b1c06", "#2b1c06")


# 書き出しの音声モード ----------------------------------------------------
AUDIO_BOTH = "映像＋音声（標準）"
AUDIO_VIDEO_ONLY = "映像のみ（無音）"
AUDIO_ONLY_MP3 = "音声のみ（MP3）"
AUDIO_ONLY_AAC = "音声のみ（AAC）"
AUDIO_ONLY_WAV = "音声のみ（WAV）"
AUDIO_MODES = (AUDIO_BOTH, AUDIO_VIDEO_ONLY,
               AUDIO_ONLY_MP3, AUDIO_ONLY_AAC, AUDIO_ONLY_WAV)

# 音声のみモード -> (拡張子, ffmpeg の引数)
AUDIO_ONLY_SPECS = {
    AUDIO_ONLY_MP3: (".mp3", ["-c:a", "libmp3lame", "-q:a", "2"]),
    AUDIO_ONLY_AAC: (".m4a", ["-c:a", "aac", "-b:a", "192k"]),
    AUDIO_ONLY_WAV: (".wav", ["-c:a", "pcm_s16le"]),
}

# 書き出しの映像プリセット ------------------------------------------------
PRESET_ORIGINAL = "元の解像度"
PRESET_720P = "720p (HD)"
PRESET_480P = "480p (SD)"
PRESET_GIF = "GIF アニメ"
VIDEO_PRESETS = (PRESET_ORIGINAL, PRESET_720P, PRESET_480P, PRESET_GIF)

# プリセット -> 目標の高さ (GIF と元解像度は None)
PRESET_HEIGHTS = {PRESET_720P: 720, PRESET_480P: 480}

# GIF 書き出しの既定値
GIF_FPS = 12
GIF_WIDTH = 480
GIF_MAX_SECONDS = 30  # これを超えると警告する

# 再エンコードの映像エンコーダー ------------------------------------------
# 設定ファイルには表示名ではなくキーを保存する (表示名を変えても設定が
# 壊れないように)。個別の GPU は ffmpeg のエンコーダー名 (h264_nvenc など)
# をそのままキーにする。使える GPU は PC ごとに違うので、プロジェクト
# ファイルには保存せずアプリの設定だけに持つ。
ENCODER_AUTO = "auto"
ENCODER_CPU = "cpu"
ENCODER_AUTO_LABEL = "自動（推奨: ハードウェアアクセラレーション）"
ENCODER_CPU_LABEL = "CPU（ソフトウェア）"

# プレビューのデコード設定 ------------------------------------------------
# 原寸がこの幅を超える動画は、ffmpeg 側で縮小してから受け取る
# (プロキシデコード)。4K のフレームを Python 側で扱うとリサイズだけで
# 8ms 近くかかり、60fps に間に合わなくなるため。
PROXY_TRIGGER_WIDTH = 1920
PROXY_MAX_WIDTH = 1920
PROXY_MAX_HEIGHT = 1080

# プレビュー用プロキシファイル (proxy.py) ----------------------------------
# 原寸がフル HD を超える動画は、裏で 720p の軽い H.264 を作り、できしだい
# プレビュー (再生・シーク・スクラブ) をそちらへ切り替える。4K60 HEVC の
# シークは 1 回 250-390ms かかるが、プロキシなら 13ms 前後 (M5 で実測)。
# 書き出し・キーフレーム・波形は常に元ファイルを使う。
PROXY_FILE_TRIGGER_PIXELS = 1920 * 1080   # これを超える画素数の動画で作る
PROXY_FILE_MAX_WIDTH = 1280
PROXY_FILE_MAX_HEIGHT = 720
PROXY_FILE_GOP_SECONDS = 0.25     # キーフレーム間隔 (短いほどシークが速い)
PROXY_CACHE_LIMIT_BYTES = 20 * 1024 ** 3   # キャッシュ全体の上限 (古い順に消す)

# プロキシの横幅の候補。プレビュー領域の広さに応じてこの中から選ぶ。
# 段階を設けているのは、ウィンドウを少し動かすたびに ffmpeg を
# 起動し直さないようにするため。
PROXY_WIDTH_STEPS = (960, 1280, 1600, 1920)

# ハードウェアデコードの既定値。
# H.264 8bit ではソフトデコードのほうが速かったが、H.265 10bit では
# videotoolbox のほうが 35% ほど速い (実測)。問題になるのは常に後者なので
# 既定で有効にする。SPLIT_HWACCEL で上書きできる
# (videotoolbox / dxva2 / cuda / qsv / auto / off)。
DEFAULT_HWACCEL = {
    "darwin": "videotoolbox",
    "win32": "auto",
}.get(sys.platform, "auto")

# 映像がこれ以上遅れたら、溜まったフレームを捨てて音声位置へ跳び直す
CATCHUP_THRESHOLD = 0.100     # 100ms
# 跳び直しの最短間隔 (ffmpeg の起動し直しを伴うので連発させない)
CATCHUP_COOLDOWN = 1.5        # 秒
# 跳び直しにかかる時間の初期推定値。実測しながら自動補正される。
CATCHUP_LEAD_DEFAULT = 0.35   # 秒


def hwaccel_mode() -> str:
    """使用するハードウェアデコードの種類。"""
    return (os.environ.get("SPLIT_HWACCEL") or DEFAULT_HWACCEL).strip().lower()


# 音声 --------------------------------------------------------------------
# デバイスを開くときに試すサンプリングレートの候補 (先頭は動画に合わせた値)
AUDIO_FALLBACK_RATES = (48000, 44100)

# 音声波形 ----------------------------------------------------------------
# 波形は解像度の違う何段かの「ピラミッド」で持つ (waveform.WaveformPyramid)。
# 最も細かい段は 5ms ごと (1 秒 200 本) のピークで、上の段ほど 4 本ずつ
# まとめて粗くなる。タイムラインをどこまで拡大しても、1 列あたり数本を
# 読むだけで描ける。値は 0-255 の 1 バイトで持つので、1 時間で約 0.96MB。
WAVEFORM_BASE_RATE = 200       # 最も細かい段の 1 秒あたりの本数
WAVEFORM_LEVEL_FACTOR = 4      # 1 段上がるごとに何本をまとめるか
WAVEFORM_TOP_BUCKETS = 2048    # 最も粗い段がこの本数以下になるまで段を重ねる
# 解析用にリサンプルするレート。ピーク検出が目的なので音質は要らない。
# 低いほど ffmpeg からの転送量が減る (8kHz モノラルで 1 時間 = 約 57MB)。
WAVEFORM_RATE = 8000
WAVEFORM_CACHE_ITEMS = 8       # メモリに残す波形の本数
WAVEFORM_CACHE_DAYS = 30       # ディスクキャッシュの保持期間 (日)

# 解析まわり --------------------------------------------------------------
THUMBNAIL_COUNT = 20      # フィルムストリップの分割数
THUMBNAIL_HEIGHT = 54     # 抽出するサムネイルの高さ (px)
# サムネイルを同時に取り出す数。ffmpeg を並べて起動するだけなのでスレッドで足りる。
# 4 並列で 1080p H.264 は 3.6 倍、10 分の 4K HEVC 10bit は 2.5 倍速くなり、
# それ以上はほとんど伸びなかった (M5 で実測)。コア数の少ない PC では半分までに
# 抑える。再生中は 1 枚ずつに落とす (analysis.MediaAnalyzer 参照)。
THUMBNAIL_WORKERS = max(2, min(4, (os.cpu_count() or 2) // 2))
KEYFRAME_SNAP_TOLERANCE = 5.0   # これ以上離れたキーフレームには吸着しない (秒)

MIN_CLIP_DURATION = 0.05  # これより短い範囲は書き出さない (秒)

# 外部プロセスの無応答検知 (watchdog.py) ------------------------------------
# 生きている合図 (進捗 / データ) がこの秒数途絶え、さらに CPU も使っていなければ
# 固まったとみなして強制終了する (判定には追加で watchdog.CPU_WINDOW 秒かかる)。
# 処理中の ffmpeg は出力が無くても CPU を使うので、重い処理を誤って止めない。
EXPORT_HANG_TIMEOUT = 60.0    # 書き出し
PREVIEW_HANG_TIMEOUT = 15.0   # プレビューのデコード (1 フレーム待ち)
STREAM_HANG_TIMEOUT = 20.0    # 音声プレビュー・波形の読み取り
# フォルダ読み込みで 1 ファイルの尺・メタ情報を調べる時間の上限 (秒)。
# ffprobe と ffmpeg による代替の解析を合わせた持ち時間で、超えたファイルは
# 壊れているとみなして飛ばす。巨大ファイルでも通常は数秒以内に終わる。
PROBE_TIMEOUT = 20.0

# シーンチェンジ検出 (analysis.detect_scenes) -------------------------------
# ffmpeg の select=gt(scene,閾値) を使う。0.4 は一般的な既定値で、カット
# 編集された素材の切り替わりはほぼ拾い、手ぶれ程度では反応しない。
SCENE_THRESHOLD = 0.4
SCENE_MIN_GAP = 0.5        # これより近い切り替わりは 1 つにまとめる (秒)
SCENE_ANALYSIS_WIDTH = 320  # 判定用に縮小する幅 (大きくしても精度はほぼ同じ)

# 確認再生 ----------------------------------------------------------------
# In 点の手前 / Out 点の後ろを再生して、カット位置を耳と目で確かめるための値。
PREROLL_SECONDS = 2.0      # In 点の何秒前から再生するか
POSTROLL_SECONDS = 2.0     # Out 点の何秒後まで再生するか
REVIEW_TAIL_SECONDS = 1.0  # 確認再生で境界を越えてから止まるまでの余韻

# 書き出しファイル名 ------------------------------------------------------
# テンプレートは str.format() で展開する。書式指定もそのまま使えるので
# {index:02d} のような桁揃えが書ける。
DEFAULT_NAME_TEMPLATE = "{stem}_{index:02d}"

# (変数, 説明, 例) …… ヘルプダイアログとテンプレート検証の両方で使う
NAME_TEMPLATE_VARIABLES = (
    ("{stem}", "元動画のファイル名 (拡張子なし)", "holiday"),
    ("{index}", "1 から始まる連番 ({index:02d} で 0 埋め)", "3"),
    ("{start_tc}", "In 点のタイムコード", "000012_500"),
    ("{end_tc}", "Out 点のタイムコード", "000018_250"),
    ("{duration}", "クリップの長さ", "000005_750"),
    ("{name}", "リストで付けた出力名 (未設定なら空)", "opening"),
    ("{note}", "クリップのメモ/ラベル (未設定なら空)", "景色良い"),
    ("{date}", "書き出した日付", "20260916"),
    ("{time}", "書き出した時刻", "1430"),
)

# 結合書き出しのファイル名に付く接尾辞
MERGE_SUFFIX = "_merged"

# 書き出しの対象 (複数一括モード)。単一モードは常に In/Out の範囲を書き出す。
EXPORT_SCOPE_ENABLED = "チェックしたクリップ"
EXPORT_SCOPE_SELECTED = "選択中のクリップのみ"
EXPORT_SCOPE_RANGE = "現在の In/Out 範囲"
EXPORT_SCOPES = (EXPORT_SCOPE_ENABLED, EXPORT_SCOPE_SELECTED, EXPORT_SCOPE_RANGE)


def is_frozen() -> bool:
    """PyInstaller などで固められた実行ファイルから起動しているか。"""
    return bool(getattr(sys, "frozen", False))


def resource_dir() -> Path:
    """同梱リソース (アイコン / ffmpeg バイナリ) の探索ルート。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent.parent


def asset_path(name: str) -> Optional[Path]:
    """assets/ に同梱したファイルのパス (無ければ None)。

    パッケージ版では PyInstaller の展開先、スクリプト版ではリポジトリ内の
    assets/ を見る。どちらでも同じ呼び方で済むようにするための関数。
    """
    candidate = resource_dir() / "assets" / name
    try:
        return candidate if candidate.is_file() else None
    except OSError:
        return None


def config_dir() -> Path:
    """OS ごとの設定ディレクトリ。存在しなければ作成する。

    SPLIT_CONFIG_DIR を設定するとその場所を使う。自動テストはこれで
    本番の設定ファイルから隔離する (テストの状態が利用者の設定を
    上書きしてしまう事故を防ぐため)。
    """
    override = os.environ.get("SPLIT_CONFIG_DIR")
    if override:
        base = Path(override)
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return base

    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / APP_NAME
    elif os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home())) / APP_NAME
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP_SLUG
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return base


def settings_path() -> Path:
    return config_dir() / "settings.json"


def log_path() -> Path:
    return config_dir() / "split.log"


# ---------------------------------------------------------------------------
# ユーザー設定 (settings.json) の読み書き
# ---------------------------------------------------------------------------
# 保存は「.bak に正常な今の内容を写す → 一時ファイルに書いて fsync → os.replace で
# 差し替え」の順で行う。途中で電源が落ちても、settings.json は古い内容か新しい
# 内容のどちらかで必ず完全な形になる。それでも壊れていた場合 (ディスクの不具合や
# 手で編集した場合) は、起動時に .bak から自動で戻す。
#
# JSON として読めても値の型が違うと起動時に落ちる (例: volume が文字列だと
# float() で ValueError)。既知の項目は型と値を確かめ、おかしいものだけ捨てて
# 初期値に戻す。知らない項目 (新しい版の設定など) はそのまま残す。
_settings_log = logging.getLogger("split.settings")

BACKUP_SUFFIX = ".bak"
CORRUPT_KEEP = 3            # 壊れていたファイルを調査用に残す数

_BOOL = (bool,)
_NUMBER = (int, float)
_STR = (str,)
SETTINGS_TYPES = {
    "geometry": _STR, "mode": _STR, "output_dir": _STR, "container": _STR,
    "stream_copy": _BOOL, "muted": _BOOL, "volume": _NUMBER, "snap_keyframes": _BOOL,
    "audio_mode": _STR, "video_preset": _STR, "video_encoder": _STR, "theme": _STR,
    "show_fps": _BOOL, "show_waveform": _BOOL, "name_template": _STR,
    "merge_clips": _BOOL, "notify_export": _BOOL, "loop": _BOOL, "clip_sort": _STR,
    "show_sidebar": _BOOL, "last_dir": _STR, "playlist_sort": _STR,
    "proxy_preview": _BOOL, "detect_scenes": _BOOL, "export_scope": _STR,
}
# 選択肢が決まっている項目 (この一覧に無い値は捨てる)
SETTINGS_CHOICES = {
    "theme": THEMES,
    "container": OUTPUT_CONTAINERS,
    "audio_mode": AUDIO_MODES,
    "video_preset": VIDEO_PRESETS,
    "export_scope": EXPORT_SCOPES,
}
_GEOMETRY_RE = re.compile(r"^\d{2,5}x\d{2,5}([+-]-?\d{1,6}[+-]-?\d{1,6})?$")

# 直近の読み込みで行った修復 (UI が起動時に知らせる)。無ければ空文字
_last_recovery = ""


def settings_backup_path(path: Optional[Path] = None) -> Path:
    path = path or settings_path()
    return path.with_name(path.name + BACKUP_SUFFIX)


def last_settings_recovery() -> str:
    """直近の load_settings() で行った修復の説明 (何もしていなければ空文字)。"""
    return _last_recovery


def _read_settings_file(path: Path) -> Tuple[Optional[dict], str]:
    """(内容, 問題) を返す。ファイルが無ければ (None, "")、正常なら (dict, "")。"""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, ""
    except OSError as exc:
        return None, "読み込めません ({})".format(exc)
    try:
        data = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return None, "文字コードが壊れています"
    except ValueError as exc:
        return None, "JSON として読めません ({})".format(exc)
    if not isinstance(data, dict):
        return None, "中身が設定の形式 (オブジェクト) ではありません"
    return data, ""


def sanitize_settings(data: dict) -> Tuple[dict, list]:
    """既知の項目の型と値を確かめる。(使える設定, 捨てた項目名) を返す。"""
    clean, dropped = {}, []
    for key, value in data.items():
        expected = SETTINGS_TYPES.get(key)
        if expected is None:
            clean[key] = value              # 知らない項目は触らない
            continue
        valid = isinstance(value, expected)
        if expected is _NUMBER:
            # bool は int の一種なので明示的に弾く。NaN / 無限大も使えない
            valid = valid and not isinstance(value, bool) and math.isfinite(value)
            if valid and key == "volume":
                value = min(1.0, max(0.0, float(value)))
        if valid and key in SETTINGS_CHOICES:
            valid = value in SETTINGS_CHOICES[key]
        if valid and key == "geometry":
            valid = bool(_GEOMETRY_RE.match(value))
        if valid:
            clean[key] = value
        else:
            dropped.append(key)
    return clean, dropped


def load_settings(path: Optional[Path] = None) -> dict:
    """設定を読む。壊れていたら自動で直す。例外は出さず、必ず dict を返す。

    1. settings.json が正常ならそれを使う
    2. 壊れていたら調査用に別名で残し、settings.json.bak が正常ならそこから戻す
    3. バックアップも使えなければ初期設定 (空の dict) で起動を続ける
    いずれの場合も、既知の項目のうち型や値がおかしいものは初期値に戻す。
    """
    global _last_recovery
    _last_recovery = ""
    path = path or settings_path()
    data, problem = _read_settings_file(path)
    notes = []

    if problem:
        _settings_log.warning("設定ファイルが壊れています: %s (%s)", path, problem)
        if _quarantine(path):
            backup, backup_problem = _read_settings_file(settings_backup_path(path))
            if backup is not None:
                data = backup
                try:
                    _write_text_atomic(path, _dump(backup))
                except OSError as exc:
                    _settings_log.warning("バックアップを書き戻せません: %s", exc)
                notes.append("設定ファイルが壊れていたため、バックアップから復元しました")
                _settings_log.warning("設定を %s から復元しました",
                                      settings_backup_path(path).name)
            else:
                notes.append("設定ファイルが壊れていたため、初期設定で起動しました")
                _settings_log.warning("使えるバックアップが無いため初期設定で起動します (%s)",
                                      backup_problem or "バックアップなし")
        else:
            notes.append("設定ファイルを読み込めないため、初期設定で起動しました")

    clean, dropped = sanitize_settings(data or {})
    if dropped:
        notes.append("不正な値だった設定を初期値に戻しました ({})".format(", ".join(dropped)))
        _settings_log.warning("不正な値の設定を初期値に戻しました: %s", ", ".join(dropped))
    _last_recovery = "。".join(notes)
    return clean


def save_settings(data: dict, path: Optional[Path] = None) -> bool:
    """設定を保存する。保存できたら True (失敗してもアプリは止めない)。

    1. 先に JSON の文字列にする (変換できなければファイルには触らない)
    2. いまの settings.json が正常なら .bak に写す (壊れたファイルで正常な
       バックアップを上書きしない)
    3. 一時ファイルに書いて fsync し、os.replace で一度に差し替える
    """
    path = path or settings_path()
    try:
        text = _dump(data)
    except (TypeError, ValueError) as exc:
        _settings_log.error("設定を保存できません (JSON に変換できない値): %s", exc)
        return False
    try:
        current, problem = _read_settings_file(path)
        if current is not None:
            _write_text_atomic(settings_backup_path(path), path.read_text(encoding="utf-8"))
        elif problem:
            _settings_log.warning("壊れた設定ファイルはバックアップしません: %s", problem)
        _write_text_atomic(path, text)
        return True
    except OSError as exc:
        _settings_log.error("設定を保存できません: %s", exc)
        return False


def _dump(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)


def _write_text_atomic(path: Path, text: str) -> None:
    """一時ファイルに書いてから差し替える (書きかけの状態を残さない)。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    for attempt in range(5):
        try:
            os.replace(str(temp), str(path))
            break
        except PermissionError:
            # Windows ではウイルス対策ソフトなどが一瞬ファイルを掴むことがある
            if attempt == 4:
                raise
            time.sleep(0.05)
    if os.name != "nt":
        # 名前の付け替え自体もディスクに確定させる (電源断対策)
        try:
            fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass


def _quarantine(path: Path) -> bool:
    """壊れた設定ファイルを別名で残す (調査用)。退避できたら True。"""
    target = path.with_name("{}.corrupt-{}".format(path.name, time.strftime("%Y%m%d-%H%M%S")))
    try:
        os.replace(str(path), str(target))
    except FileNotFoundError:
        return True
    except OSError as exc:
        _settings_log.warning("壊れた設定ファイルを退避できません: %s", exc)
        return False
    # 古い退避ファイルは数を絞る
    try:
        olds = sorted(path.parent.glob(path.name + ".corrupt-*"))
        for old in olds[:-CORRUPT_KEEP]:
            old.unlink()
    except OSError:
        pass
    return True
