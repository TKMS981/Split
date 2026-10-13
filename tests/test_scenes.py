"""シーンチェンジ検出 (split_app.analysis) のテスト。"""

import threading
import time
import unittest

from . import media
from split_app import analysis
from split_app.analysis import (SceneAnalyzer, adjacent_scene, detect_scenes,
                                merge_scene_times, scene_bounds)


class SceneHelpersTest(unittest.TestCase):
    def test_merge_drops_near_duplicates_and_edges(self):
        self.assertEqual(merge_scene_times([5.0, 2.0, 2.2, 0.1, 9.9], 0.5, 10.0),
                         [2.0, 5.0])

    def test_bounds(self):
        scenes = [2.0, 4.0]
        self.assertEqual(scene_bounds(scenes, 0.5, 6.0), (0.0, 2.0))
        self.assertEqual(scene_bounds(scenes, 2.0, 6.0), (2.0, 4.0))
        self.assertEqual(scene_bounds(scenes, 5.9, 6.0), (4.0, 6.0))
        self.assertEqual(scene_bounds([], 3.0, 6.0), (0.0, 6.0))

    def test_adjacent(self):
        scenes = [2.0, 4.0]
        self.assertEqual(adjacent_scene(scenes, 0.0, 1, 6.0), 2.0)
        self.assertEqual(adjacent_scene(scenes, 2.0, 1, 6.0), 4.0)
        self.assertIsNone(adjacent_scene(scenes, 4.5, 1, 6.0))
        self.assertEqual(adjacent_scene(scenes, 4.0, -1, 6.0), 2.0)   # 先頭からは 1 つ前へ
        self.assertEqual(adjacent_scene(scenes, 3.0, -1, 6.0), 2.0)
        self.assertEqual(adjacent_scene(scenes, 1.0, -1, 6.0), 0.0)
        self.assertIsNone(adjacent_scene(scenes, 0.0, -1, 6.0))


class DetectScenesTest(unittest.TestCase):
    def test_detects_cuts(self):
        path = media.scene_clip(("red", "blue", "green", "white"), 1.0)
        progress = []
        scenes = detect_scenes(path, 4.0, on_progress=progress.append)
        self.assertIsNotNone(scenes)
        self.assertEqual(len(scenes), 3, scenes)
        for found, expected in zip(scenes, (1.0, 2.0, 3.0)):
            self.assertAlmostEqual(found, expected, delta=0.05)

    def test_static_video_has_no_scenes(self):
        path = media.make("static.mp4", ["-f", "lavfi", "-i", "color=c=gray:s=320x180:d=3",
                                         "-c:v", "mpeg4"])
        self.assertEqual(detect_scenes(path, 3.0), [])

    def test_threshold(self):
        # 単色どうしの切り替わりは scene ≒ 1.0 になるので、1.0 (超えられない) で
        # 初めて 0 か所になる。既定の 0.4 では 3 か所。
        path = media.scene_clip(("red", "blue", "green", "white"), 1.0)
        self.assertEqual(detect_scenes(path, 4.0, threshold=1.0), [])
        self.assertEqual(len(detect_scenes(path, 4.0)), 3)

    def test_missing_file_is_failure_not_crash(self):
        self.assertIsNone(detect_scenes("/no/such/file.mp4", 3.0))

    def test_cancel(self):
        path = media.make("long.mp4", ["-f", "lavfi", "-i",
                                       "testsrc2=s=1280x720:r=60:d=60", "-c:v", "mpeg4",
                                       "-q:v", "2"])
        cancel = threading.Event()
        threading.Timer(0.3, cancel.set).start()
        began = time.monotonic()
        result = detect_scenes(path, 60.0, cancel_event=cancel)
        self.assertIsNone(result)
        self.assertLess(time.monotonic() - began, 5.0)


class SceneAnalyzerTest(unittest.TestCase):
    def _wait(self, analyzer, timeout=60):
        events = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            event = analyzer.poll_event()
            if event is not None:
                events.append(event)
                if event[0] == "scenes_done":
                    return events
            else:
                time.sleep(0.02)
        self.fail("シーン検出が終わりませんでした")

    def test_parts_are_offset_and_cached(self):
        first = media.scene_clip(("red", "blue"), 1.0)            # 1.0 に切り替わり
        second = media.scene_clip(("green", "white", "black"), 1.0)  # 1.0, 2.0
        analyzer = SceneAnalyzer()
        key = "unit-test-{}".format(time.time())
        parts = [(first, 0.0, 2.0), (second, 2.0, 3.0)]
        self.assertIsNone(analyzer.start(parts, cache_key=key))
        events = self._wait(analyzer)
        done = events[-1][1]
        self.assertEqual([round(v, 1) for v in done], [1.0, 3.0, 4.0])
        self.assertTrue(any(kind == "scene_progress" for kind, _ in events))
        # 2 回目はキャッシュから即座に返る
        cached = analyzer.start(parts, cache_key=key)
        self.assertEqual([round(v, 1) for v in cached], [1.0, 3.0, 4.0])
        # やり直し (キャッシュを使わない) ではスレッドが動く
        self.assertIsNone(analyzer.start(parts, cache_key=key, use_cache=False))
        analyzer.cancel()

    def test_failed_part_does_not_stop_others(self):
        good = media.scene_clip(("red", "blue"), 1.0)
        analyzer = SceneAnalyzer()
        analyzer.start([("/no/such.mp4", 0.0, 2.0), (good, 2.0, 2.0)])
        done = self._wait(analyzer)[-1][1]
        self.assertEqual([round(v, 1) for v in done], [3.0])
        # 失敗を含む結果はキャッシュしない
        self.assertIsNone(analysis.load_scene_cache(""))


if __name__ == "__main__":
    unittest.main()
