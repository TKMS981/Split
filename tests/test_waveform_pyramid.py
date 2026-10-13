"""音声波形ピラミッド (split_app.waveform) のテスト。"""

import math
import os
import tempfile
import time
import unittest

import numpy as np

from . import media
from split_app import waveform
from split_app.waveform import WaveformPyramid, peaks_from_samples


def _filled(duration: float, seed: int = 0, chunks: int = 37) -> tuple:
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 256, int(round(duration * 200)), dtype=np.uint8)
    pyramid = WaveformPyramid(duration)
    for chunk in np.array_split(base, chunks):
        pyramid.append(chunk)
    pyramid.finish()
    return pyramid, base


class PyramidStructureTest(unittest.TestCase):
    def test_levels_shrink_by_factor_until_top(self):
        pyramid, base = _filled(600.0)          # 10 分 = 120000 本
        sizes = [level.size for level in pyramid.levels]
        self.assertEqual(sizes[0], base.size)
        for lower, upper in zip(sizes, sizes[1:]):
            self.assertEqual(upper, math.ceil(lower / 4))
        self.assertLessEqual(sizes[-1], 2048)
        self.assertGreater(sizes[-2], 2048)

    def test_each_level_is_max_of_four_below(self):
        pyramid, _base = _filled(123.45, seed=3)
        for k in range(1, pyramid.level_count):
            below, level = pyramid.levels[k - 1], pyramid.levels[k]
            for index in (0, 1, level.size // 2, level.size - 1):
                self.assertEqual(level[index], below[index * 4:index * 4 + 4].max())

    def test_incremental_equals_batch(self):
        incremental, base = _filled(321.0, seed=5, chunks=211)
        batch = WaveformPyramid(321.0)
        batch.append(base)
        batch.finish()
        for a, b in zip(incremental.levels, batch.levels):
            np.testing.assert_array_equal(a, b)

    def test_grows_when_audio_longer_than_metadata(self):
        pyramid = WaveformPyramid(10.0)          # メタ情報は 10 秒
        pyramid.append(np.full(200 * 25, 7, dtype=np.uint8))   # 実際は 25 秒
        pyramid.finish()
        self.assertEqual(pyramid.levels[0].size, 5000)
        self.assertAlmostEqual(pyramid.duration, 25.0)
        self.assertEqual(pyramid.columns(20.0, 25.0, 10)[1], 10)

    def test_partial_progress_reports_ready_columns(self):
        pyramid = WaveformPyramid(100.0)
        pyramid.append(np.full(100 * 200 // 4, 200, dtype=np.uint8))   # 25 秒ぶん
        values, ready = pyramid.columns(0.0, 100.0, 400)
        self.assertEqual(ready, 100)
        self.assertTrue(np.all(values[:ready] > 0.7))
        self.assertTrue(np.all(values[ready:] == 0))
        self.assertAlmostEqual(pyramid.ready_ratio(), 0.25)

    def test_save_and_load_roundtrip(self):
        pyramid, _base = _filled(77.0, seed=9)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.npz")
            pyramid.save(path)
            loaded = WaveformPyramid.load(path)
        self.assertIsNotNone(loaded)
        self.assertTrue(loaded.complete)
        self.assertEqual(loaded.level_count, pyramid.level_count)
        for a, b in zip(loaded.levels, pyramid.levels):
            np.testing.assert_array_equal(a, b)
        np.testing.assert_array_equal(loaded.columns(3, 40, 300)[0],
                                      pyramid.columns(3, 40, 300)[0])

    def test_load_rejects_garbage(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad.npz")
            with open(path, "wb") as handle:
                handle.write(b"not a numpy file")
            self.assertIsNone(WaveformPyramid.load(path))


class PyramidReadTest(unittest.TestCase):
    """columns() が正しい段を選び、正しい最大値を返すこと。"""

    @classmethod
    def setUpClass(cls):
        cls.pyramid, cls.base = _filled(3600.0, seed=1)

    def test_level_choice(self):
        p = self.pyramid
        self.assertEqual(p.level_for(0.001), 0)            # 1 列 < 1 本: 最細
        self.assertEqual(p.level_for(0.005), 0)
        self.assertEqual(p.level_for(0.02), 1)             # 1 列 = 4 本
        self.assertEqual(p.level_for(0.079), 1)
        self.assertEqual(p.level_for(0.08), 2)
        self.assertEqual(p.level_for(1e9), p.level_count - 1)
        for spc in (0.003, 0.03, 0.3, 3.0, 30.0):
            level = p.level_for(spc)
            # 選んだ段は 1 列に 1 本以上、1 つ上の段では 1 本未満になる
            if level > 0:
                self.assertLessEqual(p.bucket_seconds(level), spc + 1e-12)
            if level < p.level_count - 1:
                self.assertGreater(p.bucket_seconds(level + 1), spc)

    def test_values_bracket_true_maximum(self):
        """各列の値は「列の範囲の真の最大値」以上、「段の 1 本ぶん広げた範囲」以下。"""
        p, base = self.pyramid, self.base
        rng = np.random.default_rng(42)
        for _ in range(200):
            start = rng.uniform(0, 3500)
            span = 10 ** rng.uniform(-1.5, math.log10(3600 - start))
            end = min(3600.0, start + span)
            count = int(rng.integers(50, 1600))
            values, ready = p.columns(start, end, count)
            self.assertEqual(ready, count)
            per = (end - start) / count
            level = p.level_for(per)
            width = 4 ** level                         # 段の 1 本 = 最細の何本か
            for i in rng.integers(0, count, 6):
                t0, t1 = start + i * per, start + (i + 1) * per
                lo = int(math.floor(t0 * 200))
                hi = max(int(math.ceil(t1 * 200)), lo + 1)
                exact = base[lo:hi].max()
                wide_lo = (lo // width) * width
                wide_hi = -(-hi // width) * width
                upper = base[wide_lo:wide_hi].max()
                got = int(round(values[i] * 255))
                self.assertGreaterEqual(got, exact, (start, end, count, i))
                self.assertLessEqual(got, upper, (start, end, count, i))

    def test_cost_depends_on_columns_not_zoom_or_length(self):
        """拡大率・動画の長さを変えても 1 回の読み出し時間はほぼ一定。"""
        short, _ = _filled(60.0, seed=2)

        def timed(p, start, end):
            began = time.perf_counter()
            for _ in range(50):
                p.columns(start, end, 1400)
            return (time.perf_counter() - began) / 50

        samples = [timed(self.pyramid, 0, 3600), timed(self.pyramid, 1000, 1001),
                   timed(self.pyramid, 100, 160), timed(short, 0, 60),
                   timed(short, 10, 10.5)]
        self.assertLess(max(samples), 0.005)                 # 1 回 5ms 未満
        self.assertLess(max(samples) / max(min(samples), 1e-6), 20)


class PeakConversionTest(unittest.TestCase):
    def test_peaks_from_samples(self):
        samples = np.array([0, 100, -32768, 5, 0, 0, 0, 0, 1, 2], dtype=np.int16)
        peaks = peaks_from_samples(samples, 4)
        self.assertEqual(peaks.tolist(), [255, 0])          # 端数 2 個は持ち越し
        self.assertEqual(peaks_from_samples(np.array([1, -1], np.int16), 2).tolist(), [1])


class ExtractTest(unittest.TestCase):
    """ffmpeg で実際の音声から作る。"""

    def test_extract_and_cache(self):
        path = media.tone_with_silence()
        pyramid = waveform.extract(path, 6.0)
        self.assertIsNotNone(pyramid)
        self.assertTrue(pyramid.complete)
        loud, _ = pyramid.columns(0.2, 1.8, 20)
        silent, _ = pyramid.columns(2.2, 3.8, 20)
        quiet, _ = pyramid.columns(4.2, 5.8, 20)
        self.assertGreater(loud.min(), 0.8)
        self.assertLess(silent.max(), 0.01)
        self.assertTrue(0.05 < quiet.mean() < 0.2)

        analyzer = waveform.WaveformAnalyzer()
        waveform.clear_cache()
        first = analyzer.start(path, 6.0)
        if first is None:                       # 初回は裏で作る
            deadline = time.monotonic() + 30
            done = None
            while time.monotonic() < deadline:
                event = analyzer.poll_event()
                if event and event[0] == "waveform_done":
                    done = event[1]
                    break
                time.sleep(0.02)
            self.assertIsNotNone(done)
        waveform.clear_cache()                  # メモリを捨ててもディスクから読める
        cached = analyzer.start(path, 6.0)
        self.assertIsNotNone(cached)
        np.testing.assert_array_equal(cached.levels[0], pyramid.levels[0])

    def test_no_audio_returns_none(self):
        path = media.scene_clip(name="noaudio.mp4")
        self.assertIsNone(waveform.extract(path, 3.0))


if __name__ == "__main__":
    unittest.main()
