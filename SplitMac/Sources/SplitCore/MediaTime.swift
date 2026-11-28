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

    /// value / timescale 秒（CMTime と同じ表現）から作る。最も近い flick へ丸める（0.5 は 0 から遠い方へ）。
    /// 表せない大きさは上限・下限に止め、timescale が 0 以下（壊れた素材の CMTime）なら 0 とする。
    public init(value: Int64, timescale: Int32) {
        guard timescale > 0 else { self.flicks = 0; return }
        self.flicks = Self.scaled(value, by: Self.ticksPerSecond, dividedBy: Int64(timescale), rounding: true)
    }

    public static let zero = MediaTime(flicks: 0)

    public var seconds: Double { Double(flicks) / Double(Self.ticksPerSecond) }

    /// timescale 単位の値へ変換する（CMTime 用）。表せない大きさは上限・下限に止め、timescale が 0 以下なら 0。
    public func value(timescale: Int32) -> Int64 {
        guard timescale > 0 else { return 0 }
        return Self.scaled(flicks, by: Int64(timescale), dividedBy: Self.ticksPerSecond, rounding: true)
    }

    // 演算は Int64 をあふれるときに止まらず（トラップせず）、上限・下限に張り付く。
    // 壊れた素材やプロジェクトの巨大な値が入ってきても、計算の途中でアプリが落ちないようにするため。
    public static func < (lhs: MediaTime, rhs: MediaTime) -> Bool { lhs.flicks < rhs.flicks }
    public static func + (lhs: MediaTime, rhs: MediaTime) -> MediaTime {
        let (sum, overflow) = lhs.flicks.addingReportingOverflow(rhs.flicks)
        return MediaTime(flicks: overflow ? (rhs.flicks > 0 ? .max : .min) : sum)
    }
    public static func - (lhs: MediaTime, rhs: MediaTime) -> MediaTime {
        let (difference, overflow) = lhs.flicks.subtractingReportingOverflow(rhs.flicks)
        return MediaTime(flicks: overflow ? (rhs.flicks < 0 ? .max : .min) : difference)
    }
    public static func += (lhs: inout MediaTime, rhs: MediaTime) { lhs = lhs + rhs }
    public static func -= (lhs: inout MediaTime, rhs: MediaTime) { lhs = lhs - rhs }
    public static prefix func - (value: MediaTime) -> MediaTime {
        MediaTime(flicks: value.flicks == .min ? .max : -value.flicks)
    }
    public static func * (lhs: MediaTime, rhs: Int64) -> MediaTime {
        let (product, overflow) = lhs.flicks.multipliedReportingOverflow(by: rhs)
        guard overflow else { return MediaTime(flicks: product) }
        return MediaTime(flicks: (lhs.flicks < 0) == (rhs < 0) ? .max : .min)
    }
    public static func / (lhs: MediaTime, rhs: Int64) -> MediaTime {
        // 0 での割り算は呼び出し側の誤り（定数でしか割らない）。.min / -1 だけは上限に止める
        precondition(rhs != 0, "division by zero")
        let (quotient, overflow) = lhs.flicks.dividedReportingOverflow(by: rhs)
        return MediaTime(flicks: overflow ? .max : quotient)
    }

    /// value × multiplier ÷ divisor を 128 ビットで計算し、Int64 に収まらなければ上限・下限に止める。
    /// rounding が true なら最も近い整数へ（0.5 は 0 から遠い方へ）、false なら 0 の方向へ切り捨てる。
    /// divisor は正であること。
    static func scaled(_ value: Int64, by multiplier: Int64, dividedBy divisor: Int64, rounding: Bool) -> Int64 {
        let product = Int128(value) * Int128(multiplier)
        let denominator = Int128(divisor)
        var quotient = product / denominator
        if rounding {
            let remainder = product % denominator
            if remainder.magnitude * 2 >= denominator.magnitude { quotient += product >= 0 ? 1 : -1 }
        }
        return saturating(quotient)
    }

    static func saturating(_ value: Int128) -> Int64 {
        if value > Int128(Int64.max) { return .max }
        if value < Int128(Int64.min) { return .min }
        return Int64(value)
    }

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
    static func milliseconds(_ value: Int64) -> MediaTime {
        MediaTime(flicks: scaled(value, by: ticksPerSecond, dividedBy: 1000, rounding: false))
    }
    /// 1µs は 705.6 flicks で割り切れないので、0 の方向へ切り捨てる。
    static func microseconds(_ value: Int64) -> MediaTime {
        MediaTime(flicks: scaled(value, by: ticksPerSecond, dividedBy: 1_000_000, rounding: false))
    }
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

    /// 受け付ける fps の範囲。これを外れる値は壊れた素材の情報とみなす
    /// （0.0001fps のような値は 0 に丸まり、`init(_:_:)` の前提を破って落ちるため）。
    public static let usableRange: ClosedRange<Double> = 0.01...10_000

    /// 浮動小数の fps から、よく使われる NTSC 系の値を正確に復元する。範囲外・NaN・無限大は nil。
    public init?(approximately fps: Double) {
        guard fps.isFinite, Self.usableRange.contains(fps) else { return nil }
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
        let numerator = Int128(self.numerator)
        let total = Int128(MediaTime.ticksPerSecond) * Int128(denominator) + numerator / 2
        return MediaTime(flicks: MediaTime.saturating(total / numerator))
    }

    /// t を含むフレームの番号（0 始まり）。計算は 128 ビットで行い、途中であふれない。
    public func frameIndex(at time: MediaTime) -> Int64 {
        // floor(t * num / (den * ticks))
        let product = Int128(time.flicks) * Int128(numerator)
        let divisor = Int128(denominator) * Int128(MediaTime.ticksPerSecond)
        let quotient = product / divisor
        return MediaTime.saturating(product % divisor < 0 ? quotient - 1 : quotient)
    }

    /// フレーム番号の開始時刻（0 の方向へ切り捨て）。表せない大きさは上限・下限に止める。
    public func time(ofFrame index: Int64) -> MediaTime {
        let (product, overflow) = (Int128(index) * Int128(denominator)).multipliedReportingOverflow(by: Int128(MediaTime.ticksPerSecond))
        if overflow { return MediaTime(flicks: index < 0 ? .min : .max) }
        return MediaTime(flicks: MediaTime.saturating(product / Int128(numerator)))
    }
}
