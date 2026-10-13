"""ffmpeg / ffprobe の探索と、切り出しコマンドの生成・実行。

ffmpeg-python などのラッパーは使わず subprocess で直接呼び出している。
理由は (1) 進捗を -progress から正確に拾えること、(2) 依存を減らして
PyInstaller での同梱を簡単にすること。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import watchdog
from .config import (AUDIO_BOTH, AUDIO_ONLY_SPECS, AUDIO_VIDEO_ONLY,
                     ENCODER_AUTO, ENCODER_CPU, ENCODER_CPU_LABEL,
                     EXPORT_HANG_TIMEOUT, GIF_FPS, STREAM_HANG_TIMEOUT,
                     GIF_WIDTH, PRESET_GIF, PRESET_HEIGHTS, PRESET_ORIGINAL,
                     SAME_AS_SOURCE, resource_dir)

_log = logging.getLogger("split.ffmpeg")

# Windows でコンソールウィンドウを一瞬も出さないためのフラグ。
# subprocess.CREATE_NO_WINDOW は Windows の Python 3.7+ にのみ存在する。
IS_WINDOWS = sys.platform == "win32"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

_OUT_TIME_RE = re.compile(r"out_time=(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
# -progress の中で「処理が進んだ」ことを表す項目 (watchdog の合図に使う)
_HEARTBEAT_KEYS = ("out_time_us", "total_size", "frame")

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


# 出力の受け取り ---------------------------------------------------------------
# 巨大な動画 (1 本 10GB 超) を解析すると、パケット一覧などの出力も大きくなる。
# communicate() で丸ごと受け取らず、行単位で読むか上限付きで受け取る。
MAX_LINE_BYTES = 64 * 1024            # 1 行の上限 (超えた行は読み捨てる)
MAX_CAPTURE_BYTES = 4 * 1024 * 1024   # メタ情報として受け取る出力の上限
_READ_CHUNK = 64 * 1024


@dataclass
class StreamResult:
    """read_lines() の結果。"""

    returncode: Optional[int] = None
    lines: int = 0             # on_line へ渡した行数
    bad_lines: int = 0         # on_line が例外を出した (解釈できなかった) 行数
    long_lines: int = 0        # 長すぎて読み捨てた行数
    hung: bool = False         # 無応答で止めた
    cancelled: bool = False    # 中止要求で止めた
    error: str = ""            # 起動や読み取りの失敗

    @property
    def ok(self) -> bool:
        return not (self.hung or self.cancelled or self.error)


def read_lines(cmd: Sequence[str], on_line: Callable[[str], None],
               source: str = "stdout", name: str = "ffprobe",
               hang_timeout: float = STREAM_HANG_TIMEOUT,
               cancel_event: Optional[threading.Event] = None,
               max_line_bytes: int = MAX_LINE_BYTES) -> StreamResult:
    """外部プロセスの出力 (source = "stdout" / "stderr") を 1 行ずつ処理する。

    出力全体をメモリに溜めないので、何十万行あっても使用量は一定で済む。
    無応答は watchdog で検知して止め (出力が続いている限り時間制限は
    かけない)、cancel_event がセットされればすぐ止める。on_line が例外を
    出した行は数えるだけで飛ばし、残りの行の処理は続ける。
    """
    result = StreamResult()
    pipes = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    pipes[source] = subprocess.PIPE
    try:
        proc = popen_hidden(cmd, **pipes)
    except (OSError, ValueError) as exc:
        result.error = str(exc)
        return result
    lower_priority(proc)
    watch = watchdog.watch(proc, name, hang_timeout, cancel_event=cancel_event)
    stream = getattr(proc, source)
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                break
            line = stream.readline(max_line_bytes)
            if not line:
                break
            watch.beat()
            if len(line) >= max_line_bytes and not line.endswith(b"\n"):
                # 改行の無い巨大な出力: 行末まで読み捨てて次へ進む
                result.long_lines += 1
                while line and not line.endswith(b"\n"):
                    line = stream.readline(max_line_bytes)
                    watch.beat()
                continue
            result.lines += 1
            try:
                on_line(line.decode("utf-8", "replace").rstrip("\r\n"))
            except Exception:
                result.bad_lines += 1
    except (OSError, ValueError) as exc:
        result.error = str(exc)
    finally:
        watch.close()
        try:
            stream.close()
        except OSError:
            pass
        _finish(proc)
    result.hung = watch.hung
    result.cancelled = watch.cancelled or bool(
        cancel_event is not None and cancel_event.is_set())
    result.returncode = proc.returncode
    if result.bad_lines or result.long_lines:
        _log.warning("%s: 解釈できない行 %d / 長すぎる行 %d を飛ばしました",
                     name, result.bad_lines, result.long_lines)
    return result


def run_capped(cmd: Sequence[str], source: str = "stdout",
               timeout: float = 30.0, max_bytes: int = MAX_CAPTURE_BYTES,
               name: str = "ffprobe") -> Optional[bytes]:
    """出力を上限付きで受け取る (メタ情報の取得向け)。

    timeout 秒で終わらないとき、または出力が max_bytes を超えたときは
    異常とみなしてプロセスを止め、None を返す。
    """
    pipes = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    pipes[source] = subprocess.PIPE
    try:
        proc = popen_hidden(cmd, **pipes)
    except (OSError, ValueError) as exc:
        _log.warning("%s を起動できませんでした: %s", name, exc)
        return None

    expired = threading.Event()

    def expire() -> None:
        expired.set()
        try:
            proc.kill()     # 読み取りで待っているスレッドにも EOF が届く
        except OSError:
            pass

    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    timer.start()
    stream = getattr(proc, source)
    chunks: List[bytes] = []
    size = 0
    overflow = False
    try:
        while True:
            data = stream.read1(_READ_CHUNK) if hasattr(stream, "read1") \
                else stream.read(_READ_CHUNK)
            if not data:
                break
            size += len(data)
            if size > max_bytes:
                overflow = True
                break
            chunks.append(data)
    except (OSError, ValueError) as exc:
        _log.warning("%s の出力を読めませんでした: %s", name, exc)
        return None
    finally:
        timer.cancel()
        try:
            stream.close()
        except OSError:
            pass
        _finish(proc)

    if expired.is_set():
        _log.warning("%s が %.0f 秒で終わらなかったため止めました", name, timeout)
        return None
    if overflow:
        _log.warning("%s の出力が %d バイトを超えたため打ち切りました", name, max_bytes)
        return None
    return b"".join(chunks)


def _finish(proc: subprocess.Popen) -> None:
    """出力を読み終えたプロセスの終了を少し待ち、残っていれば止める。"""
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        terminate_process(proc)
    except OSError:
        pass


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
    audio_streams: int = 0          # 音声トラックの数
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


def probe(path: str, timeout: Optional[float] = None) -> Optional[VideoInfo]:
    """動画情報を取得する。

    ffprobe があればそれを使い、無ければ ffmpeg の出力を解析する
    (配布用の .app には ffprobe を同梱しないため)。

    timeout を渡すと、二つの方法を合わせてその秒数で打ち切る
    (壊れたファイルで ffprobe と ffmpeg の両方が待たされるのを防ぐ)。
    省略時はそれぞれ 30 秒まで待つ。
    """
    if timeout is None:
        info = _probe_via_ffprobe(path)
        if info is not None:
            return info
        return _probe_via_ffmpeg(path)

    deadline = time.monotonic() + timeout
    info = _probe_via_ffprobe(path, timeout=timeout)
    if info is not None:
        return info
    remaining = deadline - time.monotonic()
    if remaining < 1.0:
        _log.warning("解析が時間内に終わりませんでした (%.0f 秒): %s", timeout, path)
        return None
    return _probe_via_ffmpeg(path, timeout=remaining)


def _probe_via_ffmpeg(path: str, timeout: float = 30.0) -> Optional[VideoInfo]:
    """`ffmpeg -i` が標準エラーへ出す情報から必要な項目を拾う。"""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return None
    raw = run_capped([ffmpeg, "-hide_banner", "-nostdin"] + input_args(path)
                     + ["-i", path], source="stderr", timeout=timeout,
                     name="ffmpeg (メタ情報)")
    if raw is None:
        return None
    text = raw.decode("utf-8", "replace")
    if "Stream #" not in text:
        return None
    try:
        return _info_from_ffmpeg_text(path, text)
    except Exception:       # 書式の違う出力でもアプリは止めない
        _log.warning("ffmpeg の出力を解釈できませんでした: %s", path, exc_info=True)
        return None


def _info_from_ffmpeg_text(path: str, text: str) -> VideoInfo:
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
        if audio:
            info.audio_streams += 1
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


def _probe_via_ffprobe(path: str, timeout: float = 30.0) -> Optional[VideoInfo]:
    ffprobe = find_ffprobe()
    if not ffprobe:
        return None
    # 使う項目だけを出させる。-show_streams だと DJI などのデータトラック
    # (テレメトリ・タイムコード) やタグまで全部出てきて、出力が無駄に膨らむ。
    cmd = [
        ffprobe, "-v", "error",
        "-show_entries",
        "format=duration,size,format_name:"
        "stream=codec_type,codec_name,width,height,avg_frame_rate,"
        "r_frame_rate,duration,sample_rate,channels",
        "-of", "json",
    ] + input_args(path) + ["-i", path]
    raw = run_capped(cmd, timeout=timeout, name="ffprobe (メタ情報)")
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
        return _info_from_ffprobe(path, data)
    except Exception:       # 想定外の形の JSON でもアプリは止めない
        _log.warning("ffprobe の出力を解釈できませんでした: %s", path, exc_info=True)
        return None


def _info_from_ffprobe(path: str, data: dict) -> VideoInfo:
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
        elif kind == "audio":
            info.audio_streams += 1
            if info.audio_streams > 1:
                continue            # 詳細は 1 本目の音声トラックから取る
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
# 映像エンコーダー (H.264)
# --------------------------------------------------------------------------

# 画質固定モードを使えないエンコーダーは -b:v で指定する。値は出力の
# 画素数で変わるので、コマンドを組み立てるときにこの印を置き換える。
BITRATE_TOKEN = "{bitrate}"

# 1 画素・1 秒あたりのビット数 (1080p で約 10Mbps)。VideoToolbox で
# 1600x900 を 7.2Mbps にしたとき、SSIM が libx264 -crf 18 と同等以上だった。
_BITS_PER_PIXEL = 5
_DEFAULT_BITRATE = "10M"     # 出力の大きさが分からないとき


@dataclass(frozen=True)
class VideoEncoder:
    """再エンコードに使う H.264 エンコーダー。"""

    name: str                       # ffmpeg のエンコーダー名
    vendor: str                     # ログに添える短い名前 (NVIDIA / Apple / CPU)
    label: str                      # 選択肢に出す名前
    pix_fmt: str                    # 渡す画素形式 (いずれも 8bit 4:2:0)
    options: Tuple[str, ...] = ()   # 速度と画質のオプション
    hardware: bool = True

    def describe(self) -> str:
        """ログ用の表記 (例: h264_nvenc (NVIDIA))。"""
        return "{} ({})".format(self.name, self.vendor)

    def video_args(self, output_size: Tuple[int, int] = (0, 0)) -> List[str]:
        """-c:v 以降の映像エンコード引数。"""
        options = [estimate_bitrate(*output_size) if token == BITRATE_TOKEN else token
                   for token in self.options]
        return ["-c:v", self.name] + options + ["-pix_fmt", self.pix_fmt]


# ハードウェアで書き出せないときの受け皿。
# -threads 0 (全コアを使う) は ffmpeg の既定値と同じだが、意図を明示しておく。
# 付けても付けなくても出力は同一で、速度も変わらなかった (M5 で実測)。
SOFTWARE_ENCODER = VideoEncoder(
    name="libx264", vendor="CPU", label=ENCODER_CPU_LABEL, pix_fmt="yuv420p",
    options=("-preset", "veryfast", "-crf", "18", "-threads", "0"), hardware=False)

# ハードウェアエンコーダーの候補 (優先順)。
#   (エンコーダー名, ベンダー, 表示名, 画素形式, オプションの候補)
# オプションは先頭から試し書きし、最初に通ったものを使う。後ろほど古い
# ドライバや機種でも通る無難な指定にしている。
# qsv / amf は yuv420p を受け付けないので nv12 で渡す。
_HARDWARE_CANDIDATES = (
    ("h264_nvenc", "NVIDIA", "NVIDIA NVENC", "yuv420p", (
        # CQP (量子化値固定)。レート制御を行わないぶん処理が軽い。
        # -qp は P フレームの値で、I / B は ffmpeg の既定の係数で上下する
        ("-preset", "p4", "-tune", "hq", "-rc", "constqp", "-qp", "21"),
        # p1-p7 を知らない古いドライバ (NVENC SDK 10 未満) 向け
        ("-preset", "fast", "-rc", "constqp", "-qp", "21"),
    )),
    ("h264_videotoolbox", "Apple", "Apple VideoToolbox", "yuv420p", (
        # CQP。-qmin と -qmax を同じ値にすると QP が固定される (macOS 13 以降)。
        # QP 26 は -q:v 65 と SSIM もサイズも一致し、libx264 -crf 18 と同等 (M5 で実測)。
        # -q:v も残すのは、qmin/qmax を無視する OS でも画質指定を効かせるため
        ("-allow_sw", "1", "-realtime", "0", "-q:v", "65", "-qmin", "26", "-qmax", "26"),
        # -q:v (画質固定) だけ。Apple Silicon でのみ使える
        ("-allow_sw", "1", "-realtime", "0", "-q:v", "65"),
        # Intel Mac はビットレートで指定する
        ("-allow_sw", "1", "-realtime", "0", "-b:v", BITRATE_TOKEN),
    )),
    ("h264_qsv", "Intel", "Intel Quick Sync (QSV)", "nv12", (
        # -global_quality だけを指定すると ICQ (画質固定) になる
        ("-preset", "veryfast", "-global_quality", "20"),
        # ICQ に対応しないドライバ (Linux の一部など) 向け
        ("-preset", "veryfast", "-b:v", BITRATE_TOKEN),
    )),
    ("h264_amf", "AMD", "AMD AMF", "nv12", (
        ("-quality", "speed", "-rc", "cqp", "-qp_i", "18", "-qp_p", "20", "-qp_b", "22"),
        ("-quality", "speed", "-b:v", BITRATE_TOKEN),
    )),
)

# `ffmpeg -encoders` の 1 行 (例: " V....D h264_nvenc  NVIDIA NVENC H.264 encoder")
_ENCODER_LINE_RE = re.compile(r"^\s*V[A-Z.]{5}\s+(\S+)", re.MULTILINE)

_encoder_lock = threading.Lock()
_encoder_cache: Dict[str, List[VideoEncoder]] = {}


def estimate_bitrate(width: int, height: int) -> str:
    """ビットレートで指定するエンコーダー向けの目標値。"""
    if width <= 0 or height <= 0:
        return _DEFAULT_BITRATE
    return "{}k".format(max(1000, width * height * _BITS_PER_PIXEL // 1000))


def hardware_encoder_label(name: str) -> str:
    """エンコーダー名から表示名を引く (知らない名前ならそのまま返す)。"""
    for candidate in _HARDWARE_CANDIDATES:
        if candidate[0] == name:
            return candidate[2]
    return name


_FILTER_LINE_RE = re.compile(r"^\s*[A-Z.]{2,3}\s+(\S+)\s+\S+->\S+", re.MULTILINE)


def listed_filters(ffmpeg: str) -> set:
    """`ffmpeg -filters` に載っているフィルター名 (シーン検出の可否の確認用)。"""
    raw = run_capped([ffmpeg, "-hide_banner", "-filters"], timeout=15,
                     name="ffmpeg (フィルター一覧)")
    if raw is None:
        return set()
    return set(_FILTER_LINE_RE.findall(raw.decode("utf-8", "replace")))


def listed_encoders(ffmpeg: str) -> set:
    """`ffmpeg -encoders` に載っている映像エンコーダー名。"""
    try:
        completed = run_hidden([ffmpeg, "-hide_banner", "-encoders"],
                               stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return set()
    return set(_ENCODER_LINE_RE.findall(completed.stdout.decode("utf-8", "replace")))


def _try_encoder(ffmpeg: str, encoder: VideoEncoder) -> str:
    """数フレームを試し書きする。通れば空文字、駄目なら理由を返す。"""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
           "-f", "lavfi", "-i", "color=c=black:s=1280x720:r=30:d=0.1"]
    cmd += encoder.video_args((1280, 720)) + ["-an", "-f", "null", "-"]
    try:
        completed = run_hidden(cmd, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc) or type(exc).__name__
    if completed.returncode == 0:
        return ""
    lines = completed.stderr.decode("utf-8", "replace").strip().splitlines()
    return lines[0] if lines else "code {}".format(completed.returncode)


def detect_hardware_encoders(ffmpeg: Optional[str] = None,
                             refresh: bool = False) -> List[VideoEncoder]:
    """この PC で使えるハードウェア H.264 エンコーダーを優先順に返す。

    `ffmpeg -encoders` に載っていても使えるとは限らない。Windows 向けの
    配布版 ffmpeg は GPU の有無に関係なく nvenc / qsv / amf をすべて含むので、
    一覧だけで選ぶと NVIDIA の無い PC でも h264_nvenc を選んで毎回失敗する。
    そこで一覧にあるものだけ、数フレームの試し書きで初期化できるかを確かめる。

    結果は ffmpeg ごとにキャッシュする。起動時の検出と書き出しの開始が
    重なっても試し書きが二重に走らないよう、ロックで直列化している。
    """
    ffmpeg = ffmpeg or find_ffmpeg()
    if not ffmpeg:
        return []
    with _encoder_lock:
        if not refresh and ffmpeg in _encoder_cache:
            return list(_encoder_cache[ffmpeg])

        listed = listed_encoders(ffmpeg)
        found: List[VideoEncoder] = []
        for name, vendor, label, pix_fmt, variants in _HARDWARE_CANDIDATES:
            if name not in listed:
                continue
            reason = ""
            for options in variants:
                encoder = VideoEncoder(name, vendor, label, pix_fmt, options)
                reason = _try_encoder(ffmpeg, encoder)
                if not reason:
                    found.append(encoder)
                    break
            if reason:
                _log.info("%s は ffmpeg に含まれていますが使用できません: %s",
                          name, reason)
        _encoder_cache[ffmpeg] = found

    _log.info("H.264 ハードウェアエンコーダー: %s",
              ", ".join(encoder.describe() for encoder in found) or "なし")
    return list(found)


def choose_video_encoder(preference: str, available: Sequence[VideoEncoder]
                         ) -> Tuple[VideoEncoder, str]:
    """設定と検出結果から、使うエンコーダーを決める (検出はしない)。

    2 つ目の戻り値は、選択どおりにならなかったときの説明 (ログ用)。
    """
    if preference == ENCODER_CPU:
        return SOFTWARE_ENCODER, ""
    note = ""
    if preference and preference != ENCODER_AUTO:
        for encoder in available:
            if encoder.name == preference:
                return encoder, ""
        # 別の PC から設定を引き継いだときなど。速さを優先して自動選択に倒す
        note = "{} は使用できないため自動で選び直しました".format(
            hardware_encoder_label(preference))
    if available:
        return available[0], note
    return SOFTWARE_ENCODER, note or "ハードウェアエンコーダーが見つかりません"


def resolve_video_encoder(preference: str, ffmpeg: Optional[str] = None
                          ) -> Tuple[VideoEncoder, str]:
    """必要なら検出したうえで、使うエンコーダーを決める。

    初回の検出は試し書きを伴うため、UI スレッドからは呼ばないこと。
    """
    if preference == ENCODER_CPU:
        return SOFTWARE_ENCODER, ""
    return choose_video_encoder(preference, detect_hardware_encoders(ffmpeg))


# --------------------------------------------------------------------------
# 書き出し設定
# --------------------------------------------------------------------------

# 再エンコード時のコーデック (出力コンテナ別)。
# ここに無いコンテナは H.264 + AAC で、映像エンコーダーは VideoEncoder で選ぶ。
_REENCODE_PRESETS = {
    ".webm": ["-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-c:a", "libopus", "-b:a", "128k"],
}
_H264_AUDIO_ARGS = ["-c:a", "aac", "-b:a", "192k"]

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
    # H.264 で再エンコードするときのエンコーダー (ENCODER_AUTO / ENCODER_CPU / 名前)
    encoder: str = ENCODER_AUTO
    # 元動画の大きさ。ビットレートで指定するエンコーダーの目安にだけ使う
    frame_size: Tuple[int, int] = (0, 0)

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

    @property
    def output_size(self) -> Tuple[int, int]:
        """再エンコード後の映像の大きさ (元の大きさが不明なら 0)。"""
        width, height = self.frame_size
        if self.has_crop:
            width, height = self.crop.width, self.crop.height
        target = self.scale_height
        if target and 0 < target < height:
            width, height = width * target // height, target
        return width, height

    def encodes_h264(self, ext: str) -> bool:
        """ext へ書き出すとき、H.264 の再エンコードを行うか。

        build_cut_command の分岐と対応させている。これが True のときだけ
        エンコーダーの選択とハードウェア失敗時のやり直しが意味を持つ。
        """
        return (not (self.effective_stream_copy or self.audio_only or self.is_gif)
                and ext.lower() not in _REENCODE_PRESETS)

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
    video_encoder: Optional[VideoEncoder] = None,
) -> List[str]:
    """1 区間を切り出す ffmpeg コマンドを組み立てる。

    settings で音声モード・解像度プリセットを指定する。
    video_encoder は H.264 で再エンコードするときに使う (省略時は libx264)。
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
            chain = _filter_chain(settings, _scale_filter(settings))
            if chain:
                cmd += ["-vf", chain]
            cmd += _encode_args(ext, settings, video_encoder,
                                with_audio=not settings.video_only)

    if ext in (".mp4", ".mov", ".m4v"):
        cmd += ["-movflags", "+faststart"]

    cmd.append(dst)
    return cmd


# 1 回の ffmpeg で結合するときに同時に開く入力の上限を決める画素数の予算。
# 入力ごとにデコーダーのバッファを持つため、4K では 1 入力あたり約 90MB
# 増える (4K x16 で 1.9GB、1080p x32 で 0.7GB。M5 で実測)。4K 8 本ぶん
# (約 1.2GB) に収まるようにし、超えるときは区間ごとの方式に任せる。
_JOIN_PIXEL_BUDGET = 8 * 3840 * 2160
_JOIN_MAX_INPUTS = 64       # Windows のコマンドライン長 (32767 文字) にも余裕を残す


def join_input_limit(width: int, height: int) -> int:
    """1 回の結合で開いてよい入力の数 (解像度が不明なら 0 = 使わない)。"""
    if width <= 0 or height <= 0:
        return 0
    return max(2, min(_JOIN_MAX_INPUTS, _JOIN_PIXEL_BUDGET // (width * height)))


def single_pass_streams(infos: Sequence[Optional["VideoInfo"]],
                        settings: "ExportSettings") -> Optional[Tuple[bool, bool]]:
    """1 回の結合に使う (映像, 音声) の有無。使えない組み合わせなら None。

    concat フィルタは全区間でストリームの数と映像の大きさが揃っている必要が
    ある。音声トラックが複数ある素材も除外する。区間ごとの方式では連結時の
    既定の選択 (チャンネル数の多いトラック) で 1 本が残り、1 本目を使う
    こちらと結果が変わりうるため。
    """
    if not infos or any(info is None for info in infos):
        return None
    audio_counts = {info.audio_streams for info in infos}
    if settings.audio_only:
        return (False, True) if min(audio_counts) >= 1 else None
    if any(not info.video_codec for info in infos):
        return None
    if len({(info.width, info.height) for info in infos}) != 1:
        return None
    if settings.is_gif or settings.video_only:
        return True, False
    if audio_counts == {0}:
        return True, False
    if audio_counts == {1}:
        return True, True
    return None     # 音声の有無が混在 / 複数トラック


def build_join_command(
    segments: Sequence[Tuple[str, float, float]],
    dst: str,
    settings: "ExportSettings",
    with_video: bool,
    with_audio: bool,
    ffmpeg: Optional[str] = None,
    video_encoder: Optional[VideoEncoder] = None,
) -> List[str]:
    """複数区間を 1 回の ffmpeg で切り出して繋ぐ (再エンコード専用)。

    各区間を入力側シーク (-ss / -t) で開き、concat フィルタで繋いでから
    1 回だけエンコードする。区間ごとに書き出して連結する方式と比べて、
    中間ファイルを作らず、エンコーダーの初期化も 1 回で済む
    (1080p 12 区間の VideoToolbox で 4.3 秒 → 2.4 秒)。
    concat フィルタは区間ごとに映像と音声の長さを揃えて繋ぐため、
    A/V のずれも小さい (実測で最大 70ms → 17ms)。

    ffmpeg の標準入出力で MPEG-TS を繋ぐ方式も試したが、区間の継ぎ目で
    DTS が逆行し、音ズレも最大 270ms に広がったため採用していない。
    """
    ffmpeg = ffmpeg or require_ffmpeg()
    ext = os.path.splitext(dst)[1].lower()
    count = len(segments)

    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    for path, start, end in segments:
        cmd += ["-ss", "{:.3f}".format(max(0.0, start)),
                "-t", "{:.3f}".format(max(0.0, end - start))]
        cmd += input_args(path) + ["-i", path]

    pads = "".join(
        ("[{}:v:0]".format(index) if with_video else "")
        + ("[{}:a:0]".format(index) if with_audio else "")
        for index in range(count))
    graph = "{}concat=n={}:v={}:a={}".format(
        pads, count, int(with_video), int(with_audio))
    graph += ("[vcat]" if with_video else "") + ("[acat]" if with_audio else "")

    if settings.audio_only:
        cmd += ["-filter_complex", graph, "-map", "[acat]"]
        cmd += AUDIO_ONLY_SPECS[settings.audio_mode][1]
    elif settings.is_gif:
        # 全区間の大きさは揃っているので、クロップは連結後に 1 回だけ掛ければよい
        chain = _filter_chain(settings, _GIF_FILTER.format(fps=GIF_FPS, width=GIF_WIDTH))
        graph += ";[vcat]{}[vout]".format(chain)
        cmd += ["-filter_complex", graph, "-map", "[vout]", "-loop", "0"]
    else:
        chain = _filter_chain(settings, _scale_filter(settings))
        video_label = "[vcat]"
        if chain:
            graph += ";[vcat]{}[vout]".format(chain)
            video_label = "[vout]"
        cmd += ["-filter_complex", graph, "-map", video_label]
        if with_audio:
            cmd += ["-map", "[acat]"]
        cmd += _encode_args(ext, settings, video_encoder, with_audio)

    if ext in (".mp4", ".mov", ".m4v"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(dst)
    return cmd


def _scale_filter(settings: "ExportSettings") -> Optional[str]:
    """解像度プリセットの縮小フィルタ (元のままなら None)。"""
    height = settings.scale_height
    if not height:
        return None
    # 元より大きくしない。-2 は偶数に丸めるため (H.264 の制約)
    return "scale=w=-2:h=min({}\\,ih)".format(height)


def _encode_args(ext: str, settings: "ExportSettings",
                 video_encoder: Optional[VideoEncoder], with_audio: bool) -> List[str]:
    """再エンコードのコーデック指定 (映像 + 音声)。"""
    if ext in _REENCODE_PRESETS:
        args = list(_REENCODE_PRESETS[ext])
    else:
        args = (video_encoder or SOFTWARE_ENCODER).video_args(
            settings.output_size) + _H264_AUDIO_ARGS
    if not with_audio:
        # 音声コーデック指定は不要なので取り除く
        args = _strip_audio_args(args)
    return args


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
    # H.264 の再エンコードに使ったエンコーダー (describe() の表記。使っていなければ空)
    encoder: str = ""
    # 無応答のため watchdog が強制終了した
    hung: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.cancelled


def run_ffmpeg(
    cmd: Sequence[str],
    total_duration: float = 0.0,
    on_progress: Optional[Callable[[float], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    hang_timeout: Optional[float] = None,
    low_priority: bool = False,
) -> FFmpegResult:
    """ffmpeg を実行し、進捗 (0.0-1.0) を on_progress へ通知する。

    low_priority=True なら優先度を下げる (プロキシ生成など裏方の処理向け)。

    -progress pipe:1 の out_time を読み取って進捗率に変換する。
    cancel_event がセットされたらプロセスを停止する。

    watchdog で監視し、進捗が hang_timeout 秒進まず CPU も使っていなければ
    固まったとみなして強制終了する (result.hung)。中止も監視スレッドが
    直接反映するので、ffmpeg が何も出力しなくなっていても効く。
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
    if low_priority:
        lower_priority(proc)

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

    hang_timeout = hang_timeout or EXPORT_HANG_TIMEOUT
    watch = watchdog.watch(proc, "ffmpeg", hang_timeout, cancel_event=cancel_event)
    # ffmpeg は処理が止まっていても 0.5 秒ごとに同じ値の進捗を出し続けるので、
    # 値が「変わった」ときだけを生きている合図にする
    latest: dict = {}
    try:
        for line in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                result.cancelled = True
                terminate_process(proc)
                break
            key, _, value = line.partition("=")
            if key in _HEARTBEAT_KEYS and latest.get(key) != value:
                latest[key] = value
                watch.beat()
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
        watch.close()
        err_thread.join(timeout=1.0)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass

    result.returncode = proc.returncode if proc.returncode is not None else -1
    result.cancelled = result.cancelled or watch.cancelled
    result.hung = watch.hung
    if watch.hung:
        log_tail.appendleft("ffmpeg が {:.0f} 秒以上応答しなかったため強制終了しました。".format(
            hang_timeout))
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
