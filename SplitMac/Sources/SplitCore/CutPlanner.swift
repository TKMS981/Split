import Foundation

/// カット 1 回ぶんの計画。
///
/// `targets` が空でなければ登録済みクリップを分ける。空なら `base`（未登録の区間）を
/// 分けて、できた 2 つをリストへ追加する。
public struct CutPlan: Hashable, Sendable {
    /// 実際に切る位置（吸着後）
    public var at: MediaTime
    /// クリックした位置（吸着前）
    public var raw: MediaTime
    /// 分ける区間の両端
    public var low: MediaTime
    public var high: MediaTime
    public var targets: [Clip.ID]
    public var base: TimeRange?

    public var snapped: Bool { (at - raw).magnitude >= MediaTime.milliseconds(1) / 2 }
}

/// 吸着関数: (位置, 許される下限, 上限) → 吸着後の位置
public typealias CutSnapper = (MediaTime, MediaTime, MediaTime) -> MediaTime

public enum CutPlanner {
    /// t の位置で切るとき、何をどこで分けるかを決める（旧 `plan_cut` と同じ規則）。
    ///
    /// 1. 登録済みクリップが t を内側に含めば、それ（重なっていれば全部）を分ける。
    /// 2. 含まなければ region（In/Out か全体）のうち、前後のクリップに挟まれた
    ///    未登録の部分を分ける。既存のクリップと重なる項目は作らない。
    ///
    /// snap は両側に minDuration 以上が残る [low, high] の中で吸着先を選ぶ
    /// （範囲外のキーフレームへ飛んで別の区間を切らないようにする）。
    public static func plan(clips: [Clip], at time: MediaTime, region: TimeRange,
                            snap: CutSnapper? = nil,
                            minDuration: MediaTime = EditConstants.minClipDuration) -> CutPlan? {
        let targets = clips.filter { $0.range.containsStrictly(time) }
        var low: MediaTime
        var high: MediaTime
        var base: TimeRange?
        if !targets.isEmpty {
            low = targets.map(\.start).max()!
            high = targets.map(\.end).min()!
        } else {
            low = region.start
            high = region.end
            guard low < time && time < high else { return nil }
            for clip in clips {
                if clip.end <= time { low = max(low, clip.end) }
                else if clip.start >= time { high = min(high, clip.start) }
            }
            base = TimeRange(start: low, end: high)
        }
        let innerLow = low + minDuration
        let innerHigh = high - minDuration
        guard innerLow <= innerHigh else { return nil }
        let at = snap?(time, innerLow, innerHigh) ?? time
        guard innerLow <= at && at <= innerHigh else { return nil }
        return CutPlan(at: at, raw: time, low: low, high: high, targets: targets.map(\.id), base: base)
    }
}
