"""アプリ全体で共有する定数と、ユーザー設定の保存/読み込み。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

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

# プレビューのデコード設定 ------------------------------------------------
# 原寸がこの幅を超える動画は、ffmpeg 側で縮小してから受け取る
# (プロキシデコード)。4K のフレームを Python 側で扱うとリサイズだけで
# 8ms 近くかかり、60fps に間に合わなくなるため。
PROXY_TRIGGER_WIDTH = 1920
PROXY_MAX_WIDTH = 1920
PROXY_MAX_HEIGHT = 1080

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
# 波形は「表示用の縦線 1 本あたり 1 ピーク」まで間引いて保持する。
# 1400 本あれば 4K ディスプレイの全画面幅でも足りるうえ、2 時間の動画でも
# メモリは 11KB 程度にしかならない。
WAVEFORM_BUCKETS = 1400
# 解析用にリサンプルするレート。ピーク検出が目的なので音質は要らない。
# 低いほど ffmpeg からの転送量が減る (8kHz モノラルで 1 時間 = 約 57MB)。
WAVEFORM_RATE = 8000
WAVEFORM_CACHE_ITEMS = 8       # メモリに残す波形の本数
WAVEFORM_CACHE_DAYS = 30       # ディスクキャッシュの保持期間 (日)

# 解析まわり --------------------------------------------------------------
THUMBNAIL_COUNT = 20      # フィルムストリップの分割数
THUMBNAIL_HEIGHT = 54     # 抽出するサムネイルの高さ (px)
KEYFRAME_SNAP_TOLERANCE = 5.0   # これ以上離れたキーフレームには吸着しない (秒)

MIN_CLIP_DURATION = 0.05  # これより短い範囲は書き出さない (秒)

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


def load_settings() -> dict:
    """設定を読む。壊れていても例外を出さず空の設定を返す。"""
    try:
        with open(settings_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data: dict) -> None:
    try:
        with open(settings_path(), "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass  # 設定の保存失敗でアプリを止めない
