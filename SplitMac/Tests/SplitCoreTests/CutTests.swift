import Foundation
import Testing
@testable import SplitCore

func s(_ value: Double) -> MediaTime { .seconds(value) }
func clip(_ start: Double, _ end: Double, _ name: String = "", _ note: String = "") -> Clip {
    Clip(range: TimeRange(seconds: start, end), name: name, note: note)
}
func spans(_ clips: [Clip]) -> [[Double]] { clips.map { [$0.start.seconds, $0.end.seconds] } }

private let minDuration = EditConstants.minClipDuration

@Suite("クリップの分割")
struct SplitTests {
    @Test func splitKeepsNameNoteAndCheck() {
        var state = EditState(clips: [Clip(range: TimeRange(seconds: 2, 10), name: "intro", note: "memo", enabled: false)])
        let originalID = state.clips[0].id
        let result1 = state.split(at: 0, time: s(4))
        #expect(result1 != nil)
        #expect(spans(state.clips) == [[2, 4], [4, 10]])
        #expect(state.clips.map(\.name) == ["intro", "intro"])
        #expect(state.clips.map(\.note) == ["memo", "memo"])
        #expect(state.clips.map(\.enabled) == [false, false])
        #expect(state.clips[0].id == originalID)          // 前半は元の項目
        #expect(state.clips[1].id != originalID)
    }

    @Test func refusesTinyPiecesAndOutside() {
        var state = EditState(clips: [clip(0, 10)])
        let result2 = state.split(at: 0, time: minDuration / 2)
        #expect(result2 == nil)
        let result3 = state.split(at: 0, time: s(10) - minDuration / 2)
        #expect(result3 == nil)
        let result4 = state.split(at: 0, time: s(12))
        #expect(result4 == nil)
        let result5 = state.split(at: 5, time: s(1))
        #expect(result5 == nil)
        #expect(state.count == 1)
    }

    @Test func insertsAfterAndNumbersTail() {
        var state = EditState(clips: [clip(0, 5), clip(5, 10)])
        let result6 = state.split(at: 0, time: s(2))
        #expect(result6! == (0, 1))
        #expect(spans(state.clips) == [[0, 2], [2, 5], [5, 10]])
        #expect(state.clips.map(\.seq) == [1, 3, 2])     // 前半は元の番号
    }
}

@Suite("カット計画")
struct PlanCutTests {
    let whole = TimeRange(seconds: 0, 100)

    @Test func emptyListSplitsRegion() throws {
        let plan = try #require(CutPlanner.plan(clips: [], at: s(30), region: TimeRange(seconds: 10, 60)))
        #expect(plan.at == s(30) && plan.low == s(10) && plan.high == s(60))
        #expect(plan.targets.isEmpty)
        #expect(plan.base == TimeRange(seconds: 10, 60))
        #expect(CutPlanner.plan(clips: [], at: s(5), region: TimeRange(seconds: 10, 60)) == nil)
    }

    @Test func registeredClipIsSplitInPlace() throws {
        let clips = [clip(0, 10), clip(10, 20)]
        let plan = try #require(CutPlanner.plan(clips: clips, at: s(14), region: whole))
        #expect(plan.targets == [clips[1].id])
        #expect(plan.base == nil)
        #expect(plan.low == s(10) && plan.high == s(20))
    }

    @Test func gapIsBoundedByNeighbours() {
        let clips = [clip(10, 20), clip(50, 60)]
        #expect(CutPlanner.plan(clips: clips, at: s(30), region: whole)?.base == TimeRange(seconds: 20, 50))
        #expect(CutPlanner.plan(clips: clips, at: s(80), region: whole)?.base == TimeRange(seconds: 60, 100))
    }

    @Test func edgesCannotBeCut() {
        let clips = [clip(0, 10), clip(10, 20)]
        #expect(CutPlanner.plan(clips: clips, at: s(10), region: TimeRange(seconds: 0, 20)) == nil)
        #expect(CutPlanner.plan(clips: clips, at: s(10) + minDuration / 2, region: TimeRange(seconds: 0, 20)) == nil)
    }

    @Test func snapStaysInsideTheTarget() throws {
        let keyframes = [s(0), s(4), s(13), s(21)]
        var calls: [(MediaTime, MediaTime)] = []
        let snap: CutSnapper = { time, low, high in
            calls.append((low, high))
            return Snapping.nearestKeyframe(keyframes, to: time, tolerance: s(5), low: low, high: high) ?? time
        }
        // 18 秒の最寄りは 21 秒だが、クリップの外なので 13 秒へ寄る
        let plan = try #require(CutPlanner.plan(clips: [clip(10, 20)], at: s(18), region: TimeRange(seconds: 0, 30), snap: snap))
        #expect(plan.at == s(13))
        #expect(plan.snapped)
        #expect(calls.last!.0 == s(10) + minDuration)
        #expect(calls.last!.1 == s(20) - minDuration)
        // 範囲の中にキーフレームが無ければクリックした位置のまま
        let plain = try #require(CutPlanner.plan(clips: [clip(5, 12)], at: s(8), region: TimeRange(seconds: 0, 30), snap: snap))
        #expect(plain.at == s(8))
        #expect(!plain.snapped)
    }

    @Test func snapRescuesClickNearEdge() {
        let plan = CutPlanner.plan(clips: [clip(10, 20)], at: s(10.01), region: TimeRange(seconds: 0, 30),
                                   snap: { _, _, _ in s(12) })
        #expect(plan?.at == s(12))
    }

    @Test func snapperFromKeyframes() {
        let snapper = Snapping.cutSnapper(keyframes: [s(0), s(4), s(13), s(21)], enabled: true)
        #expect(snapper != nil)
        #expect(Snapping.cutSnapper(keyframes: [s(1)], enabled: false) == nil)
        #expect(Snapping.cutSnapper(keyframes: [], enabled: true) == nil)
    }
}

@Suite("カットの適用")
struct ApplyCutTests {
    @Test func continuousCuttingFromWholeVideo() throws {
        var state = EditState()
        for at in [30.0, 10.0, 50.0] {
            let plan = try #require(CutPlanner.plan(clips: state.clips, at: s(at), region: TimeRange(seconds: 0, 60)))
            let result7 = state.applyCut(plan)
            #expect(result7.count == 2)
        }
        state.sort(by: .time)
        #expect(spans(state.clips) == [[0, 10], [10, 30], [30, 50], [50, 60]])
    }

    @Test func overlappingClipsAreAllSplit() throws {
        var state = EditState(clips: [clip(0, 10), clip(20, 30), clip(22, 28)])
        let plan = try #require(CutPlanner.plan(clips: state.clips, at: s(25), region: TimeRange(seconds: 0, 30)))
        #expect(plan.targets == [state.clips[1].id, state.clips[2].id])
        let made = state.applyCut(plan)
        #expect(spans(state.clips) == [[0, 10], [20, 25], [25, 30], [22, 25], [25, 28]])
        #expect(made == [1, 2, 3, 4])
    }

    @Test func staleBasePlanDoesNothing() {
        var state = EditState()
        let plan = CutPlan(at: s(0.01), raw: s(0.01), low: s(0), high: s(10), targets: [], base: TimeRange(seconds: 0, 10))
        let result8 = state.applyCut(plan)
        #expect(result8.isEmpty)
        #expect(state.count == 0)
    }
}

@Suite("編集状態")
struct EditStateTests {
    @Test func addAssignsSequenceAndKeepsGivenSeq() {
        var state = EditState()
        state.add(clip(0, 1))
        state.add(Clip(range: TimeRange(seconds: 1, 2), seq: 10))
        state.add(clip(2, 3))
        #expect(state.clips.map(\.seq) == [1, 10, 11])
    }

    @Test func sortModes() {
        var state = EditState()
        state.add(clip(5, 6, "b"))
        state.add(clip(1, 2, ""))
        state.add(clip(3, 4, "A"))
        state.sort(by: .name)
        #expect(state.clips.map(\.name) == ["A", "b", ""])   // 名前なしは後ろ
        state.sort(by: .time)
        #expect(state.clips.map { $0.start.seconds } == [1, 3, 5])
        state.sort(by: .added)
        #expect(state.clips.map(\.seq) == [1, 2, 3])
    }

    @Test func moveAndRemove() {
        var state = EditState(clips: [clip(0, 1, "a"), clip(1, 2, "b"), clip(2, 3, "c")])
        let result9 = state.move(at: 0, by: 1)
        #expect(result9 == 1)
        #expect(state.clips.map(\.name) == ["b", "a", "c"])
        let result10 = state.move(at: 0, by: -1)
        #expect(result10 == 0)                 // 端は動かない
        state.move(fromOffsets: IndexSet([2]), toOffset: 0)
        #expect(state.clips.map(\.name) == ["c", "b", "a"])
        state.remove([state.clips[1].id])
        #expect(state.clips.map(\.name) == ["c", "a"])
    }

    @Test func enabledFlags() {
        var state = EditState(clips: [clip(0, 1), clip(1, 3), clip(3, 6)])
        let result11 = state.setEnabled(state.clips[1].id, false)
        #expect(result11)
        let result12 = state.setEnabled(state.clips[1].id, false)
        #expect(!result12)     // 変化なし
        #expect(state.enabledCount == 2)
        #expect(state.enabledDuration == s(4))
        let result13 = state.setAllEnabled(false)
        #expect(result13 == 2)
        let result14 = state.setAllEnabled(true)
        #expect(result14 == 3)
    }

    @Test func renameAllCountsChanges() {
        var state = EditState(clips: [clip(0, 1, "x"), clip(1, 2)])
        let changed = state.renameAll { index, _ in "part_\(index)" }
        #expect(changed == 2)
        #expect(state.clips.map(\.name) == ["part_1", "part_2"])
        let result15 = state.renameAll { index, _ in "part_\(index)" }
        #expect(result15 == 0)
    }

    @Test func inOutRangeIsNormalized() {
        var state = EditState()
        #expect(state.inOutRange == nil)
        state.inPoint = s(9)
        state.outPoint = s(3)
        #expect(state.inOutRange == TimeRange(seconds: 3, 9))
    }
}
