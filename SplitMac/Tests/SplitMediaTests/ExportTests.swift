import AVFoundation
import Foundation
import ImageIO
import Testing
@testable import SplitCore
@testable import SplitMedia

/// 書き出し結果を確かめるための小道具。
enum Inspect {
    static func duration(_ url: URL) async throws -> Double { try await AVURLAsset(url: url).load(.duration).seconds }

    static func firstFrameNumber(_ url: URL) async throws -> Int? {
        let probed = try await MediaProbe.probe(url)
        guard let index = try await SampleIndex.build(asset: probed.asset!, video: probed.video!),
              let server = try FrameServer.make(probed: probed, index: index) else { return nil }
        defer { server.close() }
        return SyntheticMedia.frameNumber(in: try await server.frame(at: index.frameTimes.first!).pixelBuffer)
    }
}

@Suite("書き出し", .serialized)
struct ExportTests {
    let directory: URL = {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("split-export-\(UUID().uuidString)")
        try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }()

    struct Fixture {
        let asset: MediaAsset
        let engine: ExportEngine
        let timeline: Timeline
        let media: SyntheticMediaSpec
    }

    func fixture(_ media: SyntheticMediaSpec, settings: ExportSettings, parts: Int = 1) async throws -> Fixture {
        let url = try await MediaFixtures.shared.url(for: media)
        let probed = try await MediaProbe.probe(url)
        let index = try #require(try await SampleIndex.build(asset: probed.asset!, video: probed.video!))
        var assets: [MediaAsset] = []
        var sources: [UUID: ExportEngine.Source] = [:]
        for _ in 0..<parts {
            let asset = MediaAsset(url: url, info: probed.info)
            assets.append(asset)
            sources[asset.id] = ExportEngine.Source(probed: probed, keyframes: index.keyframes)
        }
        return Fixture(asset: assets[0], engine: ExportEngine(sources: sources, settings: settings), timeline: Timeline(assets: assets), media: media)
    }

    func run(_ fixture: Fixture, clips: [Clip], settings: ExportSettings, merge: Bool = false) async -> ExportSummary {
        let selection = ExportSelection(clips: clips)
        let outputs: [PlannedOutput]
        if merge {
            outputs = [ExportPlanner.planMerged(selection: selection, timeline: fixture.timeline, stem: "src", sourceExtension: ".mp4",
                                                outputDirectory: directory, settings: settings)].compactMap { $0 }
        } else {
            outputs = ExportPlanner.plan(selection: selection, timeline: fixture.timeline, stem: "src", sourceExtension: ".mp4",
                                         outputDirectory: directory, settings: settings)
        }
        var summary = ExportSummary()
        for await event in fixture.engine.run(fixture.engine.decide(outputs)) {
            if case .completed(let result) = event { summary = result }
        }
        return summary
    }

    func frames(_ media: SyntheticMediaSpec, _ start: Int, _ end: Int) -> Clip {
        Clip(range: TimeRange(start: media.frameRate.time(ofFrame: Int64(start)), end: media.frameRate.time(ofFrame: Int64(end))))
    }

    @Test func keyframeAlignedCopyIsExactAndLossless() async throws {
        let media = spec { $0.keyframeInterval = 15 }
        let settings = ExportSettings()
        let fixture = try await fixture(media, settings: settings)
        let summary = await run(fixture, clips: [frames(media, 15, 45)], settings: settings)
        let item = try #require(summary.items.first)
        #expect(item.ok, "\(item.error ?? "")")
        #expect(item.method == .passthroughExact)
        #expect(item.encoder.isEmpty)
        #expect(try await Inspect.firstFrameNumber(item.destination) == 15)
        #expect(abs(try await Inspect.duration(item.destination) - 1.0) < 0.05)
    }

    @Test func offKeyframeStartIsRoundedAndReportedHonestly() async throws {
        let media = spec { $0.keyframeInterval = 15 }
        let settings = ExportSettings()
        let fixture = try await fixture(media, settings: settings)
        let summary = await run(fixture, clips: [frames(media, 20, 45)], settings: settings)
        let item = try #require(summary.items.first)
        #expect(item.ok)
        guard case .passthroughRounded(let shift) = item.method else { Issue.record("\(item.method)"); return }
        #expect(shift == media.frameRate.frameDuration * 5)
        #expect(try await Inspect.firstFrameNumber(item.destination) == 15)   // 実際に直前のキーフレームから始まる
    }

    @Test func exactModeReencodesAndStartsOnTheRequestedFrame() async throws {
        let media = spec { $0.keyframeInterval = 15 }
        var settings = ExportSettings()
        settings.cutAccuracy = .exact
        let fixture = try await fixture(media, settings: settings)
        let summary = await run(fixture, clips: [frames(media, 20, 45)], settings: settings)
        let item = try #require(summary.items.first)
        #expect(item.ok, "\(item.error ?? "")")
        #expect(!item.method.isPassthrough)
        #expect(item.encoder.contains("VideoToolbox") || item.encoder.contains("ソフトウェア"))
        #expect(try await Inspect.firstFrameNumber(item.destination) == 20)
        #expect(abs(try await Inspect.duration(item.destination) - 25.0 / 30) < 0.05)
    }

    @Test func mergeSkipsUncheckedClips() async throws {
        let media = spec { $0.keyframeInterval = 30; $0.duration = .seconds(3) }
        let settings = ExportSettings()
        let fixture = try await fixture(media, settings: settings)
        var off = frames(media, 30, 60)
        off.enabled = false
        let summary = await run(fixture, clips: [frames(media, 0, 30), off, frames(media, 60, 90)], settings: settings, merge: true)
        let item = try #require(summary.items.first)
        #expect(item.ok, "\(item.error ?? "")")
        #expect(item.filename.contains("_merged"))
        #expect(abs(try await Inspect.duration(item.destination) - 2.0) < 0.08)
    }

    @Test func clipAcrossConcatenatedFilesIsCopied() async throws {
        let media = spec { $0.keyframeInterval = 15; $0.duration = .seconds(1) }
        let settings = ExportSettings()
        let fixture = try await fixture(media, settings: settings, parts: 2)
        let summary = await run(fixture, clips: [Clip(range: TimeRange(seconds: 0.5, 1.5))], settings: settings)
        let item = try #require(summary.items.first)
        #expect(item.ok, "\(item.error ?? "")")
        #expect(item.method == .passthroughExact)
        #expect(abs(try await Inspect.duration(item.destination) - 1.0) < 0.06)
    }

    @Test func resizeAndCropProduceExpectedSize() async throws {
        let media = spec { $0.width = 1920; $0.height = 1080 }
        var settings = ExportSettings()
        settings.videoPreset = .p720
        let fixture = try await fixture(media, settings: settings)
        var summary = await run(fixture, clips: [frames(media, 0, 30)], settings: settings)
        var item = try #require(summary.items.first)
        #expect(item.ok, "\(item.error ?? "")")
        var probed = try await MediaProbe.probe(item.destination)
        #expect(probed.info.width == 1280 && probed.info.height == 720)

        settings.videoPreset = .original
        settings.crop = .init(x: 0.25, y: 0.25, width: 0.5, height: 0.5)
        let cropped = try await self.fixture(media, settings: settings)
        summary = await run(cropped, clips: [frames(media, 0, 30)], settings: settings)
        item = try #require(summary.items.first)
        #expect(item.ok, "\(item.error ?? "")")
        probed = try await MediaProbe.probe(item.destination)
        #expect(probed.info.width == 960 && probed.info.height == 540)
    }

    @Test(arguments: [ExportSettings.AudioMode.audioAAC, .audioWAV])
    func audioOnly(mode: ExportSettings.AudioMode) async throws {
        let media = spec()
        var settings = ExportSettings()
        settings.audioMode = mode
        let fixture = try await fixture(media, settings: settings)
        let summary = await run(fixture, clips: [frames(media, 0, 30)], settings: settings)
        let item = try #require(summary.items.first)
        #expect(item.ok, "\(item.error ?? "")")
        #expect(item.destination.pathExtension == (mode == .audioWAV ? "wav" : "m4a"))
        let probed = try await MediaProbe.probe(item.destination)
        #expect(probed.info.hasAudio && !probed.info.hasVideo)
        #expect(abs(probed.info.duration.seconds - 1.0) < 0.06)
    }

    @Test func gifHasTwelveFramesPerSecond() async throws {
        let media = spec()
        var settings = ExportSettings()
        settings.videoPreset = .gif
        let fixture = try await fixture(media, settings: settings)
        let summary = await run(fixture, clips: [frames(media, 0, 30)], settings: settings)
        let item = try #require(summary.items.first)
        #expect(item.ok, "\(item.error ?? "")")
        let source = try #require(CGImageSourceCreateWithURL(item.destination as CFURL, nil))
        #expect((11...13).contains(CGImageSourceGetCount(source)))
        let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any]
        #expect(properties?[kCGImagePropertyPixelWidth] as? Int == 480)
    }

    @Test func mp3UsesFFmpegWhenAvailable() async throws {
        guard FFmpegTool.isAvailable else { return }
        let media = spec()
        var settings = ExportSettings()
        settings.audioMode = .audioMP3
        let fixture = try await fixture(media, settings: settings)
        let summary = await run(fixture, clips: [frames(media, 0, 30)], settings: settings)
        let item = try #require(summary.items.first)
        #expect(item.ok, "\(item.error ?? "")")
        #expect(item.destination.pathExtension == "mp3")
        #expect(ExportEngine.written(item.destination))
    }

    @Test func cancellationLeavesNoPartialFile() async throws {
        let media = spec { $0.width = 1920; $0.height = 1080; $0.duration = .seconds(4) }
        var settings = ExportSettings()
        settings.streamCopy = false
        let fixture = try await fixture(media, settings: settings)
        let outputs = ExportPlanner.plan(selection: ExportSelection(clips: [Clip(range: TimeRange(seconds: 0, 4))]), timeline: fixture.timeline,
                                         stem: "cancel", sourceExtension: ".mp4", outputDirectory: directory, settings: settings)
        let task = Task { () -> ExportSummary? in
            for await event in fixture.engine.run(fixture.engine.decide(outputs)) {
                if case .completed(let summary) = event { return summary }
            }
            return nil
        }
        try await Task.sleep(for: .milliseconds(150))
        task.cancel()
        _ = await task.value
        try await Task.sleep(for: .milliseconds(200))
        #expect(!FileManager.default.fileExists(atPath: outputs[0].destination.path))
    }

    @Test func readOnlyDestinationFailsWithoutFakeFallback() async throws {
        let media = spec { $0.keyframeInterval = 15 }
        let settings = ExportSettings()
        let fixture = try await fixture(media, settings: settings)
        let locked = directory.appendingPathComponent("locked")
        try FileManager.default.createDirectory(at: locked, withIntermediateDirectories: true)
        try FileManager.default.setAttributes([.posixPermissions: 0o555], ofItemAtPath: locked.path)
        defer { try? FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: locked.path) }
        let outputs = ExportPlanner.plan(selection: ExportSelection(clips: [frames(media, 15, 45)]), timeline: fixture.timeline, stem: "src",
                                         sourceExtension: ".mp4", outputDirectory: locked, settings: settings)
        var summary: ExportSummary?
        var fellBack = false
        for await event in fixture.engine.run(fixture.engine.decide(outputs)) {
            if case .completed(let result) = event { summary = result }
            if case .passthroughFallback = event { fellBack = true }
        }
        let item = try #require(summary?.items.first)
        #expect(!item.ok)
        #expect(item.error?.contains("保存先") == true)
        #expect(item.method == .passthroughExact)          // 失敗しても「再エンコードした」とは表示しない
        #expect(!fellBack)
        #expect((try? FileManager.default.contentsOfDirectory(atPath: locked.path))?.isEmpty == true)
    }

    @Test func destinationErrorsAreRecognized() {
        #expect(ExportEngine.isDestinationError(NSError(domain: NSCocoaErrorDomain, code: NSFileWriteOutOfSpaceError)))
        #expect(ExportEngine.isDestinationError(NSError(domain: "X", code: 1, userInfo: [NSUnderlyingErrorKey: NSError(domain: NSPOSIXErrorDomain, code: Int(ENOSPC))])))
        #expect(!ExportEngine.isDestinationError(NSError(domain: AVFoundationErrorDomain, code: AVError.decodeFailed.rawValue)))
    }

    @Test func capabilityExplainsIncompatibleCombinations() async throws {
        let media = spec()
        let fixture = try await fixture(media, settings: ExportSettings())
        let output = PlannedOutput(number: 1, clip: frames(media, 0, 30), destination: directory.appendingPathComponent("x.webm"),
                                   segments: fixture.timeline.sourceRanges(for: TimeRange(seconds: 0, 1)))
        #expect(fixture.engine.capability(for: output).reason == "WebM は VP9 へ変換")
    }
}
