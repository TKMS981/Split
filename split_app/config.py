"""アプリ全体で共有する定数と、ユーザー設定の保存/読み込み。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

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
COLORS = {
    "bg":           ("#eef0f4", "#16181d"),
    "panel":        ("#ffffff", "#1e2128"),
    "panel_alt":    ("#e6e9ef", "#262a33"),
    "border":       ("#ccd2dd", "#333845"),
    "text":         ("#1a1d24", "#e8eaf0"),
    "text_dim":     ("#6b7280", "#8b93a7"),
    "accent":       ("#2f6df0", "#4c8dff"),
    "accent_hover": ("#2558c8", "#3b7ae8"),
    "in":           ("#12855a", "#3ecf8e"),
    "out":          ("#d13b3b", "#ff6b6b"),
    "range":        ("#bfe3d2", "#2f6b52"),
    "clip":         ("#d98e2b", "#f0a04b"),
    "playhead":     ("#11141a", "#ffffff"),
    "track":        ("#d8dde6", "#2b2f3a"),
    "danger":       ("#d13b3b", "#e5484d"),
    "danger_hover": ("#b32e2e", "#c93c40"),
    "keyframe":     ("#9aa3b4", "#5a6275"),
    "preview_bg":   ("#20242c", "#000000"),
}

# 色付きボタンの上に載せる文字色 (背景が固定色なのでテーマに依存しない)
ON_ACCENT_TEXT = "#ffffff"
ON_IN_TEXT = "#04160e"
ON_OUT_TEXT = "#2a0f0f"
ON_CLIP_TEXT = "#2a1a06"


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

# 解析まわり --------------------------------------------------------------
THUMBNAIL_COUNT = 20      # フィルムストリップの分割数
THUMBNAIL_HEIGHT = 54     # 抽出するサムネイルの高さ (px)
KEYFRAME_SNAP_TOLERANCE = 5.0   # これ以上離れたキーフレームには吸着しない (秒)

MIN_CLIP_DURATION = 0.05  # これより短い範囲は書き出さない (秒)


def is_frozen() -> bool:
    """PyInstaller などで固められた実行ファイルから起動しているか。"""
    return bool(getattr(sys, "frozen", False))


def resource_dir() -> Path:
    """同梱リソース (アイコン / ffmpeg バイナリ) の探索ルート。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent.parent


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
