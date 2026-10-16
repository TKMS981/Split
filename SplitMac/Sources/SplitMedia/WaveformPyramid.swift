import Accelerate
import Foundation
import os
import SplitCore

/// 音声波形の階層キャッシュ（波形ピラミッド）。
///
/// levels[0] が最も細かい段（1 本 = 1/baseRate 秒 = 5ms）。levels[k] の 1 本は levels[k-1] の
/// factor 本の最大値。値は 0〜255（255 = フルスケール）。filled[k] は確定済みの本数で、
/// 解析中は少しずつ伸びる。
///
/// タイムラインがどの倍率でも、表示 1 列に対して 1〜factor 本ぶんの段を対数 1 回で選び、
/// その段から数本ずつ読むだけで描ける（計算量は表示の列数だけで決まり、動画の長さにも
/// 倍率にもよらない）。1 時間の動画でも全段で約 1MB。
public final class WaveformPyramid: @unchecked Sendable {
    public static let defaultBaseRate = 200.0
    public static let defaultFactor = 4
    public static let defaultTopBuckets = 2048

    public let baseRate: Double
    public let factor: Int
    public let topBuckets: Int

    private let lock = OSAllocatedUnfairLock()
    private var levels: [[UInt8]] = []
    private var filled: [Int] = []
    private var peak: UInt8 = 0
    private var _duration: Double
    private var _complete = false

    public init(duration: Double, baseRate: Double = defaultBaseRate, factor: Int = defaultFactor,
                topBuckets: Int = defaultTopBuckets) {
        _duration = max(0, duration)
        self.baseRate = baseRate
        self.factor = max(2, factor)
        self.topBuckets = max(1, topBuckets)
        allocate(baseCount: max(1, Int((_duration * baseRate).rounded(.up))))
    }

    // MARK: - 参照

    public var duration: Double { lock.withLockUnchecked { _duration } }
    public var isComplete: Bool { lock.withLockUnchecked { _complete } }
    public var levelCount: Int { lock.withLockUnchecked { levels.count } }

    public func levelSize(_ level: Int) -> Int { lock.withLockUnchecked { levels[level].count } }
    public func filledCount(_ level: Int) -> Int { lock.withLockUnchecked { filled[level] } }
    public func values(level: Int) -> [UInt8] { lock.withLockUnchecked { Array(levels[level].prefix(filled[level])) } }

    public func bucketSeconds(_ level: Int) -> Double { pow(Double(factor), Double(level)) / baseRate }

    /// 先頭から何秒ぶんが確定しているか。
    public var readySeconds: Double { lock.withLockUnchecked { levels.isEmpty ? 0 : Double(filled[0]) / baseRate } }

    public var readyRatio: Double {
        lock.withLockUnchecked {
            if _complete { return 1 }
            guard _duration > 0, !levels.isEmpty else { return 0 }
            return min(1, Double(filled[0]) / baseRate / _duration)
        }
    }

    /// 描画時に掛ける倍率。録音レベルが低い素材でもレーンを使い切れるよう持ち上げるが、
    /// ほぼ無音の素材のノイズが波形に見えないよう上限を設ける。
    public var displayScale: Double {
        let value = Double(lock.withLockUnchecked { peak }) / 255
        if value <= 0.02 { return 1 }
        return min(1 / value, 8)
    }

    /// 1 列あたりの秒数に最も合う段（1 列に 1 本以上が入る最も粗い段）。対数 1 回で決まる。
    public func level(forSecondsPerColumn seconds: Double) -> Int {
        let count = lock.withLockUnchecked { levels.count }
        guard seconds > 0, count > 0 else { return 0 }
        let ratio = seconds * baseRate
        if ratio < Double(factor) { return 0 }
        let level = Int((log(ratio) / log(Double(factor)) + 1e-9).rounded(.down))
        return max(0, min(level, count - 1))
    }

    /// start〜end 秒を count 列に割ったときの各列の振幅（0〜1）と、確定している列数。
    /// 確定していない列は 0。1 列あたり読む本数は高々 factor+1 本。
    public func columns(start: Double, end: Double, count: Int) -> (values: [Float], ready: Int) {
        var values = [Float](repeating: 0, count: max(0, count))
        guard count > 0, end > start else { return (values, 0) }
        let perColumn = (end - start) / Double(count)
        let level = level(forSecondsPerColumn: perColumn)
        let bucket = bucketSeconds(level)
        return lock.withLockUnchecked {
            guard level < levels.count else { return (values, 0) }
            let available = filled[level]
            guard available > 0 else { return (values, 0) }
            var ready = 0
            levels[level].withUnsafeBufferPointer { data in
                for column in 0..<count {
                    let lowEdge = (start + perColumn * Double(column)) / bucket
                    let highEdge = (start + perColumn * Double(column + 1)) / bucket
                    var low = Int(lowEdge.rounded(.down))
                    if low >= available { break }
                    low = max(0, low)
                    let high = min(max(Int(highEdge.rounded(.up)), low + 1), available)
                    var best: UInt8 = 0
                    for index in low..<high where data[index] > best { best = data[index] }
                    values[column] = Float(best) / 255
                    ready = column + 1
                }
            }
            return (values, ready)
        }
    }

    // MARK: - 書き込み（解析スレッド）

    /// 最も細かい段の続きを書き足し、上の段を追従させる。
    public func append(_ values: [UInt8]) {
        guard !values.isEmpty else { return }
        lock.withLockUnchecked {
            let start = filled[0]
            let need = start + values.count
            if need > levels[0].count {
                // メタ情報の尺より実際の音声が長かった: 余裕を持って広げる
                allocate(baseCount: max(need, Int(Double(levels[0].count) * 1.25) + 1))
            }
            levels[0].replaceSubrange(start..<need, with: values)
            peak = max(peak, values.max() ?? 0)
            filled[0] = need
            for index in 1..<levels.count { rollup(index, final: false) }
        }
    }

    /// 解析の終わり。端数も上の段へ反映し、余った領域を詰める。
    public func finish() {
        lock.withLockUnchecked {
            let base = filled[0]
            if base < levels[0].count { shrink(baseCount: base) }
            for index in 1..<levels.count { rollup(index, final: true) }
            _duration = Double(base) / baseRate
            _complete = true
        }
    }

    private func allocate(baseCount: Int) {
        var sizes = [baseCount]
        while sizes.last! > topBuckets { sizes.append(Int((Double(sizes.last!) / Double(factor)).rounded(.up))) }
        var newLevels: [[UInt8]] = []
        for (index, size) in sizes.enumerated() {
            var array = [UInt8](repeating: 0, count: size)
            if index < levels.count {
                let keep = min(filled[index], size)
                array.replaceSubrange(0..<keep, with: levels[index][0..<keep])
            }
            newLevels.append(array)
        }
        var newFilled = sizes.indices.map { $0 < filled.count ? filled[$0] : 0 }
        // 段が増えたときは、増えた段を下の段から作り直す
        for index in levels.count..<max(levels.count, sizes.count) where index > 0 { newFilled[index] = 0 }
        levels = newLevels
        filled = newFilled
        for index in 1..<max(1, levels.count) { rollup(index, final: false) }
    }

    private func rollup(_ index: Int, final: Bool) {
        let belowFilled = filled[index - 1]
        var ready = final ? Int((Double(belowFilled) / Double(factor)).rounded(.up)) : belowFilled / factor
        ready = min(ready, levels[index].count)
        let done = filled[index]
        guard ready > done else { return }
        let low = done * factor
        let high = min(ready * factor, belowFilled)
        levels[index - 1].withUnsafeBufferPointer { below in
            levels[index].withUnsafeMutableBufferPointer { target in
                var position = done
                var cursor = low
                while position < ready && cursor < high {
                    let stop = min(cursor + factor, high)
                    var best: UInt8 = 0
                    for value in below[cursor..<stop] where value > best { best = value }
                    target[position] = best
                    position += 1
                    cursor = stop
                }
            }
        }
        filled[index] = ready
    }

    private func shrink(baseCount: Int) {
        var sizes = [max(1, baseCount)]
        for _ in 1..<levels.count { sizes.append(max(1, Int((Double(sizes.last!) / Double(factor)).rounded(.up)))) }
        levels = zip(levels, sizes).map { Array($0.prefix($1)) }
        filled = zip(filled, sizes).map { min($0, $1) }
    }

    // MARK: - 直列化

    public func serialized() -> Data {
        lock.withLockUnchecked {
            var data = Data()
            func append<T>(_ value: T) { withUnsafeBytes(of: value) { data.append(contentsOf: $0) } }
            append(_duration); append(baseRate); append(Int32(factor)); append(Int32(topBuckets)); append(peak)
            append(Int32(levels.count))
            for (level, count) in zip(levels, filled) {
                append(Int64(count))
                data.append(contentsOf: level.prefix(count))
            }
            return data
        }
    }

    public static func deserialize(_ data: Data) -> WaveformPyramid? {
        var cursor = 0
        func read<T>(_ type: T.Type) -> T? {
            guard cursor + MemoryLayout<T>.size <= data.count else { return nil }
            defer { cursor += MemoryLayout<T>.size }
            return data.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: cursor, as: T.self) }
        }
        guard let duration = read(Double.self), let baseRate = read(Double.self), let factor = read(Int32.self),
              let top = read(Int32.self), let peak = read(UInt8.self), let levelCount = read(Int32.self),
              baseRate > 0, factor >= 2, top >= 1, (1...64).contains(levelCount) else { return nil }
        var levels: [[UInt8]] = []
        for _ in 0..<levelCount {
            guard let count = read(Int64.self), count >= 0, cursor + Int(count) <= data.count else { return nil }
            levels.append(Array(data[(data.startIndex + cursor)..<(data.startIndex + cursor + Int(count))]))
            cursor += Int(count)
        }
        guard cursor == data.count, !levels[0].isEmpty else { return nil }
        let pyramid = WaveformPyramid(duration: 0, baseRate: baseRate, factor: Int(factor), topBuckets: Int(top))
        pyramid.levels = levels
        pyramid.filled = levels.map(\.count)
        pyramid.peak = peak
        pyramid._duration = duration
        pyramid._complete = true
        return pyramid
    }

    // MARK: - サンプルからピークへ

    /// Float サンプル列を perBucket 個ずつのピーク（0〜255）にまとめる。
    /// 0 でない音は必ず 1 以上にして、ごく小さな音でも芯が見えるようにする。
    public static func peaks(from samples: UnsafeBufferPointer<Float>, perBucket: Int) -> [UInt8] {
        let whole = samples.count / perBucket
        guard whole > 0, let base = samples.baseAddress else { return [] }
        var result = [UInt8](repeating: 0, count: whole)
        for bucket in 0..<whole {
            var magnitude: Float = 0
            vDSP_maxmgv(base + bucket * perBucket, 1, &magnitude, vDSP_Length(perBucket))
            result[bucket] = UInt8(min(255, max(0, (magnitude * 255).rounded(.up))))
        }
        return result
    }
}
