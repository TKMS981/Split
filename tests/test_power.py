"""省電力 (UI ループの間隔・デコードスレッドの待ち方・GPU 再生ストリーム) と、
ドロップ処理を後回しにする修正のテスト。"""

import threading
import time
import types
import unittest

import numpy as np

from . import media
from split_app import pacing
from split_app.player import PlaybackEngine
from split_app.video_source import (BaseVideoSource, CvVideoSource, GpuStream,
                                    HybridVideoSource, gpu_stream_size,
                                    gpu_stream_supported, with_gpu_playback)
from split_app import ffmpeg_tools


class PacingTest(unittest.TestCase):
    def test_frame_delay(self):
        # 再生中に描いた直後は、次のフレームの少し手前まで眠る
        self.assertEqual(pacing.frame_delay(True, True, 1 / 30.0, False), 28)
        self.assertEqual(pacing.frame_delay(True, True, 1 / 60.0, False), 11)
        self.assertEqual(pacing.frame_delay(True, True, 1 / 240.0, False),
                         pacing.FRAME_POLL_MS)
        # 届いていなければ細かく見る
        self.assertEqual(pacing.frame_delay(True, False, 1 / 30.0, False),
                         pacing.FRAME_POLL_MS)
        # 一時停止中: 操作の直後だけ細かく、それ以外はゆっくり
        self.assertEqual(pacing.frame_delay(False, False, 1 / 30.0, True),
                         pacing.FRAME_POLL_MS)
        self.assertEqual(pacing.frame_delay(False, False, 1 / 30.0, False),
                         pacing.FRAME_IDLE_MS)

    def test_state_delay(self):
        self.assertEqual(pacing.state_delay(True, False, False, False), pacing.STATE_ACTIVE_MS)
        self.assertEqual(pacing.state_delay(False, False, True, False), pacing.STATE_ACTIVE_MS)
        self.assertEqual(pacing.state_delay(False, False, False, True), pacing.STATE_BUSY_MS)
        self.assertEqual(pacing.state_delay(False, False, False, False), pacing.STATE_IDLE_MS)


class FakeSource(BaseVideoSource):
    """メディアを使わない 30fps のフレーム供給。"""

    color_order = "rgb"

    def __init__(self, duration: float = 30.0) -> None:
        super().__init__("fake")
        self.width, self.height = 64, 36
        self.native_width, self.native_height = 64, 36
        self.fps, self.duration = 30.0, duration
        self._next = 0
        self.reads = 0

    def seek(self, seconds: float) -> None:
        self._next = int(round(seconds * self.fps))

    def read(self):
        if self._next / self.fps >= self.duration:
            return None
        self.reads += 1
        position = self._next / self.fps
        self._next += 1
        self._position = position
        frame = np.full((self.height, self.width, 3), self._next % 255, np.uint8)
        return position, frame

    def close(self) -> None:
        pass


class EngineIdleTest(unittest.TestCase):
    def setUp(self):
        self.engine = PlaybackEngine()
        self.activity = []
        self.engine.on_activity = lambda: self.activity.append(time.monotonic())
        self.source = FakeSource()
        self.engine._source = self.source
        self.engine._display_size = (64, 36)
        self.engine._stop = threading.Event()
        self.engine._thread = threading.Thread(target=self.engine._run, daemon=True)
        self.engine._thread.start()

    def tearDown(self):
        self.engine.close()

    def wait_frame(self, timeout=1.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            frame = self.engine.poll_frame()
            if frame is not None:
                return frame
            time.sleep(0.002)
        return None

    def test_paused_thread_sleeps_and_wakes_on_seek(self):
        time.sleep(0.1)
        before = self.engine.loop_iterations
        time.sleep(1.0)
        # 以前は 8ms ごとに起きていた (1 秒で約 125 回)
        self.assertLessEqual(self.engine.loop_iterations - before, 4)
        began = time.monotonic()
        self.engine.seek(5.0)
        frame = self.wait_frame()
        self.assertIsNotNone(frame)
        self.assertLess(time.monotonic() - began, 0.1)       # 待たずにすぐ起きる
        self.assertAlmostEqual(frame[0], 5.0, places=3)
        self.assertTrue(self.activity)                       # UI へ知らせた

    def test_hidden_display_skips_image_work(self):
        self.engine.set_render_enabled(False)
        self.engine.seek(1.0)
        self.wait_frame()
        self.engine._drain(self.engine._frames)
        emitted = self.engine.emitted_frames
        self.engine.play()
        time.sleep(0.5)
        self.assertEqual(self.engine.emitted_frames, emitted)   # 何も渡していない
        self.assertGreater(self.engine.position, 1.3)           # 時刻は進んでいる
        self.engine.set_render_enabled(True)                     # 戻したら描き直す
        self.assertIsNotNone(self.wait_frame())
        self.engine.pause()


def _h264_clip() -> str:
    return media.make("gpu_h264.mp4", [
        "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=6",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p"])


@unittest.skipUnless(gpu_stream_supported(), "GPU 再生ストリームを使えない環境")
class GpuPlaybackTest(unittest.TestCase):
    def open_hybrid(self):
        path = _h264_clip()
        info = ffmpeg_tools.probe(path)
        source = with_gpu_playback(CvVideoSource(path, info), info, (320, 180))
        self.assertIsInstance(source, HybridVideoSource)
        self.addCleanup(source.close)
        return source

    def test_size(self):
        self.assertEqual(gpu_stream_size((1920, 1080), (808, 473)), (808, 454))
        self.assertEqual(gpu_stream_size((640, 360), (1920, 1080)), (640, 360))
        self.assertEqual(gpu_stream_size((1080, 1920), (800, 450)), (252, 450))

    def test_handoff_keeps_frames_continuous(self):
        source = self.open_hybrid()
        source.seek(0.5)
        positions = [source.read()[0]]
        source.set_streaming(True)
        for _ in range(60):
            frame = source.read()
            self.assertIsNotNone(frame)
            positions.append(frame[0])
            if source.gpu_active:
                time.sleep(0)               # GPU 側は待たずに読める
            else:
                time.sleep(1 / 30.0)        # 起動中は実時間で base が繋ぐ
        steps = np.diff(positions)
        self.assertTrue(np.all(np.abs(steps - 1 / 30.0) < 0.002), steps)   # 飛びも戻りもない
        self.assertTrue(source.gpu_active)
        self.assertGreater(source.gpu_frames, 20)
        self.assertEqual(frame[1].shape, (180, 320, 3))      # GPU で縮小済み

    def test_gpu_frames_match_base_frames(self):
        source = self.open_hybrid()
        source.seek(2.0)
        source.read()
        source.set_streaming(True)
        frame = None
        for _ in range(90):
            frame = source.read()
            if source.gpu_active:
                break
            time.sleep(1 / 30.0)
        self.assertTrue(source.gpu_active)
        reference = CvVideoSource(source.path)
        self.addCleanup(reference.close)
        reference.seek(frame[0])
        _pos, bgr = reference.read()
        import cv2
        expected = cv2.cvtColor(cv2.resize(bgr, (320, 180), interpolation=cv2.INTER_AREA),
                                cv2.COLOR_BGR2RGB)
        diff = np.abs(expected.astype(int) - frame[1].astype(int)).mean()
        self.assertLess(diff, 12.0, diff)

    def test_pause_and_seek_return_to_base(self):
        source = self.open_hybrid()
        source.seek(0.0)
        source.read()
        source.set_streaming(True)
        for _ in range(90):
            frame = source.read()
            if source.gpu_active:
                break
            time.sleep(1 / 30.0)
        self.assertTrue(source.gpu_active)
        source.set_streaming(False)                 # 一時停止: GPU を手放す
        self.assertFalse(source.gpu_active)
        last = frame[0]
        nxt = source.read()                         # base が続きから読み直す
        self.assertAlmostEqual(nxt[0], last + 1 / 30.0, delta=0.002)
        source.set_streaming(True)
        source.seek(4.0)                            # 再生中のシークも base から
        self.assertAlmostEqual(source.read()[0], 4.0, delta=0.04)
        self.assertFalse(source.gpu_active)

    def test_broken_stream_falls_back(self):
        source = self.open_hybrid()
        original = GpuStream.__init__

        def broken(stream, ffmpeg, path, start, size, fps):
            original(stream, ffmpeg, path + ".missing", start, size, fps)

        GpuStream.__init__ = broken
        self.addCleanup(setattr, GpuStream, "__init__", original)
        source.seek(0.0)
        source.read()
        source.set_streaming(True)
        positions = []
        for _ in range(40):
            frame = source.read()
            self.assertIsNotNone(frame)
            positions.append(frame[0])
            time.sleep(1 / 30.0)
        self.assertTrue(source.gpu_disabled_reason)
        self.assertEqual(source.gpu_frames, 0)
        self.assertTrue(np.all(np.diff(positions) > 0))

    def test_unsupported_codec_is_not_wrapped(self):
        path = media.scene_clip(("red", "blue"), 1.0)           # MPEG-4 Part 2
        info = ffmpeg_tools.probe(path)
        source = with_gpu_playback(CvVideoSource(path, info), info)
        self.addCleanup(source.close)
        self.assertNotIsInstance(source, HybridVideoSource)


class DropDeferralTest(unittest.TestCase):
    """ドロップの処理中にダイアログを開かない (開くと Finder ごと固まる)。"""

    def test_drop_returns_before_opening(self):
        from split_app.ui.app import SplitApp

        scheduled, opened = [], []
        stub = types.SimpleNamespace(
            tk=types.SimpleNamespace(splitlist=lambda data: data.split("|")),
            _on_drop_leave=lambda: None,
            after=lambda ms, func: scheduled.append(func),
            _open_dropped=lambda paths: opened.append(list(paths)),
        )
        event = types.SimpleNamespace(data="/a.mp4|/b.mp4", action="copy")
        self.assertEqual(SplitApp._on_drop(stub, event), "copy")
        self.assertEqual(opened, [])                 # まだ何も開いていない
        self.assertEqual(len(scheduled), 1)
        scheduled[0]()                               # ドロップ完了後に開く
        self.assertEqual(opened, [["/a.mp4", "/b.mp4"]])


class AnalysisLabelTest(unittest.TestCase):
    def test_ellipsis_only_while_busy(self):
        from split_app.ui.app import SplitApp

        values = []
        stub = types.SimpleNamespace(
            _analysis_running=False, _wave_running=False, _scene_state="done",
            _proxy_state="", _keyframe_progress=None, keyframes=[1.0],
            _thumbnail_count=3, _wave_ready=True, scenes=[2.0], _scene_progress=1.0,
            _proxy_progress=0.0,
            analysis_var=types.SimpleNamespace(set=values.append))
        stub._background_busy = lambda: SplitApp._background_busy(stub)
        SplitApp._update_analysis_label(stub)
        self.assertFalse(values[-1].endswith("…"), values[-1])   # 全部終わった
        stub._wave_running = True
        SplitApp._update_analysis_label(stub)
        self.assertTrue(values[-1].endswith("…"))


if __name__ == "__main__":
    unittest.main()
