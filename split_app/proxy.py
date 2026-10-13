"""プレビュー用の低解像度プロキシファイル。

4K などの動画は、シークのたびに元ファイルの直前のキーフレームから
デコードし直すため、1 回の移動に 250-390ms かかる (4K60 HEVC 10bit、
ハードウェアデコード込みで実測)。スクラブすると操作に画面が追いつかない。

そこで読み込み後に裏で 720p・キーフレーム間隔 0.25 秒の H.264 を作り、
できあがりしだいプレビューをそちらへ切り替える (シーク 13ms 前後)。

* 時間軸は元と同じ (連結タイムラインは concat リストから 1 本で作る)。
  できたファイルの尺が元と食い違うときは使わずに捨てる。
* 使うのはプレビューの映像だけ。音声・キーフレーム・波形・書き出しは
  これまでどおり元ファイルから取るので、出力の画質には一切影響しない。
* 作ったファイルは中身の識別子 (パス・サイズ・更新日時) をキーに
  キャッシュし、同じ動画を開き直したときは即座に使う。
"""

from __future__ import annotations

import hashlib
import logging
import os
import queue
import threading
from typing import List, Optional, Sequence, Tuple

from . import ffmpeg_tools
from .config import (EXPORT_HANG_TIMEOUT, PROXY_CACHE_LIMIT_BYTES,
                     PROXY_FILE_GOP_SECONDS, PROXY_FILE_MAX_HEIGHT,
                     PROXY_FILE_MAX_WIDTH, PROXY_FILE_TRIGGER_PIXELS, config_dir)
from .ffmpeg_tools import VideoInfo

_log = logging.getLogger("split.proxy")

# 作り方を変えたら上げる (古い作り方のキャッシュを使わないため)
_FORMAT_VERSION = "1"
_SUFFIX = ".mp4"
_PARTIAL = ".part.mp4"


def enabled() -> bool:
    """SPLIT_PROXY=off で無効にできる (不具合の切り分け用)。"""
    return os.environ.get("SPLIT_PROXY", "").strip().lower() not in ("0", "off", "no")


def wanted(info: Optional[VideoInfo]) -> bool:
    """この動画にプロキシを作る価値があるか (フル HD を超えるか)。"""
    return (info is not None and info.width > 0 and info.height > 0
            and info.duration > 0
            and info.width * info.height > PROXY_FILE_TRIGGER_PIXELS)


def proxy_size(width: int, height: int) -> Tuple[int, int]:
    """縦横比を保ったまま上限 (既定 1280x720) に収めた偶数の大きさ。"""
    scale = min(PROXY_FILE_MAX_WIDTH / float(width),
                PROXY_FILE_MAX_HEIGHT / float(height), 1.0)
    return (max(2, int(width * scale) // 2 * 2),
            max(2, int(height * scale) // 2 * 2))


def cache_dir() -> str:
    return os.path.join(str(config_dir()), "proxy")


def cache_key(paths: Sequence[str]) -> str:
    """元ファイル群が同じ内容なら同じになるキー。"""
    parts = [_FORMAT_VERSION, str(PROXY_FILE_MAX_WIDTH), str(PROXY_FILE_MAX_HEIGHT)]
    for path in paths:
        try:
            stat = os.stat(path)
            parts.append("{}:{}:{}".format(os.path.abspath(path), stat.st_size,
                                           int(stat.st_mtime)))
        except OSError:
            parts.append(path)
    return hashlib.sha1("|".join(parts).encode("utf-8", "replace")).hexdigest()


def cached(key: str) -> Optional[str]:
    """作成済みのプロキシのパス (無ければ None)。使ったら更新日時を新しくする。"""
    path = os.path.join(cache_dir(), key + _SUFFIX)
    if not os.path.isfile(path):
        return None
    try:
        os.utime(path, None)      # 最近使ったものほど prune で残す
    except OSError:
        pass
    return path


def prune(limit: int = PROXY_CACHE_LIMIT_BYTES, keep: Sequence[str] = ()) -> None:
    """キャッシュが上限を超えていたら、使われていない順に消す。"""
    directory = cache_dir()
    try:
        names = os.listdir(directory)
    except OSError:
        return
    entries = []
    for name in names:
        path = os.path.join(directory, name)
        try:
            stat = os.stat(path)
        except OSError:
            continue
        entries.append((stat.st_mtime, stat.st_size, path))
    total = sum(size for _mtime, size, _path in entries)
    keep_set = {os.path.abspath(path) for path in keep}
    for _mtime, size, path in sorted(entries):
        if total <= limit:
            break
        if os.path.abspath(path) in keep_set:
            continue
        try:
            os.remove(path)
            total -= size
        except OSError:
            pass


def clear_cache() -> None:
    prune(limit=0)


def _encoder_args(ffmpeg: str, fps: float) -> List[str]:
    """プロキシ用のエンコード指定。

    libx264 の veryfast + fastdecode が、作る速さ・大きさ・デコードの軽さの
    釣り合いが最も良かった (60 秒の 4K60 で 8 秒、12MB)。B フレームは
    使わない (デコード順と表示順がずれず、シーク直後の 1 枚が速く出る)。
    libx264 の入っていない ffmpeg では内蔵の mpeg4 で代用する。
    """
    gop = max(1, int(round((fps or 30.0) * PROXY_FILE_GOP_SECONDS)))
    threads = str(max(2, (os.cpu_count() or 4) // 2))   # 再生の分を残す
    if "libx264" in ffmpeg_tools.listed_encoders(ffmpeg):
        return ["-c:v", "libx264", "-preset", "veryfast", "-tune", "fastdecode",
                "-crf", "23", "-g", str(gop), "-bf", "0", "-threads", threads]
    return ["-c:v", "mpeg4", "-q:v", "5", "-g", str(gop), "-bf", "0",
            "-threads", threads]


def build_command(ffmpeg: str, source: str, output: str,
                  info: VideoInfo) -> List[str]:
    width, height = proxy_size(info.width, info.height)
    return (
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
        + ffmpeg_tools.hwaccel_args()
        + ffmpeg_tools.input_args(source) + ["-i", source]
        + ["-map", "0:v:0", "-an", "-sn", "-dn",
           "-vf", "scale={}:{}:flags=bilinear,format=yuv420p".format(width, height)]
        + _encoder_args(ffmpeg, info.fps)
        + ["-movflags", "+faststart", "-f", "mp4", output]
    )


def _duration_matches(path: str, expected: float) -> bool:
    """できたプロキシの尺が元と揃っているか (ずれていたら位置が合わない)。"""
    info = ffmpeg_tools.probe(path, timeout=20.0)
    if info is None or info.duration <= 0:
        return False
    return abs(info.duration - expected) <= max(1.0, expected * 0.01)


class ProxyBuilder:
    """プロキシを 1 本ずつ裏で作る。

    UI は poll_event() を定期的に呼ぶ。イベントは ("progress", 0.0-1.0) /
    ("ready", パス) / ("failed", 理由) の形で届く。別の動画を開いたら
    start() し直すか cancel() する (古い結果は世代番号で捨てる)。
    """

    def __init__(self) -> None:
        self._events: "queue.Queue[Tuple[int, Tuple[str, object]]]" = queue.Queue()
        self._token = 0
        self._cancel = threading.Event()

    def start(self, source: str, key: str, info: VideoInfo) -> None:
        self.cancel()
        self._token += 1
        token = self._token
        self._cancel = cancel = threading.Event()
        threading.Thread(target=self._run, args=(source, key, info, token, cancel),
                         name="split-proxy", daemon=True).start()

    def cancel(self) -> None:
        self._cancel.set()

    def poll_event(self) -> Optional[Tuple[str, object]]:
        while True:
            try:
                token, event = self._events.get_nowait()
            except queue.Empty:
                return None
            if token == self._token:
                return event

    # ------------------------------------------------------------------
    def _run(self, source: str, key: str, info: VideoInfo, token: int,
             cancel: threading.Event) -> None:
        def emit(event) -> None:
            if not cancel.is_set():
                self._events.put((token, event))

        try:
            path = self._build(source, key, info, cancel,
                               lambda ratio: emit(("progress", ratio)))
        except Exception as exc:          # プロキシが無くてもプレビューは動く
            _log.exception("プロキシの作成に失敗しました: %s", source)
            emit(("failed", str(exc)))
            return
        if path:
            emit(("ready", path))
        elif not cancel.is_set():
            emit(("failed", "プロキシを作成できませんでした"))

    def _build(self, source: str, key: str, info: VideoInfo,
               cancel: threading.Event, on_progress) -> Optional[str]:
        ffmpeg = ffmpeg_tools.find_ffmpeg()
        if not ffmpeg:
            return None
        directory = cache_dir()
        os.makedirs(directory, exist_ok=True)
        final = os.path.join(directory, key + _SUFFIX)
        partial = os.path.join(directory, key + _PARTIAL)
        # 作りかけを残さないよう、別名で書いてから置き換える
        result = ffmpeg_tools.run_ffmpeg(
            build_command(ffmpeg, source, partial, info),
            total_duration=info.duration, on_progress=on_progress,
            cancel_event=cancel, hang_timeout=EXPORT_HANG_TIMEOUT,
            low_priority=True)
        try:
            if cancel.is_set() or not result.ok:
                if not cancel.is_set():
                    _log.warning("プロキシの作成に失敗しました: %s\n%s", source,
                                 result.log[-2000:])
                return None
            if not _duration_matches(partial, info.duration):
                _log.warning("プロキシの尺が元と合わないため使いません: %s", source)
                return None
            os.replace(partial, final)
        finally:
            if os.path.exists(partial):
                try:
                    os.remove(partial)
                except OSError:
                    pass
        prune(keep=[final])
        return final
