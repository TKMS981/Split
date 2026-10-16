import Foundation

/// 昇順に並んだ時刻列の検索と、キーフレーム・シーンへの吸着。
public enum SortedTimes {
    /// value 以上の最初の位置（lower bound）。
    public static func lowerBound(_ values: [MediaTime], _ value: MediaTime, in range: Range<Int>? = nil) -> Int {
        var low = range?.lowerBound ?? 0
        var high = range?.upperBound ?? values.count
        while low < high {
            let mid = (low + high) / 2
            if values[mid] < value { low = mid + 1 } else { high = mid }
        }
        return low
    }

    /// value より大きい最初の位置（upper bound）。
    public static func upperBound(_ values: [MediaTime], _ value: MediaTime, in range: Range<Int>? = nil) -> Int {
        var low = range?.lowerBound ?? 0
        var high = range?.upperBound ?? values.count
        while low < high {
            let mid = (low + high) / 2
            if values[mid] <= value { low = mid + 1 } else { high = mid }
        }
        return low
    }

    /// [start, end] に入る要素の範囲。
    public static func slice(_ values: [MediaTime], from start: MediaTime, to end: MediaTime) -> Range<Int> {
        let first = lowerBound(values, start)
        let stop = upperBound(values, end)
        return first..<max(first, stop)
    }

    /// t 以下で最大の要素。
    public static func atOrBefore(_ values: [MediaTime], _ time: MediaTime) -> MediaTime? {
        let index = upperBound(values, time)
        return index > 0 ? values[index - 1] : nil
    }
}

public enum Snapping {
    /// 最も近いキーフレーム（旧 `nearest_keyframe`）。
    ///
    /// low / high を渡すとその範囲（両端を含む）にあるものだけから選ぶ。
    /// tolerance より離れていれば nil。
    public static func nearestKeyframe(_ keyframes: [MediaTime], to time: MediaTime,
                                       tolerance: MediaTime? = nil,
                                       low: MediaTime? = nil, high: MediaTime? = nil) -> MediaTime? {
        guard !keyframes.isEmpty else { return nil }
        let first = low.map { SortedTimes.lowerBound(keyframes, $0) } ?? 0
        let stop = high.map { SortedTimes.upperBound(keyframes, $0) } ?? keyframes.count
        guard first < stop else { return nil }
        let index = SortedTimes.lowerBound(keyframes, time, in: first..<stop)
        var best: MediaTime?
        if index < stop { best = keyframes[index] }
        if index > first {
            let before = keyframes[index - 1]
            // 等距離なら旧版（min の先勝ち = 後ろ側）と同じく index 側を優先
            if best == nil || (time - before).magnitude < (best! - time).magnitude { best = before }
        }
        guard let found = best else { return nil }
        if let tolerance, (found - time).magnitude > tolerance { return nil }
        return found
    }

    /// In/Out 用の吸着（有効なときだけ最寄り KF へ）。
    public static func snapToKeyframe(_ time: MediaTime, keyframes: [MediaTime], enabled: Bool,
                                      tolerance: MediaTime = EditConstants.keyframeSnapTolerance) -> MediaTime {
        guard enabled else { return time }
        return nearestKeyframe(keyframes, to: time, tolerance: tolerance) ?? time
    }

    /// カット用の吸着関数。分ける区間 [low, high] の外の KF へは寄せない。
    public static func cutSnapper(keyframes: [MediaTime], enabled: Bool,
                                  tolerance: MediaTime = EditConstants.keyframeSnapTolerance) -> CutSnapper? {
        guard enabled, !keyframes.isEmpty else { return nil }
        return { time, low, high in
            nearestKeyframe(keyframes, to: time, tolerance: tolerance, low: low, high: high) ?? time
        }
    }
}

/// シーン境界の扱い（旧 `analysis.py` の scene_* 関数群）。
public enum SceneNavigation {
    /// 並べ替え、近すぎる切り替わり（フラッシュなど）を 1 つにまとめる。
    /// 先頭（minGap 未満）と末尾（duration - minGap/2 超）は切り替わりではないので除く。
    public static func merge(_ times: [MediaTime], minGap: MediaTime = EditConstants.sceneMinGap,
                             duration: MediaTime = .zero) -> [MediaTime] {
        var result: [MediaTime] = []
        let halfGap = MediaTime(flicks: minGap.flicks / 2)
        for value in times.sorted() {
            if value < minGap { continue }
            if duration > .zero && value > duration - halfGap { continue }
            if let last = result.last, value - last < minGap { continue }
            result.append(value)
        }
        return result
    }

    /// t を含むシーンの範囲。
    public static func bounds(_ scenes: [MediaTime], at time: MediaTime, duration: MediaTime) -> TimeRange {
        let index = SortedTimes.upperBound(scenes, time + MediaTime.microseconds(1))
        let start = index > 0 ? scenes[index - 1] : .zero
        let end = index < scenes.count ? scenes[index] : duration
        return TimeRange(start: start, end: end)
    }

    /// t から見た次（direction > 0）/ 前（direction < 0）の切り替わり。
    /// 前方向は今のシーンの先頭を飛ばして 1 つ前へ行けるよう、0.25 秒手前から探す。
    public static func adjacent(_ scenes: [MediaTime], from time: MediaTime, direction: Int) -> MediaTime? {
        if direction > 0 {
            let threshold = time + MediaTime.milliseconds(10)
            return scenes.first { $0 > threshold }
        }
        let threshold = time - MediaTime.milliseconds(250)
        if let previous = scenes.last(where: { $0 < threshold }) { return previous }
        return time > MediaTime.milliseconds(250) ? .zero : nil
    }

    /// 全シーンを区間の列にする（「全シーンをクリップに追加」用）。
    public static func ranges(_ scenes: [MediaTime], duration: MediaTime) -> [TimeRange] {
        var edges = [MediaTime.zero] + scenes.filter { $0 > .zero && $0 < duration } + [duration]
        edges = Array(Set(edges)).sorted()
        return zip(edges, edges.dropFirst()).map { TimeRange(start: $0, end: $1) }
            .filter { $0.duration >= EditConstants.minClipDuration }
    }
}
