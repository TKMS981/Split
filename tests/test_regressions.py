"""既存の仕組み (プロキシ・行単位の読み取り・watchdog・設定の自己修復・
フォルダ連結) が今回の変更で壊れていないことの確認。"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from . import media
from split_app import config, ffmpeg_tools, playlist, proxy, watchdog


class StreamReadingTest(unittest.TestCase):
    def test_read_lines_and_run_capped(self):
        lines = []
        result = ffmpeg_tools.read_lines(
            [sys.executable, "-c", "print('a'); print('b')"], lines.append)
        self.assertTrue(result.ok)
        self.assertEqual(lines, ["a", "b"])
        self.assertIsNone(ffmpeg_tools.run_capped(
            [sys.executable, "-c", "print('x' * 100000)"], max_bytes=1000))

    def test_watchdog_stops_hung_process(self):
        began = time.monotonic()
        result = ffmpeg_tools.read_lines(
            [sys.executable, "-c", "import time; print(1, flush=True); time.sleep(60)"],
            lambda _line: None, hang_timeout=0.5)
        self.assertTrue(result.hung)
        self.assertLess(time.monotonic() - began, 20)
        time.sleep(0.3)
        self.assertEqual(watchdog.active_watches(), 0)


class ProxyTest(unittest.TestCase):
    def test_size_and_wanted(self):
        self.assertEqual(proxy.proxy_size(3840, 2160), (1280, 720))
        self.assertEqual(proxy.proxy_size(2160, 3840), (404, 720))
        info = ffmpeg_tools.VideoInfo(path="x", duration=10, width=3840, height=2160)
        self.assertTrue(proxy.wanted(info))
        info.width, info.height = 1920, 1080
        self.assertFalse(proxy.wanted(info))

    def test_build_and_align(self):
        source = media.make("uhd.mp4", ["-f", "lavfi", "-i",
                                        "testsrc2=s=2560x1440:r=30:d=3",
                                        "-c:v", "mpeg4", "-q:v", "4"])
        info = ffmpeg_tools.probe(source)
        builder = proxy.ProxyBuilder()
        key = proxy.cache_key([source]) + "-test"
        builder.start(source, key, info)
        deadline = time.monotonic() + 60
        event = None
        while time.monotonic() < deadline:
            event = builder.poll_event()
            if event and event[0] in ("ready", "failed"):
                break
            time.sleep(0.05)
        self.assertEqual(event[0], "ready", event)
        made = ffmpeg_tools.probe(event[1])
        self.assertAlmostEqual(made.duration, info.duration, delta=0.1)
        self.assertEqual((made.width, made.height), proxy.proxy_size(2560, 1440))


class PlaylistTest(unittest.TestCase):
    def test_build_skips_broken_files(self):
        good = media.scene_clip(("red", "blue"), 1.0)
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as handle:
            handle.write(os.urandom(5000))
            broken = handle.name
        try:
            built = playlist.build([good, broken, good])
            self.assertEqual(len(built), 2)
            self.assertAlmostEqual(built.duration, 4.0, delta=0.1)
            self.assertEqual(len(built.skipped), 1)
            built.close()
        finally:
            os.remove(broken)


class SettingsHealingTest(unittest.TestCase):
    def test_broken_settings_restored_and_new_keys_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            good = {"proxy_preview": False, "detect_scenes": True, "volume": 0.5}
            self.assertTrue(config.save_settings(good, path))
            self.assertTrue(config.save_settings(good, path))   # .bak を作らせる
            path.write_text("{ broken", encoding="utf-8")
            loaded = config.load_settings(path)
            self.assertEqual(loaded.get("proxy_preview"), False)
            self.assertTrue(config.last_settings_recovery())
            path.write_text(json.dumps({"detect_scenes": "yes", "proxy_preview": 1}),
                            encoding="utf-8")
            cleaned = config.load_settings(path)
            self.assertNotIn("detect_scenes", cleaned)       # 型が違えば捨てる
            self.assertNotIn("proxy_preview", cleaned)


if __name__ == "__main__":
    unittest.main()
