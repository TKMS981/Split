"""動画の解析処理 (キーフレーム一覧 / フィルムストリップ用サムネイル /
シーンチェンジ検出)。

どちらも UI を止めないようワーカースレッドで実行し、結果はキュー経由で
受け渡す。動画を読み込み直したときは世代番号 (token) で古い結果を捨てる。
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import subprocess
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image

from . import ffmpeg_tools
from .config import (SCENE_ANALYSIS_WIDTH, SCENE_MIN_GAP, SCENE_THRESHOLD,
                     STREAM_HANG_TIMEOUT, THUMBNAIL_COUNT, THUMBNAIL_HEIGHT,
                     THUMBNAIL_WORKERS, config_dir)

_log = logging.getLogger("split.analysis")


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


def list_keyframes(path: str, hang_timeout: float = STREAM_HANG_TIMEOUT,
                   cancel_event: Optional[threading.Event] = None) -> List[float]:
    """キーフレーム (I フレーム) の時刻一覧を秒で返す。

    ffprobe があればパケットのフラグから取る (デコード不要・最速)。
    無ければ ffmpeg の -skip_frame nokey で I フレームだけデコードして
    showinfo から拾う。どちらも 5 分の動画で 0.1 秒程度で終わる。
    配布用の .app には ffprobe が入らないため、この二段構えが要る。

    10GB を超えるファイルではパケット一覧が数十万行になるため、出力は
    1 行ずつ読んでキーフレームの時刻だけを残す (メモリは一定)。全体の
    時間制限は設けず、出力が hang_timeout 秒途絶えて CPU も使っていない
    ときだけ止める。cancel_event で途中で止められる (結果は空になる)。
    """
    times = _keyframes_via_ffprobe(path, hang_timeout, cancel_event)
    if times or (cancel_event is not None and cancel_event.is_set()):
        return times
    return _keyframes_via_ffmpeg(path, hang_timeout, cancel_event)


def _keyframes_via_ffprobe(path: str, hang_timeout: float,
                           cancel_event: Optional[threading.Event]) -> List[float]:
    ffprobe = ffmpeg_tools.find_ffprobe()
    if not ffprobe:
        return []

    cmd = [
        ffprobe, "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,flags",
        "-of", "csv=p=0",
    ] + ffmpeg_tools.input_args(path) + ["-i", path]

    times: List[float] = []

    def on_line(line: str) -> None:
        pts, _sep, flags = line.strip().partition(",")
        if "K" not in flags or pts in ("", "N/A"):
            return            # pts_time が N/A のパケットは無視する
        times.append(float(pts))

    result = ffmpeg_tools.read_lines(cmd, on_line, name="ffprobe (キーフレーム)",
                                     hang_timeout=hang_timeout,
                                     cancel_event=cancel_event)
    if result.cancelled:
        return []
    if not result.ok:
        _log.warning("キーフレーム一覧を最後まで取れませんでした (%s): %s",
                     "無応答" if result.hung else result.error, path)
    times.sort()  # パケットはデコード順に出てくるので並べ直す
    return times


def _keyframes_via_ffmpeg(path: str, hang_timeout: float,
                          cancel_event: Optional[threading.Event]) -> List[float]:
    """ffmpeg だけでキーフレーム位置を得る (ffprobe が無い環境用)。

    -skip_frame nokey により I フレーム以外はデコードされないため、
    全フレームを処理するより桁違いに速い。
    """
    ffmpeg = ffmpeg_tools.find_ffmpeg()
    if not ffmpeg:
        return []
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "info", "-nostdin", "-nostats",
    ] + _hwaccel_args() + ["-skip_frame", "nokey"] \
        + ffmpeg_tools.input_args(path) + [
        "-i", path,
        "-vf", "showinfo", "-an", "-sn", "-dn", "-f", "null", "-",
    ]

    times: List[float] = []

    def on_line(line: str) -> None:
        match = _PTS_TIME_RE.search(line)
        if match:
            times.append(float(match.group(1)))

    result = ffmpeg_tools.read_lines(cmd, on_line, source="stderr",
                                     name="ffmpeg (キーフレーム)",
                                     hang_timeout=hang_timeout,
                                     cancel_event=cancel_event)
    if result.cancelled:
        return []
    times.sort()
    return times


# ---------------------------------------------------------------------------
# シーンチェンジ
# ---------------------------------------------------------------------------
_OUT_TIME_RE = re.compile(r"^out_time_(?:us|ms)=(\d+)")


def scene_command(ffmpeg: str, path: str, threshold: float = SCENE_THRESHOLD,
                  use_hwaccel: bool = True) -> List[str]:
    """シーンの切り替わりの時刻を showinfo で出させるコマンド。

    判定は小さく縮小してから行う (scene の値は縮小してもほぼ変わらず、
    計算量は画素数に比例して減る)。-progress を標準エラーへ混ぜて、
    解析がどこまで進んだかも同じ出力から読む。
    """
    graph = ("scale={}:-2:flags=fast_bilinear,"
             "select='gt(scene,{:.3f})',showinfo").format(SCENE_ANALYSIS_WIDTH,
                                                         threshold)
    return ([ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info"]
            + (_hwaccel_args() if use_hwaccel else [])
            + ffmpeg_tools.input_args(path)
            + ["-i", path, "-map", "0:v:0", "-an", "-sn", "-dn",
               "-vf", graph, "-fps_mode", "passthrough",
               "-progress", "pipe:2", "-f", "null", "-"])


def merge_scene_times(times: Sequence[float], min_gap: float = SCENE_MIN_GAP,
                      duration: float = 0.0) -> List[float]:
    """並べ替え、近すぎる切り替わり (フラッシュなど) を 1 つにまとめる。

    先頭 (0 秒付近) と末尾は「切り替わり」ではないので除く。
    """
    result: List[float] = []
    for value in sorted(times):
        if value < min_gap or (duration > 0 and value > duration - min_gap / 2):
            continue
        if result and value - result[-1] < min_gap:
            continue
        result.append(value)
    return result


def detect_scenes(path: str, duration: float = 0.0,
                  threshold: float = SCENE_THRESHOLD,
                  hang_timeout: float = STREAM_HANG_TIMEOUT,
                  cancel_event: Optional[threading.Event] = None,
                  on_progress: Optional[Callable[[float], None]] = None,
                  use_hwaccel: bool = True) -> Optional[List[float]]:
    """シーンが切り替わる時刻 (秒、ファイルの先頭からの位置) を返す。

    出力は 1 行ずつ読む (全フレームを解析するので長尺では行数が多い)。
    中止・無応答・失敗のときは None。切り替わりが無ければ空のリスト。
    """
    ffmpeg = ffmpeg_tools.find_ffmpeg()
    if not ffmpeg:
        return None
    times: List[float] = []
    last_report = [0.0]

    def on_line(line: str) -> None:
        if "pts_time:" in line:
            match = _PTS_TIME_RE.search(line)
            if match:
                times.append(float(match.group(1)))
            return
        if on_progress is not None and duration > 0 and line.startswith("out_time_"):
            match = _OUT_TIME_RE.match(line)
            if match:
                seconds = int(match.group(1)) / 1e6
                ratio = max(0.0, min(1.0, seconds / duration))
                if ratio - last_report[0] >= 0.01:
                    last_report[0] = ratio
                    on_progress(ratio)

    result = ffmpeg_tools.read_lines(
        scene_command(ffmpeg, path, threshold, use_hwaccel), on_line,
        source="stderr", name="ffmpeg (シーン検出)",
        hang_timeout=hang_timeout, cancel_event=cancel_event)
    if result.cancelled:
        return None
    if not result.ok or (result.returncode not in (0, None) and not times):
        _log.warning("シーン検出に失敗しました (%s): %s",
                     "無応答" if result.hung else result.error or result.returncode, path)
        return None
    return merge_scene_times(times, duration=duration)


def scene_cache_path(key: str, threshold: float = SCENE_THRESHOLD) -> str:
    name = "{}_{:.3f}.json".format(key, threshold)
    return os.path.join(str(config_dir()), "scenes", name)


def load_scene_cache(key: str, threshold: float = SCENE_THRESHOLD) -> Optional[List[float]]:
    try:
        with open(scene_cache_path(key, threshold), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return [float(value) for value in data.get("scenes", [])]
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def store_scene_cache(key: str, scenes: Sequence[float],
                      threshold: float = SCENE_THRESHOLD) -> None:
    path = scene_cache_path(key, threshold)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "scenes": [round(v, 4) for v in scenes]}, handle)
        os.replace(temp, path)
    except OSError:
        pass        # キャッシュは無くても動く


def scene_bounds(scenes: Sequence[float], seconds: float,
                 duration: float) -> Tuple[float, float]:
    """seconds を含むシーンの (始まり, 終わり)。"""
    import bisect

    index = bisect.bisect_right(list(scenes), seconds + 1e-6)
    start = scenes[index - 1] if index > 0 else 0.0
    end = scenes[index] if index < len(scenes) else duration
    return start, end


def adjacent_scene(scenes: Sequence[float], seconds: float, direction: int,
                   duration: float) -> Optional[float]:
    """seconds から見た次 (direction>0) / 前 (direction<0) の切り替わり。

    前方向は「今のシーンの先頭」を飛ばして 1 つ前へ行けるよう、少しだけ
    手前から探す (先頭ちょうどで押し続けても戻れるように)。
    """
    if direction > 0:
        for value in scenes:
            if value > seconds + 0.01:
                return value
        return None
    candidates = [value for value in scenes if value < seconds - 0.25]
    if candidates:
        return candidates[-1]
    return 0.0 if seconds > 0.25 else None


class SceneAnalyzer:
    """シーン検出をバックグラウンドで行う (ファイル 1 本ずつ)。

    parts は (ファイル, 連結上の開始秒, 尺) の並び。イベントは
    ("scene_progress", 0.0-1.0) / ("scenes", [秒, ...]) (途中経過を含む) /
    ("scenes_done", [秒, ...] | None) の形で届く。
    """

    def __init__(self) -> None:
        self._events: "queue.Queue[Tuple[int, Tuple[str, object]]]" = queue.Queue()
        self._token = 0
        self._cancel = threading.Event()

    def start(self, parts: Sequence[Tuple[str, float, float]],
              threshold: float = SCENE_THRESHOLD, cache_key: str = "",
              use_hwaccel: bool = True, use_cache: bool = True) -> Optional[List[float]]:
        """解析を始める。キャッシュがあればそれを返し、スレッドは起動しない。"""
        self.cancel()
        self._token += 1
        token = self._token
        if cache_key and use_cache:
            cached = load_scene_cache(cache_key, threshold)
            if cached is not None:
                return cached
        self._cancel = cancel = threading.Event()
        threading.Thread(target=self._run,
                         args=(list(parts), threshold, cache_key, use_hwaccel,
                               token, cancel),
                         name="split-scenes", daemon=True).start()
        return None

    def cancel(self) -> None:
        self._cancel.set()
        while True:
            try:
                self._events.get_nowait()
            except queue.Empty:
                break

    def poll_event(self) -> Optional[Tuple[str, object]]:
        while True:
            try:
                token, event = self._events.get_nowait()
            except queue.Empty:
                return None
            if token == self._token:
                return event

    def _run(self, parts, threshold, cache_key, use_hwaccel, token, cancel) -> None:
        def emit(event) -> None:
            if not cancel.is_set():
                self._events.put((token, event))

        total = sum(max(0.0, part[2]) for part in parts) or 1.0
        done_seconds = 0.0
        found: List[float] = []
        failed = False
        for path, offset, length in parts:
            if cancel.is_set():
                return

            def progress(ratio: float, base=done_seconds, length=length) -> None:
                emit(("scene_progress", (base + ratio * length) / total))

            try:
                times = detect_scenes(path, length, threshold, cancel_event=cancel,
                                      on_progress=progress, use_hwaccel=use_hwaccel)
            except Exception:
                _log.exception("シーン検出に失敗しました: %s", path)
                times = None
            if cancel.is_set():
                return
            if times is None:
                failed = True       # 1 本だめでも残りは続ける
            else:
                found.extend(offset + value for value in times)
                emit(("scenes", sorted(found)))
            done_seconds += max(0.0, length)
            emit(("scene_progress", done_seconds / total))

        scenes = sorted(found)
        if not failed and cache_key:
            store_scene_cache(cache_key, scenes, threshold)
        emit(("scenes_done", scenes if (scenes or not failed) else None))


def nearest_keyframe(keyframes: List[float], seconds: float,
                     tolerance: Optional[float] = None,
                     low: Optional[float] = None,
                     high: Optional[float] = None) -> Optional[float]:
    """最も近いキーフレームの時刻を返す。見つからなければ None。

    low / high を渡すと、その範囲 (両端を含む) にあるキーフレームだけから選ぶ。
    """
    if not keyframes:
        return None
    import bisect

    first = bisect.bisect_left(keyframes, low) if low is not None else 0
    stop = bisect.bisect_right(keyframes, high) if high is not None else len(keyframes)
    if first >= stop:
        return None
    index = bisect.bisect_left(keyframes, seconds, first, stop)
    candidates = []
    if index < stop:
        candidates.append(keyframes[index])
    if index > first:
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
    イベントは ("keyframes", [秒, ...]) / ("keyframe_progress", (済み, 全体)) /
    ("thumbnails", [Image または None, ...]) / ("done", None) の形で届く。
    連結タイムラインでは parts に (元ファイル, 連結上の開始秒) を渡すと、
    キーフレームを元ファイルごとに 1 本ずつ調べ、届いたぶんから順に流す。サムネイルは常に分割数ぶんの長さで、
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
              count: int = THUMBNAIL_COUNT, height: int = THUMBNAIL_HEIGHT,
              parts: Optional[Sequence[Tuple[str, float]]] = None) -> None:
        """解析を開始する (実行中の解析は破棄される)。"""
        self.cancel()
        self._token += 1
        token = self._token
        self._cancel = threading.Event()
        cancel = self._cancel

        self._threads = [
            threading.Thread(target=self._run_keyframes,
                             args=(list(parts or [(path, 0.0)]), token, cancel),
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
    def _run_keyframes(self, parts: List[Tuple[str, float]], token: int,
                       cancel: threading.Event) -> None:
        """キーフレームを元ファイルごとに集める。

        連結リスト 1 本をまとめて調べると、50GB 全体を読み終えるまで
        何も返らず、1 か所の不調で全部が無駄になる。ファイル単位なら
        途中経過を出せ、壊れたファイルがあってもそこだけ飛ばせる。
        """
        keyframes: List[float] = []
        total = len(parts)
        for index, (path, offset) in enumerate(parts):
            if cancel.is_set():
                return
            if total > 1:
                self._emit(token, ("keyframe_progress", (index, total)))
            try:
                found = list_keyframes(path, cancel_event=cancel)
            except Exception:
                _log.exception("キーフレームの解析に失敗しました: %s", path)
                found = []
            if cancel.is_set():
                return
            # concat demuxer は各ファイルの開始時刻を 0 に揃えて並べる。
            # MPEG-TS などは先頭が 0 秒でないので、先頭のキーフレーム
            # (= 最初の映像フレーム) を基準にして連結上の位置へ直す
            base = found[0] if found and total > 1 else 0.0
            keyframes.extend(offset + seconds - base for seconds in found)
            if total > 1 and index < total - 1:
                self._emit(token, ("keyframes", sorted(keyframes)))
        if total > 1:
            self._emit(token, ("keyframe_progress", None))
        self._emit(token, ("keyframes", sorted(keyframes)))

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


def compose_filmstrip_range(images: Sequence[Optional[Image.Image]], width: int,
                            height: int, view_start: float, view_end: float,
                            duration: float) -> Optional[Image.Image]:
    """タイムラインの表示範囲 (view_start-view_end 秒) ぶんだけ帯を合成する。

    サムネイル i は動画全体を等分した i 番目の区間を受け持つ。拡大すると
    1 枠が何千 px にもなるので、枠全体の画像は作らず、見えている部分に
    当たる元画像の範囲だけを切り出して縮小・拡大する (処理量は表示幅で決まる)。
    全体表示 (0-duration) のときの見た目は compose_filmstrip() と同じ。
    """
    if (not images or width <= 0 or height <= 0 or duration <= 0
            or view_end <= view_start or all(image is None for image in images)):
        return None
    count = len(images)
    span = float(view_end - view_start)
    complete = all(image is not None for image in images)
    strip = Image.new("RGB" if complete else "RGBA", (width, height),
                      (0, 0, 0) if complete else (0, 0, 0, 0))
    first = max(0, int(view_start / duration * count))
    last = min(count - 1, int(view_end / duration * count))
    for index in range(first, last + 1):
        source = images[index]
        if source is None:
            continue
        # 枠の両端 (連続座標)
        slot_left = (duration * index / count - view_start) / span * width
        slot_right = (duration * (index + 1) / count - view_start) / span * width
        left, right = int(round(slot_left)), int(round(slot_right))
        slot_width = max(1, right - left)
        visible_left, visible_right = max(0, left), min(width, right)
        if visible_right <= visible_left:
            continue

        # 枠に収めたときの元画像上の範囲 (中央クロップ。足りなければ引き伸ばし)
        scale = height / float(source.height)
        scaled_width = source.width * scale
        if scaled_width > slot_width:
            used = slot_width / scale
            src_left = (source.width - used) / 2.0
        else:
            used = float(source.width)
            src_left = 0.0
        per_px = used / slot_width
        box = (src_left + (visible_left - left) * per_px, 0,
               src_left + (visible_right - left) * per_px, source.height)
        piece = source.resize((visible_right - visible_left, height),
                              Image.BILINEAR, box=box)
        strip.paste(piece, (visible_left, 0))
    return strip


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
