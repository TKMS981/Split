import Foundation

/// メディア上の時刻。整数の flicks（1/705,600,000 秒）で持つ。
///
/// 24/25/30/48/50/60/90/120fps、29.97/59.94（1001/30000 系）、44.1k/48k/8kHz の
/// 1 単位がすべて整数になるため、フレーム境界やサンプル境界の比較に誤差許容が要らない。
/// `CMTime(value: flicks, timescale: MediaTime.ticksPerSecond)` と相互に変換できる
/// （timescale は Int32 に収まる）。
public struct MediaTime: Hashable, Comparable, Sendable, Codable {
    public static let ticksPerSecond: Int64 = 705_600_000

    public var flicks: Int64

    @inlinable public init(flicks: Int64) { self.flicks = flicks }

    /// 秒から作る（最も近い flick へ丸める）。NaN と無限大は 0 として扱う。
    public init(seconds: Double) {
        guard seconds.isFinite else { self.flicks = 0; return }
        let value = (seconds * Double(Self.ticksPerSecond)).rounded()
        if value >= Double(Int64.max) { self.flicks = .max }
        else if value <= Double(Int64.min) { self.flicks = .min }
        else { self.flicks = Int64(value) }
    }

    /// value / timescale 秒（CMTime と同じ表現）から作る。
    public init(value: Int64, timescale: Int32) {
        precondition(timescale > 0, "timescale must be positive")
        let (high, low) = value.multipliedFullWidth(by: Self.ticksPerSecond)
        let (quotient, remainder) = Int64(timescale).dividingFullWidth((high, low))
        // 最も近い値へ丸める（0.5 は 0 から遠い方へ）
        let twice = remainder.magnitude * 2
        var result = quotient
        if twice >= UInt64(timescale) { result += value >= 0 ? 1 : -1 }
        self.flicks = result
    }

    public static let zero = MediaTime(flicks: 0)

    public var seconds: Double { Double(flicks) / Double(Self.ticksPerSecond) }

    /// timescale 単位の値へ変換する（CMTime 用）。
    public func value(timescale: Int32) -> Int64 {
        let (high, low) = flicks.multipliedFullWidth(by: Int64(timescale))
        let (quotient, remainder) = Self.ticksPerSecond.dividingFullWidth((high, low))
        var result = quotient
        if remainder.magnitude * 2 >= UInt64(Self.ticksPerSecond) { result += flicks >= 0 ? 1 : -1 }
        return result
    }

    public static func < (lhs: MediaTime, rhs: MediaTime) -> Bool { lhs.flicks < rhs.flicks }
    public static func + (lhs: MediaTime, rhs: MediaTime) -> MediaTime { MediaTime(flicks: lhs.flicks + rhs.flicks) }
    public static func - (lhs: MediaTime, rhs: MediaTime) -> MediaTime { MediaTime(flicks: lhs.flicks - rhs.flicks) }
    public static func += (lhs: inout MediaTime, rhs: MediaTime) { lhs.flicks += rhs.flicks }
    public static func -= (lhs: inout MediaTime, rhs: MediaTime) { lhs.flicks -= rhs.flicks }
    public static prefix func - (value: MediaTime) -> MediaTime { MediaTime(flicks: -value.flicks) }
    public static func * (lhs: MediaTime, rhs: Int64) -> MediaTime { MediaTime(flicks: lhs.flicks * rhs) }
    public static func / (lhs: MediaTime, rhs: Int64) -> MediaTime { MediaTime(flicks: lhs.flicks / rhs) }

    public var magnitude: MediaTime { MediaTime(flicks: flicks.magnitude > UInt64(Int64.max) ? .max : Int64(flicks.magnitude)) }

    public func clamped(_ low: MediaTime, _ high: MediaTime) -> MediaTime {
        Swift.max(low, Swift.min(self, high))
    }

    // 旧 Python 版や UI とのやり取りは秒で行うため、JSON では整数の flicks をそのまま出す
    public init(from decoder: Decoder) throws {
        self.flicks = try decoder.singleValueContainer().decode(Int64.self)
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        try container.encode(flicks)
    }
}

extension MediaTime: CustomStringConvertible {
    public var description: String { Timecode.format(self) }
}

public extension MediaTime {
    static func seconds(_ value: Double) -> MediaTime { MediaTime(seconds: value) }
    static func milliseconds(_ value: Int64) -> MediaTime { MediaTime(flicks: value * (ticksPerSecond / 1000)) }
    static func microseconds(_ value: Int64) -> MediaTime { MediaTime(flicks: value * ticksPerSecond / 1_000_000) }
}

/// 有理数のフレームレート（例: 30000/1001）。
public struct FrameRate: Hashable, Sendable, Codable {
    public var numerator: Int64
    public var denominator: Int64

    public init(_ numerator: Int64, _ denominator: Int64 = 1) {
        precondition(numerator > 0 && denominator > 0)
        self.numerator = numerator
        self.denominator = denominator
    }

    /// 浮動小数の fps から、よく使われる NTSC 系の値を正確に復元する。
    public init?(approximately fps: Double) {
        guard fps.isFinite, fps > 0 else { return nil }
        for base in [24.0, 30.0, 48.0, 60.0, 120.0, 240.0] {
            let ntsc = base * 1000 / 1001
            if abs(fps - ntsc) < 0.005 {
                self.init(Int64(base * 1000), 1001)
                return
            }
        }
        let rounded = fps.rounded()
        if abs(fps - rounded) < 0.001 {
            self.init(Int64(rounded))
        } else {
            self.init(Int64((fps * 1000).rounded()), 1000)
        }
    }

    public var fps: Double { Double(numerator) / Double(denominator) }

    /// 1 フレームの長さ。flicks で割り切れない場合は最も近い値。
    public var frameDuration: MediaTime {
        MediaTime(flicks: (MediaTime.ticksPerSecond * denominator + numerator / 2) / numerator)
    }

    /// t を含むフレームの番号（0 始まり）。
    public func frameIndex(at time: MediaTime) -> Int64 {
        // floor(t * num / (den * ticks))
        let (high, low) = time.flicks.multipliedFullWidth(by: numerator)
        let divisor = denominator * MediaTime.ticksPerSecond
        let (quotient, remainder) = divisor.dividingFullWidth((high, low))
        return remainder < 0 ? quotient - 1 : quotient
    }

    /// フレーム番号の開始時刻。
    public func time(ofFrame index: Int64) -> MediaTime {
        let (high, low) = index.multipliedFullWidth(by: denominator * MediaTime.ticksPerSecond)
        let (quotient, _) = numerator.dividingFullWidth((high, low))
        return MediaTime(flicks: quotient)
    }
}
