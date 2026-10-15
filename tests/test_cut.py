"""タイムラインのカット (区間の分割と切り出しリストへの登録) のテスト。"""

import os
import tempfile
import unittest

from split_app.analysis import nearest_keyframe
from split_app.clips import Clip, ClipList, plan_cut, split_clip
from split_app.config import MIN_CLIP_DURATION
from split_app.exporter import plan_exports


def spans(clips):
    return [(round(c.start, 6), round(c.end, 6)) for c in clips]


class SplitClipTest(unittest.TestCase):
    def test_split_keeps_name_and_note(self):
        head, tail = split_clip(Clip(2.0, 10.0, "intro", "memo"), 4.0)
        self.assertEqual((head.start, head.end, tail.start, tail.end), (2.0, 4.0, 4.0, 10.0))
        self.assertEqual((head.name, head.note, tail.name, tail.note),
                         ("intro", "memo", "intro", "memo"))

    def test_split_refuses_tiny_pieces_and_outside(self):
        self.assertIsNone(split_clip(Clip(0.0, 10.0), MIN_CLIP_DURATION / 2))
        self.assertIsNone(split_clip(Clip(0.0, 10.0), 10.0 - MIN_CLIP_DURATION / 2))
        self.assertIsNone(split_clip(Clip(0.0, 10.0), 12.0))

    def test_cliplist_split_inserts_after_and_numbers_tail(self):
        clips = ClipList()
        clips.add(Clip(0.0, 5.0))
        clips.add(Clip(5.0, 10.0))
        self.assertEqual(clips.split(0, 2.0), (0, 1))
        self.assertEqual(spans(clips), [(0, 2), (2, 5), (5, 10)])
        self.assertEqual([c.seq for c in clips], [1, 3, 2])     # 前半は元の番号
        self.assertIsNone(clips.split(5, 1.0))
        self.assertIsNone(clips.split(0, 0.01))


class PlanCutTest(unittest.TestCase):
    def test_empty_list_splits_region(self):
        plan = plan_cut([], 30.0, (10.0, 60.0))
        self.assertEqual((plan.at, plan.low, plan.high), (30.0, 10.0, 60.0))
        self.assertEqual(plan.targets, [])
        self.assertEqual((plan.base.start, plan.base.end), (10.0, 60.0))
        self.assertIsNone(plan_cut([], 5.0, (10.0, 60.0)))       # 範囲の外

    def test_registered_clip_is_split_in_place(self):
        clips = [Clip(0.0, 10.0), Clip(10.0, 20.0)]
        plan = plan_cut(clips, 14.0, (0.0, 100.0))
        self.assertEqual(plan.targets, [1])
        self.assertIsNone(plan.base)
        self.assertEqual((plan.low, plan.high), (10.0, 20.0))

    def test_gap_is_bounded_by_neighbours(self):
        clips = [Clip(10.0, 20.0), Clip(50.0, 60.0)]
        plan = plan_cut(clips, 30.0, (0.0, 100.0))
        self.assertEqual((plan.base.start, plan.base.end), (20.0, 50.0))
        plan = plan_cut(clips, 80.0, (0.0, 100.0))
        self.assertEqual((plan.base.start, plan.base.end), (60.0, 100.0))

    def test_edges_cannot_be_cut(self):
        clips = [Clip(0.0, 10.0), Clip(10.0, 20.0)]
        self.assertIsNone(plan_cut(clips, 10.0, (0.0, 20.0)))   # 継ぎ目そのもの
        self.assertIsNone(plan_cut(clips, 10.0 + MIN_CLIP_DURATION / 2, (0.0, 20.0)))

    def test_snap_stays_inside_the_target(self):
        keyframes = [0.0, 4.0, 13.0, 21.0]
        calls = []

        def snap(seconds, low, high):
            calls.append((low, high))
            found = nearest_keyframe(keyframes, seconds, 5.0, low=low, high=high)
            return seconds if found is None else found

        clips = [Clip(10.0, 20.0)]
        # 18 秒の最寄りは 21 秒だが、クリップの外なので 13 秒へ寄る
        plan = plan_cut(clips, 18.0, (0.0, 30.0), snap=snap)
        self.assertEqual(plan.at, 13.0)
        self.assertTrue(plan.snapped)
        self.assertAlmostEqual(calls[-1][0], 10.0 + MIN_CLIP_DURATION)
        self.assertAlmostEqual(calls[-1][1], 20.0 - MIN_CLIP_DURATION)
        # 範囲の中にキーフレームが無ければクリックした位置のまま
        plan = plan_cut([Clip(5.0, 12.0)], 8.0, (0.0, 30.0), snap=snap)
        self.assertEqual(plan.at, 8.0)
        self.assertFalse(plan.snapped)

    def test_snap_rescues_click_near_edge(self):
        # 端ぎりぎりのクリックでも、内側のキーフレームへ寄せられれば切れる
        plan = plan_cut([Clip(10.0, 20.0)], 10.01, (0.0, 30.0),
                        snap=lambda s, lo, hi: 12.0)
        self.assertEqual(plan.at, 12.0)


class ApplyCutTest(unittest.TestCase):
    def test_continuous_cutting_from_whole_video(self):
        clips = ClipList()
        for at in (30.0, 10.0, 50.0):
            plan = plan_cut(clips, at, (0.0, 60.0))
            self.assertIsNotNone(plan, at)
            clips.apply_cut(plan)
        clips.sort_by_time()
        self.assertEqual(spans(clips), [(0, 10), (10, 30), (30, 50), (50, 60)])

    def test_overlapping_clips_are_all_split(self):
        clips = ClipList()
        clips.add(Clip(0.0, 10.0))
        clips.add(Clip(20.0, 30.0))
        clips.add(Clip(22.0, 28.0))
        plan = plan_cut(clips, 25.0, (0.0, 30.0))
        self.assertEqual(plan.targets, [1, 2])
        made = clips.apply_cut(plan)
        self.assertEqual(spans(clips), [(0, 10), (20, 25), (25, 30), (22, 25), (25, 28)])
        self.assertEqual(made, [1, 2, 3, 4])

    def test_snapshot_restore(self):
        clips = ClipList()
        clips.add(Clip(0.0, 10.0, "a"))
        before = clips.snapshot()
        clips.apply_cut(plan_cut(clips, 4.0, (0.0, 10.0)))
        self.assertEqual(len(clips), 2)
        clips[0].name = "changed"
        clips.restore(before)
        self.assertEqual(spans(clips), [(0, 10)])
        self.assertEqual(clips[0].name, "a")                  # 写しなので巻き込まれない
        self.assertEqual(clips.add(Clip(1.0, 2.0)), 1)
        self.assertEqual(clips[1].seq, 2)                      # 通し番号も戻る


class KeyframeBoundsTest(unittest.TestCase):
    def test_bounds(self):
        keys = [0.0, 2.0, 4.0, 6.0, 8.0]
        self.assertEqual(nearest_keyframe(keys, 5.1), 6.0)
        self.assertEqual(nearest_keyframe(keys, 5.1, low=0.0, high=5.0), 4.0)
        self.assertEqual(nearest_keyframe(keys, 1.0, low=3.0), 4.0)
        self.assertIsNone(nearest_keyframe(keys, 1.0, low=3.0, high=3.5))
        self.assertIsNone(nearest_keyframe(keys, 5.1, tolerance=0.5, low=0.0, high=5.0))


class DuplicateNameExportTest(unittest.TestCase):
    def test_same_names_get_numbered(self):
        # 名前付きのクリップを分けると同じ名前が並ぶ。以前はここで無限ループした
        with tempfile.TemporaryDirectory() as tmp:
            clips = [Clip(0, 1, "same"), Clip(1, 2, "same"), Clip(2, 3, "same")]
            for overwrite in (False, True):
                items = plan_exports(os.path.join(tmp, "src.mp4"), clips, tmp,
                                     overwrite=overwrite)
                names = [os.path.basename(item.destination) for item in items]
                self.assertEqual(names, ["same.mp4", "same_1.mp4", "same_2.mp4"])


class TimelineCutModeTest(unittest.TestCase):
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

        self.seeks, self.cuts, self.selected = [], [], []
        self.resolve = lambda seconds, exact: seconds
        self.timeline = Timeline(
            self.root, on_seek=self.seeks.append,
            on_clip_select=self.selected.append,
            on_cut=lambda seconds, exact: self.cuts.append((seconds, exact)),
            cut_resolver=lambda seconds, exact: self.resolve(seconds, exact))
        self.timeline.pack(fill="x")
        self.root.update()
        self.timeline.set_duration(100.0)
        self.root.update()

    def tearDown(self):
        self.timeline.destroy()

    @staticmethod
    def event(x, y):
        class Event:
            pass

        event = Event()
        event.x, event.y = x, y
        return event

    def cutter(self):
        guide, blade, box, label = self.timeline._items["cutter"]
        return guide, blade, label

    def visible(self, item):
        return self.timeline.itemcget(item, "state") != "hidden"

    def test_click_cuts_instead_of_seeking(self):
        tl = self.timeline
        tl.set_clips([(10.0, 40.0)])
        tl.set_cut_mode(True)
        x = tl._x_for(25.0)
        tl._on_press(self.event(x, tl.RIBBON_TOP + 2))        # クリップのピルの上でも
        tl._on_release(self.event(x, tl.RIBBON_TOP + 2))
        self.assertEqual(len(self.cuts), 1)
        self.assertAlmostEqual(self.cuts[0][0], 25.0, places=6)
        self.assertFalse(self.cuts[0][1])
        self.assertEqual(self.seeks, [])
        self.assertEqual(self.selected, [])
        self.assertFalse(tl.scrubbing)

        tl.set_cut_mode(False)
        tl._on_press(self.event(x, tl.TRACK_TOP + 5))
        tl._on_release(self.event(x, tl.TRACK_TOP + 5))
        self.assertEqual(len(self.cuts), 1)
        self.assertEqual(len(self.seeks), 1)

    def test_scene_marker_gives_exact_cut(self):
        tl = self.timeline
        tl.set_scenes([42.0])
        tl.set_cut_mode(True)
        tl._on_press(self.event(tl._x_for(42.0) + 3, tl.TRACK_TOP + 5))
        self.assertEqual(self.cuts[-1], (42.0, True))

    def test_preview_line_follows_resolved_position(self):
        tl = self.timeline
        tl.set_cut_mode(True)
        self.resolve = lambda seconds, exact: 50.0              # 吸着した体
        x = tl._x_for(47.0)
        tl._on_motion(self.event(x, tl.TRACK_TOP + 5))
        self.root.update()
        guide, blade, label = self.cutter()
        self.assertTrue(self.visible(blade))
        self.assertAlmostEqual(tl.coords(blade)[0], tl._x_for(50.0), places=3)
        self.assertTrue(self.visible(guide))                    # 吸着前の位置も示す
        self.assertIn("吸着", tl.itemcget(label, "text"))
        self.assertTrue(tl.itemcget(label, "text").startswith("✂"))
        self.assertIn(str(tl.cget("cursor")), ("tcross", "crosshair", ""))

        self.resolve = lambda seconds, exact: None              # 切れない位置
        tl._on_motion(self.event(x, tl.TRACK_TOP + 5))
        self.assertIn("切れません", tl.itemcget(label, "text"))

        tl._on_leave()
        self.assertFalse(any(self.visible(item) for item in tl._items["cutter"]))

    def test_preview_survives_redraw_and_turns_off(self):
        tl = self.timeline
        tl.set_cut_mode(True)
        tl._on_motion(self.event(tl._x_for(30.0), tl.TRACK_TOP + 5))
        tl.set_view(20.0, 20.0)                                 # 拡大で全体を描き直す
        self.root.update()
        _guide, blade, _label = self.cutter()
        self.assertTrue(self.visible(blade))
        tl.set_cut_mode(False)
        self.assertFalse(any(self.visible(item) for item in tl._items["cutter"]))
        self.assertEqual(str(tl.cget("cursor")), "")


if __name__ == "__main__":
    unittest.main()
