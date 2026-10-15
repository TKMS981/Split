"""再生エンジン。

デコードは専用スレッドで行い、UI スレッドはキューから最新フレームを
取り出して描画するだけにしている (Tkinter をブロックさせないため)。

映像と音声の同期はクロック方式で行う:

* 音声が再生できるときは「実際に鳴っている音声の位置」がマスタークロック。
  映像側はそこへ追いつくように待つ / フレームを捨てる。
* 音声が無い (トラック無し・miniaudio 未導入) ときは再生開始時刻を基準にした
  実時間がマスタークロックになる。

いずれの場合もデコード所要時間に左右されないため、重い動画でも再生速度が
遅くなったり音とずれたりしない。
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Optional, Tuple

import numpy as np
from PIL import Image

from .audio import AudioTrack
from .config import (CATCHUP_COOLDOWN, CATCHUP_LEAD_DEFAULT,
                     CATCHUP_THRESHOLD)
from .ffmpeg_tools import VideoInfo
from .video_source import (BaseVideoSource, ProxyFileSource, open_video,
                           with_gpu_playback)

_log = logging.getLogger("split.player")

try:  # 縮小は cv2 の方が速い。無ければ PIL で代替する。
    import cv2 as _cv2
except Exception:  # pragma: no cover - 環境依存
    _cv2 = None


# 差分描画 ---------------------------------------------------------------
# 前に渡したフレームから変わった矩形だけを UI へ知らせる。UI はその部分だけを
# Tk の画像へ転送し、変化が無ければ転送そのものを省く (1080p で全面転送は
# 約 4.7ms、1/16 の矩形なら約 1ms、変化なしは 0)。
DIRTY_BLOCK = 16            # 矩形はこの単位に広げる (Tk 側の作業画像を使い回すため)
DIRTY_FULL_RATIO = 0.5      # 変化がこれ以上の面積なら全面を転送したほうが速い
DIRTY_KEY = "split_dirty"   # Image.info に載せる (基準の番号, この番号, 矩形)

Box = Optional[Tuple[int, int, int, int]]   # None = 全面, () = 変化なし


def changed_box(previous: Optional[np.ndarray], current: np.ndarray,
                block: int = DIRTY_BLOCK, full_ratio: float = DIRTY_FULL_RATIO):
    """2 枚の RGB 配列で変わった画素を囲む矩形 (x0, y0, x1, y1)。

    変化なしは ()、全面 (大きさ違い・変化が広すぎる) は None。
    矩形は block 単位に外へ広げる。

    デコードスレッドで毎フレーム呼ぶので軽くしてある。まず行ごとに 8 バイト
    単位で比べ (要素数が 1/8)、ほぼ全行が変わっていれば (普通の動画はほぼ
    これ) 列は調べずに全面と返す。列は変わった行の帯の中だけ見る。
    """
    if previous is None or previous.shape != current.shape:
        return None
    height, width = current.shape[0], current.shape[1]
    rows = _changed_rows(previous, current)
    if not rows.any():
        return ()
    y0 = int(np.argmax(rows))
    y1 = height - int(np.argmax(rows[::-1]))
    y0, y1 = (y0 // block) * block, min(height, -(-y1 // block) * block)
    if (y1 - y0) > 0.9 * height:
        return None             # ほぼ全行が変わった (普通の動画): 列は見ずに全面

    band = previous[y0:y1] != current[y0:y1]
    cols = band.any(axis=(0, 2)) if band.ndim == 3 else band.any(axis=0)
    x0 = int(np.argmax(cols))
    x1 = width - int(np.argmax(cols[::-1]))
    x0, x1 = (x0 // block) * block, min(width, -(-x1 // block) * block)
    if (x1 - x0) * (y1 - y0) > full_ratio * width * height:
        return None
    return (x0, y0, x1, y1)


def _changed_rows(previous: np.ndarray, current: np.ndarray) -> np.ndarray:
    """行ごとに 1 画素でも違うか (bool の 1 次元配列)。"""
    height = current.shape[0]
    row_bytes = current.nbytes // height if height else 0
    if (row_bytes and row_bytes % 8 == 0 and previous.flags.c_contiguous
            and current.flags.c_contiguous):
        a = previous.reshape(height, -1).view(np.uint64)
        b = current.reshape(height, -1).view(np.uint64)
        return (a != b).any(axis=1)
    return (previous.reshape(height, -1) != current.reshape(height, -1)).any(axis=1)


def union_box(first, second):
    """2 つの変化を合わせた矩形 (全面 None は全面のまま、() は無視)。"""
    if first is None or second is None:
        return None
    if first == ():
        return second
    if second == ():
        return first
    return (min(first[0], second[0]), min(first[1], second[1]),
            max(first[2], second[2]), max(first[3], second[3]))


def _fit_size(src_w: int, src_h: int, box_w: int, box_h: int) -> Tuple[int, int]:
    """アスペクト比を保ったまま box に収まるサイズを返す。"""
    if src_w <= 0 or src_h <= 0 or box_w <= 0 or box_h <= 0:
        return max(1, src_w), max(1, src_h)
    scale = min(box_w / float(src_w), box_h / float(src_h))
    scale = min(scale, 1.0) if scale <= 0 else scale
    return max(1, int(src_w * scale)), max(1, int(src_h * scale))


def _to_image(frame, size: Tuple[int, int], color_order: str = "rgb") -> Image.Image:
    """ndarray を表示サイズの PIL.Image にする。

    色変換は「縮小したあと」に行う。フル解像度で変換するより扱う画素数が
    減るぶん速く、4K ほど差が大きい。
    """
    width, height = size
    if frame.shape[1] == width and frame.shape[0] == height and color_order == "rgb":
        # GPU ストリームは表示の大きさで届くので、縮小も変換も要らない
        return Image.fromarray(frame)
    if _cv2 is not None:
        # INTER_AREA は縮小の画質が良いが、縮小率が大きいと極端に重い
        # (4K -> プレビューで約 8ms)。2 倍を超える縮小では INTER_LINEAR に
        # 切り替える (実測 0.35ms)。
        source_width = frame.shape[1]
        if width >= source_width:
            interp = _cv2.INTER_LINEAR
        elif source_width / float(width) > 2.0:
            interp = _cv2.INTER_LINEAR
        else:
            interp = _cv2.INTER_AREA
        frame = _cv2.resize(frame, (width, height), interpolation=interp)
        if color_order == "bgr":
            frame = _cv2.cvtColor(frame, _cv2.COLOR_BGR2RGB)
        return Image.fromarray(frame)

    if color_order == "bgr":
        frame = frame[:, :, ::-1]
    return Image.fromarray(frame).resize((width, height), Image.BILINEAR)


class PlaybackEngine:
    """動画の読み込み・再生・シークを担当する。

    UI からは poll_frame() / poll_event() を定期的に呼ぶだけで良い。
    """

    # マスタークロックからこれ以上遅れたフレームは描画せずに捨てる。
    # 捨てる判断はリサイズ/PIL 変換の前に行うので、遅れたぶんの処理コストは
    # 一切かからない。
    DROP_THRESHOLD = 0.030      # 30ms

    # 連続してスキップし続けると画面が止まって見えるため、この間隔では
    # 必ず 1 枚描画する。
    FORCE_DRAW_INTERVAL = 0.10  # 100ms

    # 一時停止中のデコードスレッドは _wake で起こされるまで眠る。これは
    # 起こし忘れがあっても固まらないための保険の間隔 (以前は 8ms ごとに
    # 起きて状態を見ていた = 一時停止中も毎秒 125 回)。
    IDLE_WAIT = 0.5

    def __init__(self) -> None:
        self._source: Optional[BaseVideoSource] = None
        self.info: Optional[VideoInfo] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._playing = False
        self._seek_target: Optional[float] = None
        # デコードスレッドに差し替えてもらう新しいフレーム供給 (プロキシ)
        self._pending_source: Optional[BaseVideoSource] = None
        self.proxy_path = ""
        self._path = ""
        self._state_lock = threading.RLock()
        # 常に最新の 1 枚だけを保持する。古い未描画フレームは上書きで捨てる。
        self._frames: "queue.Queue[Tuple[float, Image.Image]]" = queue.Queue(maxsize=1)
        self._events: "queue.Queue[Tuple[str, object]]" = queue.Queue()
        self._display_size = (960, 540)
        self._position = 0.0
        # 差分描画: 最後に渡したフレーム (表示サイズの RGB) とその番号
        self._frame_seq = 0
        self._last_array: Optional[np.ndarray] = None
        self._last_seq = 0

        # 音声と同期用のクロック
        self.audio = AudioTrack()
        self._anchor_pos = 0.0        # 再生開始時点の位置
        self._anchor_wall = 0.0       # 再生開始時点の実時刻
        self._last_emit = 0.0

        # 計測用 (UI のステータス表示とベンチマークに使う)
        self.decoded_frames = 0
        self.emitted_frames = 0
        self.dropped_frames = 0
        self.catchup_count = 0
        self._last_catchup = 0.0
        # 跳び直しに要する時間の推定値。ffmpeg を起動し直すぶん、
        # 音声の「今」へ跳ぶと復帰時には既に遅れている。その分だけ先を狙う。
        self._catchup_lead = CATCHUP_LEAD_DEFAULT
        self._catchup_started = 0.0

        # デコードスレッドを起こす合図 (シーク・再生・停止・差し替え)。
        # 待つときは sleep の小刻みな繰り返しではなく、これを待つ
        self._wake = threading.Event()
        # 表示するか (ウィンドウが最小化されている間は False)。False の間は
        # 縮小・色変換・差分検出・UI への受け渡しを省き、時刻だけ進める
        self._render = True
        # UI スレッドの操作 (シークなど) を知らせる先。UI はこれを合図に
        # 描画ループの間隔を詰める (一時停止中はゆっくり回している)
        self.on_activity = None
        self.loop_iterations = 0      # デコードスレッドの周回数 (省電力の検証用)

    # ------------------------------------------------------------------
    # 読み込み / 破棄
    # ------------------------------------------------------------------
    def load(self, path: str,
             info: Optional[VideoInfo] = None) -> Optional[VideoInfo]:
        """動画を開く。失敗時は VideoOpenError を送出する。

        info を渡すと ffprobe を省略する (連結プレイリストのように、
        呼び出し側でしか正しい尺が分からない場合に使う)。
        """
        self.close()
        self.proxy_path = ""
        self._path = path
        source, info = open_video(path, display_width=self._display_size[0],
                                  info=info)
        source = with_gpu_playback(source, info, self._display_size)
        self._source = source
        self.info = info
        self._position = 0.0
        self._playing = False
        self._seek_target = 0.0
        # info が取れない環境では音声ありとみなして試し、失敗したら無効化される
        self.audio.open(
            path,
            has_audio=(info.has_audio if info is not None else True),
            sample_rate=(info.audio_sample_rate if info is not None else 0),
            channels=(info.audio_channels if info is not None else 0),
        )
        self._set_anchor(0.0)
        self.decoded_frames = self.emitted_frames = self.dropped_frames = 0
        self.catchup_count = 0
        self._last_catchup = 0.0
        # 跳び直しに要する時間の推定値。ffmpeg を起動し直すぶん、
        # 音声の「今」へ跳ぶと復帰時には既に遅れている。その分だけ先を狙う。
        self._catchup_lead = CATCHUP_LEAD_DEFAULT
        self._catchup_started = 0.0
        self._stop = threading.Event()
        self._wake.clear()
        self._last_array = None
        self._thread = threading.Thread(target=self._run, name="split-decoder", daemon=True)
        self._thread.start()
        self._notify_activity()
        return info

    def close(self) -> None:
        """再生を止めてデコーダーを閉じる。UI スレッドを長く待たせない。

        ffmpeg / OpenCV の読み取りが止まっていると、デコードスレッドは
        戻ってこない。先に interrupt() で ffmpeg を止めて読み取りを戻し、
        それでもスレッドが終わらなければ (OpenCV は外から止められない)
        後片付けを別スレッドに任せて UI には先へ進んでもらう。
        """
        self._playing = False
        self.audio.close()
        self._stop.set()
        self._wake.set()
        thread, self._thread = self._thread, None
        source, self._source = self._source, None
        with self._state_lock:
            pending, self._pending_source = self._pending_source, None
        if pending is not None:
            pending.close()
        if source is not None:
            source.interrupt()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        if source is not None:
            if thread is not None and thread.is_alive():
                _log.warning("デコードスレッドが応答しないため、後片付けを別スレッドで行います")
                threading.Thread(target=source.close, name="split-decoder-close",
                                 daemon=True).start()
            else:
                source.close()
        self._drain(self._frames)
        self._drain(self._events)
        self._last_array = None       # 前の動画の最終フレームを抱えない

    @staticmethod
    def _drain(q: "queue.Queue") -> None:
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                return

    # ------------------------------------------------------------------
    # 状態
    # ------------------------------------------------------------------
    @property
    def is_loaded(self) -> bool:
        return self._source is not None

    @property
    def is_playing(self) -> bool:
        return self._playing

    @property
    def duration(self) -> float:
        return self._source.duration if self._source else 0.0

    @property
    def fps(self) -> float:
        return self._source.fps if self._source else 0.0

    @property
    def frame_duration(self) -> float:
        return self._source.frame_duration if self._source else 1.0 / 30.0

    @property
    def size(self) -> Tuple[int, int]:
        """動画本来の解像度 (プロキシデコード中でも原寸を返す)。"""
        if not self._source:
            return (0, 0)
        return (self._source.native_width or self._source.width,
                self._source.native_height or self._source.height)

    @property
    def decode_size(self) -> Tuple[int, int]:
        """実際にデコードしている大きさ (プロキシ時は縮小後)。"""
        if not self._source:
            return (0, 0)
        return (self._source.width, self._source.height)

    @property
    def is_proxy(self) -> bool:
        return bool(self._source and self._source.proxy)

    @property
    def position(self) -> float:
        return self._position

    def set_display_size(self, width: int, height: int) -> None:
        """プレビュー領域のサイズ (この大きさに縮小してから渡す)。

        プロキシデコード中の動画では、デコード解像度もこの幅に追従させる。
        """
        if width <= 0 or height <= 0:
            return
        self._display_size = (width, height)
        source = self._source
        if source is not None:
            source.set_display_box(width, height)
        if source is not None and source.update_proxy_size(width):
            # 解像度が変わったので、その位置から開き直させる。
            # seek() ではなく refresh_frame() を使うのは、音声ストリームまで
            # 張り直すと再生中に音が途切れてしまうため。
            self.refresh_frame()

    def use_proxy(self, path: str, size: Tuple[int, int]) -> bool:
        """プレビューの映像を低解像度のプロキシファイルへ切り替える。

        差し替えはデコードスレッドが次の区切りで行い、同じ位置から
        続ける。音声は元ファイルのまま触らないので、再生中でも途切れない。
        書き出しは呼び出し側が元ファイルから行うので、ここは関係しない。
        """
        if not self.is_loaded or self.info is None:
            return False
        try:
            # プロキシは自前で作った H.264 なので、再生は GPU ストリームにも任せられる
            source = with_gpu_playback(ProxyFileSource(path, self.info, size), self.info,
                                       self._display_size, codec="h264")
        except Exception:
            _log.exception("プロキシを開けませんでした: %s", path)
            return False
        self._queue_source(source)
        self.proxy_path = path
        return True

    def use_original(self) -> bool:
        """プロキシをやめて元ファイルのデコードへ戻す。"""
        if not self.is_loaded or not self.proxy_path:
            return False
        try:
            source, _info = open_video(self._path, display_width=self._display_size[0],
                                       info=self.info)
            source = with_gpu_playback(source, self.info, self._display_size)
        except Exception:
            _log.exception("元ファイルを開き直せませんでした: %s", self._path)
            return False
        self._queue_source(source)
        self.proxy_path = ""
        return True

    def _queue_source(self, source: BaseVideoSource) -> None:
        with self._state_lock:
            old, self._pending_source = self._pending_source, source
        self._wake.set()
        if old is not None:
            old.close()

    @property
    def using_proxy_file(self) -> bool:
        source = self._source
        return source is not None and isinstance(source.inner, ProxyFileSource)

    # ------------------------------------------------------------------
    # 省電力
    # ------------------------------------------------------------------
    def set_render_enabled(self, enabled: bool) -> None:
        """表示の要否 (ウィンドウの最小化など)。

        表示しない間も再生と音声は続け、時刻は進める。戻ったときは
        いまの位置を描き直す。
        """
        enabled = bool(enabled)
        if enabled == self._render:
            return
        self._render = enabled
        self._last_array = None      # 差分の基準を捨てて、次は全面を渡す
        if enabled:
            self.refresh_frame()

    @property
    def render_enabled(self) -> bool:
        return self._render

    def _notify_activity(self) -> None:
        callback = self.on_activity
        if callback is not None:
            try:
                callback()
            except Exception:
                _log.debug("on_activity の呼び出しに失敗しました", exc_info=True)

    # ------------------------------------------------------------------
    # 操作
    # ------------------------------------------------------------------
    def play(self) -> None:
        if not self.is_loaded:
            return
        if self._position >= max(0.0, self.duration - self.frame_duration):
            self.seek(0.0)
        self._set_anchor(self._position)
        self._playing = True
        self.audio.play()
        self._wake.set()
        self._notify_activity()

    def pause(self) -> None:
        self._playing = False
        self.audio.pause()
        self._wake.set()
        self._notify_activity()

    def toggle(self) -> None:
        if self._playing:
            self.pause()
        else:
            self.play()

    def seek(self, seconds: float) -> None:
        if not self.is_loaded:
            return
        seconds = max(0.0, min(seconds, self.duration))
        with self._state_lock:
            self._seek_target = seconds
        self._position = seconds
        self._set_anchor(seconds)
        self.audio.seek(seconds)
        self._wake.set()
        self._notify_activity()

    def refresh_frame(self) -> None:
        """いまの位置のフレームを描き直す (音声には触らない)。

        ウィンドウのリサイズやテーマ変更のように「位置は変わらないが
        描き直したい」場面で使う。ここで seek() を呼ぶと音声ストリームも
        張り直されてしまい、再生中に音が途切れる原因になる。
        """
        if not self.is_loaded:
            return
        with self._state_lock:
            self._seek_target = self._position
        self._wake.set()
        self._notify_activity()

    def step(self, frames: int = 1) -> None:
        """コマ送り (再生中なら一時停止してから動かす)。"""
        if not self.is_loaded:
            return
        self.pause()
        self.seek(self._position + frames * self.frame_duration)

    def skip(self, seconds: float) -> None:
        if self.is_loaded:
            self.seek(self._position + seconds)

    # ------------------------------------------------------------------
    # 音声
    # ------------------------------------------------------------------
    @property
    def has_audio(self) -> bool:
        return self.audio.available

    @property
    def audio_status(self) -> str:
        return self.audio.status

    @property
    def muted(self) -> bool:
        return self.audio.muted

    def set_muted(self, muted: bool) -> None:
        self.audio.set_muted(muted)

    def set_volume(self, volume: float) -> None:
        self.audio.set_volume(volume)

    # ------------------------------------------------------------------
    # UI からのポーリング
    # ------------------------------------------------------------------
    def poll_frame(self) -> Optional[Tuple[float, Image.Image]]:
        """最新フレームを 1 枚返す (溜まっている古い分は捨てる)。"""
        latest = None
        while True:
            try:
                latest = self._frames.get_nowait()
            except queue.Empty:
                return latest

    def poll_event(self) -> Optional[Tuple[str, object]]:
        try:
            return self._events.get_nowait()
        except queue.Empty:
            return None

    # ------------------------------------------------------------------
    # デコードスレッド
    # ------------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            self.loop_iterations += 1
            self._swap_pending_source()
            source = self._source
            if source is None:
                break

            target = self._take_seek()
            if target is not None:
                try:
                    source.set_streaming(False)
                    source.seek(target)
                    frame = source.read()
                except Exception:
                    frame = None
                if frame is not None:
                    self._emit(frame)
                elif source.stalled:
                    self._report_stall(source)
                frame = None
                continue

            if not self._playing:
                frame = image = None      # 一時停止中は最後のフレームを抱えない
                try:
                    source.set_streaming(False)   # 再生用の ffmpeg を残さない
                except Exception:
                    pass
                # 起こされるまで眠る (シーク・再生・停止で _wake が立つ)
                self._wake.wait(self.IDLE_WAIT)
                self._wake.clear()
                continue

            try:
                source.set_streaming(True)
                frame = source.read()
            except Exception:
                frame = None
            if frame is None:
                self._playing = False
                self.audio.pause()
                if source.stalled:
                    self._report_stall(source)
                elif not self._stop.is_set():
                    self._events.put(("eof", self._position))
                continue
            self.decoded_frames += 1
            position = frame[0]
            behind = self._clock() - position

            # (0) 大きく取り残された場合は、溜まったフレームを捨てて
            #     音声の現在位置へ跳び直す (デコードが追いつかない動画対策)。
            if behind > CATCHUP_THRESHOLD and self._try_catchup(behind):
                continue

            if not self._render:
                # 表示しない間 (最小化中): 縮小・変換・受け渡しを省き、
                # 提示時刻まで待って位置だけ進める
                if -behind > 0.001:
                    self._sleep_until(time.perf_counter() - behind)
                self._position = position
                frame = None
                continue

            # (1) 重い処理をする前に、捨てるかどうかを判断する
            if behind > self.DROP_THRESHOLD and self._recently_emitted():
                self.dropped_frames += 1
                self._position = position
                continue

            # (2) 表示用の画像を先に作ってしまう。
            #     待ってから変換すると、その変換時間 (1ms 強) がそのまま
            #     表示の遅れになり、フレーム間隔が乱れる。
            image = self._prepare(frame)
            if image is None:
                continue

            # (3) 変換にかかった時間を測り直したうえで、提示時刻まで待つ
            ahead = position - self._clock()
            if ahead > 0.001:
                self._sleep_until(time.perf_counter() + ahead)

            # (4) 待ち終わった瞬間にキューへ渡す
            self._publish(position, image)
            self._note_catchup_recovery()
            # 次のフレームを読むまで原寸のフレームを抱えたままにしない
            # (1080p で 6MB、プロキシ無しの 4K なら 25MB ある)
            frame = image = None

    def _swap_pending_source(self) -> None:
        """use_proxy() で頼まれた差し替えを行う (デコードスレッドで呼ぶ)。"""
        with self._state_lock:
            pending, self._pending_source = self._pending_source, None
            if pending is None:
                return
            if self._source is None or self._stop.is_set():
                pending.close()
                return
            old, self._source = self._source, pending
            # 差し替えた供給はまだどこも指していないので、今の位置から始めさせる
            if self._seek_target is None:
                self._seek_target = self._position
        # 古い ffmpeg の後片付けで再生を待たせない
        threading.Thread(target=old.close, name="split-decoder-close",
                         daemon=True).start()

    def _report_stall(self, source) -> None:
        """デコーダーの ffmpeg が固まって watchdog に止められたことを UI へ知らせる。"""
        source.stalled = False
        _log.warning("プレビューのデコーダーが応答しないため停止しました (位置 %.2f 秒)",
                     self._position)
        self._events.put(("stalled", self._position))

    def _set_anchor(self, position: float) -> None:
        """実時間クロックの基準点を更新する。"""
        self._anchor_pos = position
        self._anchor_wall = time.perf_counter()

    def _clock(self) -> float:
        """同期の基準となる現在位置 (秒)。"""
        if self.audio.available:
            position = self.audio.position
            if position is not None:
                return position
        return self._anchor_pos + (time.perf_counter() - self._anchor_wall)

    def _try_catchup(self, behind: float) -> bool:
        """音声から取り残されたときに、その位置まで一気に飛ぶ。

        デコードが実時間に追いつかない動画 (高ビットレートの 4K HEVC など) では、
        フレームを 1 枚ずつ捨てても永久に追いつけない。溜まったぶんを捨てて
        音声の現在位置へシークし直すことで、映像だけが遅れ続ける状態を断ち切る。

        シークは ffmpeg の起動し直しを伴うので、連発しないよう間隔を空ける。
        """
        now = time.perf_counter()
        if now - self._last_catchup < CATCHUP_COOLDOWN:
            return False

        target = self._clock()
        if target <= 0 or target >= self.duration:
            return False

        # 復帰までにかかる時間ぶん先を狙う (そこへ着いた頃に音声と揃う)
        target = min(target + self._catchup_lead, self.duration - 0.05)
        if target <= 0:
            return False

        self._last_catchup = now
        self._catchup_started = now
        self.catchup_count += 1
        self._drain(self._frames)          # 未描画のフレームを捨てる
        source = self._source
        if source is not None:
            try:
                source.seek(target)
            except Exception:
                return False
        self._position = target
        self._events.put(("catchup", behind))
        return True

    def _note_catchup_recovery(self) -> None:
        """跳び直してから最初のフレームが出るまでの実測で先読み時間を補正する。"""
        if not self._catchup_started:
            return
        elapsed = time.perf_counter() - self._catchup_started
        self._catchup_started = 0.0
        # 急に変えず、ならしながら追従させる
        blended = 0.5 * self._catchup_lead + 0.5 * elapsed
        self._catchup_lead = max(0.10, min(1.20, blended))

    def _sleep_until(self, deadline: float) -> None:
        """perf_counter 基準で指定時刻まで待つ。

        _wake を待つので、シーク・停止・差し替えがあればその場で起きる。
        以前は 4ms 刻みの sleep で状態を見に起きていた (再生中に毎秒
        約 250 回)。Event.wait は 1 回の待ちで済み、遅れは 1ms 未満。
        起こされたが急ぐ理由が無いとき (合図の取りこぼし対策の空振り) は
        残りをもう一度待つ。
        """
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0.0005:
                return
            if self._stop.is_set() or not self._playing:
                return
            with self._state_lock:
                if self._seek_target is not None or self._pending_source is not None:
                    return
            # macOS はタイマーをまとめるため、長く待つほど遅れて起きる
            # (実測: 30ms の待ちで約 4ms)。期限の少し手前で一度起き、
            # 残りを短い待ちで詰める (短い待ちの遅れは 0.5ms 程度)
            slack = 0.0015 + remaining * 0.15
            wait = remaining - slack if remaining > slack + 0.002 else remaining - 0.0003
            if self._wake.wait(wait):
                self._wake.clear()

    def _recently_emitted(self) -> bool:
        """直近に描画していれば True (連続スキップで画面が固まるのを防ぐ)。"""
        return (time.perf_counter() - self._last_emit) < self.FORCE_DRAW_INTERVAL

    def _take_seek(self) -> Optional[float]:
        with self._state_lock:
            target, self._seek_target = self._seek_target, None
            return target

    def _prepare(self, frame) -> Optional[Image.Image]:
        """表示用の画像を作る (リサイズ・色変換・PIL 化)。

        重い処理はすべてこのデコードスレッド側で済ませる。UI スレッドに
        残る仕事は Tk への転送だけになる (ImageTk は Tcl インタプリタを
        触るのでメインスレッドでしか作れない)。
        """
        _, array = frame
        box_w, box_h = self._display_size
        size = _fit_size(array.shape[1], array.shape[0], box_w, box_h)
        source = self._source
        order = source.color_order if source is not None else "rgb"
        try:
            return _to_image(array, size, order)
        except Exception:
            return None

    def _publish(self, position: float, image: Image.Image) -> None:
        """完成した画像をキューへ渡す (常に最新の 1 枚だけを残す)。

        前に渡した画像からの変化 (矩形) を image.info に添える。UI はそれを
        見て、変わった部分だけを転送する。
        """
        self._position = position
        self._last_emit = time.perf_counter()
        self.emitted_frames += 1
        self._mark_dirty(image)
        try:
            self._frames.put_nowait((position, image))
        except queue.Full:
            # 未描画の古いフレームは捨てて、常に最新だけを残す。捨てた分の
            # 変化も描かれていないので、矩形を合わせて基準をそちらへ戻す
            try:
                _old_position, old_image = self._frames.get_nowait()
                self.dropped_frames += 1
                old_mark = old_image.info.get(DIRTY_KEY)
                mark = image.info.get(DIRTY_KEY)
                if old_mark and mark:
                    image.info[DIRTY_KEY] = (old_mark[0], mark[1],
                                             union_box(old_mark[2], mark[2]))
            except queue.Empty:
                pass
            try:
                self._frames.put_nowait((position, image))
            except queue.Full:
                pass

    def _mark_dirty(self, image: Image.Image) -> None:
        try:
            array = np.asarray(image)
            box = changed_box(self._last_array, array)
        except Exception:
            array, box = None, None
        self._frame_seq += 1
        image.info[DIRTY_KEY] = (self._last_seq, self._frame_seq, box)
        self._last_array, self._last_seq = array, self._frame_seq

    def _emit(self, frame) -> None:
        """シーク時など、タイミング制御なしで 1 枚出したいときに使う。"""
        image = self._prepare(frame)
        if image is not None:
            self._publish(frame[0], image)
