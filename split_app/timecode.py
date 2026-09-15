"""タイムコード (hh:mm:ss.ms) の整形とパース。"""

from __future__ import annotations

import re

_TC_PATTERN = re.compile(
    r"^\s*(?:(?:(?P<h>\d+):)?(?P<m>\d{1,2}):)?(?P<s>\d{1,2}(?:[.,]\d+)?)\s*$"
)

# ファイル名に使えない文字 (Windows の禁止文字を含む)
_UNSAFE_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def format_timecode(seconds: float, with_ms: bool = True) -> str:
    """秒数を hh:mm:ss.mmm 形式にする。負値は 0 に丸める。"""
    if seconds is None or seconds < 0 or seconds != seconds:  # NaN 対策
        seconds = 0.0
    total_ms = int(round(seconds * 1000))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    if with_ms:
        return "{:02d}:{:02d}:{:02d}.{:03d}".format(h, m, s, ms)
    return "{:02d}:{:02d}:{:02d}".format(h, m, s)


def format_duration(seconds: float) -> str:
    """長さ表示用の短い形式 (mm:ss.mmm / hh:mm:ss.mmm)。"""
    if seconds is None or seconds < 0:
        seconds = 0.0
    if seconds >= 3600:
        return format_timecode(seconds)
    total_ms = int(round(seconds * 1000))
    ms = total_ms % 1000
    m, s = divmod(total_ms // 1000, 60)
    return "{:02d}:{:02d}.{:03d}".format(m, s, ms)


def parse_timecode(text: str):
    """'hh:mm:ss.mmm' / 'mm:ss.mmm' / 'ss.mmm' を秒に変換。失敗時は None。"""
    if text is None:
        return None
    match = _TC_PATTERN.match(str(text))
    if not match:
        return None
    hours = int(match.group("h") or 0)
    minutes = int(match.group("m") or 0)
    seconds = float((match.group("s") or "0").replace(",", "."))
    if minutes > 59 or seconds >= 60.0:
        # 00:90:00 のような繰り上がり表記もそのまま加算して受け入れる
        pass
    return hours * 3600 + minutes * 60 + seconds


def timecode_for_filename(seconds: float) -> str:
    """ファイル名に埋め込めるタイムコード (hhmmss_mmm)。"""
    return format_timecode(seconds).replace(":", "").replace(".", "_")


def safe_filename(name: str, fallback: str = "clip") -> str:
    """OS を問わず使えるファイル名に整える (拡張子は含めない)。"""
    cleaned = _UNSAFE_CHARS.sub("_", (name or "").strip())
    cleaned = cleaned.strip(" .")
    if not cleaned:
        return fallback
    return cleaned[:120]
