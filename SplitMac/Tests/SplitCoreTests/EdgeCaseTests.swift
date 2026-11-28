import Foundation
import Testing
@testable import SplitCore

// 境界値・異常系のテスト（負数・0・巨大な数・空のデータ・文字コード）。
// 他人から受け取ったプロジェクトや、壊れた動画の値がそのまま入ってきても、落ちずに扱えることを確かめる。

private let maxTime = MediaTime(flicks: .max)
private let minTime = MediaTime(flicks: .min)

@Suite("境界値: 時間の計算")
struct MediaTimeBoundaryTests {
    @Test func arithmeticSaturatesInsteadOfTrapping() {
        #expect(maxTime + MediaTime(flicks: 1) == maxTime)
        #expect(minTime - MediaTime(flicks: 1) == minTime)
        #expect(-minTime == maxTime)
        #expect(maxTime * 2 == maxTime)
        #expect(maxTime * -2 == minTime)
        var up = maxTime
        up += .seconds(1)
        #expect(up == maxTime)
        var down = minTime
        down -= .seconds(1)
        #expect(down == minTime)
        #expect(TimeRange(start: minTime, end: maxTime).duration == maxTime)
        // 通常の値は従来どおり
        #expect(MediaTime.seconds(1) + .seconds(2) == .seconds(3))
        #expect(MediaTime.seconds(5) - .seconds(2) == .seconds(3))
        #expect(MediaTime.seconds(1) * 3 == .seconds(3))
        #expect(-MediaTime.seconds(1) == .seconds(-1))
    }

    @Test func unitConstructorsSaturate() {
        #expect(MediaTime.milliseconds(.max) == maxTime)
        #expect(MediaTime.milliseconds(.min) == minTime)
        #expect(MediaTime.microseconds(.max) == maxTime)
        #expect(MediaTime.microseconds(.min) == minTime)
        // 4 時間ぶんのマイクロ秒（途中の積が Int64 を超える）でも正しい値になる
        #expect(MediaTime.microseconds(4 * 3600 * 1_000_000) == .seconds(4 * 3600))
        // 1µs = 705.6 flicks は 0 の方向へ切り捨て（従来どおり）
        #expect(MediaTime.microseconds(1) == MediaTime(flicks: 705))
        #expect(MediaTime.milliseconds(50) == MediaTime(flicks: 35_280_000))
    }

    @Test func cmTimeConversionSaturates() {
        #expect(MediaTime(value: .max, timescale: 1) == maxTime)
        #expect(MediaTime(value: .min, timescale: 1) == minTime)
        // 壊れた CMTime（timescale が 0 以下）は 0 として扱う
        #expect(MediaTime(value: 5, timescale: 0) == .zero)
        #expect(MediaTime(value: 5, timescale: -1) == .zero)
        #expect(maxTime.value(timescale: .max) == .max)
        #expect(minTime.value(timescale: .max) == .min)
        #expect(MediaTime.seconds(2).value(timescale: 0) == 0)
        // 通常の値は従来どおり（0.5 は 0 から遠い方へ丸める）
        #expect(MediaTime(value: 1, timescale: 90000).flicks == 7840)
        #expect(MediaTime(value: -3, timescale: 2).seconds == -1.5)
        #expect(MediaTime.seconds(2).value(timescale: 600) == 1200)
    }

    @Test(arguments: [1e-6, 0.0001, 0.009, 1e300, -30, Double.nan, Double.infinity, 20_000] as [Double])
    func frameRateRejectsUnusableValues(fps: Double) {
        #expect(FrameRate(approximately: fps) == nil)
    }

    @Test func frameRateAcceptsSlowAndFastButUsableValues() {
        #expect(FrameRate(approximately: 0.5) == FrameRate(500, 1000))
        #expect(FrameRate(approximately: 240) == FrameRate(240))
        #expect(FrameRate(approximately: 1000) == FrameRate(1000))
    }

    @Test func frameMathDoesNotOverflow() {
        let rate = FrameRate(30000, 1001)
        #expect(rate.frameIndex(at: maxTime) > 0)
        #expect(rate.frameIndex(at: minTime) < 0)
        #expect(rate.time(ofFrame: .max) == maxTime)
        #expect(rate.time(ofFrame: .min) == minTime)
        #expect(rate.frameIndex(at: .zero) == 0)
        #expect(rate.frameIndex(at: MediaTime(flicks: -1)) == -1)
    }
}

@Suite("境界値: タイムコード")
struct TimecodeBoundaryTests {
    @Test func hugeHoursAreRejectedNotCrashing() {
        #expect(Timecode.parse("9999999:00:00") == nil)
        #expect(Timecode.parse("99999999999999999999:00:00") == nil)
        #expect(Timecode.parse("999999:00:00") == MediaTime(flicks: 999_999 * 3600 * MediaTime.ticksPerSecond))
    }

    @Test func fullWidthInputIsAccepted() {
        // 日本語入力のまま打った全角の数字・コロン・ピリオド・カンマ・空白
        #expect(Timecode.parse("０１：０２：０３．４５６") == .seconds(3723.456))
        #expect(Timecode.parse("１：３０") == .seconds(90))
        #expect(Timecode.parse("\u{3000}12.5\u{3000}") == .seconds(12.5))
        #expect(Timecode.parse("2:03，5") == .seconds(123.5))
        #expect(Timecode.parse(" 7\n") == .seconds(7))
    }

    @Test(arguments: ["-1", "+1", "1e3", "inf", "nan", "::", ":", "1:", ":1", ".5", "1.2.3", "0x10", "１２３",
                      "1:2:3:4", "\u{0661}", "1:60:00:00", "12:345", "1 2", "\u{0000}"])
    func malformedInputIsRejected(text: String) {
        #expect(Timecode.parse(text) == nil)
    }

    @Test func parseErrorExplainsTheFormat() {
        #expect(Timecode.parseError("abc")?.contains("01:23.500") == true)
        #expect(Timecode.parseError("9999999:00:00")?.contains("999999") == true)
        #expect(Timecode.parseError("01:02") == nil)
        #expect(Timecode.parseError("") == nil)
    }

    @Test func formatNeverTraps() {
        #expect(!Timecode.format(seconds: 1e300).isEmpty)
        #expect(Timecode.format(seconds: -1e300) == "00:00:00.000")
        #expect(Timecode.format(seconds: .nan) == "00:00:00.000")
        #expect(!Timecode.format(maxTime).isEmpty)
        #expect(Timecode.formatDuration(maxTime).contains(":"))
        #expect(!Timecode.forFilename(maxTime).isEmpty)
    }
}

@Suite("境界値: ファイル名")
struct FileNameBoundaryTests {
    @Test func longJapaneseNamesFitTheFilesystemLimit() {
        let name = FileNameSanitizer.sanitize(String(repeating: "景", count: 200))
        #expect(name.utf8.count <= FileNameSanitizer.maxUTF8Bytes)
        #expect(name.count == FileNameSanitizer.maxUTF8Bytes / 3)
        // 衝突回避の連番と拡張子を付けても 255 バイトに収まる
        #expect((name + "_999.webm").utf8.count <= 255)
        // 絵文字（結合した 1 文字が十数バイト）を途中で切らない
        let family = "👨‍👩‍👧"
        let emoji = FileNameSanitizer.sanitize(String(repeating: family, count: 40))
        #expect(emoji.utf8.count <= FileNameSanitizer.maxUTF8Bytes)
        #expect(!emoji.isEmpty)
        #expect(emoji.allSatisfy { String($0) == family })
    }

    @Test func invisibleAndControlCharactersAreRemoved() {
        // 文字の向きを逆にする制御文字（拡張子の偽装に使われる）やゼロ幅の文字は取り除く
        #expect(FileNameSanitizer.sanitize("clip\u{202E}4pm.exe") == "clip4pm.exe")
        #expect(FileNameSanitizer.sanitize("a\u{200B}b\u{FEFF}c\u{2066}d") == "abcd")
        // DEL・C1 制御文字・タブは _ に置き換える
        #expect(FileNameSanitizer.sanitize("a\u{7F}b\u{85}c\tz") == "a_b_c_z")
        // 前後の改行は空白と同じく取り除く
        #expect(FileNameSanitizer.sanitize("\n\n") == "clip")
        #expect(FileNameSanitizer.sanitize("\nname\r\n") == "name")
    }

    @Test func windowsReservedNamesAreAvoided() {
        // 書き出したファイルを Windows や exFAT の USB メモリへ移しても使える名前にする
        #expect(FileNameSanitizer.sanitize("CON") == "CON_")
        #expect(FileNameSanitizer.sanitize("nul") == "nul_")
        #expect(FileNameSanitizer.sanitize("com1.backup") == "com1_.backup")
        #expect(FileNameSanitizer.sanitize("LPT9") == "LPT9_")
        #expect(FileNameSanitizer.sanitize("CONSOLE") == "CONSOLE")
        #expect(FileNameSanitizer.sanitize("com10") == "com10")
        #expect(FileNameSanitizer.sanitize("aux_clip") == "aux_clip")
    }

    @Test func outputIsNFC() {
        let decomposed = "か\u{3099}"   // 「が」の NFD（Finder からコピーした名前など）
        #expect(FileNameSanitizer.sanitize(decomposed).unicodeScalars.count == 1)
    }

    @Test func truncationDoesNotLeaveTrailingDotsOrSpaces() {
        let dotted = FileNameSanitizer.sanitize(String(repeating: "a", count: 119) + ".b")
        #expect(!dotted.hasSuffix("."))
        let spaced = FileNameSanitizer.sanitize(String(repeating: "a", count: 119) + " b")
        #expect(!spaced.hasSuffix(" "))
    }

    @Test func templateEdgeCases() {
        #expect(NameTemplate.validationError("{index:,d}") != nil)
        #expect(NameTemplate.validationError("{0}") != nil)
        #expect(NameTemplate.validationError("{a.b}") != nil)
        #expect(NameTemplate.validationError("{stem:.}") != nil)
        #expect(NameTemplate.validationError("{index") != nil)
        // 幅いっぱいの書式を重ねても、ファイル名は 255 バイトに収まる
        let clip = Clip(range: TimeRange(seconds: 0, 1))
        let name = NameTemplate.outputFilename(for: clip, stem: "v", index: 1, ext: "webm",
                                               template: "{index:0255d}{stem:>255}")
        #expect(name.utf8.count <= 255)
        let long = NameTemplate.outputFilename(for: Clip(range: TimeRange(seconds: 0, 1), name: String(repeating: "名", count: 300)),
                                               stem: "v", index: 1, ext: ".mp4", template: "")
        #expect(long.utf8.count <= 255)
        #expect(long.hasSuffix(".mp4"))
    }
}

@Suite("境界値: 出力ファイル名の衝突")
struct FileNamingBoundaryTests {
    let directory = URL(fileURLWithPath: "/tmp/out")

    /// APFS（既定）は大文字・小文字も、Unicode の正規化の違い（NFC / NFD）も区別しない。
    /// 同じバッチで先に決めた名前とそれだけが違う名前は、同じファイルとして扱う。
    @Test func caseAndNormalizationVariantsCollide() {
        let first = directory.appendingPathComponent("Opening.mp4")
        let second = FileNaming.uniqueURL(directory.appendingPathComponent("opening.mp4"), taken: [first.path], exists: { _ in false })
        #expect(second.lastPathComponent == "opening_1.mp4")

        let composed = directory.appendingPathComponent("が.mp4")
        let decomposed = directory.appendingPathComponent("か\u{3099}.mp4")
        let renamed = FileNaming.uniqueURL(decomposed, taken: [composed.path], exists: { _ in false })
        #expect(renamed.deletingPathExtension().lastPathComponent.hasSuffix("_1"))

        #expect(FileNaming.collisionKey("/A/Opening.MP4") == FileNaming.collisionKey("/a/opening.mp4"))
        #expect(FileNaming.collisionKey("/a/が.mp4") == FileNaming.collisionKey("/a/か\u{3099}.mp4"))
        #expect(FileNaming.collisionKey("/a/b.mp4") != FileNaming.collisionKey("/a/c.mp4"))
    }

    @Test func exhaustedCountersNeverOverwrite() {
        let url = directory.appendingPathComponent("v.mp4")
        // v.mp4 と v_1.mp4 … v_999.mp4 がすべてある
        let exists: (URL) -> Bool = { candidate in
            let stem = candidate.deletingPathExtension().lastPathComponent
            return stem == "v" || (stem.hasPrefix("v_") && stem.dropFirst(2).allSatisfy(\.isNumber))
        }
        let result = FileNaming.uniqueURL(url, exists: exists)
        #expect(!exists(result))
        #expect(result.pathExtension == "mp4")
        #expect(result.deletingLastPathComponent().path == directory.path)
        #expect(result.lastPathComponent.utf8.count <= 255)
    }

    @Test func batchPlanAvoidsCaseOnlyDuplicates() {
        let asset = MediaAsset(url: URL(fileURLWithPath: "/tmp/src.mp4"), info: MediaInfo(duration: .seconds(600)))
        let clips = [Clip(range: TimeRange(seconds: 0, 5), name: "Opening"), Clip(range: TimeRange(seconds: 10, 15), name: "opening")]
        for overwrite in [false, true] {
            var settings = ExportSettings()
            settings.overwrite = overwrite
            let outputs = ExportPlanner.plan(selection: ExportSelection(clips: clips), timeline: Timeline(assets: [asset]), stem: "src",
                                             sourceExtension: ".mp4", outputDirectory: directory, settings: settings,
                                             exists: { _ in false })
            #expect(outputs.map(\.filename) == ["Opening.mp4", "opening_1.mp4"])
        }
    }
}

@Suite("境界値: 編集状態とカット")
struct EditStateBoundaryTests {
    @Test func clampToDurationTrimsAndDrops() {
        var state = EditState()
        state.add(range: TimeRange(seconds: -5, 3))      // 前にはみ出す → 0〜3
        state.add(range: TimeRange(seconds: 8, 20))      // 後ろにはみ出す → 8〜10
        state.add(range: TimeRange(seconds: 12, 15))     // まるごと外 → 除外
        state.add(range: TimeRange(seconds: 9.98, 11))   // 残りが 20ms → 除外
        state.add(range: TimeRange(seconds: 4, 5))       // そのまま
        state.inPoint = .seconds(-1)
        state.outPoint = .seconds(99)
        let result = state.clamp(to: .seconds(10))
        #expect(result.removed == 2)
        #expect(result.trimmed == 2)
        #expect(state.clips.map(\.range) == [TimeRange(seconds: 0, 3), TimeRange(seconds: 8, 10), TimeRange(seconds: 4, 5)])
        #expect(state.inPoint == .zero)
        #expect(state.outPoint == .seconds(10))
    }

    @Test func clampWithUnknownDurationDoesNothing() {
        var state = EditState(clips: [Clip(range: TimeRange(seconds: 0, 100))])
        let result = state.clamp(to: .zero)
        #expect(result.removed == 0 && result.trimmed == 0)
        #expect(state.count == 1)
    }

    @Test func nonPositiveSequenceNumbersAreRenumbered() {
        var state = EditState()
        state.add(Clip(range: TimeRange(seconds: 0, 1), seq: -3))
        state.add(Clip(range: TimeRange(seconds: 1, 2)))
        #expect(state.clips.map(\.seq) == [1, 2])
    }

    let region = TimeRange(seconds: 0, 10)

    @Test func cutAtOrOutsideTheEdgesIsRefused() {
        for time in [MediaTime.zero, .seconds(10), .seconds(-1), .seconds(11), maxTime, minTime] {
            #expect(CutPlanner.plan(clips: [], at: time, region: region) == nil)
        }
    }

    @Test func minimumRemainderBoundary() {
        let minimum = EditConstants.minClipDuration
        let tick = MediaTime(flicks: 1)
        #expect(CutPlanner.plan(clips: [], at: minimum, region: region) != nil)
        #expect(CutPlanner.plan(clips: [], at: minimum - tick, region: region) == nil)
        #expect(CutPlanner.plan(clips: [], at: region.end - minimum, region: region) != nil)
        #expect(CutPlanner.plan(clips: [], at: region.end - minimum + tick, region: region) == nil)
    }

    @Test func tinyAndEmptyRegionsAreRefused() {
        #expect(CutPlanner.plan(clips: [], at: .milliseconds(40), region: TimeRange(seconds: 0, 0.08)) == nil)
        #expect(CutPlanner.plan(clips: [], at: .zero, region: .empty) == nil)
    }

    @Test func snapperResultOutsideTheBoundsIsRejected() {
        let wild: CutSnapper = { _, _, _ in maxTime }
        #expect(CutPlanner.plan(clips: [], at: .seconds(5), region: region, snap: wild) == nil)
    }

    @Test func extremeClipRangesDoNotCrash() {
        let clips = [Clip(range: TimeRange(start: minTime, end: maxTime))]
        let plan = CutPlanner.plan(clips: clips, at: .seconds(5), region: region)
        #expect(plan?.targets == [clips[0].id])
        var state = EditState(clips: clips)
        _ = state.totalDuration
        _ = state.enabledDuration
        #expect(clips[0].validate(mediaDuration: .seconds(10)) != nil)
        if let plan { #expect(!state.applyCut(plan).isEmpty) }
    }
}

@Suite("境界値: プロジェクトファイル")
struct ProjectFileBoundaryTests {
    func temporaryDirectory() throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("split-edge-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    @Test func extremeTimesAreIgnoredNotCrashing() throws {
        let json = """
        {"format": 2, "edit": {"position_flicks": -9223372036854775808, "in_flicks": 9223372036854775807,
         "clips": [{"start_flicks": -9223372036854775808, "end_flicks": 9223372036854775807},
                   {"start": 1e300, "end": 2e300},
                   {"start": -5, "end": 3},
                   {"start_flicks": true, "end_flicks": false, "start": 1, "end": 2}]}}
        """
        let file = try ProjectFile.decode(Data(json.utf8), projectURL: nil)
        for clip in file.edit.clips {
            #expect(clip.start.magnitude <= ProjectFile.maxTimeMagnitude)
            #expect(clip.end.magnitude <= ProjectFile.maxTimeMagnitude)
        }
        _ = file.edit.totalDuration
        #expect(file.edit.inPoint == nil)
        #expect(file.position == .zero)
        // 真偽値は時刻として読まない（秒の値のほうを使う）
        #expect(file.edit.clips.contains { $0.range == TimeRange(seconds: 1, 2) })
        // 範囲外の時刻しか無い項目は読み込まない
        #expect(file.edit.clips.count == 2)
    }

    @Test func hugeSequenceNumbersDoNotOverflow() throws {
        let json = #"{"format": 2, "edit": {"clips": [{"start": 0, "end": 1, "seq": 9223372036854775807}, {"start": 1, "end": 2, "seq": -4}, {"start": 2, "end": 3, "seq": 1e300}]}}"#
        var state = try ProjectFile.decode(Data(json.utf8), projectURL: nil).edit
        #expect(state.clips.allSatisfy { $0.seq > 0 && $0.seq <= ProjectFile.maxSequence })
        state.add(range: TimeRange(seconds: 5, 6))           // 次の通し番号を振っても落ちない
        #expect(state.split(at: 0, time: .seconds(0.5)) != nil)
    }

    @Test func formatFieldIsValidated() {
        #expect(throws: ProjectFile.Failure.newerFormat(3)) { try ProjectFile.decode(Data(#"{"format": 3}"#.utf8), projectURL: nil) }
        #expect(throws: ProjectFile.Failure.malformed) { try ProjectFile.decode(Data(#"{"format": 1e300}"#.utf8), projectURL: nil) }
        #expect(throws: ProjectFile.Failure.malformed) { try ProjectFile.decode(Data(#"{"format": -1}"#.utf8), projectURL: nil) }
        #expect(throws: ProjectFile.Failure.malformed) { try ProjectFile.decode(Data(), projectURL: nil) }
        #expect(throws: ProjectFile.Failure.malformed) { try ProjectFile.decode(Data(#""text""#.utf8), projectURL: nil) }
        #expect(throws: ProjectFile.Failure.malformed) { try ProjectFile.decode(Data([0xFF, 0xFE, 0x00]), projectURL: nil) }
        #expect(throws: Never.self) { try ProjectFile.decode(Data(#"{"format": "2"}"#.utf8), projectURL: nil) }
        #expect(throws: Never.self) { try ProjectFile.decode(Data(#"{}"#.utf8), projectURL: nil) }
    }

    @Test func longTextFieldsAreTruncated() throws {
        let long = String(repeating: "あ", count: 100_000)
        let json = #"{"format": 2, "edit": {"clips": [{"start": 0, "end": 1, "name": "\#(long)", "note": "\#(long)"}]}}"#
        let clip = try #require(ProjectFile.decode(Data(json.utf8), projectURL: nil).edit.clips.first)
        #expect(clip.name.count <= ProjectFile.maxTextLength)
        #expect(clip.note.count <= ProjectFile.maxTextLength)
    }

    @Test func readRejectsWhatIsNotAProjectFile() throws {
        let directory = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        // フォルダ
        #expect(throws: ProjectFile.Failure.notAFile) { try ProjectFile.read(from: directory) }
        // 名前付きパイプ（読むと書き手が来るまで止まってしまう）
        let fifo = directory.appendingPathComponent("pipe.splitproj")
        #expect(mkfifo(fifo.path, 0o600) == 0)
        #expect(throws: ProjectFile.Failure.notAFile) { try ProjectFile.read(from: fifo) }
        // 大きすぎるファイル（中身は読まずにサイズで断る）
        let big = directory.appendingPathComponent("big.splitproj")
        #expect(FileManager.default.createFile(atPath: big.path, contents: nil))
        let handle = try FileHandle(forWritingTo: big)
        try handle.truncate(atOffset: UInt64(ProjectFile.maxFileSize) + 1)
        try handle.close()
        #expect(throws: ProjectFile.Failure.tooLarge) { try ProjectFile.read(from: big) }
        // 存在しないファイル
        #expect(throws: (any Error).self) { try ProjectFile.read(from: directory.appendingPathComponent("none.splitproj")) }
        // シンボリックリンク経由の正しいプロジェクトは開ける
        let real = directory.appendingPathComponent("real.splitproj")
        try Data(#"{"format": 2}"#.utf8).write(to: real)
        let link = directory.appendingPathComponent("link.splitproj")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: real)
        #expect(throws: Never.self) { try ProjectFile.read(from: link) }
    }

    @Test func failureMessagesSayWhatToDo() {
        #expect(ProjectFile.Failure.tooLarge.errorDescription?.contains("32") == true)
        #expect(ProjectFile.Failure.notAFile.errorDescription?.isEmpty == false)
        #expect(ProjectFile.Failure.malformed.errorDescription?.contains("Split") == true)
    }
}
