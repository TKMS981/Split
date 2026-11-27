import Foundation
import Testing
@testable import SplitCore

@Suite("ファイル名テンプレート")
struct NameTemplateTests {
    let date: Date = {
        var components = DateComponents()
        components.year = 2026; components.month = 9; components.day = 16; components.hour = 14; components.minute = 30
        return Calendar.current.date(from: components)!
    }()

    @Test func defaultTemplate() {
        let name = NameTemplate.render(NameTemplate.defaultTemplate, stem: "holiday", index: 3, clip: clip(0, 1), date: date)
        #expect(name == "holiday_03")
    }

    @Test func allVariables() {
        let item = clip(12.5, 18.25, "opening", "景色良い")
        let name = NameTemplate.render("{stem}-{index}-{start_tc}-{end_tc}-{duration}-{name}-{note}-{date}-{time}",
                                       stem: "holiday", index: 3, clip: item, date: date)
        #expect(name == "holiday-3-000012_500-000018_250-000005_750-opening-景色良い-20260916-1430")
    }

    @Test func formatSpecs() throws {
        let context: [String: NameTemplate.Value] = ["index": .integer(7), "stem": .string("ab")]
        #expect(try NameTemplate.expand("{index:03d}", context) == "007")
        #expect(try NameTemplate.expand("{index:3}", context) == "  7")
        #expect(try NameTemplate.expand("{index:<3}|", context) == "7  |")
        #expect(try NameTemplate.expand("{stem:>4}", context) == "  ab")
        #expect(try NameTemplate.expand("{stem:_^6}", context) == "__ab__")
        #expect(try NameTemplate.expand("{{{index}}}", context) == "{7}")
        #expect(throws: NameTemplate.Failure.invalidFormat) { try NameTemplate.expand("{stem:d}", context) }
        #expect(throws: NameTemplate.Failure.unknownVariable("foo")) { try NameTemplate.expand("{foo}", context) }
        #expect(throws: NameTemplate.Failure.invalidFormat) { try NameTemplate.expand("{index", context) }
        #expect(throws: NameTemplate.Failure.invalidFormat) { try NameTemplate.expand("}", context) }
        #expect(throws: NameTemplate.Failure.invalidFormat) { try NameTemplate.expand("{}", context) }
    }

    @Test func hugeFieldWidthIsRejected() {
        #expect(NameTemplate.validationError("{stem:99999999}") != nil)
        #expect(NameTemplate.validationError("{stem:.99999999}") != nil)
        #expect(NameTemplate.validationError("{index:0255d}") == nil)
        #expect(NameTemplate.validationError("{index:0256d}") != nil)
    }

    @Test func brokenTemplateFallsBackToDefault() {
        #expect(NameTemplate.render("{oops}", stem: "v", index: 2, clip: clip(0, 1), date: date) == "v_02")
        #expect(NameTemplate.render("{name}", stem: "v", index: 2, clip: clip(0, 1), date: date) == "v_02")  // 空になる
    }

    @Test func validationMessages() {
        #expect(NameTemplate.validationError("{stem}_{index:02d}") == nil)
        #expect(NameTemplate.validationError("") == nil)
        #expect(NameTemplate.validationError("{oops}") == "使用できない変数 {oops} が含まれています。")
        #expect(NameTemplate.validationError("{index:zz}")?.contains("書式") == true)
        #expect(NameTemplate.validationError("{name}") == "ファイル名が空になります。")
    }

    @Test func namedClipWinsOverTemplate() {
        let item = clip(0, 1, "my/clip")
        #expect(NameTemplate.outputFilename(for: item, stem: "v", index: 1, ext: "mp4", template: "{stem}") == "my_clip.mp4")
    }
}

@Suite("プロジェクトファイル")
struct ProjectFileTests {
    func temporaryDirectory() throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("split-tests-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    @Test func roundTripKeepsEverything() throws {
        let directory = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let source = directory.appendingPathComponent("x.mp4")
        FileManager.default.createFile(atPath: source.path, contents: Data())

        var file = ProjectFile()
        file.sources = [source]
        var state = EditState()
        state.add(Clip(range: TimeRange(start: MediaTime(value: 1001, timescale: 30000), end: s(3)), name: "a", note: "n"))
        state.add(Clip(range: TimeRange(seconds: 4, 5), enabled: false))
        state.inPoint = s(1)
        state.outPoint = s(2)
        file.edit = state
        file.position = s(1.25)
        file.export.audioMode = .audioWAV
        file.export.cutAccuracy = .exact
        file.export.crop = .init(x: 0.1, y: 0.2, width: 0.3, height: 0.4)
        file.mode = .batch
        file.loop = true

        let url = directory.appendingPathComponent("p.splitproj")
        try file.write(to: url, appVersion: "2.0.0")
        let loaded = try ProjectFile.read(from: url)
        #expect(loaded.sources.map(\.lastPathComponent) == ["x.mp4"])
        #expect(loaded.edit == file.edit)                      // flicks なので誤差なし
        #expect(loaded.position == s(1.25))
        #expect(loaded.export == file.export)
        #expect(loaded.mode == .batch && loaded.loop)
    }

    @Test func readsPythonVersionProjects() throws {
        let legacy = """
        {"app": "Split", "format": 1, "app_version": "1.0.0", "saved_at": "2026-09-16T14:30:00",
         "sources": [{"path": "/nowhere/a.mp4", "relative": "a.mp4"}],
         "edit": {"in_point": 1.5, "out_point": null, "position": 2.0,
                  "clips": [{"start": 0.0, "end": 1.0, "name": "x", "note": "", "seq": 1},
                            {"start": 2.0, "end": 3.0, "name": "", "note": "m", "seq": 2, "enabled": false}]},
         "export": {"output_dir": "", "container": ".mov", "audio_mode": "映像のみ（無音）",
                    "video_preset": "480p (SD)", "stream_copy": false, "snap_keyframes": false,
                    "name_template": "", "merge_clips": true, "crop": [0.1, 0.1, 0.5, 0.5]},
         "view": {"mode": "複数一括", "show_waveform": false, "loop": false}}
        """
        let file = try ProjectFile.decode(Data(legacy.utf8), projectURL: URL(fileURLWithPath: "/tmp/p.splitproj"))
        #expect(file.edit.clips.count == 2)
        #expect(file.edit.clips[0].enabled)                   // 旧版の項目は書き出す側に倒す
        #expect(!file.edit.clips[1].enabled)
        #expect(file.edit.inPoint == s(1.5) && file.edit.outPoint == nil)
        #expect(file.export.container == .mov && file.export.audioMode == .videoOnly)
        #expect(file.export.videoPreset == .p480 && !file.export.streamCopy && file.export.mergeClips)
        #expect(file.export.nameTemplate == NameTemplate.defaultTemplate)
        #expect(!file.snapToKeyframes && !file.showWaveform && file.mode == .batch)
        #expect(file.export.crop == .init(x: 0.1, y: 0.1, width: 0.5, height: 0.5))
    }

    @Test func rejectsGarbageAndNewerFormats() {
        #expect(throws: ProjectFile.Failure.malformed) { try ProjectFile.decode(Data("[1,2]".utf8), projectURL: nil) }
        #expect(throws: ProjectFile.Failure.malformed) { try ProjectFile.decode(Data("{".utf8), projectURL: nil) }
        #expect(throws: ProjectFile.Failure.newerFormat(9)) { try ProjectFile.decode(Data(#"{"format": 9}"#.utf8), projectURL: nil) }
    }

    @Test func relativePathFindsMovedSources() throws {
        let directory = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let source = directory.appendingPathComponent("media/a.mp4")
        try FileManager.default.createDirectory(at: source.deletingLastPathComponent(), withIntermediateDirectories: true)
        FileManager.default.createFile(atPath: source.path, contents: Data())
        let json = #"{"format": 2, "sources": [{"path": "/old/place/a.mp4", "relative": "media/a.mp4"}]}"#
        let file = try ProjectFile.decode(Data(json.utf8), projectURL: directory.appendingPathComponent("p.splitproj"))
        #expect(file.sources.first?.standardizedFileURL.path == source.standardizedFileURL.path)
    }

    /// 他人から受け取ったプロジェクト: 保存先・切り抜き・テンプレート・相対パスの不正な値を受け付けない。
    @Test func untrustedProjectValuesAreSanitized() throws {
        let directory = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let json = """
        {"format": 2, "sources": ["clips/b.mp4", {"path": "relative/c.mp4"}],
         "export": {"output_dir": "../../Library/LaunchAgents", "crop": [1e300, 0, 0.5, 0.5],
                    "name_template": "{stem:99999999999}"}}
        """
        let projectURL = directory.appendingPathComponent("p.splitproj")
        let file = try ProjectFile.decode(Data(json.utf8), projectURL: projectURL)
        #expect(file.outputDirectory == nil)                   // 相対パスの保存先は使わない
        #expect(file.export.crop == nil)                       // 範囲外の切り抜きは捨てる（Int 変換で落ちない）
        // 相対パスはカレントディレクトリではなくプロジェクトのフォルダから解決する
        #expect(file.sources.map(\.path) == [directory.appendingPathComponent("clips/b.mp4").standardizedFileURL.path,
                                              directory.appendingPathComponent("relative/c.mp4").standardizedFileURL.path])
        // 巨大な幅の書式は展開せず既定の名前へ戻る
        let name = NameTemplate.render(file.export.nameTemplate, stem: "a", index: 1, clip: Clip(range: TimeRange(seconds: 0, 1)))
        #expect(name == "a_01")

        let missing = #"{"format": 2, "export": {"output_dir": "/nowhere/at/all"}}"#
        #expect(try ProjectFile.decode(Data(missing.utf8), projectURL: projectURL).outputDirectory == nil)
        let existing = #"{"format": 2, "export": {"output_dir": "\#(directory.path)"}}"#
        #expect(try ProjectFile.decode(Data(existing.utf8), projectURL: projectURL).outputDirectory?.path
                == directory.standardizedFileURL.path)
    }

    @Test func cropValidation() {
        #expect(ProjectFile.validCrop(.init(x: 0.1, y: 0.1, width: 0.5, height: 0.5)) != nil)
        #expect(ProjectFile.validCrop(.init(x: 0, y: 0, width: 1, height: 1)) != nil)
        #expect(ProjectFile.validCrop(.init(x: 0.6, y: 0, width: 0.6, height: 0.5)) == nil)
        #expect(ProjectFile.validCrop(.init(x: -0.1, y: 0, width: 0.5, height: 0.5)) == nil)
        #expect(ProjectFile.validCrop(.init(x: 0, y: 0, width: 0, height: 0.5)) == nil)
        #expect(ProjectFile.validCrop(.init(x: .nan, y: 0, width: 0.5, height: 0.5)) == nil)
    }
}
