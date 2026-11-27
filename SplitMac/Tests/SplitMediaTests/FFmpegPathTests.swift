import Foundation
import Testing
@testable import SplitCore
@testable import SplitMedia

/// AVFoundation で開けない入力（MKV）の経路。FFmpeg が無い環境では何もしない。
@Suite("FFmpeg 経路（MKV）", .serialized)
struct FFmpegPathTests {
    func mkv() async throws -> URL? {
        guard FFmpegTool.isAvailable else { return nil }
        let media = spec { $0.keyframeInterval = 15; $0.duration = .seconds(2) }
        let mp4 = try await MediaFixtures.shared.url(for: media)
        let url = mp4.deletingPathExtension().appendingPathExtension("mkv")
        if !FileManager.default.fileExists(atPath: url.path) {
            try await FFmpegTool.run(["-y", "-i", mp4.path, "-c", "copy", url.path])
        }
        return url
    }

    @Test func probeKeyframesProxyAndExport() async throws {
        guard let url = try await mkv() else { return }
        // AVFoundation では開けない（環境によっては開けることもあるので、その場合は FFmpeg 経路を直接確かめる）
        let info = try await FFmpegTool.probe(url)
        #expect(info.requiresTranscodeForPreview)
        #expect(info.width == 640 && info.height == 360 && info.hasAudio)
        #expect(abs(info.duration.seconds - 2) < 0.1)

        let keyframes = try await FFmpegTool.keyframes(url)
        #expect(keyframes.first == .zero)
        #expect(keyframes.count >= 4)

        // プロキシ（プレビューはこれを通して見る）。時間軸は元と同じで、フレームも一致する
        let cache = temporaryCache()
        defer { try? FileManager.default.removeItem(at: cache.root) }
        let probed = ProbedMedia(url: url, info: info, asset: nil, video: nil, fingerprint: SourceFingerprint.read(url))
        let proxy = try await ProxyService.make(probed: probed, cache: cache)
        let proxyProbe = try await MediaProbe.probe(proxy)
        let index = try #require(try await SampleIndex.build(asset: proxyProbe.asset!, video: proxyProbe.video!))
        let server = try #require(try FrameServer.make(probed: proxyProbe, index: index))
        defer { server.close() }
        let frame = try await server.frame(at: FrameRate(30).time(ofFrame: 40))
        #expect(SyntheticMedia.frameNumber(in: frame.pixelBuffer) == 40)

        // 波形（FFmpeg 経由で読む）
        let waveform = try #require(try await WaveformBuilder.build(parts: [.init(url: url, duration: info.duration)]))
        #expect(waveform.columns(start: 0, end: 1, count: 10).values.max()! > 0.3)

        // 無劣化コピー（キーフレーム開始）
        let asset = MediaAsset(url: url, info: info)
        let engine = ExportEngine(sources: [asset.id: .init(probed: probed, keyframes: keyframes)], settings: ExportSettings())
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent("split-mkv-\(UUID())")
        defer { try? FileManager.default.removeItem(at: directory) }
        let outputs = ExportPlanner.plan(selection: ExportSelection(clips: [Clip(range: TimeRange(seconds: 0.5, 1.5))]),
                                         timeline: Timeline(assets: [asset]), stem: "mkv", sourceExtension: ".mkv",
                                         outputDirectory: directory, settings: ExportSettings())
        var summary: ExportSummary?
        for await event in engine.run(engine.decide(outputs)) { if case .completed(let result) = event { summary = result } }
        let item = try #require(summary?.items.first)
        #expect(item.ok, "\(item.error ?? "")")
        #expect(item.method == .passthroughExact)
        #expect(item.destination.pathExtension == "mkv")
        let exported = try await FFmpegTool.probe(item.destination)
        #expect(abs(exported.duration.seconds - 1.0) < 0.1)
    }

    /// 2 本の素材をまたぐクリップ: 区間ごとに切り出し、concat demuxer の一覧（ローカルファイル限定）で繋ぐ。
    /// 保存先のフォルダ名に引用符が入っていても一覧が壊れない。
    @Test func joinsSegmentsAcrossFilesWithConcat() async throws {
        guard let url = try await mkv() else { return }
        let info = try await FFmpegTool.probe(url)
        let keyframes = try await FFmpegTool.keyframes(url)
        let probed = ProbedMedia(url: url, info: info, asset: nil, video: nil, fingerprint: SourceFingerprint.read(url))
        let first = MediaAsset(url: url, info: info), second = MediaAsset(url: url, info: info)
        let engine = ExportEngine(sources: [first.id: .init(probed: probed, keyframes: keyframes),
                                            second.id: .init(probed: probed, keyframes: keyframes)], settings: ExportSettings())
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent("split-mkv-it's \(UUID())")
        defer { try? FileManager.default.removeItem(at: directory) }
        let outputs = ExportPlanner.plan(selection: ExportSelection(clips: [Clip(range: TimeRange(seconds: 1.5, 2.5))]),
                                         timeline: Timeline(assets: [first, second]), stem: "join", sourceExtension: ".mkv",
                                         outputDirectory: directory, settings: ExportSettings())
        #expect(outputs.first?.segments.count == 2)
        var summary: ExportSummary?
        for await event in engine.run(engine.decide(outputs)) { if case .completed(let result) = event { summary = result } }
        let item = try #require(summary?.items.first)
        #expect(item.ok, "\(item.error ?? "")")
        let exported = try await FFmpegTool.probe(item.destination)
        #expect(abs(exported.duration.seconds - 1.0) < 0.15)
    }
}

/// FFmpeg へ渡す引数（FFmpeg が無くても確かめられる部分）。
@Suite("FFmpeg の引数")
struct FFmpegArgumentTests {
    @Test func filePathsCannotBeReadAsOptionsOrProtocols() {
        for name in ["-y.mp4", "http:evil.mp4", "concat:a|b.mp4", "subfile,,start,0,end,0,,:x.mp4"] {
            let url = URL(fileURLWithPath: "/tmp/dir/\(name)")
            #expect(FFmpegTool.fileArgument(url) == "file:/tmp/dir/\(name)")
            #expect(FFmpegTool.inputArguments(url) == ["-protocol_whitelist", "file", "-i", "file:/tmp/dir/\(name)"])
        }
    }

    @Test func concatListQuoting() throws {
        #expect(try FFmpegExport.concatQuoted("/tmp/it's.mp4") == "/tmp/it'\\''s.mp4")
        #expect(throws: (any Error).self) { try FFmpegExport.concatQuoted("/tmp/a\nfile '/etc/passwd") }
    }

    @Test func locateIgnoresUnknownToolsAndRelativePaths() {
        #expect(FFmpegTool.locate("sh") == nil)
        if let found = FFmpegTool.locate() { #expect(found.path.hasPrefix("/")) }
    }
}
