import Foundation

/// 半開区間 [start, end) の時間範囲。
public struct TimeRange: Hashable, Sendable, Codable {
    public var start: MediaTime
    public var end: MediaTime

    /// start > end のときは入れ替える（旧版 `Clip.normalized` と同じ扱い）。
    public init(start: MediaTime, end: MediaTime) {
        if start <= end {
            self.start = start
            self.end = end
        } else {
            self.start = end
            self.end = start
        }
    }

    public init(seconds start: Double, _ end: Double) {
        self.init(start: MediaTime(seconds: start), end: MediaTime(seconds: end))
    }

    public static let empty = TimeRange(start: .zero, end: .zero)

    public var duration: MediaTime { end - start }
    public var isEmpty: Bool { end <= start }

    /// 端を含まない内側に t があるか（カット対象の判定に使う）。
    public func containsStrictly(_ time: MediaTime) -> Bool { start < time && time < end }

    /// [start, end) に t があるか。
    public func contains(_ time: MediaTime) -> Bool { start <= time && time < end }

    public func intersection(_ other: TimeRange) -> TimeRange? {
        let low = max(start, other.start)
        let high = min(end, other.end)
        return low < high ? TimeRange(start: low, end: high) : nil
    }

    public func overlaps(_ other: TimeRange) -> Bool { intersection(other) != nil }

    public func clamped(to bounds: TimeRange) -> TimeRange {
        TimeRange(start: start.clamped(bounds.start, bounds.end), end: end.clamped(bounds.start, bounds.end))
    }

    public func offset(by delta: MediaTime) -> TimeRange {
        TimeRange(start: start + delta, end: end + delta)
    }
}

extension TimeRange: CustomStringConvertible {
    public var description: String { "\(Timecode.format(start)) – \(Timecode.format(end))" }
}
