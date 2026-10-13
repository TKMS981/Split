"""プレビュー用のフレーム供給。

通常は OpenCV (cv2) でデコードする。cv2 が開けないコンテナ/コーデック
(環境によっては mkv や webm) の場合は、ffmpeg の rawvideo 出力を読む
フォールバックに自動で切り替える。
"""

from __future__ import annotations

import os
import subprocess
import threading
from typing import Optional, Tuple

import numpy as np

from . import ffmpeg_tools, watchdog

# ffmpeg からの読み出しバッファ。小さいとパイプが詰まってデコードが止まる。
PIPE_BUFFER_BYTES = 10 * 1024 * 1024
from .config import (PREVIEW_HANG_TIMEOUT, PROXY_MAX_HEIGHT, PROXY_MAX_WIDTH,
                     PROXY_TRIGGER_WIDTH, PROXY_WIDTH_STEPS, hwaccel_mode)
from .ffmpeg_tools import VideoInfo

Frame = Tuple[float, "np.ndarray"]  # (再生位置[秒], RGB フレーム)


class VideoOpenError(RuntimeError):
    """動画を開けなかったとき。"""


class BaseVideoSource:
    """フレーム供給の共通インターフェース。

    read() が返す配列の色順は color_order で示す。RGB への変換は
    「縮小したあと」に行うほうが処理量が減るため、ここでは変換しない。
    """

    color_order = "rgb"

    def __init__(self, path: str) -> None:
        self.path = path
        # width/height は「read() が返すフレームの大きさ」。
        # プロキシデコード時は原寸より小さくなるので、原寸は別に持つ。
        self.width = 0
        self.height = 0
        self.native_width = 0
        self.native_height = 0
        self.proxy = False
        self.fps = 0.0
        self.duration = 0.0
        self._position = 0.0
        self._lock = threading.RLock()
        # 直前の read() が「デコーダーが応答しない」ために失敗したか (再生エンジンが見る)
        self.stalled = False

    @property
    def position(self) -> float:
        return self._position

    @property
    def frame_duration(self) -> float:
        return 1.0 / self.fps if self.fps > 0 else 1.0 / 30.0

    def update_proxy_size(self, display_width: int) -> bool:
        """プロキシ解像度の更新 (プロキシを使わないソースでは何もしない)。"""
        return False

    def seek(self, seconds: float) -> None:
        raise NotImplementedError

    def read(self) -> Optional[Frame]:
        raise NotImplementedError

    def frame_at(self, seconds: float) -> Optional[Frame]:
        """指定位置へシークして 1 フレーム取得する。"""
        self.seek(seconds)
        return self.read()

    def interrupt(self) -> None:
        """読み取り中のスレッドを起こす (ロックを取らない)。閉じる直前に呼ぶ。"""

    def close(self) -> None:
        raise NotImplementedError


class CvVideoSource(BaseVideoSource):
    """OpenCV を使った標準のデコーダ。

    OpenCV は BGR で返す。フル解像度で cvtColor すると 4K では無視できない
    コストになるため、変換は再生エンジン側で縮小後に行う。
    """

    color_order = "bgr"

    def __init__(self, path: str, info: Optional[VideoInfo] = None) -> None:
        super().__init__(path)
        import cv2  # 遅延 import (起動を軽くする)

        self._cv2 = cv2
        self._cap = self._open_capture(cv2, path)
        if not self._cap.isOpened():
            self._cap.release()
            raise VideoOpenError("OpenCV がこのファイルを開けませんでした。")

        self.width = int(self._cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        self.height = int(self._cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        fps = float(self._cap.get(cv2.CAP_PROP_FPS) or 0.0)
        frame_count = float(self._cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)

        # 壊れたメタ情報に備えて ffprobe の値を優先的に採用する
        if info is not None and info.fps > 0:
            fps = info.fps
        self.fps = fps if 0 < fps < 1000 else 30.0

        duration = frame_count / self.fps if frame_count > 0 else 0.0
        if info is not None and info.duration > 0:
            duration = info.duration
        self.duration = duration

        if info is not None:
            self.width = self.width or info.width
            self.height = self.height or info.height

        if not self.width or not self.height:
            self._cap.release()
            raise VideoOpenError("映像トラックの解像度を取得できませんでした。")

        self.native_width, self.native_height = self.width, self.height

    @staticmethod
    def _open_capture(cv2, path: str):
        """ハードウェアデコードを要求して VideoCapture を開く。

        OpenCV のビルドによっては無視される (その場合もソフトデコードで
        普通に動く)。SPLIT_HWACCEL=off のときは要求しない。
        """
        # 開く / 読むのが止まったままにならないようタイムアウトを付ける
        # (OpenCV 4.6 以降の FFmpeg バックエンド。ネットワーク越しのファイル向け)
        timeouts = []
        for name in ("CAP_PROP_OPEN_TIMEOUT_MSEC", "CAP_PROP_READ_TIMEOUT_MSEC"):
            if hasattr(cv2, name):
                timeouts += [getattr(cv2, name), int(PREVIEW_HANG_TIMEOUT * 1000)]
        attempts = []
        if ffmpeg_tools.available_hwaccel():
            attempts.append([cv2.CAP_PROP_HW_ACCELERATION, cv2.VIDEO_ACCELERATION_ANY] + timeouts)
        if timeouts:
            attempts.append(timeouts)
        for params in attempts:
            try:
                capture = cv2.VideoCapture(path, cv2.CAP_FFMPEG, params)
                if capture.isOpened():
                    return capture
                capture.release()
            except Exception:
                pass
        return cv2.VideoCapture(path)

    def seek(self, seconds: float) -> None:
        seconds = max(0.0, min(seconds, max(0.0, self.duration - self.frame_duration)))
        with self._lock:
            self._cap.set(self._cv2.CAP_PROP_POS_MSEC, seconds * 1000.0)
            self._position = seconds

    def read(self) -> Optional[Frame]:
        with self._lock:
            pos = float(self._cap.get(self._cv2.CAP_PROP_POS_MSEC) or 0.0) / 1000.0
            ok, frame = self._cap.read()
            if not ok or frame is None:
                return None
            if pos <= 0.0:
                index = float(self._cap.get(self._cv2.CAP_PROP_POS_FRAMES) or 0.0)
                pos = max(0.0, (index - 1) / self.fps)
            self._position = pos
            return pos, frame   # BGR のまま返す (変換は縮小後)

    def close(self) -> None:
        with self._lock:
            try:
                self._cap.release()
            except Exception:
                pass


class FFmpegVideoSource(BaseVideoSource):
    """ffmpeg の rawvideo 出力を読むフォールバックデコーダ。

    こちらは rgb24 で受け取るので変換は不要。

    シークのたびに ffmpeg プロセスを張り直す。連続再生はパイプから
    読み続けるだけなので十分に軽い。
    """

    # 元ファイルを読むときは GPU でデコードし、ffmpeg 側で縮小する。
    # 縮小済みのプロキシファイル (ProxyFileSource) はどちらも要らない。
    use_hwaccel = True
    scale_in_ffmpeg = True

    def __init__(self, path: str, info: Optional[VideoInfo],
                 proxy_size: Optional[Tuple[int, int]] = None) -> None:
        super().__init__(path)
        if info is None or not info.width or not info.height:
            raise VideoOpenError("動画の解像度を取得できませんでした。")
        self._ffmpeg = ffmpeg_tools.require_ffmpeg()
        self.native_width, self.native_height = info.width, info.height

        if proxy_size:
            self.width, self.height = proxy_size
            self.proxy = (self.width, self.height) != (info.width, info.height)
        else:
            self.width, self.height = info.width, info.height

        self.fps = info.fps if 0 < info.fps < 1000 else 30.0
        self.duration = info.duration
        self._frame_bytes = self.width * self.height * 3
        self._info = info
        self._proc: Optional[subprocess.Popen] = None
        self._watch: Optional[watchdog.Watch] = None
        # UI スレッドから頼まれたプロキシ解像度。デコードスレッドが次の読み取りで反映する
        self._pending_size: Optional[Tuple[int, int]] = None
        self._segment_start = 0.0
        self._frames_in_segment = 0

    def _spawn(self, start: float) -> None:
        self._kill()
        cmd = [self._ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]

        # ハードウェアデコード (-i より前に置く必要がある)。
        # ffmpeg が対応していない種類は自動的に外れる。
        if self.use_hwaccel:
            cmd += ffmpeg_tools.hwaccel_args()

        cmd += ["-ss", "{:.3f}".format(max(0.0, start))]
        # 連結プレイリストは concat demuxer として開く
        cmd += ffmpeg_tools.input_args(self.path) + ["-i", self.path]

        if self.proxy and self.scale_in_ffmpeg:
            # 縮小を ffmpeg 側で行う (プロキシデコード)。
            # 4K のフレームを Python まで運ぶと転送とリサイズだけで
            # 60fps に間に合わなくなる。bicubic は品質と速度の釣り合いが良い。
            cmd += ["-vf", "scale={}:{}:flags=bicubic".format(
                self.width, self.height)]

        cmd += ["-an", "-sn", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]

        # パイプのバッファは大きく取る (PIPE_BUFFER_BYTES)。既定のままだと
        # ffmpeg 側の書き込みが詰まり、デコードがそこで止まってしまう。
        self._proc = ffmpeg_tools.popen_hidden(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=PIPE_BUFFER_BYTES)
        # 読み取り中だけ監視する (一時停止中はフレームを読まないのが正常なので)
        self._watch = watchdog.watch(self._proc, "ffmpeg (プレビュー)",
                                     PREVIEW_HANG_TIMEOUT, armed=False)
        self._segment_start = max(0.0, start)
        self._frames_in_segment = 0

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        watch, self._watch = self._watch, None
        if watch is not None:
            watch.close()
        if proc is None:
            return
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass
        ffmpeg_tools.terminate_process(proc)

    def update_proxy_size(self, display_width: int) -> bool:
        """プレビュー領域の広さに合わせてプロキシの解像度を変える。

        変更した場合 True。ffmpeg を開き直す必要があるため、
        変更は段階が変わったときだけ行う。

        UI スレッドから呼ばれるのでロックは取らない。デコードスレッドが
        読み取り中にロックを持っていると、ffmpeg が遅い・固まったときに
        ウィンドウのリサイズで UI まで止まってしまうため。実際の切り替えは
        デコードスレッドが次の read() で行う。
        """
        if not self.proxy or display_width <= 0 or self._info is None:
            return False
        target = min(proxy_target_width(display_width), self.native_width)
        current = self._pending_size or (self.width, self.height)
        if target == current[0]:
            return False

        scale = target / float(self.native_width)
        width = max(2, int(self.native_width * scale) // 2 * 2)
        height = max(2, int(self.native_height * scale) // 2 * 2)
        self._pending_size = (width, height)
        return True

    def seek(self, seconds: float) -> None:
        with self._lock:
            self._position = max(0.0, min(seconds, max(0.0, self.duration)))
            self._kill()  # 次の read() で開き直す

    def read(self) -> Optional[Frame]:
        with self._lock:
            pending, self._pending_size = self._pending_size, None
            if pending is not None and pending != (self.width, self.height):
                self.width, self.height = pending
                self._frame_bytes = pending[0] * pending[1] * 3
                self._kill()          # 新しいサイズで開き直す
            if self._proc is None:
                self._spawn(self._position)
            proc, watch = self._proc, self._watch
            if proc is None or proc.stdout is None:
                return None
            self.stalled = False
            if watch is not None:
                with watch.armed():
                    data = proc.stdout.read(self._frame_bytes)
                self.stalled = watch.hung
            else:
                data = proc.stdout.read(self._frame_bytes)
            if not data or len(data) < self._frame_bytes:
                self._kill()
                return None
            pos = self._segment_start + self._frames_in_segment / self.fps
            self._frames_in_segment += 1
            self._position = pos
            frame = np.frombuffer(data, dtype=np.uint8).reshape(self.height, self.width, 3)
            return pos, frame

    def interrupt(self) -> None:
        """ffmpeg を止めて、読み取りで待っているスレッドを戻らせる。

        ロックは取らない。読み取り中のスレッドがロックを持ったまま
        ffmpeg を待っていると、close() がロックを待ち続けて UI ごと
        固まるため (実際に再現した)。
        """
        proc = self._proc
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass

    def close(self) -> None:
        self.interrupt()
        # interrupt で読み取りは戻るはずだが、念のため待ち時間に上限を付ける
        if self._lock.acquire(timeout=5.0):
            try:
                self._kill()
            finally:
                self._lock.release()


class ProxyFileSource(FFmpegVideoSource):
    """事前に作った低解像度のプロキシファイル (proxy.py) を読む。

    中身は 720p・キーフレーム間隔 0.25 秒の H.264 なので、シーク直後の
    1 枚が速く出る。小さいので GPU デコードは使わない (起動の手間のほうが
    大きい)。native_width/height には元動画の解像度を入れておくので、
    クロップ枠などの座標計算は元動画のまま変わらない。
    """

    use_hwaccel = False
    scale_in_ffmpeg = False

    def __init__(self, path: str, original: VideoInfo,
                 size: Tuple[int, int]) -> None:
        info = VideoInfo(path=path, duration=original.duration,
                         width=size[0], height=size[1], fps=original.fps)
        super().__init__(path, info, proxy_size=None)
        self.native_width, self.native_height = original.width, original.height
        self.proxy = True

    def update_proxy_size(self, display_width: int) -> bool:
        return False      # 大きさはファイルで決まっている


def proxy_target_width(display_width: int) -> int:
    """プレビュー領域の広さから、プロキシの横幅を段階的に決める。

    段階にしているのは、ウィンドウサイズが少し変わるたびに ffmpeg を
    起動し直さないため。
    """
    for step in PROXY_WIDTH_STEPS:
        if display_width <= step:
            return step
    return PROXY_WIDTH_STEPS[-1]


def proxy_size_for(width: int, height: int,
                   max_width: int = PROXY_MAX_WIDTH,
                   max_height: int = PROXY_MAX_HEIGHT) -> Optional[Tuple[int, int]]:
    """プレビュー用に縮小するサイズ。縮小が不要なら None。"""
    if width <= 0 or height <= 0:
        return None
    if width <= max_width and height <= max_height:
        return None
    scale = min(max_width / float(width), max_height / float(height))
    # H.264 などの制約に合わせて偶数に丸める
    return (max(2, int(width * scale) // 2 * 2),
            max(2, int(height * scale) // 2 * 2))


def open_video(path: str, display_width: int = 0,
               info: Optional[VideoInfo] = None
               ) -> Tuple[BaseVideoSource, Optional[VideoInfo]]:
    """動画を開き、(デコーダ, メタ情報) を返す。

    原寸が大きい動画 (4K など) は ffmpeg 側で縮小しながらデコードする
    「プロキシデコード」を使う。Python 側が 4K のフレームを触らずに済むため、
    60fps でもコマ落ちしない。書き出しは常に原寸のファイルから行うので、
    この縮小は画質に影響しない。

    info を渡すと ffprobe を省略してその値を使う。連結プレイリストは
    concat demuxer が尺を返さないため、呼び出し側が合計値を詰めた
    VideoInfo を渡す必要がある。
    """
    if not os.path.isfile(path):
        raise VideoOpenError("ファイルが見つかりません: {}".format(path))

    if info is None:
        info = ffmpeg_tools.probe(path)
    errors = []

    if ffmpeg_tools.is_concat(path):
        # リストファイルは OpenCV では開けないので ffmpeg 経路だけを使う
        proxy = None
        if info is not None and info.width > PROXY_TRIGGER_WIDTH:
            max_width = PROXY_MAX_WIDTH
            if display_width > 0:
                max_width = min(max_width, proxy_target_width(display_width))
            proxy = proxy_size_for(info.width, info.height,
                                   max_width=max_width,
                                   max_height=PROXY_MAX_HEIGHT)
        return FFmpegVideoSource(path, info, proxy_size=proxy), info

    if info is not None and info.width > PROXY_TRIGGER_WIDTH:
        # プレビュー領域に合わせた幅まで落とす (既定は 1920 以下)
        max_width = PROXY_MAX_WIDTH
        if display_width > 0:
            max_width = min(max_width, proxy_target_width(display_width))
        proxy = proxy_size_for(info.width, info.height,
                               max_width=max_width,
                               max_height=PROXY_MAX_HEIGHT)
        try:
            return FFmpegVideoSource(path, info, proxy_size=proxy), info
        except Exception as exc:
            errors.append("プロキシデコード: {}".format(exc))

    try:
        return CvVideoSource(path, info), info
    except Exception as exc:  # cv2 の import 失敗も含めて捕捉
        errors.append(str(exc))

    try:
        return FFmpegVideoSource(path, info), info
    except Exception as exc:
        errors.append(str(exc))

    raise VideoOpenError(
        "この動画を読み込めませんでした。\n" + "\n".join("・" + e for e in errors if e)
    )
