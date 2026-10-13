"""音声波形の抽出と、ズーム描画用の階層キャッシュ (波形ピラミッド)。

ffmpeg から モノラル 8kHz の PCM をストリーミングで受け取り、5ms ごとの
ピークへ畳み込んで保持する。その上に「4 本を 1 本にまとめた段」を重ねた
ピラミッドを、読みながら少しずつ組み上げる。

* タイムラインがどの倍率でも、表示 1 列に対して 1-4 本ぶんの段を
  対数 1 回で選び、その段から数本ずつ読むだけで描ける。拡大・縮小のたびに
  元のピークを走査し直さない (計算量は表示の列数だけで決まり、動画の
  長さにもズーム倍率にもよらない)。
* 全サンプルをメモリに置かない。値は 0-255 の 1 バイトで持つので、
  1 時間の動画でも全段合わせて約 1.3MB。
* 生成は必ずワーカースレッドで行う。途中経過は同じオブジェクトを渡し、
  確定した本数 (filled) だけを伸ばしていくので、通知のたびの複製も無い。
* 完成したピラミッドは全段まとめてメモリとディスクにキャッシュする。
  同じ動画を開き直したとき (テーマ変更や表示切り替えを含む) は ffmpeg を
  起動しない。

外部プロセスの起動は ffmpeg_tools 経由なので、Windows でもコンソールは
一切表示されない。
"""

from __future__ import annotations

import hashlib
import math
import os
import queue
import subprocess
import threading
import time
from collections import OrderedDict
from typing import List, Optional, Tuple

import numpy as np

from . import ffmpeg_tools, watchdog
from .config import (STREAM_HANG_TIMEOUT, WAVEFORM_BASE_RATE, WAVEFORM_CACHE_DAYS,
                     WAVEFORM_CACHE_ITEMS, WAVEFORM_LEVEL_FACTOR, WAVEFORM_RATE,
                     WAVEFORM_TOP_BUCKETS, config_dir)

# 読み出し単位。大きすぎると途中経過が粗くなり、小さすぎると
# システムコールが増える。
_CHUNK_BYTES = 1 << 16          # 64KB (= 8kHz モノラルで約 4 秒)
_SAMPLE_WIDTH = 2               # s16le
_FULL_SCALE = 32768.0

# 途中経過を流す間隔 (秒)
_EMIT_INTERVAL = 0.25

# キャッシュの形式。作り方を変えたら上げる (古い形式は読まない)
_CACHE_VERSION = "pyr1"


# ---------------------------------------------------------------------------
# 波形ピラミッド
# ---------------------------------------------------------------------------
class WaveformPyramid:
    """解像度の違う何段かのピーク列。

    levels[0] が最も細かい段 (1 本 = 1/base_rate 秒)。levels[k] の 1 本は
    levels[k-1] の factor 本の最大値。値は 0-255 (255 = フルスケール)。
    filled[k] は levels[k] のうち確定済みの本数で、解析中は少しずつ伸びる。

    書き込みは解析スレッドの 1 本だけ、読み出しは UI スレッドから行う。
    配列は確保し直すとき以外は差し替えず、filled より後ろしか書き換えない
    ので、UI は filled の範囲を読む限りロック無しで安全に読める。
    """

    def __init__(self, duration: float, base_rate: float = WAVEFORM_BASE_RATE,
                 factor: int = WAVEFORM_LEVEL_FACTOR,
                 top_buckets: int = WAVEFORM_TOP_BUCKETS) -> None:
        self.duration = max(0.0, float(duration))
        self.base_rate = float(base_rate)
        self.factor = max(2, int(factor))
        self.top_buckets = max(1, int(top_buckets))
        expected = max(1, int(math.ceil(self.duration * self.base_rate)))
        self.levels: List[np.ndarray] = []
        self.filled: List[int] = []
        self._allocate(expected)          # levels / filled を作る
        self._peak = 0                    # これまでの最大値 (表示倍率の計算用)
        self.complete = False

    # ------------------------------------------------------------------
    def _allocate(self, base_count: int) -> None:
        """base_count 本ぶんの段を確保する (既存の内容は引き継ぐ)。"""
        sizes = [base_count]
        while sizes[-1] > self.top_buckets:
            sizes.append(int(math.ceil(sizes[-1] / float(self.factor))))
        levels = []
        for index, size in enumerate(sizes):
            array = np.zeros(size, dtype=np.uint8)
            if index < len(self.levels):
                keep = min(self.filled[index], size)
                array[:keep] = self.levels[index][:keep]
            levels.append(array)
        filled = [self.filled[i] if i < len(self.filled) else 0
                  for i in range(len(sizes))]
        # 段が増えたときは、増えた段を下の段から作り直す
        for index in range(len(self.levels), len(sizes)):
            if index > 0:
                filled[index] = 0
        self.levels, self.filled = levels, filled
        for index in range(1, len(self.levels)):
            self._rollup(index)

    @property
    def level_count(self) -> int:
        return len(self.levels)

    def bucket_seconds(self, level: int) -> float:
        return (self.factor ** level) / self.base_rate

    @property
    def ready_seconds(self) -> float:
        """先頭から何秒ぶんが確定しているか。"""
        return self.filled[0] / self.base_rate if self.levels else 0.0

    def ready_ratio(self) -> float:
        if self.complete:
            return 1.0
        if self.duration <= 0:
            return 0.0
        return min(1.0, self.ready_seconds / self.duration)

    def display_scale(self) -> float:
        """描画時に掛ける倍率。

        録音レベルが低い素材でもレーンの高さを使い切れるよう、全体の最大値が
        一杯になるまで持ち上げる。ただし上限を設けて、ほぼ無音の素材の
        ノイズが波形として見えてしまうのを防ぐ。
        """
        peak = self._peak / 255.0
        if peak <= 0.02:
            return 1.0
        return min(1.0 / peak, 8.0)

    # ------------------------------------------------------------------
    # 書き込み (解析スレッド)
    # ------------------------------------------------------------------
    def append(self, values: np.ndarray) -> None:
        """最も細かい段の続きを書き足し、上の段を追従させる。"""
        values = np.asarray(values, dtype=np.uint8)
        if values.size == 0:
            return
        start = self.filled[0]
        need = start + values.size
        if need > self.levels[0].size:
            # メタ情報の尺より実際の音声が長かった: 余裕を持って広げる
            self._allocate(max(need, int(self.levels[0].size * 1.25) + 1))
        self.levels[0][start:need] = values
        self._peak = max(self._peak, int(values.max()))
        self.filled[0] = need
        for index in range(1, len(self.levels)):
            self._rollup(index)

    def _rollup(self, index: int, final: bool = False) -> None:
        """下の段の確定分から、この段の確定できる本数ぶんを作る。"""
        below, below_filled = self.levels[index - 1], self.filled[index - 1]
        target = self.levels[index]
        done = self.filled[index]
        if final:
            ready = int(math.ceil(below_filled / float(self.factor)))
        else:
            ready = below_filled // self.factor     # まとめる相手が揃った本数だけ
        ready = min(ready, target.size)
        if ready <= done:
            return
        lo, hi = done * self.factor, min(ready * self.factor, below_filled)
        chunk = below[lo:hi]
        whole = (hi - lo) // self.factor
        if whole:
            target[done:done + whole] = chunk[:whole * self.factor].reshape(
                whole, self.factor).max(axis=1)
        if done + whole < ready:                    # 末尾の端数 (final のときだけ)
            target[done + whole] = chunk[whole * self.factor:].max()
        self.filled[index] = ready

    def finish(self) -> None:
        """解析の終わり。端数の本数も上の段へ反映し、余った領域を詰める。"""
        base = self.filled[0]
        if base < self.levels[0].size:
            self._shrink(base)
        for index in range(1, len(self.levels)):
            self._rollup(index, final=True)
        # 実際に読めた音声の長さに合わせる (タイムライン側は自分の尺を使う)
        self.duration = base / self.base_rate
        self.complete = True

    def _shrink(self, base_count: int) -> None:
        sizes = [max(1, base_count)]
        for _ in range(1, len(self.levels)):
            sizes.append(max(1, int(math.ceil(sizes[-1] / float(self.factor)))))
        self.levels = [level[:size].copy() for level, size in zip(self.levels, sizes)]
        self.filled = [min(f, size) for f, size in zip(self.filled, sizes)]

    # ------------------------------------------------------------------
    # 読み出し (UI スレッド)
    # ------------------------------------------------------------------
    def level_for(self, seconds_per_column: float) -> int:
        """1 列あたりの秒数に最も合う段 (1 列に 1 本以上が入る最も粗い段)。

        対数 1 回で決まるので、段の数や動画の長さにはよらない。
        """
        if seconds_per_column <= 0 or not self.levels:
            return 0
        ratio = seconds_per_column * self.base_rate
        if ratio < self.factor:
            return 0
        level = int(math.floor(math.log(ratio, self.factor) + 1e-9))
        return max(0, min(level, len(self.levels) - 1))

    def columns(self, start: float, end: float, count: int) -> Tuple[np.ndarray, int]:
        """start-end 秒を count 列に割ったときの各列の振幅 (0.0-1.0)。

        戻り値は (振幅の配列, 確定している列数)。確定していない列 (解析が
        まだ届いていない) は配列の後ろに 0 で入る。1 列あたり読む本数は
        段の選び方から高々 factor+1 本なので、計算量は count だけで決まる。
        """
        count = max(0, int(count))
        values = np.zeros(count, dtype=np.float32)
        if count == 0 or end <= start or not self.levels:
            return values, 0
        per_column = (end - start) / float(count)
        level = self.level_for(per_column)
        data, filled = self.levels[level], self.filled[level]
        if filled <= 0:
            return values, 0
        bucket = self.bucket_seconds(level)

        edges = (start + per_column * np.arange(count + 1, dtype=np.float64)) / bucket
        lo = np.floor(edges[:-1]).astype(np.int64)
        hi = np.maximum(np.ceil(edges[1:]).astype(np.int64), lo + 1)
        ready = int(np.searchsorted(lo, filled, side="left"))   # lo < filled の列数
        if ready <= 0:
            return values, 0
        lo, hi = lo[:ready], np.minimum(hi[:ready], filled)
        lo = np.clip(lo, 0, filled - 1)
        hi = np.maximum(hi, lo + 1)
        width = int((hi - lo).max())
        best = data[lo].astype(np.uint8)
        for offset in range(1, width):               # 1 列あたり高々数本
            index = np.minimum(lo + offset, hi - 1)
            np.maximum(best, data[index], out=best)
        values[:ready] = best.astype(np.float32) / 255.0
        return values, ready

    # ------------------------------------------------------------------
    # 保存
    # ------------------------------------------------------------------
    def save(self, path: str) -> None:
        arrays = {"level{}".format(i): level[:filled]
                  for i, (level, filled) in enumerate(zip(self.levels, self.filled))}
        meta = np.array([self.duration, self.base_rate, self.factor,
                         self.top_buckets, self._peak], dtype=np.float64)
        temp = path + ".tmp.npz"
        np.savez(temp, meta=meta, **arrays)
        os.replace(temp, path)

    @classmethod
    def load(cls, path: str) -> Optional["WaveformPyramid"]:
        try:
            with np.load(path) as data:
                meta = data["meta"]
                count = sum(1 for name in data.files if name.startswith("level"))
                levels = [np.array(data["level{}".format(i)], dtype=np.uint8)
                          for i in range(count)]
        except Exception:
            return None
        if not levels or levels[0].size == 0 or meta.size < 5:
            return None
        pyramid = cls.__new__(cls)
        pyramid.duration = float(meta[0])
        pyramid.base_rate = float(meta[1])
        pyramid.factor = int(meta[2])
        pyramid.top_buckets = int(meta[3])
        pyramid._peak = int(meta[4])
        pyramid.levels = levels
        pyramid.filled = [level.size for level in levels]
        pyramid.complete = True
        if pyramid.base_rate <= 0 or pyramid.factor < 2:
            return None
        return pyramid


# 以前の名前 (タイムラインや外部のスクリプトから参照されている)
Waveform = WaveformPyramid


def peaks_from_samples(samples: np.ndarray, per_bucket: int) -> np.ndarray:
    """s16 のサンプル列を per_bucket 個ずつのピーク (0-255) にまとめる。

    端数は呼び出し側が持ち越す。int16 のまま abs() を取ると -32768 が
    桁あふれするので、最大値と最小値から振幅を求める。0 でない音は
    必ず 1 以上にして、ごく小さな音でも芯が見えるようにする。
    """
    whole = samples.size // per_bucket
    if whole <= 0:
        return np.zeros(0, dtype=np.uint8)
    blocks = samples[:whole * per_bucket].reshape(whole, per_bucket)
    amplitude = np.maximum(blocks.max(axis=1).astype(np.int32),
                           -blocks.min(axis=1).astype(np.int32))
    scaled = np.ceil(amplitude * (255.0 / _FULL_SCALE))
    return np.clip(scaled, 0, 255).astype(np.uint8)


# ---------------------------------------------------------------------------
# キャッシュ
# ---------------------------------------------------------------------------
_memory_cache: "OrderedDict[str, WaveformPyramid]" = OrderedDict()
_memory_lock = threading.Lock()


def _cache_key(path: str, identity: str = "") -> str:
    """ファイルの実体が変わればキーも変わるようにする。

    連結プレイリストはリストファイル自体が読み込みのたびに作り直されるので、
    パスでは同一性を判定できない。呼び出し側が「内容が同じなら同じになる
    識別子」を渡してきた場合はそちらを使う。
    """
    tail = "{}|{}|{}|{}".format(_CACHE_VERSION, WAVEFORM_BASE_RATE,
                                WAVEFORM_LEVEL_FACTOR, WAVEFORM_RATE)
    if identity:
        raw = "{}|{}".format(identity, tail)
        return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()
    try:
        stat = os.stat(path)
        stamp = "{}:{}".format(stat.st_size, int(stat.st_mtime))
    except OSError:
        stamp = "0:0"
    raw = "{}|{}|{}".format(os.path.abspath(path), stamp, tail)
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


def _cache_dir() -> str:
    return os.path.join(str(config_dir()), "waveform")


def _load_cached(key: str) -> Optional[WaveformPyramid]:
    with _memory_lock:
        cached = _memory_cache.get(key)
        if cached is not None:
            _memory_cache.move_to_end(key)
            return cached
    pyramid = WaveformPyramid.load(os.path.join(_cache_dir(), key + ".npz"))
    if pyramid is not None:
        _remember(key, pyramid)
    return pyramid


def _remember(key: str, pyramid: WaveformPyramid) -> None:
    with _memory_lock:
        _memory_cache[key] = pyramid
        _memory_cache.move_to_end(key)
        while len(_memory_cache) > WAVEFORM_CACHE_ITEMS:
            _memory_cache.popitem(last=False)


def _store_cached(key: str, pyramid: WaveformPyramid) -> None:
    _remember(key, pyramid)
    directory = _cache_dir()
    try:
        os.makedirs(directory, exist_ok=True)
        pyramid.save(os.path.join(directory, key + ".npz"))
    except Exception:
        return          # キャッシュは無くても動く
    _prune(directory)


def _prune(directory: str) -> None:
    """古いキャッシュを掃除する (放っておくと際限なく溜まるため)。

    以前の形式 (.npy の単一解像度) も期限が来たら消える。
    """
    limit = time.time() - WAVEFORM_CACHE_DAYS * 86400
    try:
        entries = os.listdir(directory)
    except OSError:
        return
    for name in entries:
        if not name.endswith((".npy", ".npz")):
            continue
        target = os.path.join(directory, name)
        try:
            if os.path.getmtime(target) < limit:
                os.remove(target)
        except OSError:
            pass


def clear_cache() -> None:
    """メモリ上のキャッシュを捨てる (テスト用)。"""
    with _memory_lock:
        _memory_cache.clear()


# ---------------------------------------------------------------------------
# 抽出
# ---------------------------------------------------------------------------
def _build_command(ffmpeg: str, path: str) -> list:
    """波形用に モノラル / 低レート の PCM を吐かせるコマンド。

    ピークを見るだけなので音質は不要。レートを落とすほど ffmpeg からの
    転送量が減り、長尺動画の解析が速くなる。
    """
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
    ] + ffmpeg_tools.input_args(path) + [
        "-i", path,
        "-vn", "-sn", "-dn", "-map", "0:a:0?",
        "-f", "s16le", "-acodec", "pcm_s16le",
        "-ac", "1", "-ar", str(WAVEFORM_RATE),
        "pipe:1",
    ]


def extract(path: str, duration: float,
            cancel: Optional[threading.Event] = None,
            on_progress=None) -> Optional[WaveformPyramid]:
    """波形ピラミッドを作る。

    on_progress(pyramid) が与えられていれば、解析の途中経過を
    _EMIT_INTERVAL 秒ごとに通知する (毎回同じオブジェクト)。
    音声が無い / 取得できない場合は None。
    """
    if duration <= 0:
        return None
    ffmpeg = ffmpeg_tools.find_ffmpeg()
    if not ffmpeg:
        return None

    per_bucket = max(1, int(round(WAVEFORM_RATE / float(WAVEFORM_BASE_RATE))))
    pyramid = WaveformPyramid(duration)

    try:
        proc = ffmpeg_tools.popen_hidden(
            _build_command(ffmpeg, path),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    # 解析は再生より優先度を下げる (再生と CPU を奪い合わせない)
    ffmpeg_tools.lower_priority(proc)
    # 固まったら止める。中止要求も監視スレッドが直接反映するので、
    # 読み取りで待っている間に別の動画を開いても ffmpeg が残らない
    watch = watchdog.watch(proc, "ffmpeg (波形)", STREAM_HANG_TIMEOUT, cancel_event=cancel)

    residue = np.zeros(0, dtype=np.int16)
    got_any = False
    last_emit = time.monotonic()
    stream = proc.stdout
    try:
        while stream is not None:
            if cancel is not None and cancel.is_set():
                break
            data = stream.read(_CHUNK_BYTES)
            if not data:
                break
            watch.beat()
            got_any = True
            # 奇数バイトで切れた場合に備えて偶数に丸める
            usable = len(data) - (len(data) % _SAMPLE_WIDTH)
            if usable <= 0:
                continue
            block = np.frombuffer(data[:usable], dtype="<i2")
            residue = np.concatenate((residue, block)) if residue.size else block
            peaks = peaks_from_samples(residue, per_bucket)
            if peaks.size:
                pyramid.append(peaks)
                residue = residue[peaks.size * per_bucket:]
            now = time.monotonic()
            if on_progress is not None and now - last_emit >= _EMIT_INTERVAL:
                last_emit = now
                on_progress(pyramid)
    except (OSError, ValueError):
        pass
    finally:
        watch.close()
        try:
            if stream is not None:
                stream.close()
        except OSError:
            pass
        ffmpeg_tools.terminate_process(proc)

    if watch.hung or not got_any:
        return None
    if cancel is not None and cancel.is_set():
        return None
    if residue.size:                     # 末尾の端数も 1 本にする
        tail = peaks_from_samples(residue, residue.size)
        pyramid.append(tail)
    pyramid.finish()
    return pyramid


# ---------------------------------------------------------------------------
# 非同期ワーカー
# ---------------------------------------------------------------------------
class WaveformAnalyzer:
    """波形をバックグラウンドで作り、キュー経由で UI へ渡す。

    イベントは ("waveform", WaveformPyramid) / ("waveform_done", WaveformPyramid | None)。
    MediaAnalyzer と同じく世代番号で古い結果を捨てる。
    """

    def __init__(self) -> None:
        self._events: "queue.Queue[Tuple[int, Tuple[str, object]]]" = queue.Queue()
        self._token = 0
        self._cancel = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._active_key = ""

    # ------------------------------------------------------------------
    def start(self, path: str, duration: float,
              identity: str = "") -> Optional[WaveformPyramid]:
        """解析を開始する。キャッシュ済みなら即座に完成品を返す。

        戻り値が None でない場合、スレッドは起動していない。
        identity はキャッシュの同一性判定に使う (連結プレイリスト用)。
        """
        self.cancel()
        self._token += 1
        token = self._token
        key = _cache_key(path, identity)
        self._active_key = key

        cached = _load_cached(key)
        if cached is not None:
            return cached

        self._cancel = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(path, duration, key, token, self._cancel),
            name="split-waveform", daemon=True)
        self._thread.start()
        return None

    def cancel(self) -> None:
        """実行中の解析を打ち切る (スレッドの終了は待たない)。"""
        self._cancel.set()
        self._drain()

    def poll_event(self):
        while True:
            try:
                token, event = self._events.get_nowait()
            except queue.Empty:
                return None
            if token == self._token:      # 古い動画の結果は捨てる
                return event

    # ------------------------------------------------------------------
    def _drain(self) -> None:
        while True:
            try:
                self._events.get_nowait()
            except queue.Empty:
                return

    def _run(self, path: str, duration: float, key: str,
             token: int, cancel: threading.Event) -> None:
        def progress(pyramid: WaveformPyramid) -> None:
            if not cancel.is_set():
                self._events.put((token, ("waveform", pyramid)))

        try:
            pyramid = extract(path, duration, cancel, progress)
        except Exception:
            pyramid = None

        if cancel.is_set():
            return
        if pyramid is None:
            self._events.put((token, ("waveform_done", None)))
            return
        _store_cached(key, pyramid)
        self._events.put((token, ("waveform_done", pyramid)))
