"""プレビューの差分描画 (変わった矩形だけを転送する仕組み) のテスト。"""

import queue
import types
import unittest

import numpy as np
from PIL import Image

from split_app import player
from split_app.player import DIRTY_KEY, PlaybackEngine, changed_box, union_box


def _frame(seed: int, size=(160, 96)) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(0, 256, (size[1], size[0], 3), dtype=np.uint8)


class ChangedBoxTest(unittest.TestCase):
    def test_identical_is_empty(self):
        a = _frame(1)
        self.assertEqual(changed_box(a, a.copy()), ())

    def test_small_change_is_block_aligned(self):
        a = _frame(1)
        b = a.copy()
        b[40:43, 100:105] ^= 0xFF
        self.assertEqual(changed_box(a, b), (96, 32, 112, 48))

    def test_large_change_is_full(self):
        a = _frame(1)
        self.assertIsNone(changed_box(a, _frame(2)))

    def test_size_change_or_first_frame_is_full(self):
        self.assertIsNone(changed_box(None, _frame(1)))
        self.assertIsNone(changed_box(_frame(1), _frame(1, size=(80, 48))))

    def test_box_clamped_to_edges(self):
        a = np.zeros((50, 70, 3), np.uint8)
        b = a.copy()
        b[49, 69] = 1
        self.assertEqual(changed_box(a, b), (64, 48, 70, 50))

    def test_union(self):
        self.assertEqual(union_box((), ()), ())
        self.assertEqual(union_box((), (1, 2, 3, 4)), (1, 2, 3, 4))
        self.assertIsNone(union_box(None, (1, 2, 3, 4)))
        self.assertEqual(union_box((0, 10, 5, 20), (3, 2, 8, 12)), (0, 2, 8, 20))


class _FakePhoto:
    """UI 側 (_show_frame) の振る舞いを配列で真似る: 差分は矩形だけ書き換える。"""

    def __init__(self):
        self.pixels = None
        self.shown = -1
        self.stats = {"full": 0, "partial": 0, "skipped": 0}

    def show(self, image):
        mark = image.info.get(DIRTY_KEY)
        array = np.asarray(image)
        if self.pixels is not None and mark and mark[0] == self.shown:
            box = mark[2]
            if box == ():
                self.stats["skipped"] += 1
                self.shown = mark[1]
                return
            if box is not None:
                x0, y0, x1, y1 = box
                self.pixels[y0:y1, x0:x1] = array[y0:y1, x0:x1]
                self.stats["partial"] += 1
                self.shown = mark[1]
                return
        self.pixels = array.copy()
        self.stats["full"] += 1
        self.shown = mark[1] if mark else -1


class EnginePublishTest(unittest.TestCase):
    """PlaybackEngine._publish の印付けと、取りこぼし時の矩形の合成。"""

    def _engine(self):
        engine = PlaybackEngine.__new__(PlaybackEngine)
        engine._frames = queue.Queue(maxsize=1)
        engine._frame_seq = 0
        engine._last_array = None
        engine._last_seq = 0
        engine.emitted_frames = engine.dropped_frames = 0
        engine._position = 0.0
        engine._last_emit = 0.0
        return engine

    def _sequence(self, count=60):
        """ほとんど止まっていて、ときどき一部だけ動く映像。"""
        rng = np.random.default_rng(7)
        frame = _frame(0)
        frames = []
        for index in range(count):
            frame = frame.copy()
            kind = index % 5
            if kind == 1:
                y, x = rng.integers(0, 80), rng.integers(0, 140)
                frame[y:y + 10, x:x + 15] = rng.integers(0, 256, 3, dtype=np.uint8)
            elif kind == 3 and index % 15 == 3:
                frame = _frame(100 + index)          # たまに全面が変わる
            frames.append(frame)
        return frames

    def test_ui_always_matches_latest_frame_even_with_drops(self):
        engine = self._engine()
        ui = _FakePhoto()
        rng = np.random.default_rng(3)
        for index, array in enumerate(self._sequence()):
            engine._publish(index / 30.0, Image.fromarray(array))
            # UI はときどき取りに来ない (その間のフレームは捨てられる)
            if rng.random() < 0.6:
                _pos, image = engine._frames.get_nowait()
                ui.show(image)
                np.testing.assert_array_equal(ui.pixels, array)
        # 最後に溜まっていた分も正しく反映される
        try:
            _pos, image = engine._frames.get_nowait()
            ui.show(image)
        except queue.Empty:
            pass
        np.testing.assert_array_equal(ui.pixels, self._sequence()[-1])
        self.assertGreater(ui.stats["skipped"] + ui.stats["partial"], ui.stats["full"])

    def test_queue_drain_forces_full_repaint(self):
        """捨てられた (描かれていない) 画像を基準にした差分は使わない。"""
        engine = self._engine()
        ui = _FakePhoto()
        frames = self._sequence(6)
        engine._publish(0.0, Image.fromarray(frames[0]))
        ui.show(engine._frames.get_nowait()[1])
        engine._publish(0.1, Image.fromarray(frames[1]))
        PlaybackEngine._drain(engine._frames)             # 跳び直しで捨てられた
        engine._publish(0.2, Image.fromarray(frames[2]))
        before = ui.stats["full"]
        ui.show(engine._frames.get_nowait()[1])
        np.testing.assert_array_equal(ui.pixels, frames[2])
        self.assertEqual(ui.stats["full"], before + 1)


class TkPasteRegionTest(unittest.TestCase):
    """実際の Tk 画像で、部分転送の結果が全面転送と同じ画素になること。"""

    def setUp(self):
        try:
            import tkinter as tk
            self.root = tk.Tk()
            self.root.withdraw()
        except Exception as exc:          # 画面の無い環境
            raise unittest.SkipTest("Tk を使えません: {}".format(exc))

    def tearDown(self):
        self.root.destroy()

    def test_partial_paste_matches_full(self):
        import tkinter as tk
        from PIL import ImageTk
        from split_app.ui.app import SplitApp

        canvas = tk.Canvas(self.root, width=80, height=48)
        first, second = _frame(1, (80, 48)), _frame(1, (80, 48))
        second[10:20, 30:50] = (12, 200, 99)
        state = types.SimpleNamespace(
            canvas=canvas, _scratch_photos={},
            _photo=ImageTk.PhotoImage(Image.fromarray(first), master=canvas))
        box = changed_box(first, second)
        self.assertIsNotNone(box)
        SplitApp._paste_region(state, Image.fromarray(second), box)

        def pixel(x, y):
            value = self.root.tk.call(str(state._photo), "get", x, y)
            if isinstance(value, str):
                value = value.split()
            return tuple(int(v) for v in value)[:3]

        for x, y in ((0, 0), (31, 11), (49, 19), (35, 15), (79, 47), (29, 9)):
            self.assertEqual(pixel(x, y), tuple(int(v) for v in second[y, x]), (x, y))
        self.assertEqual(len(state._scratch_photos), 1)


if __name__ == "__main__":
    unittest.main()
