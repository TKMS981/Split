"""音声波形の抽出。

ffmpeg から モノラル 8kHz の PCM をストリーミングで受け取り、表示に必要な
「縦線 1 本ぶんのピーク値」だけに間引いて保持する。

* 全サンプルをメモリに置かない。読みながらバケットへ畳み込むので、
  2 時間の動画でも常時使うメモリは数十 KB で済む。
* 生成は必ずワーカースレッドで行い、途中経過を随時流す。長尺動画でも
  UI が固まらず、波形が左から順に埋まっていく。
* 結果はメモリとディスクの両方にキャッシュする。同じ動画を開き直したとき
  (テーマ変更や表示 ON/OFF の切り替えを含む) は ffmpeg を起動しない。

外部プロセスの起動は ffmpeg_tools 経由なので、Windows でもコンソールは
一切表示されない。
"""

from __future__ import annotations

import hashlib
import os
import queue
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np

from . import ffmpeg_tools, watchdog
from .config import (STREAM_HANG_TIMEOUT, WAVEFORM_BUCKETS, WAVEFORM_CACHE_DAYS,
                     WAVEFORM_CACHE_ITEMS, WAVEFORM_RATE, config_dir)

# 読み出し単位。大きすぎると途中経過が粗くなり、小さすぎると
# システムコールが増える。
_CHUNK_BYTES = 1 << 16          # 64KB (= 8kHz モノラルで約 4 秒)
_SAMPLE_WIDTH = 2               # s16le
_FULL_SCALE = 32768.0

# 何バケット進むごとに途中経過を流すか
_EMIT_EVERY = 24


@dataclass
class Waveform:
    """表示用に間引いた波形。

    peaks は 0.0-1.0 の振幅で、先頭から filled 個だけが確定済み。
    解析中はここが少しずつ伸びていく。
    """

    peaks: np.ndarray
    filled: int
    duration: float

    @property
    def buckets(self) -> int:
        return int(self.peaks.shape[0])

    @property
    def complete(self) -> bool:
        return self.filled >= self.buckets

    def ready_ratio(self) -> float:
        """解析がどこまで進んだか (0.0-1.0)。"""
        total = self.buckets
        return min(1.0, self.filled / float(total)) if total else 0.0

    def display_scale(self) -> float:
        """描画時に掛ける倍率。

        録音レベルが低い素材でもレーンの高さを使い切れるよう、全体の最大値が
        一杯になるまで持ち上げる。ただし上限を設けて、ほぼ無音の素材の
        ノイズが波形として見えてしまうのを防ぐ。
        """
        if self.filled <= 0:
            return 1.0
        peak = float(self.peaks[:self.filled].max())
        if peak <= 0.02:
            return 1.0
        return min(1.0 / peak, 8.0)


# ---------------------------------------------------------------------------
# キャッシュ
# ---------------------------------------------------------------------------
_memory_cache: "OrderedDict[str, np.ndarray]" = OrderedDict()
_memory_lock = threading.Lock()


def _cache_key(path: str, buckets: int, identity: str = "") -> str:
    """ファイルの実体が変わればキーも変わるようにする。

    連結プレイリストはリストファイル自体が読み込みのたびに作り直されるので、
    パスでは同一性を判定できない。呼び出し側が「内容が同じなら同じになる
    識別子」を渡してきた場合はそちらを使う。
    """
    if identity:
        raw = "{}|{}|{}".format(identity, buckets, WAVEFORM_RATE)
        return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()
    try:
        stat = os.stat(path)
        stamp = "{}:{}".format(stat.st_size, int(stat.st_mtime))
    except OSError:
        stamp = "0:0"
    raw = "{}|{}|{}|{}".format(os.path.abspath(path), stamp, buckets, WAVEFORM_RATE)
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


def _cache_dir() -> str:
    return os.path.join(str(config_dir()), "waveform")


def _load_cached(key: str) -> Optional[np.ndarray]:
    with _memory_lock:
        cached = _memory_cache.get(key)
        if cached is not None:
            _memory_cache.move_to_end(key)
            return cached

    path = os.path.join(_cache_dir(), key + ".npy")
    try:
        peaks = np.load(path)
    except Exception:
        return None
    if peaks.ndim != 1 or peaks.size == 0:
        return None
    peaks = peaks.astype(np.float32, copy=False)
    _remember(key, peaks)
    return peaks


def _remember(key: str, peaks: np.ndarray) -> None:
    with _memory_lock:
        _memory_cache[key] = peaks
        _memory_cache.move_to_end(key)
        while len(_memory_cache) > WAVEFORM_CACHE_ITEMS:
            _memory_cache.popitem(last=False)


def _store_cached(key: str, peaks: np.ndarray) -> None:
    _remember(key, peaks)
    directory = _cache_dir()
    try:
        os.makedirs(directory, exist_ok=True)
        np.save(os.path.join(directory, key + ".npy"), peaks)
    except Exception:
        return          # キャッシュは無くても動く
    _prune(directory)


def _prune(directory: str) -> None:
    """古いキャッシュを掃除する (放っておくと際限なく溜まるため)。"""
    limit = time.time() - WAVEFORM_CACHE_DAYS * 86400
    try:
        entries = os.listdir(directory)
    except OSError:
        return
    for name in entries:
        if not name.endswith(".npy"):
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


def extract(path: str, duration: float, buckets: int = WAVEFORM_BUCKETS,
            cancel: Optional[threading.Event] = None,
            on_progress=None) -> Optional[np.ndarray]:
    """波形を抽出して 0.0-1.0 のピーク配列を返す。

    on_progress(peaks, filled) が与えられていれば、解析の途中経過を
    バケット単位で通知する。音声が無い / 取得できない場合は None。
    """
    if duration <= 0 or buckets <= 0:
        return None
    ffmpeg = ffmpeg_tools.find_ffmpeg()
    if not ffmpeg:
        return None

    # 1 バケットぶんのサンプル数。端数はバケット境界を都度計算して吸収する。
    total_samples = max(1, int(round(duration * WAVEFORM_RATE)))
    peaks = np.zeros(buckets, dtype=np.float32)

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

    filled = 0            # 確定したバケット数
    last_emit = 0         # 最後に途中経過を流したときのバケット数
    consumed = 0          # 処理済みサンプル数
    residue = np.zeros(0, dtype=np.int16)
    got_any = False
    stream = proc.stdout

    def bucket_end(index: int) -> int:
        """index 番目のバケットが終わるサンプル位置。"""
        return int(round(total_samples * (index + 1) / float(buckets)))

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

            while filled < buckets:
                need = bucket_end(filled) - consumed
                if need <= 0:          # 長さ 0 のバケット (極端に短い動画)
                    peaks[filled] = peaks[filled - 1] if filled else 0.0
                    filled += 1
                    continue
                if residue.size < need:
                    break
                chunk = residue[:need]
                # int16 のまま abs() を取ると -32768 が桁あふれするので
                # Python の int に落としてから振幅を求める
                peaks[filled] = max(int(chunk.max()),
                                    -int(chunk.min())) / _FULL_SCALE
                residue = residue[need:]
                consumed += need
                filled += 1
            if on_progress is not None and filled - last_emit >= _EMIT_EVERY:
                last_emit = filled
                on_progress(peaks, filled)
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

    # 末尾に届かなかったぶん (メタ情報の duration が実尺より長い場合など) は
    # 最後に読めた値で埋めずに 0 のままにする。無音として描かれる。
    if residue.size and filled < buckets:
        peaks[filled] = max(int(residue.max()), -int(residue.min())) / _FULL_SCALE
        filled += 1
    return peaks


# ---------------------------------------------------------------------------
# 非同期ワーカー
# ---------------------------------------------------------------------------
class WaveformAnalyzer:
    """波形をバックグラウンドで作り、キュー経由で UI へ渡す。

    イベントは ("waveform", Waveform) / ("waveform_done", Waveform | None)。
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
              buckets: int = WAVEFORM_BUCKETS,
              identity: str = "") -> Optional[Waveform]:
        """解析を開始する。キャッシュ済みなら即座に完成品を返す。

        戻り値が None でない場合、スレッドは起動していない。
        identity はキャッシュの同一性判定に使う (連結プレイリスト用)。
        """
        self.cancel()
        self._token += 1
        token = self._token
        key = _cache_key(path, buckets, identity)
        self._active_key = key

        cached = _load_cached(key)
        if cached is not None and cached.shape[0] == buckets:
            return Waveform(peaks=cached, filled=buckets, duration=duration)

        self._cancel = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(path, duration, buckets, key, token,
                                    self._cancel),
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

    def _run(self, path: str, duration: float, buckets: int, key: str,
             token: int, cancel: threading.Event) -> None:
        def progress(peaks: np.ndarray, filled: int) -> None:
            if cancel.is_set():
                return
            # 途中経過は複製して渡す (ワーカー側は書き換え続けるため)
            self._events.put((token, ("waveform", Waveform(
                peaks=peaks.copy(), filled=filled, duration=duration))))

        try:
            peaks = extract(path, duration, buckets, cancel, progress)
        except Exception:
            peaks = None

        if cancel.is_set():
            return
        if peaks is None:
            self._events.put((token, ("waveform_done", None)))
            return
        _store_cached(key, peaks)
        self._events.put((token, ("waveform_done", Waveform(
            peaks=peaks, filled=buckets, duration=duration))))
