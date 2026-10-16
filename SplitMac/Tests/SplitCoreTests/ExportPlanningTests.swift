import Foundation
import Testing
@testable import SplitCore

private func makeClips(_ flags: Bool...) -> [Clip] {
    flags.enumerated().map { index, enabled in
        Clip(range: TimeRange(seconds: Double(index) * 10, Double(index) * 10 + 5), enabled: enabled)
    }
}

private let asset = MediaAsset(url: URL(fileURLWithPath: "/tmp/src.mp4"), info: MediaInfo(duration: s(600)))
private let singleTimeline = Timeline(assets: [asset])
private let outputDirectory = URL(fileURLWithPath: "/tmp/out")
private let noFiles: @Sendable (URL) -> Bool = { _ in false }

private func names(_ outputs: [PlannedOutput]) -> [String] { outputs.map(\.filename) }

@Suite("書き出し対象の選択")
struct ExportSelectionTests {
    @Test func enabledScope() {
        let clips = makeClips(true, false, true)
        let selection = ExportSelection.select(clips: clips, scope: .enabled, mediaDuration: s(60))
        #expect(selection.error == nil)
        #expect(selection.targets.map(\.number) == [1, 3])
        #expect(ExportSelection.select(clips: makeClips(false, false), scope: .enabled).error?.contains("すべてのチェックが外れています") == true)
        #expect(ExportSelection.select(clips: [], scope: .enabled).error?.contains("リストが空") == true)
    }

    @Test func selectedScope() {
        let clips = makeClips(true, false, true)
        let selection = ExportSelection.select(clips: clips, scope: .selected, selectedIndex: 2, mediaDuration: s(60))
        #expect(selection.targets.map(\.number) == [3])
        #expect(ExportSelection.select(clips: clips, scope: .selected, selectedIndex: nil).error?.contains("選択してください") == true)
        #expect(ExportSelection.select(clips: clips, scope: .selected, selectedIndex: 7).error?.contains("選択してください") == true)
        let disabled = ExportSelection.select(clips: clips, scope: .selected, selectedIndex: 1)
        #expect(disabled.error?.contains("2 番") == true)
        #expect(disabled.targets.isEmpty)
    }

    @Test func rangeScopeIgnoresList() throws {
        let clips = makeClips(false, false)
        let selection = ExportSelection.select(clips: clips, scope: .range, inOut: TimeRange(seconds: 8, 3), mediaDuration: s(60))
        #expect(selection.error == nil)
        let target = try #require(selection.targets.first)
        #expect(target.number == 1 && target.clip.range == TimeRange(seconds: 3, 8))
        #expect(ExportSelection.select(clips: clips, scope: .range).error?.contains("In/Out") == true)
        #expect(ExportSelection.select(clips: clips, scope: .range, inOut: TimeRange(seconds: 1, 1)).error?.contains("短すぎ") == true)
    }

    @Test func onlyExportedClipsAreValidated() {
        var clips = [Clip(range: TimeRange(seconds: 0, 5)), Clip(range: TimeRange(seconds: 90, 95), enabled: false)]
        #expect(ExportSelection.select(clips: clips, scope: .enabled, mediaDuration: s(60)).error == nil)
        clips[1].enabled = true
        #expect(ExportSelection.select(clips: clips, scope: .enabled, mediaDuration: s(60)).error?.contains("2 番目") == true)
    }
}

@Suite("書き出し計画")
struct ExportPlannerTests {
    @Test func disabledClipsNeverPlannedAndNumbersKept() {
        let clips = makeClips(true, false, true)
        let settings = ExportSettings()
        let all = ExportPlanner.plan(selection: ExportSelection(clips: clips), timeline: singleTimeline, stem: "src",
                                     sourceExtension: ".mp4", outputDirectory: outputDirectory, settings: settings, exists: noFiles)
        // {index} は一覧の # 列と同じ番号（外した 2 番は欠番）
        #expect(names(all) == ["src_01.mp4", "src_03.mp4"])
        let only = ExportPlanner.plan(selection: ExportSelection(clips: clips, only: [2]), timeline: singleTimeline, stem: "src",
                                      sourceExtension: ".mp4", outputDirectory: outputDirectory, settings: settings, exists: noFiles)
        #expect(names(only) == ["src_03.mp4"])
        // only に入れても、チェックを外した項目は入らない
        let none = ExportPlanner.plan(selection: ExportSelection(clips: clips, only: [1]), timeline: singleTimeline, stem: "src",
                                      sourceExtension: ".mp4", outputDirectory: outputDirectory, settings: settings, exists: noFiles)
        #expect(none.isEmpty)
    }

    @Test func sameNamesGetNumberedEvenWhenOverwriting() {
        let clips = [clip(0, 1, "same"), clip(1, 2, "same"), clip(2, 3, "same")]
        for overwrite in [false, true] {
            var settings = ExportSettings()
            settings.overwrite = overwrite
            let outputs = ExportPlanner.plan(selection: ExportSelection(clips: clips), timeline: singleTimeline, stem: "src",
                                             sourceExtension: ".mp4", outputDirectory: outputDirectory, settings: settings, exists: noFiles)
            #expect(names(outputs) == ["same.mp4", "same_1.mp4", "same_2.mp4"])
        }
    }

    @Test func existingFilesAreAvoided() {
        let taken: Set<String> = ["/tmp/out/src_01.mp4", "/tmp/out/src_01_1.mp4"]
        let outputs = ExportPlanner.plan(selection: ExportSelection(clips: makeClips(true)), timeline: singleTimeline, stem: "src",
                                         sourceExtension: ".mp4", outputDirectory: outputDirectory, settings: ExportSettings(),
                                         exists: { taken.contains($0.path) })
        #expect(names(outputs) == ["src_01_2.mp4"])
    }

    @Test func mergeSpanUsesOnlyExportedClips() throws {
        let clips = [Clip(range: TimeRange(seconds: 0, 5), enabled: false), clip(20, 25), clip(40, 45),
                     Clip(range: TimeRange(seconds: 70, 75), enabled: false)]
        var settings = ExportSettings()
        settings.nameTemplate = "{start_tc}-{end_tc}"
        let merged = try #require(ExportPlanner.planMerged(selection: ExportSelection(clips: clips), timeline: singleTimeline,
                                                           stem: "src", sourceExtension: ".mp4", outputDirectory: outputDirectory,
                                                           settings: settings, exists: noFiles))
        #expect(merged.filename == "000020_000-000045_000_merged.mp4")
        #expect(merged.segments.map(\.range) == [TimeRange(seconds: 20, 25), TimeRange(seconds: 40, 45)])
    }

    @Test func extensionsFollowSettings() {
        var settings = ExportSettings()
        #expect(settings.outputExtension(sourceExtension: ".MOV") == ".mov")
        settings.container = .mkv
        #expect(settings.outputExtension(sourceExtension: ".mov") == ".mkv")
        settings.videoPreset = .gif
        #expect(settings.outputExtension(sourceExtension: ".mov") == ".gif")
        settings.audioMode = .audioAAC
        #expect(settings.outputExtension(sourceExtension: ".mov") == ".m4a")
    }
}

@Suite("連結タイムライン")
struct TimelineTests {
    let a = MediaAsset(url: URL(fileURLWithPath: "/tmp/a.mp4"), info: MediaInfo(duration: s(10)))
    let b = MediaAsset(url: URL(fileURLWithPath: "/tmp/b.mp4"), info: MediaInfo(duration: s(20)))
    let c = MediaAsset(url: URL(fileURLWithPath: "/tmp/c.mp4"), info: MediaInfo(duration: s(5)))

    @Test func partsAndBoundaries() {
        let timeline = Timeline(assets: [a, b, c])
        #expect(timeline.duration == s(35))
        #expect(timeline.boundaries == [s(10), s(30)])
        #expect(timeline.partIndex(at: s(0)) == 0)
        #expect(timeline.partIndex(at: s(10)) == 1)
        #expect(timeline.partIndex(at: s(34.9)) == 2)
        #expect(timeline.partIndex(at: s(99)) == 2)
        #expect(timeline.locate(s(12))?.local == s(2))
    }

    @Test func rangesAreMappedBackToSourceFiles() {
        let timeline = Timeline(assets: [a, b, c])
        let inside = timeline.sourceRanges(for: TimeRange(seconds: 12, 15))
        #expect(inside.count == 1)
        #expect(inside[0].assetID == b.id && inside[0].range == TimeRange(seconds: 2, 5))
        let across = timeline.sourceRanges(for: TimeRange(seconds: 8, 32))
        #expect(across.map(\.assetID) == [a.id, b.id, c.id])
        #expect(across.map(\.range) == [TimeRange(seconds: 8, 10), TimeRange(seconds: 0, 20), TimeRange(seconds: 0, 2)])
        #expect(across.map(\.timelineStart) == [s(8), s(10), s(30)])
        #expect(timeline.sourceRanges(for: .empty).isEmpty)
    }

    @Test func zeroLengthAssetsAreSkipped() {
        let empty = MediaAsset(url: URL(fileURLWithPath: "/tmp/e.mp4"), info: MediaInfo(duration: .zero))
        #expect(Timeline(assets: [a, empty, c]).parts.count == 2)
    }
}

@Suite("書き出し方式の判定")
struct ExportStrategyTests {
    let keys = [s(0), s(2), s(4)]
    func segment(_ start: Double, _ end: Double) -> SourceRange {
        SourceRange(assetID: asset.id, range: TimeRange(seconds: start, end), timelineStart: s(start))
    }

    @Test func keyframeAlignedStartIsExactPassthrough() {
        let decision = ExportStrategy.decide(segment(2, 3.5), keyframes: keys, settings: ExportSettings(), capability: .supported)
        #expect(decision.method == .passthroughExact)
        #expect(decision.actualRange == TimeRange(seconds: 2, 3.5))
    }

    @Test func offKeyframeStartIsRoundedAndReported() {
        let decision = ExportStrategy.decide(segment(2.5, 3.5), keyframes: keys, settings: ExportSettings(), capability: .supported)
        #expect(decision.method == .passthroughRounded(shift: s(0.5)))
        #expect(decision.actualRange == TimeRange(seconds: 2, 3.5))   // 実際の開始を記録する
        #expect(decision.method.label.contains("0.500"))
    }

    @Test func exactAccuracyReencodesOffKeyframe() {
        var settings = ExportSettings()
        settings.cutAccuracy = .exact
        let decision = ExportStrategy.decide(segment(2.5, 3.5), keyframes: keys, settings: settings, capability: .supported)
        #expect(decision.method == .reencode(reason: "開始がキーフレーム外"))
        #expect(decision.actualRange == TimeRange(seconds: 2.5, 3.5))
    }

    @Test func settingsThatNeedReencodeNeverClaimLossless() {
        for configure: (inout ExportSettings) -> Void in [
            { $0.videoPreset = .p720 }, { $0.videoPreset = .gif }, { $0.audioMode = .audioMP3 },
            { $0.crop = .init(x: 0.1, y: 0.1, width: 0.5, height: 0.5) }, { $0.streamCopy = false },
        ] {
            var settings = ExportSettings()
            configure(&settings)
            let decision = ExportStrategy.decide(segment(2, 3), keyframes: keys, settings: settings, capability: .supported)
            #expect(!decision.method.isPassthrough)
            #expect(decision.method.label.hasPrefix("再エンコード"))
        }
        let incompatible = ExportStrategy.decide(segment(2, 3), keyframes: keys, settings: ExportSettings(),
                                                 capability: PassthroughCapability(supported: false, reason: "コーデック非対応"))
        #expect(incompatible.method == .reencode(reason: "コーデック非対応"))
    }

    @Test func oneReencodedSegmentMakesWholeOutputReencode() {
        var settings = ExportSettings()
        settings.cutAccuracy = .exact
        let output = PlannedOutput(number: 1, clip: clip(0, 10), destination: outputDirectory.appendingPathComponent("x.mp4"),
                                   segments: [segment(2, 3), segment(2.5, 3.5)])
        let decision = ExportStrategy.decide(output, keyframes: { _ in keys }, settings: settings, capability: .supported)
        #expect(decision.segments.allSatisfy { !$0.method.isPassthrough })
        #expect(decision.segments.map(\.actualRange) == [TimeRange(seconds: 2, 3), TimeRange(seconds: 2.5, 3.5)])

        let rounded = ExportStrategy.decide(output, keyframes: { _ in keys }, settings: ExportSettings(), capability: .supported)
        #expect(rounded.method == .passthroughRounded(shift: s(0.5)))
    }

    @Test func cropIsRoundedToEvenPixelsAndFullFrameIsNone() {
        let crop = ExportSettings.CropRatio(x: 0.1, y: 0.1, width: 0.5, height: 0.5)
        let rect = crop.pixelRect(frameWidth: 1921, frameHeight: 1081)
        #expect(rect.map { [$0.x, $0.y, $0.width, $0.height].allSatisfy { $0 % 2 == 0 } } == true)
        #expect(ExportSettings.CropRatio(x: 0, y: 0, width: 1, height: 1).pixelRect(frameWidth: 1920, frameHeight: 1080) == nil)
    }

    @Test func outputSizeNeverUpscales() {
        var settings = ExportSettings()
        settings.videoPreset = .p720
        #expect(settings.outputSize(frameWidth: 3840, frameHeight: 2160) == (1280, 720))
        #expect(settings.outputSize(frameWidth: 640, frameHeight: 360) == (640, 360))
        settings.videoPreset = .gif
        #expect(settings.outputSize(frameWidth: 1920, frameHeight: 1080) == (480, 270))
    }
}
