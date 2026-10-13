"""タイムラインの拡大縮小・シーンマーカー・波形の段選択のテスト (Tk を使う)。"""

import unittest

import numpy as np

from split_app.waveform import WaveformPyramid


class TimelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import customtkinter as ctk
            cls.root = ctk.CTk()
            cls.root.geometry("1040x200+0+0")
        except Exception as exc:
            raise unittest.SkipTest("Tk を使えません: {}".format(exc))

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()

    def setUp(self):
        from split_app.ui.timeline import Timeline

        self.seeks = []
        self.contexts = []
        self.timeline = Timeline(self.root, on_seek=self.seeks.append,
                                 on_context=lambda s, x, y: self.contexts.append(s))
        self.timeline.pack(fill="x")
        self.root.update()
        self.timeline.set_duration(600.0)
        self.root.update()

    def tearDown(self):
        self.timeline.destroy()

    # ------------------------------------------------------------------
    def test_mapping_roundtrip_under_zoom(self):
        tl = self.timeline
        for start, span in ((0, 600), (100, 50), (590, 10), (300, 0.25)):
            tl.set_view(start, span)
            self.root.update()
            view_start, view_end = tl.view_range
            for seconds in np.linspace(view_start, view_end, 7):
                self.assertAlmostEqual(tl._time_for(tl._x_for(seconds)), seconds, places=6)
            self.assertAlmostEqual(tl._x_for(view_start), tl.PAD)
            self.assertAlmostEqual(tl._x_for(view_end), tl._right())

    def test_zoom_keeps_anchor_in_place(self):
        tl = self.timeline
        x_before = tl._x_for(150.0)
        tl.zoom(8.0, anchor=150.0)
        self.root.update()
        self.assertAlmostEqual(tl._x_for(150.0), x_before, places=6)
        self.assertAlmostEqual(tl.zoom_factor, 8.0)
        tl.zoom_to_fit()
        self.assertFalse(tl.zoomed)
        self.assertEqual(tl.view_range, (0.0, 600.0))

    def test_view_is_clamped(self):
        tl = self.timeline
        tl.set_view(-50, 30)
        self.assertEqual(tl.view_range, (0.0, 30.0))
        tl.set_view(590, 30)
        self.assertEqual(tl.view_range, (570.0, 600.0))
        tl.set_view(10, 0.001)                     # 最小の範囲で止まる
        start, end = tl.view_range
        self.assertAlmostEqual(end - start, 0.25)
        tl.set_view(0, 10_000)
        self.assertFalse(tl.zoomed)

    def test_pan_and_follow_playhead(self):
        tl = self.timeline
        tl.set_view(100, 20)
        tl.pan(0.5)
        self.assertEqual(tl.view_range, (110.0, 130.0))
        tl.set_position(200.0)                     # 表示範囲の外へ出た: めくる
        start, end = tl.view_range
        self.assertTrue(start <= 200.0 <= end)
        self.assertAlmostEqual(end - start, 20.0)

    def test_new_duration_resets_zoom(self):
        tl = self.timeline
        tl.set_view(10, 5)
        tl.set_duration(90.0)
        self.assertFalse(tl.zoomed)

    def test_only_visible_keyframes_and_scenes_are_drawn(self):
        tl = self.timeline
        tl.set_keyframes([float(v) for v in range(0, 600, 2)])     # 300 個
        tl.set_scenes([50.0, 120.0, 121.0, 400.0])
        self.root.update()
        # 全体表示では 120 と 121 秒は 3px 未満の間隔なので 1 本にまとまる
        self.assertEqual(len(tl.find_withtag("scenes")), 6)          # (線 + 三角) x 3
        tl.set_view(100, 30)
        self.root.update()
        keys = tl.find_withtag("keys")
        self.assertTrue(10 <= len(keys) <= 16, len(keys))            # 100-130 秒の 16 本
        self.assertEqual(len(tl.find_withtag("scenes")), 4)          # 120, 121 だけ

    def test_scene_snap_and_context(self):
        tl = self.timeline
        tl.set_scenes([123.0])
        self.root.update()
        x = tl._x_for(123.0)
        self.assertEqual(tl.scene_near(x + 4), 123.0)
        self.assertIsNone(tl.scene_near(x + 40))

        class Event:
            pass

        press = Event()
        press.x, press.y = x + 3, tl.TRACK_TOP + 5
        tl._on_press(press)
        tl._on_release(press)
        self.assertEqual(self.seeks[-1], 123.0)                  # 吸着して正確な位置へ

        click = Event()
        click.x, click.y, click.x_root, click.y_root = x - 2, tl.TRACK_TOP, 0, 0
        tl._on_context_click(click)
        self.assertEqual(self.contexts[-1], 123.0)

    def test_wheel_zoom_and_pan(self):
        tl = self.timeline

        class Event:
            pass

        event = Event()
        event.x, event.delta = tl._x_for(300.0), 120
        tl._on_wheel(event, zoom=True)
        self.assertAlmostEqual(tl.zoom_factor, 1.25)
        before = tl.view_range
        event.delta = -120
        tl._on_wheel(event)                       # 修飾キー無し: 横移動
        self.assertGreater(tl.view_range[0], before[0])

    def test_waveform_uses_pyramid_for_view(self):
        tl = self.timeline
        tl.set_waveform_visible(True)
        pyramid = WaveformPyramid(600.0)
        values = np.zeros(600 * 200, np.uint8)
        values[200 * 300:200 * 301] = 255                    # 300-301 秒だけ音がある
        pyramid.append(values)
        pyramid.finish()
        tl.set_waveform(pyramid)
        self.root.update()
        width = int(tl._right() - tl.PAD)
        xs, heights, _center = tl._wave_shape
        self.assertEqual(len(xs), width)
        tl.set_view(299.0, 3.0)
        self.root.update()
        xs, heights, _center = tl._wave_shape
        self.assertEqual(len(xs), width)
        loud = heights > 2
        # 拡大すると音のある 1 秒が表示幅の約 1/3 を占める
        self.assertAlmostEqual(loud.sum() / float(width), 1 / 3.0, delta=0.02)
        self.assertAlmostEqual(tl._time_for(xs[loud][0]), 300.0, delta=0.02)

    def test_ruler_uses_fine_ticks_when_zoomed(self):
        tl = self.timeline
        tl.set_view(10, 2)
        self.root.update()
        labels = [tl.itemcget(item, "text") for item in tl.find_withtag("ruler")]
        self.assertTrue(any("." in text for text in labels), labels)   # ミリ秒付き
        self.assertTrue(any(text.startswith("×") for text in labels))


if __name__ == "__main__":
    unittest.main()
