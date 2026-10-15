"""プレビュー用のフレーム供給。

通常は OpenCV (cv2) でデコードする。cv2 が開けないコンテナ/コーデック
(環境によっては mkv や webm) の場合は、ffmpeg の rawvideo 出力を読む
フォールバックに自動で切り替える。

macOS では、連続再生だけを VideoToolbox (GPU) で復号・縮小する ffmpeg に
任せる (HybridVideoSource)。一時停止中のシークやコマ送りは従来の
デコーダーのまま (OpenCV のシークは約 22ms、ffmpeg は起動込みで約 200ms)。
1080p30 の再生でデコードの CPU 使用率が約 41% から約 7% へ下がる。
"""

from __future__ import annotations

import logging
import os
import queue
import subprocess
import sys
import threading
import time
from typing import List, Optional, Tuple

import numpy as np

from . import ffmpeg_tools, watchdog

# ffmpeg からの読み出しバッファ。小さいとパイプが詰まってデコードが止まる。
PIPE_BUFFER_BYTES = 10 * 1024 * 1024
from .config import (PREVIEW_HANG_TIMEOUT, PROXY_MAX_HEIGHT, PROXY_MAX_WIDTH,
                     PROXY_TRIGGER_WIDTH, PROXY_WIDTH_STEPS, hwaccel_mode)
from .ffmpeg_tools import VideoInfo

Frame = Tuple[float, "np.ndarray"]  # (再生位置[秒], RGB フレーム)

_log = logging.getLogger("split.video")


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
        # 連続再生中か (再生エンジンが set_streaming で知らせる)
        self.streaming = False

    @property
    def position(self) -> float:
        return self._position

    @property
    def frame_duration(self) -> float:
        return 1.0 / self.fps if self.fps > 0 else 1.0 / 30.0

    @property
    def inner(self) -> "BaseVideoSource":
        """包んでいる本体 (HybridVideoSource 以外は自分自身)。"""
        return self

    def update_proxy_size(self, display_width: int) -> bool:
        """プロキシ解像度の更新 (プロキシを使わないソースでは何もしない)。"""
        return False

    def set_display_box(self, width: int, height: int) -> None:
        """プレビュー領域の大きさ (GPU で縮小するソースが使う)。"""

    def set_streaming(self, streaming: bool) -> None:
        """連続再生の開始 / 終了を知らせる (再生エンジンのデコードスレッドから)。"""
        self.streaming = bool(streaming)

    def suspend(self) -> None:
        """しばらく読まないので、抱えている外部プロセスなどを手放す。

        次の seek() で元に戻る。OpenCV は外部プロセスを持たないので何もしない。
        """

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
            ok, frame = self._cap.read()
            if not ok or frame is None:
                return None
            # 位置は読んだ「後」に問い合わせる。読む前の値はシーク直後だけ
            # 1 コマ前を指していて、シーク後の 1 枚目が 1 コマ早い位置として
            # 扱われていた (シーク 466.7ms → 433.3ms と報告。実測)
            pos = float(self._cap.get(self._cv2.CAP_PROP_POS_MSEC) or 0.0) / 1000.0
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

    def suspend(self) -> None:
        # 読まれないまま書き込みで止まっている ffmpeg を残さない
        with self._lock:
            self._kill()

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


# ---------------------------------------------------------------------------
# GPU で復号・縮小する再生専用ストリーム (macOS / VideoToolbox)
# ---------------------------------------------------------------------------
# VideoToolbox が復号できるコーデック。これ以外 (MPEG-4 Part 2 など) は
# ffmpeg がすぐエラーで終わるので、最初から使わない。
GPU_CODECS = ("h264", "hevc", "prores")
# 再生開始から GPU の 1 枚目が届くまでの見込み (実測 170ms 前後)。
# この先の位置から ffmpeg を起動し、届くまでは従来のデコーダーで繋ぐ。
GPU_LEAD_DEFAULT = 0.40
GPU_LEAD_RANGE = (0.25, 1.50)
GPU_MAX_RESTARTS = 3        # 追いつけない / 失敗が続いたら、その動画では使わない

_gpu_support: List[Optional[bool]] = [None]


def gpu_stream_supported() -> bool:
    """GPU 再生ストリームを使えるか (結果は覚えておく)。

    macOS で、ffmpeg が VideoToolbox と scale_vt / hwdownload を持ち、
    NV12 → RGB の変換に使う OpenCV があるとき。SPLIT_GPU_PREVIEW=off で無効。
    """
    if _gpu_support[0] is None:
        _gpu_support[0] = _detect_gpu_stream()
    return bool(_gpu_support[0])


def _detect_gpu_stream() -> bool:
    if sys.platform != "darwin":
        return False
    if os.environ.get("SPLIT_GPU_PREVIEW", "").strip().lower() in ("0", "off", "false", "no"):
        return False
    try:
        import cv2  # noqa: F401  (NV12 → RGB の変換に使う)
    except Exception:
        return False
    if ffmpeg_tools.available_hwaccel() != "videotoolbox":
        return False
    ffmpeg = ffmpeg_tools.find_ffmpeg()
    if not ffmpeg:
        return False
    found = {"scale_vt", "hwdownload"} <= ffmpeg_tools.listed_filters(ffmpeg)
    if not found:
        _log.info("ffmpeg に scale_vt が無いため、GPU 再生ストリームは使いません")
    return found


def gpu_stream_size(native: Tuple[int, int], box: Tuple[int, int]) -> Tuple[int, int]:
    """GPU で縮小する大きさ。プレビュー枠に収まる最大で、拡大はしない (偶数)。"""
    native_w, native_h = native
    box_w, box_h = box
    if native_w <= 0 or native_h <= 0:
        return (0, 0)
    scale = min(1.0, box_w / float(native_w) if box_w > 0 else 1.0,
                box_h / float(native_h) if box_h > 0 else 1.0)
    width = max(16, int(native_w * scale) // 2 * 2)
    height = max(16, int(native_h * scale) // 2 * 2)
    return width, height


class GpuStream:
    """VideoToolbox で復号し、GPU (scale_vt) で縮小した NV12 を読む ffmpeg。

    読み取りは専用スレッドで行い、RGB にしたフレームを数枚だけ先読みして
    おく。macOS のパイプは 64KB しか溜められず、1 枚 (808x456 の NV12 で
    約 550KB) を先に書いておけないため、読む側が待たずに「もう届いているか」
    を確かめるにはこうするしかない (起動中は従来のデコーダーで繋ぐため)。
    NV12 → RGB は OpenCV で行う (808x456 で約 0.07ms)。ffmpeg 側で RGB に
    させると swscale が 1 フレーム数 ms を使う。
    """

    QUEUE_FRAMES = 3

    def __init__(self, ffmpeg: str, path: str, start: float,
                 size: Tuple[int, int], fps: float) -> None:
        import cv2

        self._cv2 = cv2
        self.start = max(0.0, start)
        self.width, self.height = size
        self.fps = fps if fps > 0 else 30.0
        self.ended = False           # ffmpeg の出力が終わった (または失敗した)
        self.spawned_at = time.perf_counter()
        self.first_ready_after: Optional[float] = None
        self._frame_bytes = self.width * self.height * 3 // 2
        self._queue: "queue.Queue[Frame]" = queue.Queue(maxsize=self.QUEUE_FRAMES)
        self._head: Optional[Frame] = None
        self._stop = threading.Event()
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
               "-hwaccel", "videotoolbox", "-hwaccel_output_format", "videotoolbox_vld",
               "-ss", "{:.3f}".format(self.start)]
        cmd += ffmpeg_tools.input_args(path) + ["-i", path]
        cmd += ["-vf", "scale_vt=w={}:h={},hwdownload,format=nv12".format(
            self.width, self.height),
            "-an", "-sn", "-dn", "-f", "rawvideo", "-pix_fmt", "nv12", "pipe:1"]
        # bufsize=0: Python 側でバッファさせず、記述子から直接読む
        self._proc = ffmpeg_tools.popen_hidden(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self._thread = threading.Thread(target=self._reader, name="split-gpu-reader",
                                        daemon=True)
        self._thread.start()

    def _reader(self) -> None:
        stream = self._proc.stdout
        index = 0
        try:
            while not self._stop.is_set():
                buffer = bytearray(self._frame_bytes)
                view = memoryview(buffer)
                filled = 0
                while filled < self._frame_bytes:
                    got = stream.readinto(view[filled:])
                    if not got:
                        return
                    filled += got
                nv12 = np.frombuffer(buffer, dtype=np.uint8).reshape(
                    self.height * 3 // 2, self.width)
                rgb = self._cv2.cvtColor(nv12, self._cv2.COLOR_YUV2RGB_NV12)
                item = (self.start + index / self.fps, rgb)
                index += 1
                if self.first_ready_after is None:
                    self.first_ready_after = time.perf_counter() - self.spawned_at
                while not self._stop.is_set():
                    try:
                        self._queue.put(item, timeout=0.2)
                        break
                    except queue.Full:
                        continue
        except (OSError, ValueError, AttributeError):
            pass
        finally:
            self.ended = True

    @property
    def exhausted(self) -> bool:
        """もう 1 枚も出てこない。"""
        return self.ended and self._head is None and self._queue.empty()

    @property
    def next_position(self) -> float:
        """ready() で確かめた先頭のフレームの位置。"""
        return self._head[0] if self._head is not None else self.start

    def ready(self, timeout: float = 0.0) -> bool:
        """1 枚届いているか。timeout 秒まで待つ (0 なら待たない)。"""
        if self._head is not None:
            return True
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            remaining = deadline - time.monotonic()
            try:
                if remaining <= 0:
                    self._head = self._queue.get_nowait()
                else:
                    self._head = self._queue.get(timeout=min(0.1, remaining))
                return True
            except queue.Empty:
                if self.ended and self._queue.empty():
                    return False
                if remaining <= 0:
                    return False

    def skip(self) -> None:
        """先頭の 1 枚を捨てる (もう過ぎた位置のもの)。"""
        self._head = None

    def take(self) -> Frame:
        """先頭の 1 枚を返す (ready() が True のときだけ呼ぶ)。"""
        frame, self._head = self._head, None
        return frame

    def close(self) -> None:
        self._stop.set()
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)
        if proc is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                pass
        self._head = None


class HybridVideoSource(BaseVideoSource):
    """シークは従来のデコーダー、連続再生は GPU ストリームで読む。

    * 一時停止中のシーク・コマ送り …… 包んでいるデコーダー (base) が答える。
      OpenCV なら 20ms 台で 1 枚目が出るので、スクラブの手応えは変わらない。
    * 連続再生 …… 少し先 (lead 秒) の位置から GPU ストリームを起動し、
      その 1 枚目が届くまでは base で繋ぐ。届いたら GPU に切り替え、
      base は手放す (ffmpeg なら止める)。継ぎ目でコマが飛んだり戻ったりしない。
    * GPU ストリームが動かない (非対応の素材・途中で終わった) ときは、
      その動画では使うのをやめて base だけで続ける。
    """

    def __init__(self, base: BaseVideoSource, ffmpeg: str,
                 display_box: Tuple[int, int] = (960, 540)) -> None:
        super().__init__(base.path)
        self._base = base
        self._ffmpeg = ffmpeg
        self._display_box = display_box
        self._stream: Optional[GpuStream] = None
        self._on_stream = False      # いま GPU のフレームを返しているか
        self._base_stale = False     # GPU に切り替えた後で base の位置が古いか
        self._fresh = True           # シーク直後 (まず base で 1 枚返す)
        self._disabled = ""          # 使うのをやめた理由 (空なら使う)
        self._restarts = 0
        self.lead = GPU_LEAD_DEFAULT
        self.color_order = base.color_order
        self.gpu_frames = 0          # GPU から返した枚数 (計測用)
        self._sync_from_base()
        self._position = base.position

    # --- 状態 ---------------------------------------------------------
    @property
    def inner(self) -> BaseVideoSource:
        return self._base

    @property
    def gpu_active(self) -> bool:
        return self._on_stream

    @property
    def gpu_disabled_reason(self) -> str:
        return self._disabled

    def _sync_from_base(self) -> None:
        base = self._base
        self.width, self.height = base.width, base.height
        self.native_width = base.native_width or base.width
        self.native_height = base.native_height or base.height
        self.proxy, self.fps, self.duration = base.proxy, base.fps, base.duration

    def update_proxy_size(self, display_width: int) -> bool:
        changed = self._base.update_proxy_size(display_width)
        self._sync_from_base()
        return changed

    def set_display_box(self, width: int, height: int) -> None:
        # 再生中のストリームはそのまま。次に起動するときからこの大きさで縮小する
        if width > 0 and height > 0:
            self._display_box = (width, height)

    def set_streaming(self, streaming: bool) -> None:
        streaming = bool(streaming)
        if streaming == self.streaming:
            return
        with self._lock:
            self.streaming = streaming
            if not streaming:
                self._leave_stream()

    # --- 操作 ---------------------------------------------------------
    def seek(self, seconds: float) -> None:
        with self._lock:
            self._stop_stream()
            self._on_stream = False
            self._base_stale = False
            self._fresh = True
            self._base.seek(seconds)
            self._position = self._base.position

    def read(self) -> Optional[Frame]:
        with self._lock:
            self.stalled = False
            if not self.streaming or self._disabled or self._fresh:
                self._fresh = False
                if not self.streaming:
                    self._leave_stream()
                return self._read_base()
            return self._read_streaming()

    def interrupt(self) -> None:
        stream = self._stream
        if stream is not None:
            stream.close()
        self._base.interrupt()

    def close(self) -> None:
        self.interrupt()
        if self._lock.acquire(timeout=5.0):
            try:
                self._stop_stream()
            finally:
                self._lock.release()
        self._base.close()

    # --- 内部 ---------------------------------------------------------
    def _read_base(self) -> Optional[Frame]:
        base = self._base
        resynced = False
        if self._base_stale:
            # GPU に任せていた間 base は止まっている。次のコマから読み直す
            base.seek(self._position + self.frame_duration)
            self._base_stale = False
            resynced = True
        frame = base.read()
        if resynced:
            # 読み直しで、もう返したコマが戻ってきたら飛ばす (数コマまで)
            for _ in range(3):
                if frame is None or frame[0] > self._position + self.frame_duration / 2:
                    break
                frame = base.read()
        self.stalled = base.stalled
        self.color_order = base.color_order
        self._sync_from_base()
        if frame is not None:
            self._position = frame[0]
        return frame

    def _read_streaming(self) -> Optional[Frame]:
        if self._on_stream:
            return self._read_from_stream()
        frame_duration = self.frame_duration
        expected = self._position + frame_duration       # 次に返すべきコマの位置
        stream = self._stream
        if stream is None:
            self._start_stream(expected + self.lead)
            stream = self._stream
        if stream is not None:
            # 届いている GPU のフレームのうち、もう過ぎたものは捨てる
            while stream.ready(0.0):
                position = stream.next_position
                if position < expected - frame_duration / 2:
                    stream.skip()
                    continue
                if position <= expected + frame_duration / 2:
                    return self._switch_to_stream(stream)
                break
            if stream.exhausted:
                self._stream_failed("GPU ストリームが 1 枚も出さずに終わりました")
            elif expected - stream.start > 1.0 + self.lead:
                # 起動が遅すぎて base に追い越された。先を狙い直す
                self._restart_later("GPU ストリームが追いつきませんでした")
        return self._read_base()

    def _switch_to_stream(self, stream: GpuStream) -> Frame:
        self._on_stream = True
        self._restarts = 0
        if stream.first_ready_after is not None:
            # 実測した起動時間に合わせて、次回はその 1.5 倍先から起動する
            low, high = GPU_LEAD_RANGE
            self.lead = max(low, min(high, stream.first_ready_after * 1.5 + 0.05))
        # base は当分読まないので手放す (ffmpeg なら止める)
        self._base.suspend()
        self._base_stale = True
        return self._take(stream)

    def _read_from_stream(self) -> Optional[Frame]:
        stream = self._stream
        if stream is None:
            self._on_stream = False
            return self._read_base()
        if not stream.ready(PREVIEW_HANG_TIMEOUT):
            if stream.exhausted:
                if self._position < self.duration - 2 * self.frame_duration:
                    # 終端の手前で止まった: GPU をあきらめて base で続ける
                    self._stream_failed("GPU ストリームが途中で終わりました")
                    return self._read_base()
                return None                      # 終端
            self.stalled = True                  # 応答なし
            self._leave_stream()
            return None
        return self._take(stream)

    def _take(self, stream: GpuStream) -> Frame:
        frame = stream.take()
        self._position = frame[0]
        self.color_order = "rgb"
        self.gpu_frames += 1
        return frame

    def _start_stream(self, start: float) -> None:
        self._stop_stream()
        if start >= self.duration - 0.5:
            return                               # 終端間際は起動の手間に見合わない
        size = gpu_stream_size((self.native_width, self.native_height),
                               self._display_box)
        if size[0] <= 0:
            return
        try:
            self._stream = GpuStream(self._ffmpeg, self.path, start, size, self.fps)
        except Exception as exc:
            self._disable("GPU ストリームを起動できませんでした: {}".format(exc))

    def _stop_stream(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            stream.close()

    def _leave_stream(self) -> None:
        """GPU をやめて base に戻る (一時停止・失敗時)。"""
        was_on = self._on_stream
        self._stop_stream()
        self._on_stream = False
        if was_on:
            self._base_stale = True

    def _restart_later(self, reason: str) -> None:
        self._stop_stream()
        self._restarts += 1
        self.lead = min(GPU_LEAD_RANGE[1], self.lead * 2)
        if self._restarts >= GPU_MAX_RESTARTS:
            self._disable(reason)

    def _stream_failed(self, reason: str) -> None:
        self._leave_stream()
        self._restarts += 1
        if self._restarts >= GPU_MAX_RESTARTS or not self.gpu_frames:
            self._disable(reason)

    def _disable(self, reason: str) -> None:
        if not self._disabled:
            _log.info("%s。この動画は従来のデコードで再生します: %s", reason, self.path)
        self._disabled = reason
        self._leave_stream()


def with_gpu_playback(source: BaseVideoSource, info: Optional[VideoInfo],
                      display_box: Tuple[int, int] = (960, 540),
                      codec: str = "") -> BaseVideoSource:
    """使える環境なら、連続再生を GPU ストリームに任せるソースで包む。"""
    codec = (codec or (info.video_codec if info is not None else "") or "").lower()
    if codec not in GPU_CODECS or not gpu_stream_supported():
        return source
    ffmpeg = ffmpeg_tools.find_ffmpeg()
    if not ffmpeg:
        return source
    return HybridVideoSource(source, ffmpeg, display_box)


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
