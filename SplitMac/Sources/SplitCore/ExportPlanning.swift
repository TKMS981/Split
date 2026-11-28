import Foundation

/// 何を書き出すか。
public enum ExportScope: String, CaseIterable, Sendable, Codable {
    case enabled = "チェックしたクリップ"
    case selected = "選択中のクリップのみ"
    case range = "現在の In/Out 範囲"
}

/// 書き出し対象を選んだ結果。
///
/// `clips` は名前の番号を決める並び（リスト全体、または In/Out の 1 件）、
/// `only` はそのうち書き出す番号（0 始まり。nil なら有効な項目すべて）。
public struct ExportSelection: Sendable, Hashable {
    public var clips: [Clip] = []
    public var only: Set<Int>?
    public var error: String?

    public init(clips: [Clip] = [], only: Set<Int>? = nil, error: String? = nil) {
        self.clips = clips
        self.only = only
        self.error = error
    }

    /// 実際に書き出す (一覧上の番号（1 始まり）, クリップ)。
    /// チェックを外した項目は必ず除く。番号は一覧の位置のままなので、一部だけ書き出しても
    /// 自動命名の {index} が一覧の # 列と一致する。
    public var targets: [(number: Int, clip: Clip)] {
        guard error == nil else { return [] }
        return Self.targets(clips, only: only)
    }

    public var count: Int { targets.count }

    public static func targets(_ clips: [Clip], only: Set<Int>?) -> [(number: Int, clip: Clip)] {
        clips.enumerated().compactMap { offset, clip in
            guard clip.enabled, only == nil || only!.contains(offset) else { return nil }
            return (offset + 1, clip)
        }
    }

    /// scope に応じて書き出すクリップを選び、中身を確かめる。
    /// チェックを外したクリップは、選択していても書き出さない。
    /// 検査するのは書き出す項目だけ（外した項目に不備があっても止めない）。
    public static func select(clips: [Clip], scope: ExportScope, selectedIndex: Int? = nil,
                              inOut: TimeRange? = nil, mediaDuration: MediaTime = .zero) -> ExportSelection {
        switch scope {
        case .range:
            guard let inOut else { return ExportSelection(error: L10n.tr("In/Out を指定してください。")) }
            let clip = Clip(range: inOut)
            return ExportSelection(clips: [clip], error: clip.validate(mediaDuration: mediaDuration))
        case .selected:
            guard let index = selectedIndex, clips.indices.contains(index) else {
                return ExportSelection(clips: clips, only: [], error: L10n.tr("書き出すクリップを一覧で選択してください。"))
            }
            guard clips[index].enabled else {
                return ExportSelection(clips: clips, only: [index],
                                       error: L10n.tr("選択中のクリップ（%lld 番）はチェックが外れています。チェックを入れてから書き出してください。", index + 1))
            }
            return validated(ExportSelection(clips: clips, only: [index]), mediaDuration)
        case .enabled:
            guard !clips.isEmpty else {
                return ExportSelection(error: L10n.tr("リストが空です。In/Out を指定して「＋ 追加」を押してください。"))
            }
            let selection = ExportSelection(clips: clips)
            guard !selection.targets.isEmpty else {
                return ExportSelection(clips: clips, error: L10n.tr("書き出すクリップがありません（すべてのチェックが外れています）。"))
            }
            return validated(selection, mediaDuration)
        }
    }

    private static func validated(_ selection: ExportSelection, _ duration: MediaTime) -> ExportSelection {
        var result = selection
        for (number, clip) in selection.targets {
            if let error = clip.validate(mediaDuration: duration) {
                result.error = L10n.tr("%lld 番目のクリップ: %@", number, error)
                break
            }
        }
        return result
    }
}

/// ファイル名の衝突回避。
public enum FileNaming {
    /// 既存ファイル（と taken に入っているパス）を上書きしないよう `_1`, `_2`… を付ける。
    /// taken は同じバッチで先に割り当てたパス（まだディスクに無いので存在確認では避けられない）。
    ///
    /// taken との比較は `collisionKey` で行う（APFS の既定は大文字・小文字と Unicode の正規化の違いを区別しないので、
    /// `Opening.mp4` と `opening.mp4` は同じファイルになる）。`_999` まで埋まっていても元の名前へは戻さず
    /// （上書きになるため）、ランダムな 8 桁を付ける。
    public static func uniqueURL(_ url: URL, taken: Set<String> = [],
                                 exists: (URL) -> Bool = { FileManager.default.fileExists(atPath: $0.path) }) -> URL {
        let takenKeys = Set(taken.map { collisionKey($0) })
        if isFree(url, takenKeys, exists) { return url }
        for counter in 1..<1000 {
            let candidate = numbered(url, String(counter))
            if isFree(candidate, takenKeys, exists) { return candidate }
        }
        var last = numbered(url, String(UUID().uuidString.prefix(8)))
        for _ in 0..<16 {
            if isFree(last, takenKeys, exists) { break }
            last = numbered(url, String(UUID().uuidString.prefix(8)))
        }
        return last
    }

    private static func isFree(_ candidate: URL, _ takenKeys: Set<String>, _ exists: (URL) -> Bool) -> Bool {
        !exists(candidate) && !takenKeys.contains(collisionKey(candidate.path))
    }

    /// `stem_suffix.ext`（同じフォルダ）。
    private static func numbered(_ url: URL, _ suffix: String) -> URL {
        let ext = url.pathExtension
        var result = url.deletingLastPathComponent().appendingPathComponent("\(url.deletingPathExtension().lastPathComponent)_\(suffix)")
        if !ext.isEmpty { result.appendPathExtension(ext) }
        return result
    }

    /// 同じファイルを指すかを比べるための鍵（Unicode の正規化を NFC にそろえ、大文字・小文字を区別しない）。
    public static func collisionKey(_ path: String) -> String {
        path.precomposedStringWithCanonicalMapping.folding(options: .caseInsensitive, locale: nil).precomposedStringWithCanonicalMapping
    }
}

/// 出力 1 本ぶんの計画。
public struct PlannedOutput: Hashable, Sendable {
    /// 一覧上の番号（1 始まり。結合なら 1）
    public var number: Int
    public var clip: Clip
    public var destination: URL
    /// 元ファイル単位に割り戻した区間（連結タイムラインをまたげば複数）
    public var segments: [SourceRange]

    public init(number: Int, clip: Clip, destination: URL, segments: [SourceRange]) {
        self.number = number
        self.clip = clip
        self.destination = destination
        self.segments = segments
    }

    public var filename: String { destination.lastPathComponent }
}

public enum ExportPlanner {
    /// クリップごとに 1 ファイル書き出す計画（出力先パスを確定する）。
    public static func plan(selection: ExportSelection, timeline: Timeline, stem: String,
                            sourceExtension: String, outputDirectory: URL, settings: ExportSettings,
                            date: Date = Date(),
                            exists: (URL) -> Bool = { FileManager.default.fileExists(atPath: $0.path) }) -> [PlannedOutput] {
        let ext = settings.outputExtension(sourceExtension: sourceExtension)
        var used = Set<String>()
        var usedKeys = Set<String>()
        var outputs: [PlannedOutput] = []
        for (number, clip) in selection.targets {
            let name = NameTemplate.outputFilename(for: clip, stem: stem, index: number, ext: ext,
                                                   template: settings.nameTemplate, date: date)
            var destination = outputDirectory.appendingPathComponent(name)
            // 同じバッチ内での名前衝突も避ける（同じ名前のクリップを分割したとき、大文字・小文字だけが違うときなど）
            if !settings.overwrite || usedKeys.contains(FileNaming.collisionKey(destination.path)) {
                destination = FileNaming.uniqueURL(destination, taken: used, exists: exists)
            }
            used.insert(destination.path)
            usedKeys.insert(FileNaming.collisionKey(destination.path))
            outputs.append(PlannedOutput(number: number, clip: clip, destination: destination,
                                         segments: timeline.sourceRanges(for: clip.range)))
        }
        return outputs
    }

    /// 全対象を順に繋いだ 1 本の計画。名前は「最初の In から最後の Out までの 1 本」として
    /// テンプレートを展開し `_merged` を付ける。範囲は書き出す対象クリップだけから決める。
    public static func planMerged(selection: ExportSelection, timeline: Timeline, stem: String,
                                  sourceExtension: String, outputDirectory: URL, settings: ExportSettings,
                                  date: Date = Date(),
                                  exists: (URL) -> Bool = { FileManager.default.fileExists(atPath: $0.path) }) -> PlannedOutput? {
        let targets = selection.targets.map(\.clip)
        guard let first = targets.map(\.start).min(), let last = targets.map(\.end).max() else { return nil }
        let span = Clip(range: TimeRange(start: first, end: last))
        let ext = settings.outputExtension(sourceExtension: sourceExtension)
        let base = NameTemplate.render(settings.nameTemplate, stem: stem, index: 1, clip: span, date: date)
            + NameTemplate.mergeSuffix
        var destination = outputDirectory.appendingPathComponent(base + ext)
        if !settings.overwrite { destination = FileNaming.uniqueURL(destination, exists: exists) }
        let segments = targets.flatMap { timeline.sourceRanges(for: $0.range) }
        return PlannedOutput(number: 1, clip: span, destination: destination, segments: segments)
    }
}

// MARK: - 方式の判定

/// 実際の書き出し方式。UI とログはこの値から表示を作る（表示と実際が食い違わない）。
public enum ExportMethod: Hashable, Sendable {
    /// ストリームコピー。開始がキーフレーム上で、指定どおりの範囲
    case passthroughExact
    /// ストリームコピー。開始を直前のキーフレームへ shift だけ早めた
    case passthroughRounded(shift: MediaTime)
    /// 再エンコード（理由）
    case reencode(reason: String)

    public var isPassthrough: Bool {
        if case .reencode = self { return false }
        return true
    }

    public var label: String {
        switch self {
        case .passthroughExact: return L10n.tr("無劣化（フレーム一致）")
        case .passthroughRounded(let shift):
            return L10n.tr("無劣化（開始をキーフレームへ −%.3f 秒丸め）", shift.seconds)
        case .reencode(let reason): return L10n.tr("再エンコード（%@）", reason)
        }
    }
}

/// 区間ごとの判定結果。
public struct SegmentDecision: Hashable, Sendable {
    public var source: SourceRange
    public var method: ExportMethod
    /// 実際に書き出す元ファイル内の範囲
    public var actualRange: TimeRange

    public init(source: SourceRange, method: ExportMethod, actualRange: TimeRange) {
        self.source = source
        self.method = method
        self.actualRange = actualRange
    }
}

/// 出力 1 本ぶんの判定結果。
public struct OutputDecision: Hashable, Sendable {
    public var output: PlannedOutput
    public var segments: [SegmentDecision]

    public init(output: PlannedOutput, segments: [SegmentDecision]) {
        self.output = output
        self.segments = segments
    }

    /// 1 本の中で方式は揃える（無劣化と再エンコードは同じファイルに混在できない）。
    public var method: ExportMethod {
        if let reencode = segments.first(where: { !$0.method.isPassthrough }) { return reencode.method }
        let maxShift = segments.compactMap { decision -> MediaTime? in
            if case .passthroughRounded(let shift) = decision.method { return shift }
            return nil
        }.max()
        return maxShift.map { .passthroughRounded(shift: $0) } ?? .passthroughExact
    }
}

/// 無劣化コピーが可能かどうか（コーデック・コンテナの組み合わせ。メディア層が調べて渡す）。
public struct PassthroughCapability: Hashable, Sendable {
    public var supported: Bool
    public var reason: String?
    public init(supported: Bool, reason: String? = nil) {
        self.supported = supported
        self.reason = reason
    }
    public static let supported = PassthroughCapability(supported: true)
}

public enum ExportStrategy {
    /// 区間 1 つの方式を決める。keyframes は元ファイル内の時刻（昇順）。
    public static func decide(_ segment: SourceRange, keyframes: [MediaTime], settings: ExportSettings,
                              capability: PassthroughCapability) -> SegmentDecision {
        let range = segment.range
        if let reason = settings.reencodeReason {
            return SegmentDecision(source: segment, method: .reencode(reason: reason), actualRange: range)
        }
        guard settings.streamCopy else {
            return SegmentDecision(source: segment, method: .reencode(reason: L10n.tr("無劣化カットが OFF")), actualRange: range)
        }
        guard capability.supported else {
            return SegmentDecision(source: segment, method: .reencode(reason: capability.reason ?? L10n.tr("コンテナ非互換")),
                                   actualRange: range)
        }
        // 先頭は常にキーフレーム（キーフレーム一覧が空の素材は全フレームがキーとみなせない）
        guard let keyframe = SortedTimes.atOrBefore(keyframes, range.start) ?? (range.start == .zero ? .zero : nil) else {
            return SegmentDecision(source: segment, method: .reencode(reason: L10n.tr("キーフレーム情報なし")), actualRange: range)
        }
        if keyframe == range.start {
            return SegmentDecision(source: segment, method: .passthroughExact, actualRange: range)
        }
        switch settings.cutAccuracy {
        case .roundToKeyframe:
            return SegmentDecision(source: segment, method: .passthroughRounded(shift: range.start - keyframe),
                                   actualRange: TimeRange(start: keyframe, end: range.end))
        case .exact:
            return SegmentDecision(source: segment, method: .reencode(reason: L10n.tr("開始がキーフレーム外")), actualRange: range)
        }
    }

    /// 出力 1 本の方式を決める。どれか 1 区間でも再エンコードなら、全区間を指定どおりの範囲で再エンコードする。
    public static func decide(_ output: PlannedOutput, keyframes: (UUID) -> [MediaTime], settings: ExportSettings,
                              capability: PassthroughCapability) -> OutputDecision {
        let decisions = output.segments.map {
            decide($0, keyframes: keyframes($0.assetID), settings: settings, capability: capability)
        }
        if let reencode = decisions.first(where: { !$0.method.isPassthrough }) {
            let unified = output.segments.map {
                SegmentDecision(source: $0, method: reencode.method, actualRange: $0.range)
            }
            return OutputDecision(output: output, segments: unified)
        }
        return OutputDecision(output: output, segments: decisions)
    }
}
