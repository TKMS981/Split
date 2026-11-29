import Foundation
import Testing
@testable import SplitCore

// 共通仕様のベクタ（リポジトリの spec/vectors/*.json）を SplitCore で確かめる。
// Windows 版（SplitWin）も同じファイルを読むので、ここが通れば両方の版が同じ結果を出す。
// ベクタの形式は spec/SPEC-CORE.md §10。作り直しは `python -I spec/tools/gen_vectors.py`。

private let vectorDirectory = URL(fileURLWithPath: #filePath)
    .deletingLastPathComponent()   // SplitCoreTests
    .deletingLastPathComponent()   // Tests
    .deletingLastPathComponent()   // SplitMac
    .deletingLastPathComponent()   // リポジトリ
    .appendingPathComponent("spec/vectors")

private func loadCases(_ name: String) throws -> [[String: Any]] {
    let data = try Data(contentsOf: vectorDirectory.appendingPathComponent(name))
    let root = try #require(try JSONSerialization.jsonObject(with: data) as? [String: Any])
    #expect(root["schema"] as? Int == 1, "\(name): schema")
    return try #require(root["cases"] as? [[String: Any]])
}

// MARK: - 値の取り出し（JSON の null と「無し」は nil）

private func int64(_ value: Any?) -> Int64? {
    guard let number = value as? NSNumber else { return nil }
    return number.int64Value
}

private func int(_ value: Any?) -> Int? { (value as? NSNumber)?.intValue }

private func double(_ value: Any?) -> Double? { (value as? NSNumber)?.doubleValue }

private func time(_ value: Any?) -> MediaTime? { int64(value).map { MediaTime(flicks: $0) } }

private func times(_ value: Any?) -> [MediaTime] {
    ((value as? [Any]) ?? []).compactMap { time($0) }
}

private func string(_ value: Any?) -> String { value as? String ?? "" }

private func range(_ value: Any?) -> TimeRange {
    let pair = times(value)
    return TimeRange(start: pair[0], end: pair[1])
}

// MARK: - 列挙値のコード（SPEC-CORE.md §7.4）

private let containers: [String: ExportSettings.Container] = [
    "same_as_source": .sameAsSource, "mp4": .mp4, "mov": .mov, "mkv": .mkv, "webm": .webm,
]
private let audioModes: [String: ExportSettings.AudioMode] = [
    "both": .both, "video_only": .videoOnly, "audio_mp3": .audioMP3, "audio_aac": .audioAAC, "audio_wav": .audioWAV,
]
private let videoPresets: [String: ExportSettings.VideoPreset] = ["original": .original, "p720": .p720, "p480": .p480, "gif": .gif]
private let cutAccuracies: [String: ExportSettings.CutAccuracy] = ["round_to_keyframe": .roundToKeyframe, "exact": .exact]
private let codecs: [String: ExportSettings.VideoCodec] = ["h264": .h264, "hevc": .hevc]
private let modes: [String: EditMode] = ["single": .single, "batch": .batch]

/// 再エンコードの理由コード → 表示の原文（SPEC-CORE.md §6.2）
private let reasonTexts: [String: String] = [
    "wav_conversion": "WAV への変換", "audio_conversion": "音声の変換", "gif_conversion": "GIF への変換",
    "resolution_change": "解像度の変更", "crop": "クロップ", "stream_copy_off": "無劣化カットが OFF",
    "container_incompatible": "コンテナ非互換", "no_keyframe_info": "キーフレーム情報なし",
    "start_off_keyframe": "開始がキーフレーム外",
]

private func code<Value: Equatable>(_ value: Value, in table: [String: Value]) -> String? {
    table.first { $0.value == value }?.key
}

private func reasonCode(_ reason: String) -> String? {
    reasonTexts.first { L10n.tr($0.value) == reason }?.key
}

private func settings(_ value: Any?) -> ExportSettings {
    let dict = value as? [String: Any] ?? [:]
    var result = ExportSettings()
    if let raw = dict["container"] as? String, let item = containers[raw] { result.container = item }
    if let raw = dict["audio_mode"] as? String, let item = audioModes[raw] { result.audioMode = item }
    if let raw = dict["video_preset"] as? String, let item = videoPresets[raw] { result.videoPreset = item }
    if let raw = dict["cut_accuracy"] as? String, let item = cutAccuracies[raw] { result.cutAccuracy = item }
    if let flag = dict["stream_copy"] as? Bool { result.streamCopy = flag }
    if let crop = dict["crop"] as? [Any] {
        let values = crop.compactMap { double($0) }
        result.crop = ExportSettings.CropRatio(x: values[0], y: values[1], width: values[2], height: values[3])
    }
    return result
}

/// 書き出し方式を、ベクタと同じ形（method・reason・shift）にする。
private func describe(_ method: ExportMethod) -> [String: String] {
    switch method {
    case .passthroughExact:
        return ["method": "passthrough_exact"]
    case .passthroughRounded(let shift):
        return ["method": "passthrough_rounded", "shift": String(shift.flicks)]
    case .reencode(let reason):
        return ["method": "reencode", "reason": reasonCode(reason) ?? "?\(reason)"]
    }
}

private func describeExpected(_ expected: [String: Any]) -> [String: String] {
    var result = ["method": string(expected["method"])]
    if let reason = expected["reason"] as? String { result["reason"] = reason }
    if let shift = int64(expected["shift"]) { result["shift"] = String(shift) }
    return result
}

@Suite("共通仕様のベクタ")
struct SpecVectorTests {
    @Test func allVectorFilesArePresent() throws {
        let names = try FileManager.default.contentsOfDirectory(atPath: vectorDirectory.path).filter { $0.hasSuffix(".json") }
        #expect(Set(names) == ["mediatime.json", "framerate.json", "timecode.json", "filename.json", "nametemplate.json",
                               "cut.json", "snapping.json", "clamp.json", "timeline.json", "export.json", "project.json"])
        var total = 0
        for name in names { total += try loadCases(name).count }
        #expect(total == 384, "ベクタの件数が変わった（SPEC-CORE.md §10.1 の表も直す）")
    }

    @Test func mediaTime() throws {
        for (index, item) in try loadCases("mediatime.json").enumerated() {
            let op = string(item["op"])
            let expected = int64(item["expected"])
            let a = time(item["a"]) ?? .zero
            var actual: Int64?
            switch op {
            case "from_seconds": actual = MediaTime(seconds: double(item["seconds"]) ?? .nan).flicks
            case "from_value": actual = MediaTime(value: int64(item["value"])!, timescale: Int32(int64(item["timescale"])!)).flicks
            case "to_value": actual = time(item["flicks"])!.value(timescale: Int32(int64(item["timescale"])!))
            case "add": actual = (a + time(item["b"])!).flicks
            case "sub": actual = (a - time(item["b"])!).flicks
            case "neg": actual = (-a).flicks
            case "mul": actual = (a * int64(item["b"])!).flicks
            case "div": actual = (a / int64(item["b"])!).flicks
            case "milliseconds": actual = MediaTime.milliseconds(int64(item["value"])!).flicks
            case "microseconds": actual = MediaTime.microseconds(int64(item["value"])!).flicks
            default: Issue.record("mediatime.json#\(index): 知らない op \(op)")
            }
            #expect(actual == expected, "mediatime.json#\(index) \(op) \(item)")
        }
    }

    @Test func frameRate() throws {
        for (index, item) in try loadCases("framerate.json").enumerated() {
            let op = string(item["op"])
            let pair = (item["rate"] as? [Any])?.compactMap { int64($0) } ?? []
            let rate = pair.count == 2 ? FrameRate(pair[0], pair[1]) : FrameRate(30)
            switch op {
            case "approximately":
                let result = FrameRate(approximately: double(item["fps"])!).map { [$0.numerator, $0.denominator] }
                let expected = (item["expected"] as? [Any])?.compactMap { int64($0) }
                #expect(result == expected, "framerate.json#\(index) fps=\(item["fps"] ?? "")")
            case "frame_duration":
                #expect(rate.frameDuration.flicks == int64(item["expected"]), "framerate.json#\(index)")
            case "frame_index":
                #expect(rate.frameIndex(at: time(item["time"])!) == int64(item["expected"]), "framerate.json#\(index)")
            case "time_of_frame":
                #expect(rate.time(ofFrame: int64(item["index"])!).flicks == int64(item["expected"]), "framerate.json#\(index)")
            default:
                Issue.record("framerate.json#\(index): 知らない op \(op)")
            }
        }
    }

    @Test func timecode() throws {
        let tooLong = L10n.tr("時間が長すぎます（999999 時間まで）。")
        for (index, item) in try loadCases("timecode.json").enumerated() {
            let op = string(item["op"])
            let label = "timecode.json#\(index) \(op) \(item["text"] ?? item["flicks"] ?? "")"
            switch op {
            case "format":
                let withMS = item["with_ms"] as? Bool ?? true
                #expect(Timecode.format(time(item["flicks"])!, withMilliseconds: withMS) == string(item["expected"]), "\(label)")
            case "format_seconds":
                // NaN は JSON に書けないので seconds が無い（note に書いてある）
                #expect(Timecode.format(seconds: double(item["seconds"]) ?? .nan) == string(item["expected"]), "\(label)")
            case "format_duration":
                #expect(Timecode.formatDuration(time(item["flicks"])!) == string(item["expected"]), "\(label)")
            case "for_filename":
                #expect(Timecode.forFilename(time(item["flicks"])!) == string(item["expected"]), "\(label)")
            case "parse":
                #expect(Timecode.parse(string(item["text"]))?.flicks == int64(item["expected"]), "\(label)")
            case "parse_error":
                let message = Timecode.parseError(string(item["text"]))
                let actual = message == nil ? "none" : (message == tooLong ? "too_long" : "invalid")
                #expect(actual == string(item["expected"]), "\(label)")
            default:
                Issue.record("timecode.json#\(index): 知らない op \(op)")
            }
        }
    }

    @Test func fileNames() throws {
        for (index, item) in try loadCases("filename.json").enumerated() {
            let op = string(item["op"])
            switch op {
            case "sanitize":
                let actual = FileNameSanitizer.sanitize(string(item["name"]), fallback: string(item["fallback"]))
                #expect(actual == string(item["expected"]), "filename.json#\(index) \(item["name"] ?? "")")
                // 正規化（NFC）まで一致すること（Swift の == は正規化の違いを同じとみなすので、スカラーで比べる）
                #expect(Array(actual.unicodeScalars) == Array(string(item["expected"]).unicodeScalars), "filename.json#\(index) スカラー")
            case "collision_equal":
                let equal = FileNaming.collisionKey(string(item["a"])) == FileNaming.collisionKey(string(item["b"]))
                #expect(equal == (item["expected"] as? Bool), "filename.json#\(index) \(item["a"] ?? "") / \(item["b"] ?? "")")
            case "unique":
                let directory = URL(fileURLWithPath: string(item["directory"]), isDirectory: true)
                let taken = Set(((item["taken"] as? [Any]) ?? []).map { string($0) })
                let existing = ((item["existing"] as? [Any]) ?? []).map { string($0) }
                let result = FileNaming.uniqueURL(directory.appendingPathComponent(string(item["filename"])), taken: taken,
                                                  exists: { url in existing.contains(url.path) })
                #expect(result.path == string(item["expected"]), "filename.json#\(index) \(item["filename"] ?? "")")
            default:
                Issue.record("filename.json#\(index): 知らない op \(op)")
            }
        }
    }

    @Test func nameTemplates() throws {
        func expandResult(_ template: String, _ context: [String: NameTemplate.Value]) -> [String: String] {
            do {
                return ["ok": try NameTemplate.expand(template, context)]
            } catch .unknownVariable(let name) {
                return ["error": "unknown_variable", "name": name]
            } catch {
                return ["error": "invalid_format"]
            }
        }
        for (index, item) in try loadCases("nametemplate.json").enumerated() {
            let op = string(item["op"])
            let template = string(item["template"])
            let label = "nametemplate.json#\(index) \(op) \(template)"
            switch op {
            case "expand":
                var context: [String: NameTemplate.Value] = [:]
                for (key, value) in item["context"] as? [String: Any] ?? [:] {
                    if let text = value as? String { context[key] = .string(text) } else if let number = int(value) { context[key] = .integer(number) }
                }
                let expected = (item["expected"] as? [String: Any] ?? [:]).mapValues { string($0) }
                #expect(expandResult(template, context) == expected, "\(label)")
            case "render":
                let clip = Clip(range: TimeRange(start: time(item["start"])!, end: time(item["end"])!),
                                name: string(item["name"]), note: string(item["note"]))
                let actual = NameTemplate.render(template, stem: string(item["stem"]), index: int(item["index"])!, clip: clip)
                #expect(actual == string(item["expected"]), "\(label)")
            case "validation_error":
                let expectedCode = string(item["expected"])
                let expected: String? = switch expectedCode {
                case "none": nil
                case "empty_name": L10n.tr("ファイル名が空になります。")
                case "invalid_format": L10n.tr("書式の指定が不正です (例: {index:02d})。")
                default: L10n.tr("使用できない変数 {%@} が含まれています。", String(expectedCode.dropFirst("unknown_variable:".count)))
                }
                #expect(NameTemplate.validationError(template) == expected, "\(label)")
            case "output_filename":
                let clip = Clip(range: TimeRange(start: time(item["start"])!, end: time(item["end"])!), name: string(item["clip_name"]))
                let actual = NameTemplate.outputFilename(for: clip, stem: string(item["stem"]), index: int(item["index"])!,
                                                         ext: string(item["ext"]), template: template)
                #expect(actual == string(item["expected"]), "\(label)")
            default:
                Issue.record("nametemplate.json#\(index): 知らない op \(op)")
            }
        }
    }

    @Test func cutting() throws {
        for (index, item) in try loadCases("cut.json").enumerated() {
            let label = "cut.json#\(index) \(item["name"] ?? "")"
            let region = range(item["region"])
            if let sequence = item["sequence"] as? [[String: Any]] {
                // 連続カット（同じ状態に続けて切る）
                var state = EditState()
                for step in sequence {
                    let plan = try #require(CutPlanner.plan(clips: state.clips, at: time(step["at"])!, region: region), "\(label)")
                    state.applyCut(plan)
                    let expected = ((step["ranges_after"] as? [Any]) ?? []).map { times($0) }
                    #expect(state.clips.map { [$0.start, $0.end] } == expected, "\(label)")
                }
                continue
            }
            // ベクタの id ↔ UUID
            var ids: [UUID: String] = [:]
            var clips: [Clip] = []
            for raw in item["clips"] as? [[String: Any]] ?? [] {
                let clip = Clip(range: TimeRange(start: time(raw["start"])!, end: time(raw["end"])!))
                ids[clip.id] = string(raw["id"])
                clips.append(clip)
            }
            let keyframes = times(item["keyframes"])
            let snap = Snapping.cutSnapper(keyframes: keyframes, enabled: item["snap"] as? Bool ?? false)
            let plan = CutPlanner.plan(clips: clips, at: time(item["at"])!, region: region, snap: snap)
            guard let expected = item["expected"] as? [String: Any] else {
                #expect(plan == nil, "\(label): 切れないはず")
                continue
            }
            let found = try #require(plan, "\(label): 切れるはず")
            #expect(found.at == time(expected["at"]), "\(label) at")
            #expect(found.low == time(expected["low"]), "\(label) low")
            #expect(found.high == time(expected["high"]), "\(label) high")
            #expect(found.targets.map { ids[$0] ?? "?" } == ((expected["targets"] as? [Any]) ?? []).map { string($0) }, "\(label) targets")
            let base = (expected["base"] as? [Any]).map { range($0) }
            #expect(found.base == base, "\(label) base")
            var state = EditState(clips: clips)
            state.applyCut(found)
            let after = (expected["clips_after"] as? [[String: Any]] ?? []).map {
                "\(int64($0["start"]) ?? 0)-\(int64($0["end"]) ?? 0)-\($0["from"] as? String ?? "new")"
            }
            #expect(state.clips.map { "\($0.start.flicks)-\($0.end.flicks)-\(ids[$0.id] ?? "new")" } == after, "\(label) clips_after")
        }
    }

    @Test func snapping() throws {
        for (index, item) in try loadCases("snapping.json").enumerated() {
            let found = Snapping.nearestKeyframe(times(item["keyframes"]), to: time(item["time"])!, tolerance: time(item["tolerance"]),
                                                 low: time(item["low"]), high: time(item["high"]))
            #expect(found?.flicks == int64(item["expected"]), "snapping.json#\(index)")
        }
    }

    @Test func clampingLoadedProjects() throws {
        for (index, item) in try loadCases("clamp.json").enumerated() {
            let label = "clamp.json#\(index) \(item["name"] ?? "")"
            var state = EditState()
            for pair in item["clips"] as? [Any] ?? [] {
                let values = times(pair)
                state.add(range: TimeRange(start: values[0], end: values[1]))
            }
            state.inPoint = time(item["in_point"])
            state.outPoint = time(item["out_point"])
            let result = state.clamp(to: time(item["duration"])!)
            let expected = item["expected"] as? [String: Any] ?? [:]
            #expect(result.removed == int(expected["removed"]), "\(label) removed")
            #expect(result.trimmed == int(expected["trimmed"]), "\(label) trimmed")
            #expect(state.clips.map { [$0.start, $0.end] } == ((expected["clips"] as? [Any]) ?? []).map { times($0) }, "\(label) clips")
            #expect(state.inPoint == time(expected["in_point"]), "\(label) in")
            #expect(state.outPoint == time(expected["out_point"]), "\(label) out")
        }
    }

    @Test func timelineMapping() throws {
        for (index, item) in try loadCases("timeline.json").enumerated() {
            let durations = times(item["durations"])
            let assets = durations.enumerated().map { offset, duration in
                MediaAsset(url: URL(fileURLWithPath: "/tmp/part\(offset).mp4"), info: MediaInfo(duration: duration))
            }
            let timeline = Timeline(assets: assets)
            let ranges = timeline.sourceRanges(for: TimeRange(start: time(item["start"])!, end: time(item["end"])!))
            let actual = ranges.map { piece in
                let part = assets.firstIndex { $0.id == piece.assetID } ?? -1
                return "\(part):\(piece.range.start.flicks)-\(piece.range.end.flicks)@\(piece.timelineStart.flicks)"
            }
            let expected = (item["expected"] as? [[String: Any]] ?? []).map {
                "\(int($0["part"]) ?? -1):\(int64($0["start"]) ?? 0)-\(int64($0["end"]) ?? 0)@\(int64($0["timeline_start"]) ?? 0)"
            }
            #expect(actual == expected, "timeline.json#\(index)")
        }
    }

    @Test func exportDecisions() throws {
        for (index, item) in try loadCases("export.json").enumerated() {
            let op = string(item["op"])
            let label = "export.json#\(index) \(op)"
            let options = settings(item["settings"])
            // capability が文字列なら「無劣化コピーできない」。理由はメディア層が出す原文の代わりに既定の文言を使う
            let capability = item["capability"] is String ? PassthroughCapability(supported: false) : .supported
            switch op {
            case "segment":
                let source = SourceRange(assetID: UUID(), range: TimeRange(start: time(item["start"])!, end: time(item["end"])!),
                                         timelineStart: .zero)
                let decision = ExportStrategy.decide(source, keyframes: times(item["keyframes"]), settings: options, capability: capability)
                let expected = item["expected"] as? [String: Any] ?? [:]
                #expect(describe(decision.method) == describeExpected(expected), "\(label)")
                #expect(decision.actualRange.start == time(expected["start"]), "\(label) start")
                #expect(decision.actualRange.end == time(expected["end"]), "\(label) end")
            case "output":
                var keyframesByAsset: [UUID: [MediaTime]] = [:]
                var segments: [SourceRange] = []
                for raw in item["segments"] as? [[String: Any]] ?? [] {
                    let id = UUID()
                    keyframesByAsset[id] = times(raw["keyframes"])
                    segments.append(SourceRange(assetID: id, range: TimeRange(start: time(raw["start"])!, end: time(raw["end"])!),
                                                timelineStart: .zero))
                }
                let output = PlannedOutput(number: 1, clip: Clip(range: TimeRange(seconds: 0, 1)),
                                           destination: URL(fileURLWithPath: "/tmp/out.mp4"), segments: segments)
                let decision = ExportStrategy.decide(output, keyframes: { keyframesByAsset[$0] ?? [] }, settings: options,
                                                     capability: capability)
                let expected = item["expected"] as? [String: Any] ?? [:]
                #expect(describe(decision.method) == describeExpected(expected), "\(label)")
                let expectedRanges = (expected["segments"] as? [[String: Any]] ?? []).map { [time($0["start"]), time($0["end"])] }
                #expect(decision.segments.map { [Optional($0.actualRange.start), Optional($0.actualRange.end)] } == expectedRanges,
                        "\(label) segments")
            case "pixel_rect":
                let crop = (item["crop"] as? [Any] ?? []).compactMap { double($0) }
                let rect = ExportSettings.CropRatio(x: crop[0], y: crop[1], width: crop[2], height: crop[3])
                    .pixelRect(frameWidth: int(item["width"])!, frameHeight: int(item["height"])!)
                let expected = (item["expected"] as? [String: Any]).map {
                    ExportSettings.PixelRect(x: int($0["x"])!, y: int($0["y"])!, width: int($0["width"])!, height: int($0["height"])!)
                }
                #expect(rect == expected, "\(label) \(crop)")
            case "output_extension":
                #expect(options.outputExtension(sourceExtension: string(item["source_extension"])) == string(item["expected"]), "\(label)")
            default:
                Issue.record("export.json#\(index): 知らない op \(op)")
            }
        }
    }

    @Test func projectFiles() throws {
        for (index, item) in try loadCases("project.json").enumerated() {
            let label = "project.json#\(index) \(item["name"] ?? "")"
            let data = try JSONSerialization.data(withJSONObject: item["json"] ?? NSNull(), options: [.fragmentsAllowed])
            let expected = item["expected"] as? [String: Any] ?? [:]
            let file: ProjectFile
            do {
                file = try ProjectFile.decode(data, projectURL: nil)
            } catch let failure as ProjectFile.Failure {
                let actual = switch failure {
                case .malformed: "malformed"
                case .newerFormat(let version): "newer_format:\(version)"
                case .tooLarge: "too_large"
                case .notAFile: "not_a_file"
                }
                #expect(actual == expected["error"] as? String, "\(label)")
                continue
            }
            let ok = try #require(expected["ok"] as? [String: Any], "\(label): 誤りになるはず \(expected)")
            let clips = (ok["clips"] as? [[String: Any]] ?? []).map {
                "\(int64($0["start"]) ?? 0)-\(int64($0["end"]) ?? 0)|\(string($0["name"]))|\(string($0["note"]))|\(int($0["seq"]) ?? -1)|\($0["enabled"] as? Bool ?? false)"
            }
            #expect(file.edit.clips.map { "\($0.start.flicks)-\($0.end.flicks)|\($0.name)|\($0.note)|\($0.seq)|\($0.enabled)" } == clips,
                    "\(label) clips")
            #expect(file.edit.inPoint == time(ok["in_point"]), "\(label) in")
            #expect(file.edit.outPoint == time(ok["out_point"]), "\(label) out")
            #expect(file.position == time(ok["position"]), "\(label) position")
            let export = ok["export"] as? [String: Any] ?? [:]
            #expect(code(file.export.container, in: containers) == export["container"] as? String, "\(label) container")
            #expect(code(file.export.audioMode, in: audioModes) == export["audio_mode"] as? String, "\(label) audio_mode")
            #expect(code(file.export.videoPreset, in: videoPresets) == export["video_preset"] as? String, "\(label) video_preset")
            #expect(code(file.export.cutAccuracy, in: cutAccuracies) == export["cut_accuracy"] as? String, "\(label) cut_accuracy")
            #expect(code(file.export.codec, in: codecs) == export["codec"] as? String, "\(label) codec")
            #expect(file.export.streamCopy == export["stream_copy"] as? Bool, "\(label) stream_copy")
            #expect(file.export.mergeClips == export["merge_clips"] as? Bool, "\(label) merge_clips")
            #expect(file.export.nameTemplate == string(export["name_template"]), "\(label) name_template")
            let crop = (export["crop"] as? [Any])?.compactMap { double($0) }
            #expect(file.export.crop.map { [$0.x, $0.y, $0.width, $0.height] } == crop, "\(label) crop")
            #expect(file.snapToKeyframes == ok["snap_keyframes"] as? Bool, "\(label) snap_keyframes")
            #expect(code(file.mode, in: modes) == ok["mode"] as? String, "\(label) mode")
            #expect(file.showWaveform == ok["show_waveform"] as? Bool, "\(label) show_waveform")
            #expect(file.loop == ok["loop"] as? Bool, "\(label) loop")
        }
    }
}
