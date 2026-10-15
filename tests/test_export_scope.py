"""書き出し対象の絞り込み (チェックボックス・選択中のみ・In/Out) のテスト。"""

import json
import os
import tempfile
import unittest
from pathlib import Path

from . import media
from split_app import config, ffmpeg_tools
from split_app import project as project_mod
from split_app.clips import Clip, ClipList, plan_cut, split_clip
from split_app.config import (EXPORT_SCOPE_ENABLED, EXPORT_SCOPE_RANGE,
                              EXPORT_SCOPE_SELECTED, MERGE_SUFFIX)
from split_app.exporter import (Exporter, export_targets, plan_exports, plan_merge,
                                select_export)


def names(items):
    return [os.path.basename(item.destination) for item in items]


def make_list(*flags):
    """10 秒ずつのクリップを並べ、flags の順にチェックを付ける。"""
    clips = ClipList()
    for index, enabled in enumerate(flags):
        clips.add(Clip(index * 10.0, index * 10.0 + 5.0, enabled=enabled))
    return clips


class ClipEnabledTest(unittest.TestCase):
    def test_default_and_roundtrip(self):
        self.assertTrue(Clip(0, 1).enabled)
        off = Clip(0, 1, "a", "n", 3, enabled=False)
        self.assertFalse(Clip.from_dict(off.to_dict()).enabled)
        # 以前の版のプロジェクト (enabled が無い) は書き出す側に倒す
        self.assertTrue(Clip.from_dict({"start": 0, "end": 1}).enabled)
        self.assertFalse(Clip(5, 1, enabled=False).normalized().enabled)

    def test_flag_survives_split_snapshot_and_cut(self):
        head, tail = split_clip(Clip(0, 10, enabled=False), 4.0)
        self.assertFalse(head.enabled or tail.enabled)
        clips = make_list(True, False)
        before = clips.snapshot()
        clips.apply_cut(plan_cut(clips, 12.0, (0.0, 20.0)))   # 外した 2 件目を分ける
        self.assertEqual([c.enabled for c in clips], [True, False, False])
        clips.set_enabled(0, False)
        clips.restore(before)
        self.assertEqual([c.enabled for c in clips], [True, False])

    def test_list_helpers(self):
        clips = make_list(True, False, True)
        self.assertEqual(clips.enabled_count, 2)
        self.assertAlmostEqual(clips.enabled_duration, 10.0)
        self.assertTrue(clips.set_enabled(1, True))
        self.assertFalse(clips.set_enabled(1, True))          # 変化なし
        self.assertFalse(clips.set_enabled(9, False))         # 範囲外
        self.assertEqual(clips.set_all_enabled(False), 3)
        self.assertEqual(clips.enabled_count, 0)


class PlanFilteringTest(unittest.TestCase):
    def test_disabled_clips_never_planned_and_numbers_kept(self):
        clips = make_list(True, False, True)
        self.assertEqual([n for n, _c in export_targets(clips)], [1, 3])
        with tempfile.TemporaryDirectory() as tmp:
            items = plan_exports(os.path.join(tmp, "src.mp4"), clips, tmp)
            # {index} は一覧の # 列と同じ番号 (外した 2 番は欠番)
            self.assertEqual(names(items), ["src_01.mp4", "src_03.mp4"])
            items = plan_exports(os.path.join(tmp, "src.mp4"), clips, tmp, only=[2])
            self.assertEqual(names(items), ["src_03.mp4"])
            # only に入れても、チェックを外した項目は入らない
            self.assertEqual(plan_exports(os.path.join(tmp, "src.mp4"), clips, tmp,
                                          only=[1]), [])

    def test_merge_span_uses_only_exported_clips(self):
        clips = ClipList()
        clips.add(Clip(0.0, 5.0, enabled=False))
        clips.add(Clip(20.0, 25.0))
        clips.add(Clip(40.0, 45.0))
        clips.add(Clip(70.0, 75.0, enabled=False))
        with tempfile.TemporaryDirectory() as tmp:
            path = plan_merge(os.path.join(tmp, "src.mp4"), clips, tmp,
                              name_template="{start_tc}-{end_tc}")
        self.assertEqual(os.path.basename(path),
                         "000020_000-000045_000{}.mp4".format(MERGE_SUFFIX))


class SelectExportTest(unittest.TestCase):
    def test_enabled_scope(self):
        clips = make_list(True, False, True)
        selection = select_export(clips, EXPORT_SCOPE_ENABLED, media_duration=60)
        self.assertEqual(selection.error, "")
        self.assertEqual([n for n, _c in selection.targets], [1, 3])
        self.assertIn("すべてのチェックが外れています",
                      select_export(make_list(False, False), EXPORT_SCOPE_ENABLED).error)
        self.assertIn("リストが空", select_export([], EXPORT_SCOPE_ENABLED).error)

    def test_selected_scope(self):
        clips = make_list(True, False, True)
        selection = select_export(clips, EXPORT_SCOPE_SELECTED, selected=2,
                                  media_duration=60)
        self.assertEqual([n for n, _c in selection.targets], [3])
        self.assertIn("選択してください",
                      select_export(clips, EXPORT_SCOPE_SELECTED, selected=None).error)
        self.assertIn("選択してください",
                      select_export(clips, EXPORT_SCOPE_SELECTED, selected=7).error)
        disabled = select_export(clips, EXPORT_SCOPE_SELECTED, selected=1)
        self.assertIn("2 番", disabled.error)
        self.assertEqual(disabled.targets, [])

    def test_range_scope_ignores_list(self):
        clips = make_list(False, False)
        selection = select_export(clips, EXPORT_SCOPE_RANGE, in_out=(8.0, 3.0),
                                  media_duration=60)
        self.assertEqual(selection.error, "")
        (number, clip), = selection.targets
        self.assertEqual((number, clip.start, clip.end), (1, 3.0, 8.0))
        self.assertIn("In/Out", select_export(clips, EXPORT_SCOPE_RANGE).error)
        self.assertIn("短すぎ", select_export(clips, EXPORT_SCOPE_RANGE,
                                            in_out=(1.0, 1.0)).error)

    def test_only_exported_clips_are_validated(self):
        clips = ClipList()
        clips.add(Clip(0.0, 5.0))
        clips.add(Clip(90.0, 95.0, enabled=False))       # 動画 (60 秒) の外だが外してある
        self.assertEqual(select_export(clips, EXPORT_SCOPE_ENABLED,
                                       media_duration=60).error, "")
        clips.set_enabled(1, True)
        self.assertIn("2 番目", select_export(clips, EXPORT_SCOPE_ENABLED,
                                             media_duration=60).error)


class PersistenceTest(unittest.TestCase):
    def test_project_keeps_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p" + project_mod.PROJECT_EXTENSION)
            data = project_mod.ProjectData(
                paths=[os.path.join(tmp, "x.mp4")],
                clips=[Clip(0, 1), Clip(2, 3, enabled=False)])
            project_mod.save(path, data)
            loaded = project_mod.load(path)
        self.assertEqual([c.enabled for c in loaded.clips], [True, False])

    def test_settings_validate_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"export_scope": EXPORT_SCOPE_SELECTED}),
                            encoding="utf-8")
            self.assertEqual(config.load_settings(path)["export_scope"],
                             EXPORT_SCOPE_SELECTED)
            path.write_text(json.dumps({"export_scope": "全部"}), encoding="utf-8")
            self.assertNotIn("export_scope", config.load_settings(path))


class ExportRunTest(unittest.TestCase):
    """実際に ffmpeg で書き出し、チェックを外した区間が出力に入らないことを確かめる。"""

    def run_export(self, items, settings, merge=""):
        source = items[0].segments[0][0] if items[0].segments else ""
        worker = Exporter(source, items, settings, merge_destination=merge)
        worker.start()
        worker.join(timeout=120)
        self.assertFalse(worker.is_alive())
        return worker.summary

    def test_stream_copy_and_merge_skip_unchecked(self):
        video = media.scene_clip(("red", "blue", "green", "yellow"), 1.0)
        clips = ClipList()
        clips.add(Clip(0.0, 1.0))
        clips.add(Clip(1.0, 2.0, enabled=False))
        clips.add(Clip(2.0, 3.0))
        settings = ffmpeg_tools.ExportSettings(stream_copy=True)
        with tempfile.TemporaryDirectory() as tmp:
            items = plan_exports(video, clips, tmp, settings)
            self.assertEqual(len(items), 2)
            summary = self.run_export(items, settings)
            self.assertTrue(summary.ok, summary.failed)
            self.assertEqual(sorted(os.path.basename(p) for p in summary.succeeded),
                             sorted(names(items)))
            self.assertEqual(len([n for n in os.listdir(tmp) if n.endswith(".mp4")]), 2)

            # 1 本に結合: 外した 1-2 秒は入らないので 2 秒になる
            merge = plan_merge(video, clips, tmp, settings)
            items = plan_exports(video, clips, tmp, settings)
            summary = self.run_export(items, settings, merge=merge)
            self.assertTrue(summary.ok, summary.failed)
            self.assertTrue(summary.merged)
            merged = ffmpeg_tools.probe(merge)
            self.assertAlmostEqual(merged.duration, 2.0, delta=0.15)


if __name__ == "__main__":
    unittest.main()
