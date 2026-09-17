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

from PIL import Image

from .audio import AudioTrack
from .config import (CATCHUP_COOLDOWN, CATCHUP_LEAD_DEFAULT,
                     CATCHUP_THRESHOLD)
from .ffmpeg_tools import VideoInfo
from .video_source import BaseVideoSource, open_video

_log = logging.getLogger("split.player")

try:  # 縮小は cv2 の方が速い。無ければ PIL で代替する。
    import cv2 as _cv2
except Exception:  # pragma: no cover - 環境依存
    _cv2 = None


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

    def __init__(self) -> None:
        self._source: Optional[BaseVideoSource] = None
        self.info: Optional[VideoInfo] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._playing = False
        self._seek_target: Optional[float] = None
        self._state_lock = threading.RLock()
        # 常に最新の 1 枚だけを保持する。古い未描画フレームは上書きで捨てる。
        self._frames: "queue.Queue[Tuple[float, Image.Image]]" = queue.Queue(maxsize=1)
        self._events: "queue.Queue[Tuple[str, object]]" = queue.Queue()
        self._display_size = (960, 540)
        self._position = 0.0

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
        source, info = open_video(path, display_width=self._display_size[0],
                                  info=info)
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
        self._thread = threading.Thread(target=self._run, name="split-decoder", daemon=True)
        self._thread.start()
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
        thread, self._thread = self._thread, None
        source, self._source = self._source, None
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
        if source is not None and source.update_proxy_size(width):
            # 解像度が変わったので、その位置から開き直させる。
            # seek() ではなく refresh_frame() を使うのは、音声ストリームまで
            # 張り直すと再生中に音が途切れてしまうため。
            self.refresh_frame()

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

    def pause(self) -> None:
        self._playing = False
        self.audio.pause()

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
            source = self._source
            if source is None:
                break

            target = self._take_seek()
            if target is not None:
                try:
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
                time.sleep(0.008)
                continue

            try:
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

        time.sleep() は要求より長く眠ることがあるため、細かく刻みながら
        残り時間を測り直す。最後の 1ms は取りこぼさないよう空回しで詰める。
        シークや停止の操作に即応できるよう、待っている間も要求を確認する。
        """
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0.0005:
                return
            if self._stop.is_set() or not self._playing:
                return
            with self._state_lock:
                if self._seek_target is not None:
                    return
            time.sleep(min(remaining - 0.0005, 0.004))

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
        """完成した画像をキューへ渡す (常に最新の 1 枚だけを残す)。"""
        self._position = position
        self._last_emit = time.perf_counter()
        self.emitted_frames += 1
        try:
            self._frames.put_nowait((position, image))
        except queue.Full:
            # 未描画の古いフレームは捨てて、常に最新だけを残す
            try:
                self._frames.get_nowait()
                self.dropped_frames += 1
            except queue.Empty:
                pass
            try:
                self._frames.put_nowait((position, image))
            except queue.Full:
                pass

    def _emit(self, frame) -> None:
        """シーク時など、タイミング制御なしで 1 枚出したいときに使う。"""
        image = self._prepare(frame)
        if image is not None:
            self._publish(frame[0], image)
