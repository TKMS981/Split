"""複数の動画ファイルを 1 本の連続タイムラインとして扱う。

ドラレコやアクションカムは長時間の撮影を数分単位のファイルへ自動分割する。
それらをフォルダごと読み込み、並べ替えたうえで「切れ目のない 1 本」として
プレビュー・編集できるようにするのがこのモジュール。

仕組みは用途で二段構えになっている。

* **プレビューと解析** …… ffmpeg の concat demuxer 用のリストファイル
  (`*.splitconcat`) を書き出し、それを 1 つの入力として扱う。シーク位置も
  キーフレーム位置も連結後の時間軸で返ってくるため、再生・波形・
  サムネイルの各処理は単一ファイルのときと同じコードで動く。
* **書き出し** …… concat demuxer 経由では、ファイルをまたぐ無劣化カットで
  タイムスタンプが崩れる (実測: 6 秒を要求して 9 秒のファイルができる)。
  そのため書き出しだけは、範囲を元ファイル単位の区間へ割り戻してから
  個別に切り出し、必要なら連結する。segments() がその割り戻しを行う。
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from . import ffmpeg_tools
from .config import PROBE_TIMEOUT, SUPPORTED_EXTENSIONS
from .ffmpeg_tools import VideoInfo

_log = logging.getLogger("split.playlist")

# 並び順
SORT_NAME = "名前順"
SORT_TIME = "日時順"
SORT_MODES = (SORT_NAME, SORT_TIME)

# 一度に扱うファイル数の上限 (これを超える指定は切り捨てて警告する)
MAX_PARTS = 400

Segment = Tuple[str, float, float]     # (入力パス, 開始秒, 終了秒)


class Cancelled(Exception):
    """利用者が読み込みを取りやめた。"""


def _check(cancel_event) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise Cancelled()


@dataclass
class Part:
    """連結タイムライン上の 1 ファイル。"""

    path: str
    duration: float
    start: float = 0.0          # 連結タイムライン上での開始位置
    width: int = 0
    height: int = 0
    has_audio: bool = False

    @property
    def end(self) -> float:
        return self.start + self.duration

    @property
    def name(self) -> str:
        return os.path.basename(self.path)


@dataclass
class Playlist:
    """並び順を確定した連続タイムライン。"""

    parts: List[Part] = field(default_factory=list)
    # 連結後の代表値 (最初の有効なファイルから取る)
    fps: float = 0.0
    video_codec: str = ""
    audio_rate: int = 0
    audio_channels: int = 0
    # 読み込めずに飛ばしたファイル (ファイル名, 理由)
    skipped: List[Tuple[str, str]] = field(default_factory=list)
    _concat_path: Optional[str] = None

    # ------------------------------------------------------------------
    # 基本情報
    # ------------------------------------------------------------------
    def __len__(self) -> int:
        return len(self.parts)

    @property
    def duration(self) -> float:
        return sum(part.duration for part in self.parts)

    @property
    def paths(self) -> List[str]:
        return [part.path for part in self.parts]

    @property
    def is_multi(self) -> bool:
        return len(self.parts) > 1

    @property
    def first_path(self) -> str:
        return self.parts[0].path if self.parts else ""

    def describe(self) -> str:
        """状態表示用の短い説明。"""
        if not self.parts:
            return "ファイルなし"
        return "{} ファイル / 合計 {:.0f} 秒".format(len(self.parts), self.duration)

    # ------------------------------------------------------------------
    # 位置の変換
    # ------------------------------------------------------------------
    def index_at(self, seconds: float) -> int:
        """連結タイムライン上の位置がどのファイルに属するか。"""
        if not self.parts:
            return -1
        for index, part in enumerate(self.parts):
            if seconds < part.end or index == len(self.parts) - 1:
                return index
        return len(self.parts) - 1

    def locate(self, seconds: float) -> Optional[Tuple[int, Part, float]]:
        """(番号, Part, ファイル内の位置) を返す。"""
        index = self.index_at(seconds)
        if index < 0:
            return None
        part = self.parts[index]
        return index, part, max(0.0, min(seconds - part.start, part.duration))

    def boundaries(self) -> List[float]:
        """ファイルの切れ目の位置 (先頭と末尾は含まない)。"""
        return [part.start for part in self.parts[1:]]

    def segments(self, start: float, end: float) -> List[Segment]:
        """連結タイムライン上の範囲を、元ファイル単位の区間へ割り戻す。

        1 ファイルに収まっていれば 1 件、またいでいればファイルごとに
        分かれた複数件を返す。書き出しはこの単位で行う。
        """
        result: List[Segment] = []
        if end <= start:
            return result
        for part in self.parts:
            low = max(start, part.start)
            high = min(end, part.end)
            if high - low <= 1e-4:
                continue
            result.append((part.path, low - part.start, high - part.start))
        if not result and self.parts:
            # 丸め誤差などで 1 件も拾えなかったときは先頭のファイルへ寄せる
            part = self.parts[self.index_at(start)]
            result.append((part.path, max(0.0, start - part.start),
                           max(0.0, end - part.start)))
        return result

    # ------------------------------------------------------------------
    # ffmpeg への入力
    # ------------------------------------------------------------------
    def concat_path(self) -> str:
        """concat demuxer 用のリストファイルを用意してパスを返す。"""
        if self._concat_path and os.path.isfile(self._concat_path):
            return self._concat_path
        handle, path = tempfile.mkstemp(prefix="split_playlist_",
                                        suffix=ffmpeg_tools.CONCAT_SUFFIX)
        os.close(handle)
        ffmpeg_tools.write_concat_list(path, self.paths)
        self._concat_path = path
        return path

    def media_info(self) -> VideoInfo:
        """連結後の 1 本ぶんのメタ情報。

        concat demuxer は尺を返さない (実測で Duration: N/A) ため、
        各ファイルを個別に調べた合計をここで詰め直す。
        """
        head = self.parts[0] if self.parts else None
        return VideoInfo(
            path=self.concat_path(),
            duration=self.duration,
            width=head.width if head else 0,
            height=head.height if head else 0,
            fps=self.fps,
            video_codec=self.video_codec,
            has_audio=any(part.has_audio for part in self.parts),
            audio_sample_rate=self.audio_rate,
            audio_channels=self.audio_channels,
            size_bytes=sum(_size_of(part.path) for part in self.parts),
        )

    def identity(self) -> str:
        """内容が同じなら同じになる識別子 (波形キャッシュのキー用)。"""
        parts = []
        for part in self.parts:
            try:
                stat = os.stat(part.path)
                parts.append("{}:{}:{}".format(part.path, stat.st_size,
                                               int(stat.st_mtime)))
            except OSError:
                parts.append(part.path)
        return hashlib.sha1("|".join(parts).encode("utf-8", "replace")).hexdigest()

    def close(self) -> None:
        """一時ファイルを片付ける。"""
        path, self._concat_path = self._concat_path, None
        if path:
            try:
                os.remove(path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 構築
# ---------------------------------------------------------------------------
def _size_of(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _natural_key(path: str):
    """DSC_9.mp4 が DSC_10.mp4 より前に来るように数字を数値として比較する。"""
    name = os.path.basename(path).lower()
    key: List = []
    digits = ""
    for char in name:
        if char.isdigit():
            digits += char
            continue
        if digits:
            key.append((0, int(digits)))
            digits = ""
        key.append((1, char))
    if digits:
        key.append((0, int(digits)))
    return key


def _mtime_of(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


FileStat = Tuple[int, float]           # (サイズ, 更新日時)


def stat_files(paths: Sequence[str], on_progress=None,
               cancel_event=None) -> Dict[str, FileStat]:
    """名前・サイズ・更新日時だけの軽い一覧を作る (動画の中身は読まない)。

    並べ替えと確認ダイアログの表示はこれで足りる。尺や解像度など
    ffprobe が要る重い情報は、並びが決まってから build() で 1 本ずつ取る。
    on_progress(済み, 全体) で途中経過を知らせる。
    """
    stats: Dict[str, FileStat] = {}
    total = len(paths)
    for index, path in enumerate(paths):
        _check(cancel_event)
        try:
            info = os.stat(path)
            stats[path] = (info.st_size, info.st_mtime)
        except OSError:
            stats[path] = (0, 0.0)
        if on_progress is not None and (index % 20 == 0 or index == total - 1):
            on_progress(index + 1, total)
    return stats


def sort_paths(paths: Sequence[str], mode: str = SORT_NAME,
               stats: Optional[Dict[str, FileStat]] = None) -> List[str]:
    """並び順を適用したパス一覧を返す (stats があれば日時はそこから取る)。"""
    items = list(paths)
    if mode == SORT_TIME:
        def mtime(path: str) -> float:
            if stats is not None and path in stats:
                return stats[path][1]
            return _mtime_of(path)

        # 更新日時が同じファイルは名前順で安定させる
        return sorted(items, key=lambda p: (mtime(p), _natural_key(p)))
    return sorted(items, key=_natural_key)


def scan_folder(folder: str, recursive: bool = False, on_progress=None,
                cancel_event=None) -> List[str]:
    """フォルダ内の対応動画を集める (並べ替えは呼び出し側で行う)。

    on_progress(見つけた件数) で途中経過を知らせる。cancel_event が
    セットされると Cancelled を送出する。
    """
    found: List[str] = []
    if not os.path.isdir(folder):
        return found
    if recursive:
        for root, _dirs, files in os.walk(folder):
            _check(cancel_event)
            for name in files:
                if name.lower().endswith(SUPPORTED_EXTENSIONS):
                    found.append(os.path.join(root, name))
            if on_progress is not None:
                on_progress(len(found))
    else:
        try:
            entries = os.listdir(folder)
        except OSError:
            return found
        for name in entries:
            _check(cancel_event)
            path = os.path.join(folder, name)
            if os.path.isfile(path) and name.lower().endswith(SUPPORTED_EXTENSIONS):
                found.append(path)
                if on_progress is not None:
                    on_progress(len(found))
    return found


def build(paths: Sequence[str], on_progress=None, cancel_event=None,
          probe_timeout: float = PROBE_TIMEOUT) -> Playlist:
    """パス一覧から Playlist を作る (順序は渡された並びをそのまま使う)。

    尺はファイルごとに調べる必要があるため、件数が多いと時間がかかる。
    UI スレッドを止めないよう、呼び出し側はワーカースレッドで実行すること。
    on_progress(処理済み, 全体, ファイル名) で進み具合を通知する。

    1 ファイルの解析は probe_timeout 秒で打ち切る。読み込めなかった
    ファイルは飛ばし、理由を Playlist.skipped に残す。cancel_event が
    セットされるとファイルの切れ目で Cancelled を送出する。
    """
    playlist = Playlist()
    total = len(paths)
    cursor = 0.0
    fps = 0.0
    video_codec = ""
    audio_rate = 0
    audio_channels = 0

    for index, path in enumerate(paths):
        _check(cancel_event)
        name = os.path.basename(path)
        if on_progress is not None:
            on_progress(index, total, name)
        began = time.monotonic()
        try:
            info = ffmpeg_tools.probe(path, timeout=probe_timeout)
        except Exception as exc:     # 想定外の失敗でも残りのファイルは読む
            _log.exception("解析に失敗しました: %s", path)
            playlist.skipped.append((name, "解析エラー: {}".format(exc)))
            continue
        _check(cancel_event)
        if info is None:
            if time.monotonic() - began >= probe_timeout - 1.0:
                reason = "{:.0f} 秒以内に解析できませんでした".format(probe_timeout)
            else:
                reason = "動画として読み込めませんでした (破損の可能性)"
            _log.warning("%s: %s", reason, path)
            playlist.skipped.append((name, reason))
            continue
        if info.duration <= 0:
            playlist.skipped.append((name, "尺を取得できませんでした (破損の可能性)"))
            continue
        playlist.parts.append(Part(
            path=path, duration=info.duration, start=cursor,
            width=info.width, height=info.height, has_audio=info.has_audio,
        ))
        cursor += info.duration
        if not fps and info.fps:
            fps = info.fps
        if not video_codec and info.video_codec:
            video_codec = info.video_codec
        if not audio_rate and info.audio_sample_rate:
            audio_rate = info.audio_sample_rate
        if not audio_channels and info.audio_channels:
            audio_channels = info.audio_channels

    # media_info() で使う代表値 (先頭の有効なファイルのもの)
    playlist.fps = fps
    playlist.video_codec = video_codec
    playlist.audio_rate = audio_rate
    playlist.audio_channels = audio_channels
    if on_progress is not None:
        on_progress(total, total, "")
    return playlist


def mismatched(playlist: Playlist) -> List[str]:
    """解像度が先頭と違うファイルの名前一覧。

    concat demuxer は解像度やコーデックが揃っていることを前提にしている。
    揃っていない場合は再生が崩れることがあるので、呼び出し側で警告する。
    """
    if not playlist.parts:
        return []
    head = playlist.parts[0]
    return [part.name for part in playlist.parts[1:]
            if (part.width, part.height) != (head.width, head.height)]
