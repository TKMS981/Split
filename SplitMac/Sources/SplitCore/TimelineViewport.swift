import Foundation

/// タイムラインの表示範囲（ズーム・パン）と座標変換。
///
/// View は描画だけを担当し、時間 ⇄ x 座標の変換・ズーム・パン・追従・目盛りの刻み選択は
/// ここで決める。x は描画領域の左端を 0 とした座標（View 側で余白を足す）。
public struct TimelineViewport: Hashable, Sendable {
    /// 拡大の限度（表示する最短の範囲）
    public static let minViewSpan = MediaTime.milliseconds(250)
    /// 1 段あたりの倍率（ホイール 1 目盛り）
    public static let zoomStep = 1.25

    public private(set) var duration: MediaTime = .zero
    /// 拡大していないときは 0（全体表示）
    public private(set) var viewStart: MediaTime = .zero
    public private(set) var viewSpan: MediaTime = .zero
    /// 描画領域の幅（ポイント）
    public var width: Double = 1

    public init(duration: MediaTime = .zero, width: Double = 1) {
        self.duration = max(.zero, duration)
        self.width = max(1, width)
    }

    /// 別の動画では全体表示に戻す。
    public mutating func setDuration(_ duration: MediaTime) {
        self.duration = max(.zero, duration)
        viewStart = .zero
        viewSpan = .zero
    }

    public var isZoomed: Bool { viewSpan > .zero && viewSpan < duration }

    public var visibleRange: TimeRange {
        isZoomed ? TimeRange(start: viewStart, end: viewStart + viewSpan) : TimeRange(start: .zero, end: duration)
    }

    public var zoomFactor: Double {
        let span = visibleRange.duration
        return span > .zero ? duration.seconds / span.seconds : 1
    }

    /// 1 ポイントあたりの秒数。
    public var secondsPerPoint: Double { visibleRange.duration.seconds / max(1, width) }

    /// 表示範囲を変える（動画の内側に丸める）。変わったら true。
    @discardableResult
    public mutating func setView(start: MediaTime, span: MediaTime) -> Bool {
        guard duration > .zero else { return false }
        var span = max(min(Self.minViewSpan, duration), min(span, duration))
        var start = start
        if span >= duration {
            start = .zero
            span = .zero
        } else {
            start = start.clamped(.zero, duration - span)
        }
        guard start != viewStart || span != viewSpan else { return false }
        viewStart = start
        viewSpan = span
        return true
    }

    /// factor 倍に拡大する（1 未満で縮小）。anchor の位置を画面上で固定する。
    /// anchor が無ければ playhead（表示範囲内なら）、それも無ければ中央。
    @discardableResult
    public mutating func zoom(by factor: Double, anchor: MediaTime? = nil, playhead: MediaTime? = nil) -> Bool {
        guard duration > .zero, factor > 0, factor.isFinite else { return false }
        let range = visibleRange
        let span = range.duration
        let pivot: MediaTime
        if let anchor { pivot = anchor }
        else if let playhead, range.start <= playhead && playhead <= range.end { pivot = playhead }
        else { pivot = range.start + span / 2 }
        let ratio = span > .zero ? (pivot - range.start).seconds / span.seconds : 0.5
        let newSpan = MediaTime(seconds: span.seconds / factor)
        return setView(start: pivot - MediaTime(seconds: ratio * newSpan.seconds), span: newSpan)
    }

    @discardableResult
    public mutating func zoomToFit() -> Bool { setView(start: .zero, span: duration) }

    /// 表示幅の fraction 倍だけ横へずらす（正で右へ）。
    @discardableResult
    public mutating func pan(by fraction: Double) -> Bool {
        guard isZoomed else { return false }
        return setView(start: viewStart + MediaTime(seconds: viewSpan.seconds * fraction), span: viewSpan)
    }

    /// 再生ヘッドが表示範囲を出たら、少し手前（表示幅の 1 割）から見えるようにめくる。
    @discardableResult
    public mutating func follow(playhead: MediaTime) -> Bool {
        guard isZoomed else { return false }
        let range = visibleRange
        guard playhead < range.start || playhead > range.end else { return false }
        return setView(start: playhead - MediaTime(seconds: viewSpan.seconds * 0.1), span: viewSpan)
    }

    // MARK: - 座標変換

    /// 時刻 → x。表示範囲の外は描画領域の外側の座標になる（丸めない）。
    public func x(for time: MediaTime) -> Double {
        guard duration > .zero else { return 0 }
        let range = visibleRange
        let t = time.clamped(.zero, duration)
        return (t - range.start).seconds / range.duration.seconds * width
    }

    /// x → 時刻（描画領域の内側に丸める）。
    public func time(forX x: Double) -> MediaTime {
        guard duration > .zero else { return .zero }
        let range = visibleRange
        let ratio = min(1, max(0, x / width))
        return range.start + MediaTime(seconds: ratio * range.duration.seconds)
    }

    public func isVisible(_ time: MediaTime) -> Bool {
        let x = x(for: time)
        return -0.5 <= x && x <= width + 0.5
    }

    /// 昇順の時刻列のうち表示範囲に入るもの（二分探索）。
    public func visibleSlice(_ values: [MediaTime]) -> ArraySlice<MediaTime> {
        let range = visibleRange
        return values[SortedTimes.slice(values, from: range.start, to: range.end)]
    }

    /// 表示範囲に入る値を、minGap ポイント未満の間隔なら間引いた x 座標の列にする。
    public func thinnedPositions(_ values: [MediaTime], minGap: Double = 3) -> [Double] {
        var result: [Double] = []
        var last = -minGap
        for value in visibleSlice(values) {
            let x = x(for: value)
            if x - last < minGap { continue }
            result.append(x)
            last = x
        }
        return result
    }

    /// x の近く（tolerance ポイント以内）にある値（シーン線のクリック吸着）。
    public func nearest(_ values: [MediaTime], toX x: Double,
                        tolerance: Double = EditConstants.sceneSnapPixels) -> MediaTime? {
        guard !values.isEmpty, duration > .zero else { return nil }
        let index = SortedTimes.lowerBound(values, time(forX: x))
        var best: (Double, MediaTime)?
        for candidate in values[max(0, index - 1)..<min(values.count, index + 1)] {
            let distance = abs(self.x(for: candidate) - x)
            if distance <= tolerance, best == nil || distance < best!.0 { best = (distance, candidate) }
        }
        return best?.1
    }

    // MARK: - 目盛り

    static let tickSteps: [Double] = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600]
    static let fineTickSteps: [Double] = [0.05, 0.1, 0.25, 0.5]

    public struct Tick: Hashable, Sendable {
        public var time: MediaTime
        public var x: Double
        public var label: String
    }

    /// 目盛り（ラベル同士が minSpacing ポイント以上離れる最小の刻み）。
    /// 全体表示では 1 秒未満の刻みは使わない。
    public func ticks(minSpacing: Double = 78) -> [Tick] {
        guard duration > .zero else { return [] }
        let range = visibleRange
        var step = Self.tickSteps.last!
        for candidate in Self.fineTickSteps + Self.tickSteps {
            if candidate < 1 && !isZoomed { continue }
            if candidate / range.duration.seconds * width >= minSpacing {
                step = candidate
                break
            }
        }
        let fine = step < 1
        let stepTime = MediaTime(seconds: step)
        var index = range.start.flicks / stepTime.flicks
        if stepTime * index < range.start { index += 1 }
        var result: [Tick] = []
        let limit = min(range.end, duration)
        while true {
            let tick = stepTime * index     // 足し算を重ねると誤差が溜まるので毎回掛ける
            if tick > limit { break }
            result.append(Tick(time: tick, x: x(for: tick), label: Timecode.format(tick, withMilliseconds: fine)))
            index += 1
            if result.count > 4096 { break }
        }
        return result
    }
}
