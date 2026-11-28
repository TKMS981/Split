"""spec/vectors/*.json を作る。

    python -I spec/tools/gen_vectors.py          # 書き出す
    python -I spec/tools/gen_vectors.py --check  # 書き出さずに、今のファイルと一致するか確かめる（CI 用）

入力（cases）はここに手で書き、期待値は reference.py で計算する。計算の前に、SplitMac の既存のテストが
すでに確かめている値（KNOWN）と reference.py が一致することを確かめる（参照実装の移し間違いを防ぐ）。
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reference as r  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "vectors")
S = r.from_seconds
MAX, MIN = r.INT64_MAX, r.INT64_MIN


# ---------------------------------------------------------------------------
# 既存の Swift テストが確かめている値（SplitMac/Tests/SplitCoreTests）。参照実装の検査に使う
# ---------------------------------------------------------------------------

def known_checks() -> None:
    assert S(1.5) == 1_058_400_000
    assert r.from_value(1, 90000) == 7840
    assert r.seconds_of(r.from_value(-3, 2)) == -1.5
    assert r.to_value(S(2), 600) == 1200
    for value, scale in [(1001, 30000), (1, 60), (1, 24), (1, 25), (1, 48000), (1, 44100), (1, 8000), (1001, 60000)]:
        t = r.from_value(value, scale)
        assert r.to_value(t, scale) == value and t * scale == value * r.TICKS
    assert r.fps_approximately(29.97002997) == (30000, 1001)
    assert r.fps_approximately(59.94) == (60000, 1001)
    assert r.fps_approximately(60) == (60, 1)
    assert r.fps_approximately(0) is None
    assert r.frame_duration(60, 1) == 11_760_000
    for index in [0, 1, 29, 30, 1799, 107_892]:
        start = r.time_of_frame(30000, 1001, index)
        assert r.frame_index(30000, 1001, start) == index
        assert r.frame_index(30000, 1001, start - 1) == index - 1
    assert r.tc_format(S(3723.456)) == "01:02:03.456"
    assert r.tc_format(S(59.9996)) == "00:01:00.000"
    assert r.tc_format(S(-1)) == "00:00:00.000"
    assert r.tc_format(S(61), False) == "00:01:01"
    assert r.tc_format_duration(S(65.5)) == "01:05.500"
    assert r.tc_format_duration(S(3600)) == "01:00:00.000"
    assert r.tc_for_filename(S(12.5)) == "000012_500"
    assert r.tc_parse("01:02:03.456") == S(3723.456)
    assert r.tc_parse("2:03,5") == S(123.5)
    assert r.tc_parse("7") == S(7)
    assert r.tc_parse(" 00:90:00 ") == S(5400)
    assert r.tc_parse("123:00:00") == S(442_800)
    for bad in ["abc", "1:2:3:4", "", "1."]:
        assert r.tc_parse(bad) is None
    assert r.sanitize("a/b:c*?") == "a_b_c__"
    assert r.sanitize("  ..  ") == "clip"
    assert len(r.sanitize("x" * 200)) == 120
    assert r.sanitize("", "") == ""
    ctx = {"index": 7, "stem": "ab"}
    assert r.expand("{index:03d}", ctx) == "007"
    assert r.expand("{index:3}", ctx) == "  7"
    assert r.expand("{index:<3}|", ctx) == "7  |"
    assert r.expand("{stem:>4}", ctx) == "  ab"
    assert r.expand("{stem:_^6}", ctx) == "__ab__"
    assert r.expand("{{{index}}}", ctx) == "{7}"
    assert r.render(r.DEFAULT_TEMPLATE, "holiday", 3, 0, S(1)) == "holiday_03"
    assert r.render("{stem}-{index}-{start_tc}-{end_tc}-{duration}-{name}-{note}-{date}-{time}", "holiday", 3,
                    S(12.5), S(18.25), "opening", "景色良い") == \
        "holiday-3-000012_500-000018_250-000005_750-opening-景色良い-20260916-1430"
    assert r.validation_error("{stem:99999999}") != "none"
    assert r.validation_error("{index:0255d}") == "none"
    assert r.validation_error("{index:0256d}") != "none"
    assert r.render("{oops}", "v", 2, 0, S(1)) == "v_02"
    assert r.render("{name}", "v", 2, 0, S(1)) == "v_02"
    assert r.validation_error("{oops}") == "unknown_variable:oops"
    assert r.validation_error("{name}") == "empty_name"
    assert r.output_filename("my/clip", "v", 1, "mp4", "{stem}", 0, S(1)) == "my_clip.mp4"
    # カット（CutTests）
    plan = r.plan_cut([], S(30), (S(10), S(60)))
    assert plan["at"] == S(30) and plan["base"] == (S(10), S(60))
    assert r.plan_cut([], S(5), (S(10), S(60))) is None
    clips = [r.Clip("a", S(10), S(20)), r.Clip("b", S(50), S(60))]
    assert r.plan_cut(clips, S(30), (0, S(100)))["base"] == (S(20), S(50))
    assert r.plan_cut(clips, S(80), (0, S(100)))["base"] == (S(60), S(100))
    snap = r.plan_cut([r.Clip("c", S(10), S(20))], S(18), (0, S(30)), [S(0), S(4), S(13), S(21)], True)
    assert snap["at"] == S(13)
    # 境界値（EdgeCaseTests、feature/hardening）
    assert r.add(MAX, 1) == MAX and r.sub(MIN, 1) == MIN and r.neg(MIN) == MAX
    assert r.microseconds(4 * 3600 * 1_000_000) == S(4 * 3600) and r.microseconds(1) == 705
    assert r.tc_parse("９９９９９９９:00:00") is None and r.tc_parse("１：３０") == S(90)
    assert len(r.sanitize("景" * 200)) == 66
    assert r.sanitize("com1.backup") == "com1_.backup"
    assert r.sanitize("clip‮4pm.exe") == "clip4pm.exe"


# ---------------------------------------------------------------------------
# ベクタ
# ---------------------------------------------------------------------------

def mediatime_cases() -> list:
    cases = []
    for seconds in [0.0, 1.5, -1.5, 1 / 3, 2.5e-9, 59.9996, 13_000_000_000.0, -13_000_000_000.0, 1e300]:
        cases.append({"op": "from_seconds", "seconds": seconds, "expected": S(seconds)})
    for value, scale in [(1001, 30000), (1, 90000), (-3, 2), (1, 3), (-1, 3), (MAX, 1), (MIN, 1), (5, 0), (5, -1)]:
        cases.append({"op": "from_value", "value": value, "timescale": scale, "expected": r.from_value(value, scale)})
    for flicks, scale in [(S(2), 600), (S(1.5), 90000), (7840, 90000), (MAX, 2**31 - 1), (MIN, 2**31 - 1), (S(2), 0)]:
        cases.append({"op": "to_value", "flicks": flicks, "timescale": scale, "expected": r.to_value(flicks, scale)})
    for a, b in [(S(1), S(2)), (MAX, 1), (MIN, -1), (MAX, MIN), (MIN, MIN)]:
        cases.append({"op": "add", "a": a, "b": b, "expected": r.add(a, b)})
        cases.append({"op": "sub", "a": a, "b": b, "expected": r.sub(a, b)})
    for a in [S(1), 0, MIN, MAX]:
        cases.append({"op": "neg", "a": a, "expected": r.neg(a)})
    for a, b in [(S(1), 3), (MAX, 2), (MAX, -2), (MIN, -1), (-5, 0)]:
        cases.append({"op": "mul", "a": a, "b": b, "expected": r.mul(a, b)})
    for a, b in [(S(3), 2), (-7, 2), (MIN, -1)]:
        cases.append({"op": "div", "a": a, "b": b, "expected": r.div(a, b)})
    for value in [1, 50, -50, MAX, MIN]:
        cases.append({"op": "milliseconds", "value": value, "expected": r.milliseconds(value)})
    for value in [1, -1, 1_000_000, 4 * 3600 * 1_000_000, MAX, MIN]:
        cases.append({"op": "microseconds", "value": value, "expected": r.microseconds(value)})
    return cases


def framerate_cases() -> list:
    cases = []
    for fps in [29.97002997, 59.94, 23.976, 60.0, 25.0, 24.0, 119.88, 0.5, 12.5, 1000.0, 240.0, 0.01, 10_000.0,
                0.0, -30.0, 0.009, 1e-6, 10_000.5, 1e300]:
        result = r.fps_approximately(fps)
        cases.append({"op": "approximately", "fps": fps, "expected": list(result) if result else None})
    for num, den in [(60, 1), (30000, 1001), (24000, 1001), (25, 1), (12500, 1000)]:
        cases.append({"op": "frame_duration", "rate": [num, den], "expected": r.frame_duration(num, den)})
    for t in [0, -1, S(1), S(1) - 1, MAX, MIN]:
        cases.append({"op": "frame_index", "rate": [30000, 1001], "time": t, "expected": r.frame_index(30000, 1001, t)})
    for index in [0, 1, 30, 107_892, -1, MAX, MIN]:
        cases.append({"op": "time_of_frame", "rate": [30000, 1001], "index": index,
                      "expected": r.time_of_frame(30000, 1001, index)})
    return cases


def timecode_cases() -> list:
    cases = []
    for flicks in [0, S(3723.456), S(59.9996), S(-1), S(61), S(0.0004), S(0.0005), S(36_000), MAX]:
        cases.append({"op": "format", "flicks": flicks, "with_ms": True, "expected": r.tc_format(flicks)})
    cases.append({"op": "format", "flicks": S(61), "with_ms": False, "expected": r.tc_format(S(61), False)})
    for seconds in [1e300, -1e300, float("nan")]:
        cases.append({"op": "format_seconds", "seconds": None if seconds != seconds else seconds,
                      "note": "null は NaN" if seconds != seconds else None, "expected": r.format_seconds(seconds)})
    for flicks in [S(65.5), S(3599.9994), S(3600), 0, S(-3)]:
        cases.append({"op": "format_duration", "flicks": flicks, "expected": r.tc_format_duration(flicks)})
    for flicks in [S(12.5), 0, S(3723.456)]:
        cases.append({"op": "for_filename", "flicks": flicks, "expected": r.tc_for_filename(flicks)})
    parse_inputs = [
        "01:02:03.456", "2:03,5", "7", " 00:90:00 ", "123:00:00", "999999:00:00", "9999999:00:00",
        "99999999999999999999:00:00", "０１：０２：０３．４５６", "１：３０", "　12.5　", "2:03，5", " 7\n",
        "59.9999", "1:59:59.999", "00:00:00.0005", "abc", "1:2:3:4", "", "   ", "1.", "-1", "+1", "1e3", "inf",
        "nan", "::", ":", "1:", ":1", ".5", "1.2.3", "0x10", "１２３", "١", "1:60:00:00", "12:345", "1 2",
        "\u0000", "100:00", "1:5", "01:02:3",
    ]
    for text in parse_inputs:
        cases.append({"op": "parse", "text": text, "expected": r.tc_parse(text)})
    for text in ["abc", "9999999:00:00", "01:02", "", "１：３０", "1:2:3:4", "99999999999999999999:00:00"]:
        cases.append({"op": "parse_error", "text": text, "expected": r.tc_parse_error(text)})
    return [{k: v for k, v in case.items() if v is not None or k == "expected"} for case in cases]


def filename_cases() -> list:
    cases = []
    inputs = [
        ("a/b:c*?", "clip"), ("  ..  ", "clip"), ("x" * 200, "clip"), ("", ""), ("", "clip"),
        ("景" * 200, "clip"), ("👨‍👩‍👧" * 40, "clip"), ("clip‮4pm.exe", "clip"),
        ("a​b﻿c⁦d", "clip"), ("a\u007fb\u0085c\tz", "clip"), ("\n\n", "clip"), ("\nname\r\n", "clip"),
        ("CON", "clip"), ("nul", "clip"), ("com1.backup", "clip"), ("LPT9", "clip"), ("CONSOLE", "clip"),
        ("com10", "clip"), ("aux_clip", "clip"), ("が", "clip"), ("a" * 119 + ".b", "clip"),
        ("a" * 119 + " b", "clip"), ("..foo..", "clip"), (".hidden", "clip"), ("-rf", "clip"),
        ("ペルシア語‌の区切り", "clip"), ("名前 ", "clip"), ("　全角空白　", "clip"),
        ("é", "clip"), ("<>", "x"), ("...", ""),
    ]
    for name, fallback in inputs:
        cases.append({"op": "sanitize", "name": name, "fallback": fallback, "expected": r.sanitize(name, fallback)})
    pairs = [("/A/Opening.MP4", "/a/opening.mp4"), ("/a/が.mp4", "/a/が.mp4"), ("/a/b.mp4", "/a/c.mp4"),
             ("/a/Ab_1.mov", "/a/aB_1.MOV"), ("/a/b.mp4", "/a/b.mp4 ")]
    for a, b in pairs:
        cases.append({"op": "collision_equal", "a": a, "b": b, "expected": r.collision_key(a) == r.collision_key(b)})
    uniques = [
        ("v.mp4", [], []), ("v.mp4", [], ["/out/v.mp4"]), ("v.mp4", [], ["/out/v.mp4", "/out/v_1.mp4"]),
        ("opening.mp4", ["/out/Opening.mp4"], []), ("が.mp4", ["/out/が.mp4"], []),
        ("src_01.mp4", [], ["/out/src_01.mp4", "/out/src_01_1.mp4"]), ("noext", [], ["/out/noext"]),
        ("a.b.c", ["/out/a.b.c"], []),
    ]
    for filename, taken, existing in uniques:
        cases.append({"op": "unique", "directory": "/out", "filename": filename, "taken": taken, "existing": existing,
                      "expected": r.unique_name("/out", filename, taken, existing)})
    return cases


def template_cases() -> list:
    cases = []
    ctx = {"index": 7, "stem": "ab", "name": "", "neg": -3}
    for template in ["{index:03d}", "{index:3}", "{index:<3}|", "{stem:>4}", "{stem:_^6}", "{{{index}}}", "{stem:d}",
                     "{foo}", "{index", "}", "{}", "{0}", "{a.b}", "{index:,d}", "{stem:.}", "{stem:.1}", "{index:+d}",
                     "{neg:05d}", "{neg:>5}", "{index:=5}", "{stem:=5}", "{index:x}", "{index:.2}", "{index:0256d}",
                     "{index:0255d}", "{stem:1000}", "{名前}", "{index}}}", "plain", "{{}}", "{stem:s}", "{index:n}",
                     "{index: d}", "{stem:+}"]:
        try:
            expected = {"ok": r.expand(template, ctx)}
        except r.TemplateError as error:
            expected = {"error": error.code} if error.code != "unknown_variable" else \
                {"error": "unknown_variable", "name": error.name}
        cases.append({"op": "expand", "template": template, "context": ctx, "expected": expected})
    renders = [
        (r.DEFAULT_TEMPLATE, "holiday", 3, 0, S(1), "", ""),
        ("{stem}-{index}-{start_tc}-{end_tc}-{duration}-{name}-{note}", "holiday", 3, S(12.5), S(18.25), "opening", "景色良い"),
        ("{oops}", "v", 2, 0, S(1), "", ""), ("{name}", "v", 2, 0, S(1), "", ""), ("", "v", 2, 0, S(1), "", ""),
        ("{stem}", "a/b", 1, 0, S(1), "", ""), ("{stem}", "", 1, 0, S(1), "", ""), ("{note}", "v", 9, 0, S(1), "", " "),
        ("{index:0255d}{stem:>255}", "v", 1, 0, S(1), "", ""), ("{start_tc}", "v", 1, S(3723.456), S(3724), "", ""),
    ]
    for template, stem, index, start, end, name, note in renders:
        cases.append({"op": "render", "template": template, "stem": stem, "index": index, "start": start, "end": end,
                      "name": name, "note": note, "expected": r.render(template, stem, index, start, end, name, note)})
    for template in ["{stem}_{index:02d}", "", "   ", "{oops}", "{index:zz}", "{name}", "{stem:99999999}",
                     "{stem:.99999999}", "{index:0255d}", "{index:0256d}", "{stem", "{date}-{time}"]:
        cases.append({"op": "validation_error", "template": template, "expected": r.validation_error(template)})
    outputs = [("my/clip", "v", 1, "mp4", "{stem}"), ("", "v", 1, "mp4", "{stem}"), ("", "v", 1, ".mov", ""),
               ("名" * 300, "v", 1, ".mp4", ""), ("  ", "src", 4, "webm", r.DEFAULT_TEMPLATE)]
    for name, stem, index, ext, template in outputs:
        cases.append({"op": "output_filename", "clip_name": name, "stem": stem, "index": index, "ext": ext,
                      "template": template, "start": 0, "end": S(1),
                      "expected": r.output_filename(name, stem, index, ext, template, 0, S(1))})
    return cases


def clips_json(clips: list) -> list:
    return [{"id": c.id, "start": c.start, "end": c.end} for c in clips]


def cut_cases() -> list:
    cases = []
    region = (0, S(100))
    scenarios = [
        ("empty list splits region", [], S(30), (S(10), S(60)), [], False),
        ("outside region", [], S(5), (S(10), S(60)), [], False),
        ("registered clip split in place", [("a", 0, 10), ("b", 10, 20)], S(14), region, [], False),
        ("gap bounded by neighbours", [("a", 10, 20), ("b", 50, 60)], S(30), region, [], False),
        ("gap after last clip", [("a", 10, 20), ("b", 50, 60)], S(80), region, [], False),
        ("edge cannot be cut", [("a", 0, 10), ("b", 10, 20)], S(10), (0, S(20)), [], False),
        ("near edge cannot be cut", [("a", 0, 10), ("b", 10, 20)], S(10.025), (0, S(20)), [], False),
        ("snap stays inside target", [("c", 10, 20)], S(18), (0, S(30)), [0, 4, 13, 21], True),
        ("no keyframe inside keeps click", [("c", 5, 12)], S(8), (0, S(30)), [0, 4, 13, 21], True),
        ("snap disabled ignores keyframes", [("c", 10, 20)], S(18), (0, S(30)), [0, 4, 13, 21], False),
        ("keyframe farther than tolerance", [], S(30), (0, S(100)), [0, 60], True),
        ("overlapping clips split together", [("a", 0, 40), ("b", 20, 60)], S(30), region, [], False),
        ("minimum remainder at start", [], r.MIN_CLIP, (0, S(10)), [], False),
        ("just under minimum at start", [], r.MIN_CLIP - 1, (0, S(10)), [], False),
        ("minimum remainder at end", [], S(10) - r.MIN_CLIP, (0, S(10)), [], False),
        ("tiny region", [], r.milliseconds(40), (0, S(0.08)), [], False),
        ("empty region", [], 0, (0, 0), [], False),
        ("time at int64 max", [], MAX, (0, S(10)), [], False),
        ("extreme clip range", [("x", None, None)], S(5), (0, S(10)), [], False),
    ]
    for name, raw_clips, at, reg, keyframes, snap in scenarios:
        clips = [r.Clip(cid, MIN if a is None else S(a), MAX if b is None else S(b)) for cid, a, b in raw_clips]
        kf = [S(k) for k in keyframes]
        plan = r.plan_cut(clips, at, reg, kf, snap)
        expected = None
        if plan is not None:
            state = r.EditState()
            for clip in clips:
                state.add(clip)
            state.apply_cut(plan)
            expected = {"at": plan["at"], "low": plan["low"], "high": plan["high"], "targets": plan["targets"],
                        "base": list(plan["base"]) if plan["base"] else None,
                        "clips_after": [{"start": c.start, "end": c.end, "from": c.id if not c.id.startswith("new") else None}
                                        for c in state.clips]}
        cases.append({"name": name, "clips": clips_json(clips), "at": at, "region": list(reg), "keyframes": kf,
                      "snap": snap, "expected": expected})
    # 連続カット（全体から 30 → 10 → 50）
    state = r.EditState()
    steps = []
    for at in [30, 10, 50]:
        plan = r.plan_cut(state.clips, S(at), (0, S(60)))
        state.apply_cut(plan)
        steps.append({"at": S(at), "ranges_after": [[c.start, c.end] for c in state.clips]})
    cases.append({"name": "continuous cutting from whole video", "sequence": steps, "region": [0, S(60)]})
    return cases


def snapping_cases() -> list:
    kf = [S(0), S(4), S(13), S(21)]
    cases = []
    for t, tol, low, high in [(S(18), None, None, None), (S(17), None, None, None), (S(18), S(5), S(10), S(20)),
                              (S(8.5), None, None, None), (S(30), S(5), None, None), (S(-1), None, None, None),
                              (S(5), None, S(5), S(12)), (S(5), None, S(14), S(20))]:
        cases.append({"keyframes": kf, "time": t, "tolerance": tol, "low": low, "high": high,
                      "expected": r.nearest_keyframe(kf, t, tol, low, high)})
    cases.append({"keyframes": [], "time": S(1), "tolerance": None, "low": None, "high": None, "expected": None})
    return cases


def clamp_cases() -> list:
    cases = []
    scenarios = [
        ("trims and drops", [(-5, 3), (8, 20), (12, 15), (9.98, 11), (4, 5)], -1, 99, 10),
        ("unknown duration does nothing", [(0, 100)], None, None, 0),
        ("nothing to change", [(0, 1), (2, 3)], 0.5, 2.5, 10),
        ("exactly minimum remains", [(9.95, 12)], None, None, 10),
    ]
    for name, ranges, in_point, out_point, duration in scenarios:
        state = r.EditState()
        for a, b in ranges:
            state.add(r.Clip(state.new_id(), S(a), S(b)))
        state.in_point = None if in_point is None else S(in_point)
        state.out_point = None if out_point is None else S(out_point)
        before = [[c.start, c.end] for c in state.clips]
        removed, trimmed = state.clamp(S(duration))
        cases.append({"name": name, "clips": before, "in_point": None if in_point is None else S(in_point),
                      "out_point": None if out_point is None else S(out_point), "duration": S(duration),
                      "expected": {"clips": [[c.start, c.end] for c in state.clips], "removed": removed,
                                   "trimmed": trimmed, "in_point": state.in_point, "out_point": state.out_point}})
    return cases


def timeline_cases() -> list:
    cases = []
    for durations, start, end in [([S(10)], S(2), S(5)), ([S(10), S(10)], S(8), S(14)), ([S(10), S(10), S(10)], S(5), S(25)),
                                  ([S(10), 0, S(10)], S(9), S(11)), ([S(10), S(10)], S(10), S(10)),
                                  ([S(10), S(10)], S(10) - 10, S(10) + 10), ([S(10)], S(12), S(15)), ([], 0, S(1))]:
        cases.append({"durations": durations, "start": start, "end": end, "expected": r.source_ranges(durations, start, end)})
    return cases


def export_cases() -> list:
    cases = []
    kf = [S(0), S(2), S(4)]
    settings_list = [
        {}, {"cut_accuracy": "exact"}, {"stream_copy": False}, {"audio_mode": "audio_wav"}, {"audio_mode": "audio_mp3"},
        {"video_preset": "gif"}, {"video_preset": "p720"}, {"crop": [0.1, 0.1, 0.5, 0.5]},
        {"audio_mode": "audio_aac", "crop": [0.1, 0.1, 0.5, 0.5]},
    ]
    for settings in settings_list:
        for start, end in [(S(2), S(3)), (S(2.5), S(3.5)), (0, S(1))]:
            cases.append({"op": "segment", "start": start, "end": end, "keyframes": kf, "settings": settings,
                          "capability": None, "expected": r.decide_segment(start, end, kf, settings, None)})
    cases.append({"op": "segment", "start": S(1), "end": S(2), "keyframes": [], "settings": {}, "capability": None,
                  "expected": r.decide_segment(S(1), S(2), [], {}, None)})
    cases.append({"op": "segment", "start": 0, "end": S(2), "keyframes": [], "settings": {}, "capability": None,
                  "expected": r.decide_segment(0, S(2), [], {}, None)})
    cases.append({"op": "segment", "start": S(2), "end": S(3), "keyframes": kf, "settings": {},
                  "capability": "container_incompatible",
                  "expected": r.decide_segment(S(2), S(3), kf, {}, "container_incompatible")})
    for segments in [[(S(2), S(3), kf), (S(4.5), S(5), kf)], [(S(2.25), S(3), kf), (S(4.5), S(5), kf)],
                     [(S(2), S(3), kf), (S(1), S(2), [])]]:
        cases.append({"op": "output", "segments": [{"start": s, "end": e, "keyframes": k} for s, e, k in segments],
                      "settings": {}, "capability": None, "expected": r.decide_output(segments, {}, None)})
    for crop, w, h in [((0.1, 0.1, 0.5, 0.5), 1920, 1080), ((0, 0, 1, 1), 1920, 1080), ((0.999, 0.999, 0.001, 0.001), 1920, 1080),
                       ((0.1, 0.2, 0.3, 0.4), 1, 1), ((0.25, 0.25, 0.5, 0.5), 0, 1080), ((0.3333, 0.3333, 0.3333, 0.3333), 1279, 719)]:
        cases.append({"op": "pixel_rect", "crop": list(crop), "width": w, "height": h, "expected": r.pixel_rect(crop, w, h)})
    for settings, ext in [({}, ".MOV"), ({}, "mp4"), ({}, ""), ({"container": "webm"}, ".mp4"), ({"video_preset": "gif"}, ".mp4"),
                          ({"audio_mode": "audio_aac"}, ".mov"), ({"audio_mode": "audio_wav", "video_preset": "gif"}, ".mp4")]:
        cases.append({"op": "output_extension", "settings": settings, "source_extension": ext,
                      "expected": r.output_extension(settings, ext)})
    return cases


def project_cases() -> list:
    raw_cases = [
        ("python version project (format 1)",
         {"app": "Split", "format": 1, "app_version": "1.0.0", "saved_at": "2026-09-16T14:30:00",
          "edit": {"in_point": 1.5, "out_point": None, "position": 2.0,
                   "clips": [{"start": 0.0, "end": 1.0, "name": "x", "note": "", "seq": 1},
                             {"start": 2.0, "end": 3.0, "name": "", "note": "m", "seq": 2, "enabled": False}]},
          "export": {"output_dir": "", "container": ".mov", "audio_mode": "映像のみ（無音）", "video_preset": "480p (SD)",
                     "stream_copy": False, "snap_keyframes": False, "name_template": "", "merge_clips": True,
                     "crop": [0.1, 0.1, 0.5, 0.5]},
          "view": {"mode": "複数一括", "show_waveform": False, "loop": False}}),
        ("native project (format 2) prefers flicks",
         {"format": 2, "edit": {"position": 1.25, "position_flicks": S(1.25), "in_point": 1, "in_flicks": S(1),
                                "clips": [{"start": 0.0334, "end": 3.0, "start_flicks": r.from_value(1001, 30000),
                                           "end_flicks": S(3), "name": "a", "note": "n", "seq": 1, "enabled": True}]},
          "export": {"audio_mode": "音声のみ（WAV）", "cut_accuracy": "正確さ優先（必要なら再エンコード）", "codec": "HEVC (H.265)"},
          "view": {"mode": "単一", "loop": True}}),
        ("empty object", {}),
        ("format as string", {"format": "2"}),
        ("newer format", {"format": 9}),
        ("format 3", {"format": 3}),
        ("format huge", {"format": 1e300}),
        ("format negative", {"format": -1}),
        ("format null", {"format": None}),
        ("format fractional", {"format": 1.5}),
        ("top-level array", [1, 2]),
        ("top-level string", "text"),
        ("extreme times are ignored",
         {"format": 2, "edit": {"position_flicks": MIN, "in_flicks": MAX,
                                "clips": [{"start_flicks": MIN, "end_flicks": MAX}, {"start": 1e300, "end": 2e300},
                                          {"start": -5, "end": 3}, {"start_flicks": True, "end_flicks": False, "start": 1, "end": 2}]}}),
        ("huge sequence numbers",
         {"format": 2, "edit": {"clips": [{"start": 0, "end": 1, "seq": MAX}, {"start": 1, "end": 2, "seq": -4},
                                          {"start": 2, "end": 3, "seq": 1e300}, {"start": 3, "end": 4, "seq": "7"}]}}),
        ("reversed clip range is normalized", {"format": 2, "edit": {"clips": [{"start": 5, "end": 2}]}}),
        ("clip without end is skipped", {"format": 2, "edit": {"clips": [{"start": 1}, "not a clip", 3, {"end": 2}]}}),
        ("seconds as string", {"format": 2, "edit": {"clips": [{"start": "1.5", "end": "2.5"}]}}),
        ("unknown enum values fall back",
         {"format": 2, "export": {"container": ".avi", "audio_mode": "both", "video_preset": 720, "codec": "h264"},
          "view": {"mode": "batch"}, "edit": {"clips": [{"start": 0, "end": 1}]}}),
        ("invalid crop is dropped", {"format": 2, "export": {"crop": [1e300, 0, 0.5, 0.5]}}),
        ("crop overflowing the frame is dropped", {"format": 2, "export": {"crop": [0.6, 0, 0.6, 0.5]}}),
        ("crop with zero area is dropped", {"format": 2, "export": {"crop": [0, 0, 0, 0.5]}}),
        ("crop full frame is kept", {"format": 2, "export": {"crop": [0, 0, 1, 1]}}),
        ("crop with wrong count is dropped", {"format": 2, "export": {"crop": [0.1, 0.1, 0.5]}}),
        ("long template falls back", {"format": 2, "export": {"name_template": "x" * 1025}}),
        ("template at limit is kept", {"format": 2, "export": {"name_template": "x" * 1024}}),
        ("long name and note are truncated",
         {"format": 2, "edit": {"clips": [{"start": 0, "end": 1, "name": "あ" * 1500, "note": "い" * 1001}]}}),
        ("non-string name is empty", {"format": 2, "edit": {"clips": [{"start": 0, "end": 1, "name": 5, "note": None}]}}),
        ("wrong container types are ignored", {"format": 2, "edit": [], "export": "x", "view": 3}),
    ]
    cases = []
    for name, payload in raw_cases:
        try:
            expected = {"ok": r.decode_project(payload)}
        except r.ProjectError as error:
            expected = {"error": error.code}
        cases.append({"name": name, "json": payload, "expected": expected})
    return cases


FILES = {
    "mediatime.json": ("MediaTime の変換と演算（あふれは上限・下限に止める）", "§1", mediatime_cases),
    "framerate.json": ("FrameRate（fps の復元・フレーム番号）", "§1.3", framerate_cases),
    "timecode.json": ("Timecode の整形と解析", "§2", timecode_cases),
    "filename.json": ("出力ファイル名の整形・衝突の判定・連番", "§3", filename_cases),
    "nametemplate.json": ("ファイル名テンプレート", "§4", template_cases),
    "cut.json": ("カット計画とカットの適用", "§5.2", cut_cases),
    "snapping.json": ("最寄りのキーフレーム", "§5.3", snapping_cases),
    "clamp.json": ("読み込んだ編集状態を動画の長さに収める", "§5.4", clamp_cases),
    "timeline.json": ("連結タイムラインから元ファイルの区間への割り戻し", "§6.1", timeline_cases),
    "export.json": ("書き出し方式の判定・切り抜き・拡張子", "§6.2", export_cases),
    "project.json": ("プロジェクトファイル（.splitproj）の読み込み", "§7", project_cases),
}


def render_file(title: str, section: str, cases: list) -> str:
    document = {
        "schema": 1,
        "title": title,
        "spec": f"spec/SPEC-CORE.md {section}",
        "generated_by": "spec/tools/gen_vectors.py",
        "units": "時刻はすべて flicks（1 秒 = 705600000）の整数",
        "cases": cases,
    }
    return json.dumps(document, ensure_ascii=False, indent=1, allow_nan=False) + "\n"


def main() -> int:
    known_checks()
    check = "--check" in sys.argv
    os.makedirs(OUT, exist_ok=True)
    stale = []
    total = 0
    for filename, (title, section, build) in FILES.items():
        cases = build()
        total += len(cases)
        text = render_file(title, section, cases)
        path = os.path.join(OUT, filename)
        if check:
            current = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
            if current.replace("\r\n", "\n") != text:
                stale.append(filename)
        else:
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
    if check and stale:
        print("stale:", ", ".join(stale))
        return 1
    print(f"{'checked' if check else 'wrote'} {len(FILES)} files, {total} cases")
    return 0


if __name__ == "__main__":
    sys.exit(main())
