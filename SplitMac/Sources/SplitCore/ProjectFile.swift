import Foundation

/// 編集モード（単一 = In/Out の 1 箇所、複数一括 = クリップ一覧）。
public enum EditMode: String, CaseIterable, Sendable, Codable {
    case single = "単一"
    case batch = "複数一括"
}

/// プロジェクトファイル（.splitproj）の中身。
///
/// 形式 2（ネイティブ版）で保存し、形式 1（Python 版、秒の float）も読み込める。
/// パスは絶対パスとプロジェクトからの相対パスの両方を書くので、フォルダごと移動しても開ける。
public struct ProjectFile: Sendable, Equatable {
    public static let formatVersion = 2
    public static let fileExtension = "splitproj"

    public var sources: [URL] = []
    public var edit = EditState()
    public var position: MediaTime = .zero
    public var outputDirectory: URL?
    public var export = ExportSettings()
    public var snapToKeyframes = true
    public var mode = EditMode.single
    public var showWaveform = true
    public var loop = false
    public var savedAt: String = ""
    public var appVersion: String = ""

    public init() {}

    public enum Failure: Error, Equatable, LocalizedError {
        case malformed
        case newerFormat(Int)
        /// maxFileSize を超える
        case tooLarge
        /// 通常のファイルではない（フォルダ・名前付きパイプ・デバイスなど）
        case notAFile

        public var errorDescription: String? {
            switch self {
            case .malformed: L10n.tr("プロジェクトファイルを読み取れません。壊れているか、Split のプロジェクトではありません。")
            case .newerFormat(let version): L10n.tr("このプロジェクトは新しい版の Split で作られています (format %lld)。Split を更新してから開いてください。", version)
            case .tooLarge: L10n.tr("プロジェクトファイルが大きすぎます（32MB まで）。動画ではなく .splitproj を選んでください。")
            case .notAFile: L10n.tr("プロジェクトとして開けるのは通常のファイルだけです（フォルダなどは開けません）。")
            }
        }
    }

    // MARK: - 保存

    public func encoded(projectURL: URL?, appVersion: String, now: Date = Date()) throws -> Data {
        let baseDirectory = projectURL?.deletingLastPathComponent().standardizedFileURL
        let sources: [[String: Any]] = self.sources.map { url in
            var entry: [String: Any] = ["path": url.standardizedFileURL.path]
            if let baseDirectory, let relative = Self.relativePath(url.standardizedFileURL, from: baseDirectory) {
                entry["relative"] = relative
            }
            return entry
        }
        let clips: [[String: Any]] = edit.clips.map { clip in
            [
                "id": clip.id.uuidString,
                "start": Self.round4(clip.start.seconds), "end": Self.round4(clip.end.seconds),
                "start_flicks": clip.start.flicks, "end_flicks": clip.end.flicks,
                "name": clip.name, "note": clip.note, "seq": clip.seq, "enabled": clip.enabled,
            ]
        }
        var editDict: [String: Any] = [
            "position": Self.round4(position.seconds), "position_flicks": position.flicks, "clips": clips,
        ]
        editDict["in_point"] = edit.inPoint.map { Self.round4($0.seconds) } ?? NSNull()
        editDict["out_point"] = edit.outPoint.map { Self.round4($0.seconds) } ?? NSNull()
        if let inPoint = edit.inPoint { editDict["in_flicks"] = inPoint.flicks }
        if let outPoint = edit.outPoint { editDict["out_flicks"] = outPoint.flicks }

        var crop: Any = NSNull()
        if let ratio = export.crop { crop = [ratio.x, ratio.y, ratio.width, ratio.height] }
        let exportDict: [String: Any] = [
            "output_dir": outputDirectory?.path ?? "",
            "container": export.container.rawValue,
            "audio_mode": export.audioMode.rawValue,
            "video_preset": export.videoPreset.rawValue,
            "stream_copy": export.streamCopy,
            "cut_accuracy": export.cutAccuracy.rawValue,
            "codec": export.codec.rawValue,
            "snap_keyframes": snapToKeyframes,
            "name_template": export.nameTemplate,
            "merge_clips": export.mergeClips,
            "crop": crop,
        ]
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        let payload: [String: Any] = [
            "app": "Split", "format": Self.formatVersion, "app_version": appVersion,
            "saved_at": formatter.string(from: now),
            "sources": sources, "edit": editDict, "export": exportDict,
            "view": ["mode": mode.rawValue, "show_waveform": showWaveform, "loop": loop],
        ]
        return try JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys])
    }

    /// 原子的に書き込む（一時ファイルへ書いてから置き換える）。
    public func write(to url: URL, appVersion: String) throws {
        let data = try encoded(projectURL: url, appVersion: appVersion)
        try data.write(to: url, options: [.atomic])
    }

    // MARK: - 読み込み

    /// これより大きいファイルはプロジェクトとして読まない（誤って動画などを開いたときにメモリを使い切らない）。
    public static let maxFileSize = 32 << 20
    /// 名前テンプレートの最大長（ファイル名は 255 バイトまでなので十分）。
    static let maxTemplateLength = 1024
    /// 時刻として受け付ける大きさ（±100 年）。これを超える値は壊れているか細工されたものとして読まない
    /// （巨大な値のまま長さや差を計算させない）。
    static let maxTimeMagnitude = MediaTime.seconds(100 * 365.25 * 86_400)
    /// 通し番号の上限（次の番号を振る足し算であふれさせない）。範囲外は 0（振り直し）にする
    static let maxSequence = 1_000_000_000
    /// クリップの名前・メモの最大文字数
    static let maxTextLength = 1000

    public static func read(from url: URL) throws -> ProjectFile {
        // 中身を読む前に、通常のファイルかどうかと大きさを確かめる（名前付きパイプは読むと止まり、
        // 誤って選んだ動画はメモリを使い切る）。シンボリックリンクは指す先で判断する
        let target = url.resolvingSymlinksInPath()
        let values = try target.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
        guard values.isRegularFile == true else { throw Failure.notAFile }
        guard (values.fileSize ?? 0) <= maxFileSize else { throw Failure.tooLarge }
        return try decode(Data(contentsOf: target), projectURL: url)
    }

    public static func decode(_ data: Data, projectURL: URL?) throws -> ProjectFile {
        guard let payload = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            throw Failure.malformed
        }
        if let raw = payload["format"] {
            guard let version = boundedInt(raw, 0...10_000) else { throw Failure.malformed }
            if version > formatVersion { throw Failure.newerFormat(version) }
        }
        let baseDirectory = projectURL?.deletingLastPathComponent()
        var file = ProjectFile()

        for entry in payload["sources"] as? [Any] ?? [] {
            if let url = resolve(entry, baseDirectory: baseDirectory) { file.sources.append(url) }
        }

        let edit = payload["edit"] as? [String: Any] ?? [:]
        var state = EditState()
        for case let raw as [String: Any] in edit["clips"] as? [Any] ?? [] {
            guard let start = time(raw, flicks: "start_flicks", seconds: "start") ?? .some(.zero),
                  let end = time(raw, flicks: "end_flicks", seconds: "end") else { continue }
            let id = (raw["id"] as? String).flatMap(UUID.init(uuidString:)) ?? UUID()
            // 旧版には enabled が無い。無ければ書き出す側に倒す
            let enabled = (raw["enabled"] as? Bool) ?? true
            state.add(Clip(id: id, range: TimeRange(start: start, end: end),
                           name: text(raw["name"]), note: text(raw["note"]),
                           seq: boundedInt(raw["seq"], 0...maxSequence) ?? 0, enabled: enabled))
        }
        state.inPoint = time(edit, flicks: "in_flicks", seconds: "in_point")
        state.outPoint = time(edit, flicks: "out_flicks", seconds: "out_point")
        file.edit = state
        file.position = time(edit, flicks: "position_flicks", seconds: "position") ?? .zero

        let export = payload["export"] as? [String: Any] ?? [:]
        // 保存先は他人から受け取ったプロジェクトでも勝手な場所へ書かないよう、実在する絶対パスのフォルダだけを使う
        // （相対パス・存在しない場所は無視して「元の動画と同じフォルダ」に戻す）
        if let dir = export["output_dir"] as? String { file.outputDirectory = existingDirectory(dir) }
        var settings = ExportSettings()
        settings.container = (export["container"] as? String).flatMap(ExportSettings.Container.init(rawValue:)) ?? .sameAsSource
        settings.audioMode = (export["audio_mode"] as? String).flatMap(ExportSettings.AudioMode.init(rawValue:)) ?? .both
        settings.videoPreset = (export["video_preset"] as? String).flatMap(ExportSettings.VideoPreset.init(rawValue:)) ?? .original
        settings.streamCopy = (export["stream_copy"] as? Bool) ?? true
        settings.cutAccuracy = (export["cut_accuracy"] as? String).flatMap(ExportSettings.CutAccuracy.init(rawValue:)) ?? .roundToKeyframe
        settings.codec = (export["codec"] as? String).flatMap(ExportSettings.VideoCodec.init(rawValue:)) ?? .h264
        let template = (export["name_template"] as? String) ?? ""
        settings.nameTemplate = template.isEmpty || template.count > maxTemplateLength ? NameTemplate.defaultTemplate : template
        settings.mergeClips = (export["merge_clips"] as? Bool) ?? false
        if let crop = export["crop"] as? [Any], crop.count == 4 {
            let values = crop.compactMap(double)
            if values.count == 4 {
                settings.crop = validCrop(ExportSettings.CropRatio(x: values[0], y: values[1], width: values[2], height: values[3]))
            }
        }
        file.export = settings
        file.snapToKeyframes = (export["snap_keyframes"] as? Bool) ?? true

        let view = payload["view"] as? [String: Any] ?? [:]
        file.mode = (view["mode"] as? String).flatMap(EditMode.init(rawValue:)) ?? (state.count > 0 ? .batch : .single)
        file.showWaveform = (view["show_waveform"] as? Bool) ?? true
        file.loop = (view["loop"] as? Bool) ?? false
        file.savedAt = payload["saved_at"] as? String ?? ""
        file.appVersion = payload["app_version"] as? String ?? ""
        return file
    }

    /// 見つからない元ファイル。
    public var missingSources: [URL] {
        sources.filter { !FileManager.default.fileExists(atPath: $0.path) }
    }

    /// 既定のファイル名（最初の元ファイル名 + .splitproj）。
    public static func defaultFilename(for sources: [URL]) -> String {
        let stem = sources.first?.deletingPathExtension().lastPathComponent ?? "untitled"
        return FileNameSanitizer.sanitize(stem, fallback: "untitled") + "." + fileExtension
    }

    // MARK: - 小道具

    /// 元ファイルの場所。絶対パスはそのまま、相対パス（旧版の文字列形式を含む）はプロジェクトのフォルダから解決する。
    /// カレントディレクトリ（アプリの起動場所で変わる）を基準にはしない。
    private static func resolve(_ entry: Any, baseDirectory: URL?) -> URL? {
        if let path = entry as? String { return localURL(path, baseDirectory: baseDirectory) }
        guard let dict = entry as? [String: Any] else { return nil }
        let absolute = (dict["path"] as? String).flatMap { localURL($0, baseDirectory: baseDirectory) }
        if let absolute, FileManager.default.fileExists(atPath: absolute.path) { return absolute }
        // 絶対パスが見つからなければ、プロジェクトからの相対パスで探す（フォルダごと移動したとき）
        if let relative = dict["relative"] as? String, !relative.hasPrefix("/"), let baseDirectory {
            let candidate = baseDirectory.appendingPathComponent(relative).standardizedFileURL
            if FileManager.default.fileExists(atPath: candidate.path) { return candidate }
        }
        return absolute
    }

    private static func localURL(_ path: String, baseDirectory: URL?) -> URL? {
        guard !path.isEmpty, !path.contains("\0") else { return nil }
        if path.hasPrefix("/") { return URL(fileURLWithPath: path).standardizedFileURL }
        if path.hasPrefix("~/") { return URL(fileURLWithPath: (path as NSString).expandingTildeInPath).standardizedFileURL }
        guard let baseDirectory else { return nil }
        return baseDirectory.appendingPathComponent(path).standardizedFileURL
    }

    static func existingDirectory(_ path: String) -> URL? {
        guard path.hasPrefix("/"), !path.contains("\0") else { return nil }
        let url = URL(fileURLWithPath: path, isDirectory: true).standardizedFileURL
        var isDirectory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: url.path, isDirectory: &isDirectory), isDirectory.boolValue else { return nil }
        return url
    }

    /// 切り抜きは 0〜1 の割合で、面積があり、枠からはみ出さないものだけを受け付ける
    /// （巨大な値や NaN はピクセル換算の Int 変換で落ちるため）。
    static func validCrop(_ crop: ExportSettings.CropRatio) -> ExportSettings.CropRatio? {
        let values = [crop.x, crop.y, crop.width, crop.height]
        guard values.allSatisfy({ $0.isFinite && $0 >= 0 && $0 <= 1 }),
              crop.width > 0, crop.height > 0,
              crop.x + crop.width <= 1 + 1e-6, crop.y + crop.height <= 1 + 1e-6 else { return nil }
        return crop
    }

    private static func relativePath(_ url: URL, from base: URL) -> String? {
        let target = url.pathComponents
        let origin = base.pathComponents
        guard target.first == origin.first else { return nil }
        var common = 0
        while common < min(target.count, origin.count) && target[common] == origin[common] { common += 1 }
        let ups = Array(repeating: "..", count: origin.count - common)
        let rest = Array(target[common...])
        let parts = ups + rest
        return parts.isEmpty ? nil : parts.joined(separator: "/")
    }

    /// 時刻を読む。flicks（整数）を優先し、無いか範囲外なら秒を使う。真偽値・範囲外（±100 年超）・NaN は時刻として読まない。
    private static func time(_ dict: [String: Any], flicks: String, seconds: String) -> MediaTime? {
        if let number = dict[flicks] as? NSNumber, !isBoolean(number) {
            let approximate = number.doubleValue
            if approximate.isFinite, abs(approximate) <= Double(maxTimeMagnitude.flicks) {
                return MediaTime(flicks: number.int64Value)
            }
        }
        if let value = double(dict[seconds] as Any), value.isFinite, abs(value) <= maxTimeMagnitude.seconds {
            return MediaTime(seconds: value)
        }
        return nil
    }

    private static func isBoolean(_ number: NSNumber) -> Bool { CFGetTypeID(number) == CFBooleanGetTypeID() }

    /// 範囲内の整数だけを返す（巨大な数・小数・真偽値は nil。NSNumber の intValue は範囲外で値が定まらないため）。
    private static func boundedInt(_ value: Any?, _ range: ClosedRange<Int>) -> Int? {
        guard let value else { return nil }
        if let number = value as? NSNumber {
            guard !isBoolean(number) else { return nil }
            let approximate = number.doubleValue
            guard approximate.isFinite, approximate == approximate.rounded(),
                  approximate >= Double(range.lowerBound), approximate <= Double(range.upperBound) else { return nil }
            return number.intValue
        }
        if let text = value as? String, let number = Int(text.trimmingCharacters(in: .whitespaces)), range.contains(number) {
            return number
        }
        return nil
    }

    /// 名前・メモ。文字列でなければ空、長すぎれば maxTextLength 文字で切る。
    private static func text(_ value: Any?) -> String {
        guard let string = value as? String else { return "" }
        return string.count > maxTextLength ? String(string.prefix(maxTextLength)) : string
    }

    private static func double(_ value: Any) -> Double? {
        if value is NSNull { return nil }
        if let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() { return number.doubleValue }
        if let text = value as? String { return Double(text) }
        return nil
    }

    private static func round4(_ value: Double) -> Double { (value * 10_000).rounded() / 10_000 }
}
