"""動画の解析処理 (キーフレーム一覧 / フィルムストリップ用サムネイル)。

どちらも UI を止めないようワーカースレッドで実行し、結果はキュー経由で
受け渡す。動画を読み込み直したときは世代番号 (token) で古い結果を捨てる。
"""

from __future__ import annotations

import queue
import re
import subprocess
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image

from . import ffmpeg_tools
from .config import THUMBNAIL_COUNT, THUMBNAIL_HEIGHT, THUMBNAIL_WORKERS


def _hwaccel_args() -> List[str]:
    """デコードを伴う解析にもハードウェアデコードを使う。

    15 分の 4K HEVC などでは解析が重く、再生と CPU を奪い合ってしまうため。
    ffmpeg が対応していない種類は自動的に外れる。
    """
    return ffmpeg_tools.hwaccel_args()


# ---------------------------------------------------------------------------
# キーフレーム
# ---------------------------------------------------------------------------
_PTS_TIME_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")


def list_keyframes(path: str, timeout: float = 90.0) -> List[float]:
    """キーフレーム (I フレーム) の時刻一覧を秒で返す。

    ffprobe があればパケットのフラグから取る (デコード不要・最速)。
    無ければ ffmpeg の -skip_frame nokey で I フレームだけデコードして
    showinfo から拾う。どちらも 5 分の動画で 0.1 秒程度で終わる。
    配布用の .app には ffprobe が入らないため、この二段構えが要る。
    """
    times = _keyframes_via_ffprobe(path, timeout)
    if times:
        return times
    return _keyframes_via_ffmpeg(path, timeout)


def _keyframes_via_ffprobe(path: str, timeout: float) -> List[float]:
    ffprobe = ffmpeg_tools.find_ffprobe()
    if not ffprobe:
        return []

    cmd = [
        ffprobe, "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,flags",
        "-of", "csv=p=0",
    ] + ffmpeg_tools.input_args(path) + ["-i", path]
    try:
        completed = ffmpeg_tools.run_background(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return []

    times: List[float] = []
    for line in completed.stdout.decode("utf-8", "replace").splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2 or "K" not in parts[1]:
            continue
        try:
            times.append(float(parts[0]))
        except ValueError:
            continue  # pts_time が N/A のパケットは無視する

    times.sort()  # パケットはデコード順に出てくるので並べ直す
    return times


def _keyframes_via_ffmpeg(path: str, timeout: float) -> List[float]:
    """ffmpeg だけでキーフレーム位置を得る (ffprobe が無い環境用)。

    -skip_frame nokey により I フレーム以外はデコードされないため、
    全フレームを処理するより桁違いに速い。
    """
    ffmpeg = ffmpeg_tools.find_ffmpeg()
    if not ffmpeg:
        return []
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "info", "-nostdin",
    ] + _hwaccel_args() + ["-skip_frame", "nokey"] \
        + ffmpeg_tools.input_args(path) + [
        "-i", path,
        "-vf", "showinfo", "-an", "-sn", "-f", "null", "-",
    ]
    try:
        completed = ffmpeg_tools.run_background(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return []

    text = completed.stderr.decode("utf-8", "replace")
    times = []
    for match in _PTS_TIME_RE.finditer(text):
        try:
            times.append(float(match.group(1)))
        except ValueError:
            continue
    times.sort()
    return times


def nearest_keyframe(keyframes: List[float], seconds: float,
                     tolerance: Optional[float] = None) -> Optional[float]:
    """最も近いキーフレームの時刻を返す。見つからなければ None。"""
    if not keyframes:
        return None
    import bisect

    index = bisect.bisect_left(keyframes, seconds)
    candidates = []
    if index < len(keyframes):
        candidates.append(keyframes[index])
    if index > 0:
        candidates.append(keyframes[index - 1])
    if not candidates:
        return None
    best = min(candidates, key=lambda value: abs(value - seconds))
    if tolerance is not None and abs(best - seconds) > tolerance:
        return None
    return best


# ---------------------------------------------------------------------------
# サムネイル
# ---------------------------------------------------------------------------
def _thumbnail_size(src_width: int, src_height: int, height: int) -> Tuple[int, int]:
    """アスペクト比を保った偶数幅のサムネイルサイズ。"""
    if src_width <= 0 or src_height <= 0:
        return (int(height * 16 / 9) // 2 * 2, height)
    width = int(round(height * src_width / float(src_height)))
    return (max(2, width // 2 * 2), height)


def grab_thumbnail(path: str, seconds: float, size: Tuple[int, int],
                   timeout: float = 20.0) -> Optional[Image.Image]:
    """指定位置のフレームを縮小画像として取り出す。"""
    ffmpeg = ffmpeg_tools.find_ffmpeg()
    if not ffmpeg:
        return None
    width, height = size
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
    ] + _hwaccel_args() + ["-ss", "{:.3f}".format(max(0.0, seconds))] \
        + ffmpeg_tools.input_args(path) + [
        "-i", path,
        "-frames:v", "1", "-an", "-sn",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "{}x{}".format(width, height),
        "pipe:1",
    ]
    try:
        completed = ffmpeg_tools.run_background(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None

    expected = width * height * 3
    data = completed.stdout
    if not data or len(data) < expected:
        return None
    array = np.frombuffer(data[:expected], dtype=np.uint8).reshape(height, width, 3)
    return Image.fromarray(array.copy())


# ---------------------------------------------------------------------------
# 非同期の解析ワーカー
# ---------------------------------------------------------------------------
class MediaAnalyzer:
    """読み込んだ動画に対してキーフレームとサムネイルを非同期に集める。

    UI 側は poll_event() を定期的に呼ぶだけでよい。
    イベントは ("keyframes", [秒, ...]) / ("thumbnails", [Image または None, ...]) /
    ("done", None) の形で届く。サムネイルは常に分割数ぶんの長さで、
    まだ届いていない (または取り出せなかった) 枠は None になる。
    """

    def __init__(self, busy: Optional[Callable[[], bool]] = None) -> None:
        # True を返す間はサムネイルを 1 枚ずつ取り出す (再生中など)
        self._busy = busy
        self._events: "queue.Queue[Tuple[str, object]]" = queue.Queue()
        self._token = 0
        self._cancel = threading.Event()
        self._threads: List[threading.Thread] = []

    # ------------------------------------------------------------------
    def start(self, path: str, duration: float, size: Tuple[int, int],
              count: int = THUMBNAIL_COUNT, height: int = THUMBNAIL_HEIGHT) -> None:
        """解析を開始する (実行中の解析は破棄される)。"""
        self.cancel()
        self._token += 1
        token = self._token
        self._cancel = threading.Event()
        cancel = self._cancel

        self._threads = [
            threading.Thread(target=self._run_keyframes, args=(path, token, cancel),
                             name="split-keyframes", daemon=True),
            threading.Thread(
                target=self._run_thumbnails,
                args=(path, duration, size, count, height, token, cancel),
                name="split-thumbnails", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def cancel(self) -> None:
        """実行中の解析を打ち切る (スレッドの終了は待たない)。"""
        self._cancel.set()
        self._drain()

    def poll_event(self) -> Optional[Tuple[str, object]]:
        while True:
            try:
                token, event = self._events.get_nowait()
            except queue.Empty:
                return None
            if token == self._token:   # 古い動画の結果は捨てる
                return event

    def _drain(self) -> None:
        while True:
            try:
                self._events.get_nowait()
            except queue.Empty:
                return

    def _emit(self, token: int, event: Tuple[str, object]) -> None:
        self._events.put((token, event))

    # ------------------------------------------------------------------
    def _run_keyframes(self, path: str, token: int, cancel: threading.Event) -> None:
        try:
            keyframes = list_keyframes(path)
        except Exception:
            keyframes = []
        if not cancel.is_set():
            self._emit(token, ("keyframes", keyframes))

    def _run_thumbnails(self, path: str, duration: float, size: Tuple[int, int],
                        count: int, height: int, token: int,
                        cancel: threading.Event) -> None:
        if duration <= 0 or count <= 0:
            self._emit(token, ("done", None))
            return

        thumb_size = _thumbnail_size(size[0], size[1], height)
        # 各区間の中央を代表フレームにする (先頭/末尾の黒フレームを避ける)
        positions = [duration * (index + 0.5) / count for index in range(count)]
        # 届いた順ではなく位置どおりに埋める (並列なので完了順はばらばら)
        slots: List[Optional[Image.Image]] = [None] * count
        workers = max(1, min(THUMBNAIL_WORKERS, count))

        def grab(index: int) -> Tuple[int, Optional[Image.Image]]:
            if cancel.is_set():
                return index, None
            try:
                return index, grab_thumbnail(path, positions[index], thumb_size)
            except Exception:
                return index, None   # 1 枚の失敗で帯全体を止めない

        pool = ThreadPoolExecutor(max_workers=workers,
                                  thread_name_prefix="split-thumbnail")
        pending = list(range(count))
        running: set = set()
        finished = 0
        try:
            while pending or running:
                if cancel.is_set():
                    return
                # 再生中は 1 枚ずつにする。並列で取り出すと再生側のデコードと
                # 奪い合い、4K60 で破棄フレームが 11 → 20 に増えた (M5 で実測)。
                # 止まっている間は並列で一気に作る。
                limit = 1 if (self._busy is not None and self._busy()) else workers
                while pending and len(running) < limit:
                    running.add(pool.submit(grab, pending.pop(0)))
                # 再生の開始/停止に追従できるよう、短い間隔で見直す
                done, running = wait(running, timeout=0.1, return_when=FIRST_COMPLETED)
                for future in done:
                    index, image = future.result()
                    slots[index] = image
                    finished += 1
                    # 並列数ぶん届くごとに途中経過を流して、帯が徐々に埋まるようにする
                    if finished % workers == 0 and finished < count:
                        self._emit(token, ("thumbnails", list(slots)))
        finally:
            # 動画を読み込み直したときは、まだ始まっていない取り出しを捨てる
            pool.shutdown(wait=False, cancel_futures=True)

        if not cancel.is_set():
            self._emit(token, ("thumbnails", slots))
            self._emit(token, ("done", None))


def compose_filmstrip(images: Sequence[Optional[Image.Image]], width: int,
                      height: int) -> Optional[Image.Image]:
    """サムネイル群を指定サイズ 1 枚の帯画像に合成する。

    各スロットは中央クロップで埋めるため、横に引き伸ばされて歪むことがない。
    None の枠 (未着・取り出し失敗) は透明にして、下のトラックの色を見せる。
    """
    if not images or width <= 0 or height <= 0 or all(image is None for image in images):
        return None

    count = len(images)
    complete = all(image is not None for image in images)
    strip = Image.new("RGB" if complete else "RGBA", (width, height),
                      (0, 0, 0) if complete else (0, 0, 0, 0))
    for index, source in enumerate(images):
        if source is None:
            continue
        left = int(round(width * index / count))
        right = int(round(width * (index + 1) / count))
        slot_width = max(1, right - left)

        # 高さを合わせてから、スロット幅ぶんだけ中央を切り出す
        scale = height / float(source.height)
        scaled_width = max(1, int(round(source.width * scale)))
        resized = source.resize((scaled_width, height), Image.BILINEAR)
        if scaled_width > slot_width:
            offset = (scaled_width - slot_width) // 2
            resized = resized.crop((offset, 0, offset + slot_width, height))
        elif scaled_width < slot_width:
            resized = resized.resize((slot_width, height), Image.BILINEAR)
        strip.paste(resized, (left, 0))
    return strip
