import Foundation

/// 編集履歴。`EditState` のスナップショットを積む Undo/Redo スタック。
public struct EditHistory: Sendable {
    public struct Entry: Sendable, Hashable {
        public var label: String
        public var state: EditState
    }

    public private(set) var undoStack: [Entry] = []
    public private(set) var redoStack: [Entry] = []
    public let limit: Int

    public init(limit: Int = EditConstants.historyLimit) {
        self.limit = max(1, limit)
    }

    public var canUndo: Bool { !undoStack.isEmpty }
    public var canRedo: Bool { !redoStack.isEmpty }
    public var undoLabel: String? { undoStack.last?.label }
    public var redoLabel: String? { redoStack.last?.label }

    /// 変更前の状態を記録する（新しい操作をしたので Redo は捨てる）。
    public mutating func record(before state: EditState, label: String) {
        undoStack.append(Entry(label: label, state: state))
        if undoStack.count > limit { undoStack.removeFirst(undoStack.count - limit) }
        redoStack.removeAll()
    }

    /// 取り消す。current は今の状態で、Redo 用に保存する。戻した状態とラベルを返す。
    public mutating func undo(current: EditState) -> (state: EditState, label: String)? {
        guard let entry = undoStack.popLast() else { return nil }
        redoStack.append(Entry(label: entry.label, state: current))
        return (entry.state, entry.label)
    }

    public mutating func redo(current: EditState) -> (state: EditState, label: String)? {
        guard let entry = redoStack.popLast() else { return nil }
        undoStack.append(Entry(label: entry.label, state: current))
        return (entry.state, entry.label)
    }

    public mutating func clear() {
        undoStack.removeAll()
        redoStack.removeAll()
    }
}

/// 編集状態と履歴の組。すべての変更は `perform` を通す。
public struct EditSession: Sendable {
    public private(set) var state: EditState
    public private(set) var history: EditHistory

    public init(state: EditState = EditState(), historyLimit: Int = EditConstants.historyLimit) {
        self.state = state
        self.history = EditHistory(limit: historyLimit)
    }

    /// body で状態を変更する。実際に変わったときだけ履歴に積む。
    @discardableResult
    public mutating func perform<Result>(_ label: String, _ body: (inout EditState) throws -> Result) rethrows -> Result {
        let before = state
        let result = try body(&state)
        if state != before {
            history.record(before: before, label: label)
        }
        return result
    }

    @discardableResult
    public mutating func undo() -> String? {
        guard let (restored, label) = history.undo(current: state) else { return nil }
        state = restored
        return label
    }

    @discardableResult
    public mutating func redo() -> String? {
        guard let (restored, label) = history.redo(current: state) else { return nil }
        state = restored
        return label
    }

    /// 文書を開き直したときなど、履歴ごと置き換える。
    public mutating func reset(to state: EditState) {
        self.state = state
        history.clear()
    }
}
