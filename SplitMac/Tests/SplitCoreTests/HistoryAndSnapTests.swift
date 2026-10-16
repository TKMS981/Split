import Foundation
import Testing
@testable import SplitCore

@Suite("Undo / Redo")
struct EditHistoryTests {
    @Test func undoRedoRoundTrip() {
        var session = EditSession()
        session.perform("追加") { $0.add(clip(0, 10, "a")) }
        session.perform("カット") { state in
            let plan = CutPlanner.plan(clips: state.clips, at: s(4), region: TimeRange(seconds: 0, 10))!
            state.applyCut(plan)
        }
        #expect(spans(session.state.clips) == [[0, 4], [4, 10]])
        #expect(session.history.undoLabel == "カット")

        let undone = session.undo()
        #expect(undone == "カット")
        #expect(spans(session.state.clips) == [[0, 10]])
        #expect(session.history.redoLabel == "カット")
        let redone = session.redo()
        #expect(redone == "カット")
        #expect(spans(session.state.clips) == [[0, 4], [4, 10]])
    }

    @Test func undoWorksEvenAfterOtherEdits() {
        // 旧版はカットの後にリストを変えると取り消せなかった。新版はすべて戻せる
        var session = EditSession()
        session.perform("追加") { $0.add(clip(0, 10, "a")) }
        session.perform("カット") { $0.split(at: 0, time: s(5)) }
        session.perform("名前の変更") { $0.rename($0.clips[1].id, to: "tail") }
        session.perform("削除") { $0.remove(at: 0) }
        #expect(session.state.clips.map(\.name) == ["tail"])
        session.undo(); session.undo(); session.undo()
        #expect(spans(session.state.clips) == [[0, 10]])
        #expect(session.state.clips[0].name == "a")
    }

    @Test func noChangeIsNotRecorded() {
        var session = EditSession()
        session.perform("何もしない") { _ in }
        session.perform("範囲外の分割") { $0.split(at: 3, time: s(1)) }
        #expect(!session.history.canUndo)
    }

    @Test func newEditClearsRedo() {
        var session = EditSession()
        session.perform("追加") { $0.add(clip(0, 1)) }
        session.undo()
        #expect(session.history.canRedo)
        session.perform("追加") { $0.add(clip(1, 2)) }
        #expect(!session.history.canRedo)
    }

    @Test func limitDropsOldest() {
        var session = EditSession(historyLimit: 3)
        for index in 0..<5 { session.perform("追加 \(index)") { $0.add(clip(Double(index), Double(index) + 1)) } }
        var undone = 0
        while session.undo() != nil { undone += 1 }
        #expect(undone == 3)
        #expect(session.state.count == 2)
    }

    @Test func sequenceCounterIsRestored() {
        var session = EditSession()
        session.perform("追加") { $0.add(clip(0, 10)) }
        session.perform("カット") { $0.split(at: 0, time: s(4)) }
        session.undo()
        session.perform("追加") { $0.add(clip(20, 30)) }
        #expect(session.state.clips.map(\.seq) == [1, 2])   // 通し番号も戻る
    }
}

@Suite("吸着")
struct SnappingTests {
    let keys = [s(0), s(2), s(4), s(6), s(8)]

    @Test func nearestKeyframeBounds() {
        #expect(Snapping.nearestKeyframe(keys, to: s(5.1)) == s(6))
        #expect(Snapping.nearestKeyframe(keys, to: s(5.1), low: s(0), high: s(5)) == s(4))
        #expect(Snapping.nearestKeyframe(keys, to: s(1), low: s(3)) == s(4))
        #expect(Snapping.nearestKeyframe(keys, to: s(1), low: s(3), high: s(3.5)) == nil)
        #expect(Snapping.nearestKeyframe(keys, to: s(5.1), tolerance: s(0.5), low: s(0), high: s(5)) == nil)
        #expect(Snapping.nearestKeyframe([], to: s(1)) == nil)
        // 等距離なら後ろ側（旧版と同じ）
        #expect(Snapping.nearestKeyframe(keys, to: s(3)) == s(4))
    }

    @Test func snapToKeyframeRespectsSwitchAndTolerance() {
        #expect(Snapping.snapToKeyframe(s(2.9), keyframes: keys, enabled: true) == s(2))
        #expect(Snapping.snapToKeyframe(s(2.9), keyframes: keys, enabled: false) == s(2.9))
        #expect(Snapping.snapToKeyframe(s(20), keyframes: keys, enabled: true) == s(20))  // 5 秒より遠い
    }

    @Test func sortedSlices() {
        #expect(SortedTimes.slice(keys, from: s(2), to: s(6)) == 1..<4)
        #expect(SortedTimes.slice(keys, from: s(9), to: s(10)).isEmpty)
        #expect(SortedTimes.atOrBefore(keys, s(5)) == s(4))
        #expect(SortedTimes.atOrBefore(keys, s(4)) == s(4))
        #expect(SortedTimes.atOrBefore([s(1)], s(0.5)) == nil)
    }
}

@Suite("シーン")
struct SceneTests {
    @Test func mergeDropsNearDuplicatesAndEdges() {
        let merged = SceneNavigation.merge([s(0.2), s(5), s(5.3), s(10), s(29.9)], duration: s(30))
        #expect(merged == [s(5), s(10)])
    }

    @Test func bounds() {
        let scenes = [s(5), s(10)]
        #expect(SceneNavigation.bounds(scenes, at: s(7), duration: s(30)) == TimeRange(seconds: 5, 10))
        #expect(SceneNavigation.bounds(scenes, at: s(5), duration: s(30)) == TimeRange(seconds: 5, 10))
        #expect(SceneNavigation.bounds(scenes, at: s(1), duration: s(30)) == TimeRange(seconds: 0, 5))
        #expect(SceneNavigation.bounds(scenes, at: s(20), duration: s(30)) == TimeRange(seconds: 10, 30))
    }

    @Test func adjacent() {
        let scenes = [s(5), s(10)]
        #expect(SceneNavigation.adjacent(scenes, from: s(1), direction: 1) == s(5))
        #expect(SceneNavigation.adjacent(scenes, from: s(5), direction: 1) == s(10))
        #expect(SceneNavigation.adjacent(scenes, from: s(10), direction: 1) == nil)
        // 先頭ちょうどで押し続けても 1 つ前へ戻れる
        #expect(SceneNavigation.adjacent(scenes, from: s(10), direction: -1) == s(5))
        #expect(SceneNavigation.adjacent(scenes, from: s(5.1), direction: -1) == s(0))
        #expect(SceneNavigation.adjacent(scenes, from: s(0.1), direction: -1) == nil)
    }

    @Test func rangesCoverWholeDuration() {
        let ranges = SceneNavigation.ranges([s(5), s(10)], duration: s(30))
        #expect(ranges == [TimeRange(seconds: 0, 5), TimeRange(seconds: 5, 10), TimeRange(seconds: 10, 30)])
    }
}
