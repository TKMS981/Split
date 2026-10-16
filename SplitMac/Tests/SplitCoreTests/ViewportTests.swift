import Foundation
import Testing
@testable import SplitCore

@Suite("タイムラインの表示範囲")
struct ViewportTests {
    func make(_ duration: Double = 600, width: Double = 1000) -> TimelineViewport {
        TimelineViewport(duration: s(duration), width: width)
    }

    @Test func mappingRoundTripUnderZoom() {
        var viewport = make()
        viewport.setView(start: s(100), span: s(20))
        for seconds in [100.0, 105.5, 119.0] {
            let x = viewport.x(for: s(seconds))
            #expect(abs(viewport.time(forX: x).seconds - seconds) < 1e-6)
        }
        #expect(viewport.x(for: s(100)) == 0)
        #expect(viewport.x(for: s(120)) == 1000)
        #expect(viewport.x(for: s(90)) < 0)        // 表示範囲の外は外側の座標
    }

    @Test func zoomKeepsAnchorInPlace() {
        var viewport = make()
        let anchor = s(300)
        let before = viewport.x(for: anchor)
        viewport.zoom(by: 4, anchor: anchor)
        #expect(abs(viewport.x(for: anchor) - before) < 1e-6)
        #expect(abs(viewport.zoomFactor - 4) < 1e-9)
        viewport.zoom(by: 1 / 4.0, anchor: anchor)
        #expect(!viewport.isZoomed)
    }

    @Test func viewIsClamped() {
        var viewport = make()
        viewport.setView(start: s(-50), span: s(10))
        #expect(viewport.visibleRange == TimeRange(seconds: 0, 10))
        viewport.setView(start: s(595), span: s(10))
        #expect(viewport.visibleRange == TimeRange(seconds: 590, 600))
        viewport.setView(start: s(10), span: s(0.01))
        #expect(viewport.visibleRange.duration == TimelineViewport.minViewSpan)
        viewport.setView(start: s(10), span: s(10_000))
        #expect(!viewport.isZoomed)
    }

    @Test func panAndFollowPlayhead() {
        var viewport = make()
        viewport.setView(start: s(100), span: s(20))
        viewport.pan(by: 0.5)
        #expect(viewport.visibleRange == TimeRange(seconds: 110, 130))
        let flipped = viewport.follow(playhead: s(200))    // 表示範囲の外へ出た: めくる
        #expect(flipped)
        let range = viewport.visibleRange
        #expect(range.start <= s(200) && s(200) <= range.end)
        #expect(range.duration == s(20))
        let moved = viewport.follow(playhead: s(205))      // 内側なら動かない
        #expect(!moved)
    }

    @Test func newDurationResetsZoom() {
        var viewport = make()
        viewport.setView(start: s(10), span: s(5))
        viewport.setDuration(s(90))
        #expect(!viewport.isZoomed)
    }

    @Test func onlyVisibleValuesAreReturnedAndThinned() {
        var viewport = make(width: 100)
        viewport.setView(start: s(100), span: s(10))
        let values = stride(from: 0.0, to: 600, by: 0.5).map(s)
        #expect(viewport.visibleSlice(values).count == 21)
        // 0.5 秒 = 5pt 間隔。最小間隔 3pt なら全部、6pt なら 1 本おきになる
        #expect(viewport.thinnedPositions(values, minGap: 3).count == 21)
        #expect(viewport.thinnedPositions(values, minGap: 6).count == 11)
    }

    @Test func sceneSnapWithinPixels() {
        var viewport = make(width: 1000)
        viewport.setView(start: s(0), span: s(100))   // 10pt / 秒
        let scenes = [s(10), s(50)]
        #expect(viewport.nearest(scenes, toX: 104) == s(10))
        #expect(viewport.nearest(scenes, toX: 107) == nil)
        #expect(viewport.nearest(scenes, toX: 497) == s(50))
    }

    @Test func rulerUsesFineTicksWhenZoomed() {
        var viewport = make(width: 1000)
        let coarse = viewport.ticks()
        #expect(coarse.allSatisfy { !$0.label.contains(".") })
        viewport.setView(start: s(10), span: s(1))
        let fine = viewport.ticks()
        #expect(fine.contains { $0.label.hasSuffix(".100") })
        #expect(fine.first!.time >= s(10))
        // ラベル同士は 78pt 以上離れる
        for (a, b) in zip(fine, fine.dropFirst()) { #expect(b.x - a.x >= 78 - 1e-6) }
    }
}
