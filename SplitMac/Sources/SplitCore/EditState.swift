import Foundation

/// 編集状態。Undo/Redo の単位となる値型スナップショット。
///
/// クリップ一覧・In/Out・通し番号だけを持つ（数 KB）。メディアや解析結果は含まない。
public struct EditState: Hashable, Sendable, Codable {
    public private(set) var clips: [Clip]
    public var inPoint: MediaTime?
    public var outPoint: MediaTime?
    /// 追加順を覚えるための通し番号（最後に振った値）
    public private(set) var lastSeq: Int

    public init(clips: [Clip] = [], inPoint: MediaTime? = nil, outPoint: MediaTime? = nil) {
        self.clips = []
        self.inPoint = inPoint
        self.outPoint = outPoint
        self.lastSeq = 0
        for clip in clips { add(clip) }
    }

    // MARK: - 参照

    public var count: Int { clips.count }

    public func index(of id: Clip.ID) -> Int? { clips.firstIndex { $0.id == id } }

    public func clip(_ id: Clip.ID) -> Clip? { index(of: id).map { clips[$0] } }

    /// t を内側（端を含まない）に含むクリップの番号。
    public func indices(at time: MediaTime) -> [Int] {
        clips.indices.filter { clips[$0].range.containsStrictly(time) }
    }

    public var enabledCount: Int { clips.lazy.filter(\.enabled).count }

    public var enabledDuration: MediaTime {
        clips.lazy.filter(\.enabled).reduce(.zero) { $0 + $1.duration }
    }

    public var totalDuration: MediaTime { clips.reduce(.zero) { $0 + $1.duration } }

    /// In/Out の範囲（両方あるときだけ。逆順なら入れ替える）。
    public var inOutRange: TimeRange? {
        guard let inPoint, let outPoint else { return nil }
        return TimeRange(start: inPoint, end: outPoint)
    }

    // MARK: - 追加・削除・移動

    /// 末尾に追加し、その番号を返す。seq が 0 以下なら新しい通し番号を振る。
    @discardableResult
    public mutating func add(_ clip: Clip) -> Int {
        var item = clip
        if item.seq <= 0 {
            lastSeq += 1
            item.seq = lastSeq
        } else {
            lastSeq = max(lastSeq, item.seq)
        }
        clips.append(item)
        return clips.count - 1
    }

    @discardableResult
    public mutating func add(range: TimeRange, name: String = "", note: String = "") -> Int {
        add(Clip(range: range, name: name, note: note))
    }

    public mutating func replace(_ id: Clip.ID, with clip: Clip) {
        guard let index = index(of: id) else { return }
        var item = clip
        item.id = id
        clips[index] = item
    }

    public mutating func setRange(_ id: Clip.ID, _ range: TimeRange) {
        guard let index = index(of: id) else { return }
        clips[index].range = range
    }

    public mutating func remove(_ ids: Set<Clip.ID>) {
        clips.removeAll { ids.contains($0.id) }
    }

    public mutating func remove(at index: Int) {
        guard clips.indices.contains(index) else { return }
        clips.remove(at: index)
    }

    /// 項目を上下に動かし、移動後の番号を返す（動かせなければ元の番号）。
    @discardableResult
    public mutating func move(at index: Int, by delta: Int) -> Int {
        let target = index + delta
        guard clips.indices.contains(index), clips.indices.contains(target) else { return index }
        clips.swapAt(index, target)
        return target
    }

    /// 任意の位置への並べ替え（ドラッグ&ドロップ用）。
    public mutating func move(fromOffsets source: IndexSet, toOffset destination: Int) {
        let moving = source.sorted().map { clips[$0] }
        let before = source.filter { $0 < destination }.count
        for index in source.sorted(by: >) { clips.remove(at: index) }
        clips.insert(contentsOf: moving, at: min(destination - before, clips.count))
    }

    public mutating func removeAll() {
        clips.removeAll()
        lastSeq = 0
    }

    /// クリップと In / Out を動画の長さ [0, duration] に収める（プロジェクトを開いたときに使う）。
    ///
    /// 他人から受け取ったプロジェクトや、別の（短い）動画に差し替えたプロジェクトでは、範囲が動画の外を指すことがある。
    /// はみ出した部分は詰め、詰めると minDuration より短くなるクリップは取り除く。duration が 0 以下（長さが分からない）
    /// なら何もしない。戻り値は取り除いた件数と、範囲を詰めた件数。
    @discardableResult
    public mutating func clamp(to duration: MediaTime,
                               minDuration: MediaTime = EditConstants.minClipDuration) -> (removed: Int, trimmed: Int) {
        guard duration > .zero else { return (0, 0) }
        let bounds = TimeRange(start: .zero, end: duration)
        var removed = 0, trimmed = 0
        var kept: [Clip] = []
        for var clip in clips {
            let range = clip.range.clamped(to: bounds)
            if range.duration < minDuration {
                removed += 1
                continue
            }
            if range != clip.range {
                clip.range = range
                trimmed += 1
            }
            kept.append(clip)
        }
        clips = kept
        inPoint = inPoint?.clamped(.zero, duration)
        outPoint = outPoint?.clamped(.zero, duration)
        return (removed, trimmed)
    }

    // MARK: - 属性

    @discardableResult
    public mutating func setEnabled(_ id: Clip.ID, _ enabled: Bool) -> Bool {
        guard let index = index(of: id), clips[index].enabled != enabled else { return false }
        clips[index].enabled = enabled
        return true
    }

    /// 全項目のチェックをそろえ、変わった件数を返す。
    @discardableResult
    public mutating func setAllEnabled(_ enabled: Bool) -> Int {
        var changed = 0
        for index in clips.indices where clips[index].enabled != enabled {
            clips[index].enabled = enabled
            changed += 1
        }
        return changed
    }

    public mutating func rename(_ id: Clip.ID, to name: String) {
        guard let index = index(of: id) else { return }
        clips[index].name = name.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    public mutating func setNote(_ id: Clip.ID, _ note: String) {
        guard let index = index(of: id) else { return }
        clips[index].note = note.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// 全項目の名前を付け直す。renderer(1 始まりの番号, クリップ) が新しい名前を返す。
    @discardableResult
    public mutating func renameAll(_ renderer: (Int, Clip) -> String) -> Int {
        var changed = 0
        for index in clips.indices {
            let name = renderer(index + 1, clips[index]).trimmingCharacters(in: .whitespacesAndNewlines)
            if name != clips[index].name {
                clips[index].name = name
                changed += 1
            }
        }
        return changed
    }

    public mutating func sort(by mode: ClipSortMode) {
        switch mode {
        case .time:
            clips.sort { ($0.start, $0.end) < ($1.start, $1.end) }
        case .added:
            clips.sort { $0.seq < $1.seq }
        case .name:
            // 名前が空（自動命名）のものは後ろへ回す
            clips.sort { lhs, rhs in
                let l = (lhs.name.trimmingCharacters(in: .whitespaces).isEmpty ? 1 : 0, lhs.name.lowercased(), lhs.start.flicks)
                let r = (rhs.name.trimmingCharacters(in: .whitespaces).isEmpty ? 1 : 0, rhs.name.lowercased(), rhs.start.flicks)
                return l < r
            }
        }
    }

    // MARK: - 分割

    /// index の項目を at で前後に分ける。前半は元の id と seq を引き継ぎ、後半はすぐ後ろへ
    /// 新しい id と seq で差し込む。名前・メモ・チェックは両方へ引き継ぐ。
    @discardableResult
    public mutating func split(at index: Int, time: MediaTime,
                               minDuration: MediaTime = EditConstants.minClipDuration) -> (Int, Int)? {
        guard clips.indices.contains(index) else { return nil }
        let clip = clips[index]
        guard clip.start + minDuration <= time, time <= clip.end - minDuration else { return nil }
        var head = clip
        head.range = TimeRange(start: clip.start, end: time)
        lastSeq += 1
        let tail = Clip(range: TimeRange(start: time, end: clip.end), name: clip.name, note: clip.note,
                        seq: lastSeq, enabled: clip.enabled)
        clips[index] = head
        clips.insert(tail, at: index + 1)
        return (index, index + 1)
    }

    /// カット計画を適用し、新しくできた項目の番号を返す（空なら何もしていない）。
    @discardableResult
    public mutating func applyCut(_ plan: CutPlan) -> [Int] {
        if let base = plan.base {
            let minDuration = EditConstants.minClipDuration
            guard base.start + minDuration <= plan.at, plan.at <= base.end - minDuration else { return [] }
            let head = add(range: TimeRange(start: base.start, end: plan.at))
            let tail = add(range: TimeRange(start: plan.at, end: base.end))
            return [head, tail]
        }
        // 後ろから分けると、まだ分けていない項目の番号がずれない
        let targetIndices = plan.targets.compactMap { index(of: $0) }.sorted(by: >)
        var done: [Int] = []
        for index in targetIndices where split(at: index, time: plan.at) != nil {
            done.append(index)
        }
        var made: [Int] = []
        for index in done.sorted() {
            let position = index + done.filter { $0 < index }.count
            made.append(contentsOf: [position, position + 1])
        }
        return made
    }
}
