"""ffmpeg / ffprobe の探索と、切り出しコマンドの生成・実行。

ffmpeg-python などのラッパーは使わず subprocess で直接呼び出している。
理由は (1) 進捗を -progress から正確に拾えること、(2) 依存を減らして
PyInstaller での同梱を簡単にすること。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, List, Optional, Sequence

from .config import (AUDIO_BOTH, AUDIO_ONLY_SPECS, AUDIO_VIDEO_ONLY, GIF_FPS,
                     GIF_WIDTH, PRESET_GIF, PRESET_HEIGHTS, PRESET_ORIGINAL,
                     SAME_AS_SOURCE, resource_dir)

# Windows でコンソールウィンドウを一瞬も出さないためのフラグ。
# subprocess.CREATE_NO_WINDOW は Windows の Python 3.7+ にのみ存在する。
IS_WINDOWS = sys.platform == "win32"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

_OUT_TIME_RE = re.compile(r"out_time=(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")

_MAC_FALLBACK_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/opt/local/bin")

# 複数ファイルを 1 本として扱うための concat demuxer 用リストの拡張子。
# playlist.py が書き出し、ここの input_args() が入力オプションを決める。
CONCAT_SUFFIX = ".splitconcat"


class FFmpegNotFound(RuntimeError):
    """ffmpeg 実行ファイルが見つからないとき。"""


def is_concat(path: str) -> bool:
    """連結プレイリスト (.splitconcat) かどうか。"""
    return str(path).lower().endswith(CONCAT_SUFFIX)


def input_args(path: str) -> List[str]:
    """-i の直前に置く入力オプション。

    連結プレイリストは concat demuxer で開く必要がある。ここを通さずに
    コマンドを組むと、リストファイルが動画として解釈されて失敗するので、
    入力を組み立てる箇所は必ずこの関数を経由すること。
    """
    return ["-f", "concat", "-safe", "0"] if is_concat(path) else []


def subprocess_kwargs() -> dict:
    """GUI アプリからの subprocess 呼び出し用の共通引数 (コンソール非表示)。

    Windows で ffmpeg などを起動すると既定では一瞬コンソールウィンドウが
    ポップアップする。CREATE_NO_WINDOW と STARTUPINFO の両方を指定して
    これを完全に抑止する。他の OS では空の dict を返す。
    """
    kwargs: dict = {}
    if IS_WINDOWS:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        kwargs["startupinfo"] = startupinfo
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    return kwargs


def popen_hidden(cmd: Sequence[str], **kwargs) -> subprocess.Popen:
    """コンソールを出さずに Popen する。

    外部プロセスの起動は必ずこの関数か run_hidden() を通すこと
    (呼び出し箇所ごとにフラグを付け忘れると Windows で黒い窓が出る)。
    """
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    merged = dict(subprocess_kwargs())
    merged.update(kwargs)
    return subprocess.Popen(list(cmd), **merged)


def run_hidden(cmd: Sequence[str], **kwargs) -> subprocess.CompletedProcess:
    """コンソールを出さずに subprocess.run する。"""
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    merged = dict(subprocess_kwargs())
    merged.update(kwargs)
    return subprocess.run(list(cmd), **merged)


def lower_priority(proc: subprocess.Popen) -> None:
    """プロセスの優先度を下げる。

    解析 (キーフレーム走査・サムネイル生成) は重いので、再生と CPU を
    奪い合わないように後回しにさせる。15 分の 4K HEVC では解析だけで
    10 秒以上 CPU を使うため、これが無いと再生がカクつく。
    """
    try:
        if IS_WINDOWS:
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x0200, False, proc.pid)
            if handle:
                ctypes.windll.kernel32.SetPriorityClass(handle, 0x00004000)
                ctypes.windll.kernel32.CloseHandle(handle)
        else:
            os.setpriority(os.PRIO_PROCESS, proc.pid, 10)
    except Exception:
        pass  # 優先度を下げられなくても処理自体は続行する


def run_background(cmd: Sequence[str], timeout: float = 120.0,
                   **kwargs) -> subprocess.CompletedProcess:
    """低優先度で実行して結果を待つ (解析処理向け)。"""
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    proc = popen_hidden(cmd, **kwargs)
    lower_priority(proc)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        terminate_process(proc)
        stdout, stderr = b"", b""
    return subprocess.CompletedProcess(list(cmd), proc.returncode or 0,
                                       stdout, stderr)


def _executable_candidates(name: str) -> List[str]:
    exe = name + (".exe" if os.name == "nt" else "")
    candidates: List[str] = []

    env_override = os.environ.get("SPLIT_" + name.upper())
    if env_override:
        candidates.append(env_override)

    # PyInstaller で同梱した場合 (spec の binaries に入れる)
    root = resource_dir()
    candidates += [str(root / exe), str(root / "bin" / exe), str(root / "ffmpeg" / exe)]

    found = shutil.which(name)
    if found:
        candidates.append(found)

    if sys.platform != "win32":
        candidates += [os.path.join(d, name) for d in _MAC_FALLBACK_DIRS]

    return candidates


def _resolve(name: str) -> Optional[str]:
    for candidate in _executable_candidates(name):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


_ffmpeg_cache: List[Optional[str]] = [None]
_ffprobe_cache: List[Optional[str]] = [None]


def find_ffmpeg() -> Optional[str]:
    """ffmpeg のパス。システムに無ければ imageio-ffmpeg の同梱版を使う。"""
    if _ffmpeg_cache[0]:
        return _ffmpeg_cache[0]
    path = _resolve("ffmpeg")
    if not path:
        try:
            import imageio_ffmpeg  # 遅延 import (無くても動くように)

            path = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            path = None
    _ffmpeg_cache[0] = path
    return path


def find_ffprobe() -> Optional[str]:
    """ffprobe のパス。無い場合は None (メタ情報は OpenCV 側で代替する)。"""
    if _ffprobe_cache[0]:
        return _ffprobe_cache[0]
    _ffprobe_cache[0] = _resolve("ffprobe")
    return _ffprobe_cache[0]


def require_ffmpeg() -> str:
    path = find_ffmpeg()
    if not path:
        raise FFmpegNotFound(
            "ffmpeg が見つかりません。\n"
            "brew install ffmpeg (macOS) などで導入するか、\n"
            "pip install imageio-ffmpeg を実行してください。"
        )
    return path


@dataclass
class VideoInfo:
    """ffprobe から取得した動画のメタ情報。"""

    path: str
    duration: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    video_codec: str = ""
    audio_codec: str = ""
    has_audio: bool = False
    audio_sample_rate: int = 0
    audio_channels: int = 0
    size_bytes: int = 0
    format_name: str = ""

    @property
    def resolution(self) -> str:
        if self.width and self.height:
            return "{}x{}".format(self.width, self.height)
        return "-"

    @property
    def size_mb(self) -> float:
        return self.size_bytes / (1024 * 1024) if self.size_bytes else 0.0


def _parse_fraction(value: str) -> float:
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f else 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
_VIDEO_STREAM_RE = re.compile(r"Stream #\S+:\s*Video:\s*(\w+)")
_AUDIO_STREAM_RE = re.compile(r"Stream #\S+:\s*Audio:\s*(\w+)")
_SIZE_RE = re.compile(r"(\d{2,5})x(\d{2,5})")
_AUDIO_RATE_RE = re.compile(r"(\d{4,6})\s*Hz")
_AUDIO_LAYOUT_RE = re.compile(r"Hz,\s*([a-z0-9.()]+)")
_LAYOUT_CHANNELS = {
    "mono": 1, "stereo": 2, "2.1": 3, "quad": 4,
    "4.0": 4, "5.0": 5, "5.1": 6, "7.1": 8,
}
_FPS_RE = re.compile(r"([\d.]+)\s*fps")


def probe(path: str) -> Optional[VideoInfo]:
    """動画情報を取得する。

    ffprobe があればそれを使い、無ければ ffmpeg の出力を解析する
    (配布用の .app には ffprobe を同梱しないため)。
    """
    info = _probe_via_ffprobe(path)
    if info is not None:
        return info
    return _probe_via_ffmpeg(path)


def _probe_via_ffmpeg(path: str) -> Optional[VideoInfo]:
    """`ffmpeg -i` が標準エラーへ出す情報から必要な項目を拾う。"""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return None
    try:
        completed = run_hidden(
            [ffmpeg, "-hide_banner"] + input_args(path) + ["-i", path],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None

    text = completed.stderr.decode("utf-8", "replace")
    if "Stream #" not in text:
        return None

    info = VideoInfo(path=path)
    match = _DURATION_RE.search(text)
    if match:
        info.duration = (int(match.group(1)) * 3600 + int(match.group(2)) * 60
                         + float(match.group(3)))

    for line in text.splitlines():
        video = _VIDEO_STREAM_RE.search(line)
        if video and not info.video_codec:
            info.video_codec = video.group(1)
            size = _SIZE_RE.search(line)
            if size:
                info.width, info.height = int(size.group(1)), int(size.group(2))
            fps = _FPS_RE.search(line)
            if fps:
                try:
                    info.fps = float(fps.group(1))
                except ValueError:
                    pass
            continue
        audio = _AUDIO_STREAM_RE.search(line)
        if audio and not info.audio_codec:
            info.audio_codec = audio.group(1)
            info.has_audio = True
            rate = _AUDIO_RATE_RE.search(line)
            if rate:
                try:
                    info.audio_sample_rate = int(rate.group(1))
                except ValueError:
                    pass
            layout = _AUDIO_LAYOUT_RE.search(line)
            if layout:
                info.audio_channels = _LAYOUT_CHANNELS.get(layout.group(1), 0)

    try:
        info.size_bytes = os.path.getsize(path)
    except OSError:
        pass
    return info


def _probe_via_ffprobe(path: str) -> Optional[VideoInfo]:
    ffprobe = find_ffprobe()
    if not ffprobe:
        return None
    cmd = [
        ffprobe, "-v", "error",
        "-show_entries", "format=duration,size,format_name",
        "-show_streams",
        "-of", "json",
    ] + input_args(path) + ["-i", path]
    try:
        completed = run_hidden(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        data = json.loads(completed.stdout.decode("utf-8", "replace") or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None

    fmt = data.get("format", {})
    info = VideoInfo(path=path, format_name=fmt.get("format_name", ""))
    try:
        info.duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        info.duration = 0.0
    try:
        info.size_bytes = int(fmt.get("size") or 0)
    except (TypeError, ValueError):
        info.size_bytes = 0

    for stream in data.get("streams", []):
        kind = stream.get("codec_type")
        if kind == "video" and not info.video_codec:
            info.video_codec = stream.get("codec_name", "")
            info.width = int(stream.get("width") or 0)
            info.height = int(stream.get("height") or 0)
            info.fps = _parse_fraction(stream.get("avg_frame_rate") or "0") or \
                _parse_fraction(stream.get("r_frame_rate") or "0")
            if not info.duration:
                try:
                    info.duration = float(stream.get("duration") or 0.0)
                except (TypeError, ValueError):
                    pass
        elif kind == "audio" and not info.audio_codec:
            info.audio_codec = stream.get("codec_name", "")
            info.has_audio = True
            try:
                info.audio_sample_rate = int(stream.get("sample_rate") or 0)
            except (TypeError, ValueError):
                info.audio_sample_rate = 0
            try:
                info.audio_channels = int(stream.get("channels") or 0)
            except (TypeError, ValueError):
                info.audio_channels = 0
    return info


# --------------------------------------------------------------------------
# 書き出し設定
# --------------------------------------------------------------------------

# 再エンコード時のコーデック (出力コンテナ別)
_REENCODE_PRESETS = {
    ".webm": ["-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-c:a", "libopus", "-b:a", "128k"],
    "_default": [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
    ],
}

# GIF は 2 パス相当の処理を 1 本のフィルタグラフで行う
# (パレット生成 -> 適用)。元より大きくしないよう min() を使う。
_GIF_FILTER = (
    "fps={fps},scale=w=min({width}\\,iw):h=-2:flags=lanczos,"
    "split[s0][s1];[s0]palettegen=stats_mode=diff[p];"
    "[s1][p]paletteuse=dither=bayer:bayer_scale=5"
)


@dataclass(frozen=True)
class CropRect:
    """切り抜き範囲 (元動画のピクセル座標)。

    UI 側は解像度に依存しない 0.0-1.0 の割合で持ち、書き出し直前に
    from_ratio() で実ピクセルへ直す。
    """

    x: int
    y: int
    width: int
    height: int

    @classmethod
    def from_ratio(cls, rect, frame_width: int, frame_height: int):
        """(x, y, w, h) の割合から実ピクセルの矩形を作る。

        H.264 / yuv420p は幅・高さ・オフセットのいずれも偶数でなければ
        ならないため、ここで偶数に丸めて枠内へ収める。
        """
        if not rect or frame_width <= 0 or frame_height <= 0:
            return None
        rx, ry, rw, rh = (float(v) for v in rect)
        x = int(round(rx * frame_width)) // 2 * 2
        y = int(round(ry * frame_height)) // 2 * 2
        width = int(round(rw * frame_width)) // 2 * 2
        height = int(round(rh * frame_height)) // 2 * 2
        x = max(0, min(x, max(0, frame_width - 2)))
        y = max(0, min(y, max(0, frame_height - 2)))
        width = max(2, min(width, frame_width - x))
        height = max(2, min(height, frame_height - y))
        if width >= frame_width and height >= frame_height:
            return None          # 全面 = クロップなし
        return cls(x=x, y=y, width=width, height=height)

    @property
    def filter_arg(self) -> str:
        return "crop={}:{}:{}:{}".format(self.width, self.height, self.x, self.y)

    def describe(self) -> str:
        return "{}x{} (x={}, y={})".format(self.width, self.height, self.x, self.y)


@dataclass
class ExportSettings:
    """書き出しの条件をまとめたもの。

    プリセットや音声モードによっては、ユーザーが「高速無劣化カット」を
    選んでいても再エンコードが必須になる (解像度変更・GIF・音声のみ)。
    その判定は effective_stream_copy に集約している。
    """

    stream_copy: bool = True
    container: str = SAME_AS_SOURCE
    audio_mode: str = AUDIO_BOTH
    video_preset: str = PRESET_ORIGINAL
    crop: Optional[CropRect] = None

    # ---- 判定 ----
    @property
    def audio_only(self) -> bool:
        return self.audio_mode in AUDIO_ONLY_SPECS

    @property
    def video_only(self) -> bool:
        return self.audio_mode == AUDIO_VIDEO_ONLY

    @property
    def is_gif(self) -> bool:
        return self.video_preset == PRESET_GIF

    @property
    def scale_height(self) -> Optional[int]:
        return PRESET_HEIGHTS.get(self.video_preset)

    @property
    def has_crop(self) -> bool:
        """映像を切り抜くか (音声のみのときは無視する)。"""
        return self.crop is not None and not self.audio_only

    @property
    def requires_reencode(self) -> bool:
        """ストリームコピーでは実現できない設定か。"""
        return (self.audio_only or self.is_gif
                or self.scale_height is not None or self.has_crop)

    @property
    def effective_stream_copy(self) -> bool:
        return self.stream_copy and not self.requires_reencode

    def output_extension(self, source_ext: str) -> str:
        """このモードでの出力拡張子を決める。"""
        if self.audio_only:
            return AUDIO_ONLY_SPECS[self.audio_mode][0]
        if self.is_gif:
            return ".gif"
        if self.container and self.container != SAME_AS_SOURCE:
            return self.container
        return source_ext or ".mp4"

    def describe(self) -> str:
        """状態表示用の短い説明。"""
        if self.audio_only:
            return "{} で音声を抽出".format(self.output_extension("").lstrip("."). upper())
        parts = []
        parts.append("無劣化コピー" if self.effective_stream_copy else "再エンコード")
        if self.is_gif:
            parts.append("GIF")
        elif self.scale_height:
            parts.append("{}p".format(self.scale_height))
        if self.has_crop:
            parts.append("クロップ {}".format(self.crop.describe()))
        if self.video_only:
            parts.append("音声なし")
        return " / ".join(parts)


def build_cut_command(
    src: str,
    dst: str,
    start: float,
    end: float,
    settings: Optional[ExportSettings] = None,
    ffmpeg: Optional[str] = None,
    stream_copy: Optional[bool] = None,
) -> List[str]:
    """1 区間を切り出す ffmpeg コマンドを組み立てる。

    settings で音声モード・解像度プリセットを指定する。
    stream_copy 引数は後方互換のために残している。
    """
    ffmpeg = ffmpeg or require_ffmpeg()
    if settings is None:
        settings = ExportSettings(stream_copy=True if stream_copy is None else stream_copy)
    elif stream_copy is not None:
        settings = replace(settings, stream_copy=stream_copy)

    duration = max(0.0, end - start)
    ext = os.path.splitext(dst)[1].lower()

    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    # -i より前の -ss は高速シーク (入力側シーク)
    cmd += ["-ss", "{:.3f}".format(max(0.0, start))]
    cmd += input_args(src) + ["-i", src, "-t", "{:.3f}".format(duration)]

    if settings.audio_only:
        # 音声のみ抽出
        cmd += ["-vn", "-sn", "-dn", "-map", "0:a:0?"]
        cmd += AUDIO_ONLY_SPECS[settings.audio_mode][1]
    elif settings.is_gif:
        # GIF は音声を持てない
        cmd += ["-map", "0:v:0?", "-an", "-sn", "-dn"]
        # クロップは GIF のパレット生成より前に済ませる
        chain = _filter_chain(settings,
                              _GIF_FILTER.format(fps=GIF_FPS, width=GIF_WIDTH))
        cmd += ["-vf", chain, "-loop", "0"]
    else:
        # 映像 1 本 (+ 音声)。字幕やデータは非互換を避けて捨てる
        cmd += ["-map", "0:v:0?"]
        if settings.video_only:
            cmd += ["-an", "-sn", "-dn"]
        else:
            cmd += ["-map", "0:a?", "-sn", "-dn"]

        if settings.effective_stream_copy:
            cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero"]
        else:
            height = settings.scale_height
            scale = None
            if height:
                # 元より大きくしない。-2 は偶数に丸めるため (H.264 の制約)
                scale = "scale=w=-2:h=min({}\\,ih)".format(height)
            chain = _filter_chain(settings, scale)
            if chain:
                cmd += ["-vf", chain]
            encoder = list(_REENCODE_PRESETS.get(ext, _REENCODE_PRESETS["_default"]))
            if settings.video_only:
                # 音声コーデック指定は不要なので取り除く
                encoder = _strip_audio_args(encoder)
            cmd += encoder

    if ext in (".mp4", ".mov", ".m4v"):
        cmd += ["-movflags", "+faststart"]

    cmd.append(dst)
    return cmd


def _filter_chain(settings: "ExportSettings", tail: Optional[str] = None) -> str:
    """-vf に渡すフィルタ列を組み立てる。

    クロップは必ず先頭に置く。縮小やパレット生成より前に画素を捨てた方が
    速く、切り抜き後の大きさを基準に縮小できるため。
    """
    parts = []
    if settings.has_crop:
        parts.append(settings.crop.filter_arg)
    if tail:
        parts.append(tail)
    return ",".join(parts)


def _strip_audio_args(args: List[str]) -> List[str]:
    """-c:a / -b:a などの音声向け引数を取り除く。"""
    cleaned: List[str] = []
    skip = False
    for token in args:
        if skip:
            skip = False
            continue
        if token in ("-c:a", "-b:a", "-acodec"):
            skip = True
            continue
        cleaned.append(token)
    return cleaned


def write_concat_list(path: str, segments: Sequence[str]) -> None:
    """concat demuxer 用のリストファイルを書き出す。

    パスは単一引用符で囲む決まりなので、値の中の ' だけを退避させる。
    """
    with open(path, "w", encoding="utf-8") as handle:
        for segment in segments:
            handle.write("file '{}'\n".format(
                os.path.abspath(segment).replace("'", "'\\''")))


def build_concat_command(list_file: str, dst: str,
                         ffmpeg: Optional[str] = None) -> List[str]:
    """複数の中間ファイルを 1 本に繋ぐコマンド。

    すべて同じ設定で切り出した断片なので、再エンコードせずに
    demuxer 側で連結できる (一瞬で終わり、画質も落ちない)。
    """
    ffmpeg = ffmpeg or require_ffmpeg()
    ext = os.path.splitext(dst)[1].lower()
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
           "-f", "concat", "-safe", "0", "-i", list_file, "-c", "copy"]
    if ext in (".mp4", ".mov", ".m4v"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(dst)
    return cmd


@dataclass
class FFmpegResult:
    returncode: int = -1
    cancelled: bool = False
    log: str = ""
    command: Sequence[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.cancelled


def run_ffmpeg(
    cmd: Sequence[str],
    total_duration: float = 0.0,
    on_progress: Optional[Callable[[float], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> FFmpegResult:
    """ffmpeg を実行し、進捗 (0.0-1.0) を on_progress へ通知する。

    -progress pipe:1 の out_time を読み取って進捗率に変換する。
    cancel_event がセットされたらプロセスを停止する。
    """
    full_cmd = list(cmd)
    # 出力ファイル名の直前に -progress を差し込む
    full_cmd = full_cmd[:-1] + ["-progress", "pipe:1", "-nostats"] + full_cmd[-1:]

    result = FFmpegResult(command=full_cmd)
    log_tail: deque = deque(maxlen=40)

    try:
        proc = popen_hidden(
            full_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=1,
            universal_newlines=True,
        )
    except OSError as exc:
        result.log = "ffmpeg を起動できませんでした: {}".format(exc)
        return result

    def _drain_stderr() -> None:
        try:
            for line in proc.stderr:
                line = line.strip()
                if line:
                    log_tail.append(line)
        except (ValueError, OSError):
            pass

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    try:
        for line in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                result.cancelled = True
                terminate_process(proc)
                break
            if on_progress is None or total_duration <= 0:
                continue
            match = _OUT_TIME_RE.search(line)
            if match:
                secs = (int(match.group(1)) * 3600 + int(match.group(2)) * 60
                        + float(match.group(3)))
                on_progress(max(0.0, min(1.0, secs / total_duration)))
    except (ValueError, OSError):
        pass
    finally:
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            terminate_process(proc)
        err_thread.join(timeout=1.0)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass

    result.returncode = proc.returncode if proc.returncode is not None else -1
    result.log = "\n".join(log_tail)
    if result.ok and on_progress is not None:
        on_progress(1.0)
    return result


def terminate_process(proc: subprocess.Popen) -> None:
    """ffmpeg を穏やかに止め、駄目なら強制終了する。"""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except (subprocess.TimeoutExpired, OSError):
        try:
            proc.kill()
        except OSError:
            pass


_hwaccel_cache: List[Optional[str]] = [None]


def available_hwaccel() -> str:
    """実際に使えるハードウェアデコードの種類を返す (使えなければ空文字)。

    設定された種類を ffmpeg が対応していない場合、そのまま -hwaccel を
    渡すとデコード自体が失敗してプレビューが出なくなる。ここで
    `ffmpeg -hwaccels` と突き合わせて安全側に倒す。
    """
    if _hwaccel_cache[0] is not None:
        return _hwaccel_cache[0]

    from .config import hwaccel_mode

    mode = hwaccel_mode()
    if mode in ("", "off", "none"):
        _hwaccel_cache[0] = ""
        return ""
    if mode == "auto":
        # auto は ffmpeg 側が判断し、使えなければソフトデコードに落ちる
        _hwaccel_cache[0] = "auto"
        return "auto"

    path = find_ffmpeg()
    if not path:
        _hwaccel_cache[0] = ""
        return ""
    try:
        completed = run_hidden([path, "-hide_banner", "-hwaccels"],
                               stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=15)
        listed = completed.stdout.decode("utf-8", "replace").split()
    except (OSError, subprocess.SubprocessError):
        listed = []

    _hwaccel_cache[0] = mode if mode in listed else ""
    return _hwaccel_cache[0]


def hwaccel_args() -> List[str]:
    """-i の前に置くハードウェアデコード指定。"""
    mode = available_hwaccel()
    return ["-hwaccel", mode] if mode else []


def ffmpeg_version() -> str:
    """バージョン文字列 (見つからなければ空文字)。"""
    path = find_ffmpeg()
    if not path:
        return ""
    try:
        completed = run_hidden(
            [path, "-version"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=10)
        first = completed.stdout.decode("utf-8", "replace").splitlines()[0]
        return first.strip()
    except (OSError, IndexError, subprocess.SubprocessError):
        return ""
