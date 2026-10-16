import Foundation

/// 切り出し区間。元動画を複製せず、タイムライン上の時間範囲を参照する。
///
/// - name: 空なら書き出し時にテンプレートで自動命名する
/// - note: 「ここ危ない」「景色良い」のような覚書き（書き出しには影響しない）
/// - seq: 登録した順番。並べ替えた後でも「追加順」へ戻せる
/// - enabled: 書き出し対象のチェック。外すとリストに残したまま対象から外れる
public struct Clip: Identifiable, Hashable, Sendable, Codable {
    public var id: UUID
    public var range: TimeRange
    public var name: String
    public var note: String
    public var seq: Int
    public var enabled: Bool

    public init(id: UUID = UUID(), range: TimeRange, name: String = "", note: String = "",
                seq: Int = 0, enabled: Bool = true) {
        self.id = id
        self.range = range
        self.name = name
        self.note = note
        self.seq = seq
        self.enabled = enabled
    }

    public var start: MediaTime { range.start }
    public var end: MediaTime { range.end }
    public var duration: MediaTime { range.duration }

    /// 問題があれば説明文を返す。
    public func validate(mediaDuration: MediaTime = .zero) -> String? {
        if start < .zero { return L10n.tr("In 点が負の値です。") }
        if duration < EditConstants.minClipDuration { return L10n.tr("区間が短すぎます (In 点と Out 点を離してください)。") }
        if mediaDuration > .zero && start >= mediaDuration { return L10n.tr("In 点が動画の長さを超えています。") }
        return nil
    }
}

public enum EditConstants {
    /// これより短い区間は作らない・書き出さない（両側にこれだけ残らなければカットしない）
    public static let minClipDuration = MediaTime.milliseconds(50)
    /// キーフレーム吸着の最大距離
    public static let keyframeSnapTolerance = MediaTime.seconds(5)
    /// カット履歴の上限（旧版は 50、新版は全操作を記録するので多めに持つ）
    public static let historyLimit = 200
    /// シーン境界のクリック吸着距離（px）
    public static let sceneSnapPixels: Double = 6
    /// シーン検出の既定値
    public static let sceneThreshold: Double = 0.4
    public static let sceneMinGap = MediaTime.milliseconds(500)
    /// 確認再生
    public static let prerollSeconds = MediaTime.seconds(2)
    public static let postrollSeconds = MediaTime.seconds(2)
    public static let reviewTailSeconds = MediaTime.seconds(1)
}

/// クリップ一覧の並べ方。
public enum ClipSortMode: String, CaseIterable, Sendable, Codable {
    case time = "時間順"
    case added = "追加順"
    case name = "名前順"
}
