import Foundation
import Metal
import SplitCore
import SplitMedia
import SplitRender
import VideoToolbox

/// `Split --selftest [動画]`: GUI を出さずに環境と各機能を点検する。
///
/// 動画を渡さなければ合成素材（1080p60 H.264 と 4K30 HEVC 10bit）で、渡せばその動画で、
/// 索引・シーク・波形・シーン検出・プロキシ・書き出し（無劣化と再エンコード）まで実際に試す。
enum SelfTest {
    private nonisolated(unsafe) static var failures = 0

    private static func report(_ name: String, _ ok: Bool, _ detail: String = "") {
        if !ok { failures += 1 }
        print("\(ok ? "OK  " : "NG  ") \(L10n.tr(name))\(detail.isEmpty ? "" : "  — \(detail)")")
    }

    private static func check(_ name: String, _ body: () async throws -> String) async {
        do {
            report(name, true, try await body())
        } catch {
            report(name, false, error.localizedDescription)
        }
    }

    static func run(media: URL?) async -> Int32 {
        print(L10n.tr("Split %@ 自己診断", AppInfo.version))
        print("macOS \(ProcessInfo.processInfo.operatingSystemVersionString) / \(ProcessInfo.processInfo.processorCount) cores")

        // 環境
        let renderer = try? VideoRenderer()
        report("Metal（シェーダーの実行時コンパイル）", renderer != nil, renderer?.device.name ?? L10n.tr("GPU を使えません"))
        report("ハードウェアデコード H.264", VTIsHardwareDecodeSupported(kCMVideoCodecType_H264))
        report("ハードウェアデコード HEVC", VTIsHardwareDecodeSupported(kCMVideoCodecType_HEVC))
        let encoders = hardwareEncoders()
        report("ハードウェアエンコード", !encoders.isEmpty, encoders.joined(separator: ", "))
        let ffmpeg = FFmpegTool.locate()
        print(L10n.tr("情報  FFmpeg: %@", ffmpeg?.path ?? L10n.tr("なし（MKV/WebM/AVI 入力と MP3/WebM/MKV 出力は使えません）")))
        let cacheProbe = CacheStore.shared.root.appendingPathComponent("selftest-\(UUID().uuidString)")
        report("キャッシュフォルダへの書き込み", (try? Data("ok".utf8).write(to: cacheProbe)) != nil, CacheStore.shared.root.path)
        try? FileManager.default.removeItem(at: cacheProbe)

        // 素材
        let work = FileManager.default.temporaryDirectory.appendingPathComponent("split-selftest-\(UUID().uuidString)")
        try? FileManager.default.createDirectory(at: work, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: work) }
        var targets: [(URL, SyntheticMediaSpec?)] = []
        if let media {
            targets.append((media, nil))
        } else {
            var hd = SyntheticMediaSpec()
            hd.width = 1920; hd.height = 1080; hd.frameRate = FrameRate(60); hd.duration = .seconds(4); hd.keyframeInterval = 60
            hd.allowFrameReordering = true; hd.sceneDuration = .seconds(1)
            var uhd = SyntheticMediaSpec()
            uhd.width = 3840; uhd.height = 2160; uhd.codec = .hevc; uhd.tenBit = true; uhd.duration = .seconds(3)
            for (name, spec) in [("1080p60-h264", hd), ("2160p30-hevc10", uhd)] {
                let url = work.appendingPathComponent("\(name).mp4")
                do {
                    try await SyntheticMedia.write(spec, to: url)
                    targets.append((url, spec))
                } catch {
                    report(L10n.tr("合成素材の作成 %@", name), false, error.localizedDescription)
                }
            }
        }

        let cache = CacheStore(root: work.appendingPathComponent("cache"))
        for (url, spec) in targets {
            print("— \(url.lastPathComponent)")
            await exercise(url, spec: spec, cache: cache, work: work)
        }

        print(failures == 0 ? L10n.tr("すべての点検に合格しました。") : L10n.tr("%lld 件の点検に失敗しました。", failures))
        return failures == 0 ? 0 : 1
    }

    private static func hardwareEncoders() -> [String] {
        var list: CFArray?
        guard VTCopyVideoEncoderList(nil, &list) == noErr, let encoders = list as? [[String: Any]] else { return [] }
        return encoders.compactMap { encoder -> String? in
            guard (encoder[kVTVideoEncoderList_IsHardwareAccelerated as String] as? Bool) == true else { return nil }
            return encoder[kVTVideoEncoderList_DisplayName as String] as? String
        }
    }

    private static func exercise(_ url: URL, spec: SyntheticMediaSpec?, cache: CacheStore, work: URL) async {
        guard let probed = try? await MediaProbe.probe(url) else {
            await exerciseFFmpegPath(url, cache: cache, work: work)
            return
        }
        let info = probed.info
        report("メタ情報", info.duration > .zero,
               "\(info.width)x\(info.height) \(info.frameRate.map { String(format: "%.3g", $0.fps) } ?? "?")fps \(info.videoCodec) \(info.bitDepth)bit \(Timecode.format(info.duration))")

        var keyframes: [MediaTime] = []
        var server: FrameServer?
        await check("サンプル索引") {
            let start = ContinuousClock.now
            guard let index = try await SampleIndex.load(probed, cache: cache) else { throw SelfTestError(L10n.tr("サンプル直読みできない素材です")) }
            keyframes = index.keyframes
            server = try FrameServer.make(probed: probed, index: index)
            return L10n.tr("%1$lld フレーム / キーフレーム %2$lld 個 (%3$@ ms)", index.count, index.keyframes.count, "\(milliseconds(ContinuousClock.now - start))")
        }
        if let server {
            await check("ランダムシーク") {
                server.cache.setLimit(0)
                var samples: [Double] = []
                var mismatched = 0
                for step in 0..<12 {
                    let time = MediaTime(seconds: info.duration.seconds * Double(step) / 12)
                    let start = ContinuousClock.now
                    let frame = try await server.frame(at: time)
                    samples.append(Double(milliseconds(ContinuousClock.now - start)))
                    if let spec, SyntheticMedia.frameNumber(in: frame.pixelBuffer) != Int(spec.frameRate.frameIndex(at: frame.time)) {
                        mismatched += 1
                    }
                }
                server.close()
                if mismatched > 0 { throw SelfTestError(L10n.tr("%lld 回、違うフレームが返りました", mismatched)) }
                samples.sort()
                return L10n.tr("中央値 %1$.1f ms / 最大 %2$.1f ms", samples[samples.count / 2], samples.last ?? 0)
            }
        }
        if info.hasAudio {
            await check("音声波形ピラミッド") {
                guard let pyramid = try await WaveformBuilder.load(parts: [.init(url: url, duration: info.duration)], cache: cache) else {
                    throw SelfTestError(L10n.tr("音声を読めません"))
                }
                return L10n.tr("%lld 段", pyramid.levelCount)
            }
        }
        var analysisURL = url
        if ProxyService.wanted(info) {
            await check("プロキシ（720p）") {
                let start = ContinuousClock.now
                let proxy = try await ProxyService.make(probed: probed, cache: cache)
                analysisURL = proxy
                let seconds = Double(milliseconds(ContinuousClock.now - start)) / 1000
                return L10n.tr("%1$.1f 秒（%2$.1f 倍速）", seconds, info.duration.seconds / max(0.001, seconds))
            }
        }
        await check("シーン検出") {
            let scenes = try await SceneDetector.analyze(url: analysisURL, duration: info.duration)
            if let spec {
                let expected = Int((spec.duration.seconds / spec.sceneDuration.seconds).rounded(.up)) - 1
                if scenes.count != expected { throw SelfTestError(L10n.tr("%1$lld 箇所（期待 %2$lld）", scenes.count, expected)) }
            }
            return L10n.tr("%lld 箇所", scenes.count)
        }

        // 書き出し（無劣化 / 再エンコード）
        let asset = MediaAsset(url: url, info: info)
        let timeline = Timeline(assets: [asset])
        let end = min(info.duration, MediaTime.seconds(2))
        let clip = Clip(range: TimeRange(start: keyframes.first ?? .zero, end: end))
        for streamCopy in [true, false] {
            var settings = ExportSettings()
            settings.streamCopy = streamCopy
            settings.nameTemplate = "{stem}_\(streamCopy ? "copy" : "encode")"
            let engine = ExportEngine(sources: [asset.id: ExportEngine.Source(probed: probed, keyframes: keyframes)], settings: settings)
            let outputs = ExportPlanner.plan(selection: ExportSelection(clips: [clip]), timeline: timeline, stem: asset.stem,
                                             sourceExtension: info.containerExtension, outputDirectory: work, settings: settings)
            await check(streamCopy ? "書き出し（無劣化）" : "書き出し（再エンコード）") {
                var summary: ExportSummary?
                for await event in engine.run(engine.decide(outputs)) {
                    if case .completed(let result) = event { summary = result }
                }
                guard let item = summary?.items.first else { throw SelfTestError(L10n.tr("結果がありません")) }
                if let error = item.error { throw SelfTestError(error) }
                if streamCopy != item.method.isPassthrough { throw SelfTestError(L10n.tr("方式が想定と違います: %@", item.method.label)) }
                return "\(item.method.label)\(item.encoder.isEmpty ? "" : " · \(item.encoder)") · " + L10n.tr("%.1f 秒", summary?.elapsed ?? 0)
            }
        }
    }

    /// AVFoundation で開けない形式（MKV / WebM / AVI 等）: FFmpeg で調べ、プロキシと無劣化の書き出しまで試す。
    private static func exerciseFFmpegPath(_ url: URL, cache: CacheStore, work: URL) async {
        guard FFmpegTool.isAvailable else {
            report("読み込み", false, L10n.tr("AVFoundation で開けない形式で、FFmpeg も見つかりません"))
            return
        }
        var info: MediaInfo?
        await check("メタ情報（FFmpeg）") {
            let probed = try await FFmpegTool.probe(url)
            info = probed
            return "\(probed.width)x\(probed.height) \(probed.videoCodec) \(Timecode.format(probed.duration))"
        }
        guard let info else { return }
        var keyframes: [MediaTime] = []
        await check("キーフレーム（FFmpeg）") {
            keyframes = try await FFmpegTool.keyframes(url)
            return L10n.tr("%lld 個", keyframes.count)
        }
        let probed = ProbedMedia(url: url, info: info, asset: nil, video: nil, fingerprint: SourceFingerprint.read(url))
        await check("プレビュー用プロキシ（FFmpeg）") {
            let proxy = try await ProxyService.make(probed: probed, cache: cache)
            let proxyInfo = try await MediaProbe.probe(proxy).info
            return "\(proxyInfo.width)x\(proxyInfo.height) \(Timecode.format(proxyInfo.duration))"
        }
        let asset = MediaAsset(url: url, info: info)
        let engine = ExportEngine(sources: [asset.id: .init(probed: probed, keyframes: keyframes)], settings: ExportSettings())
        let start = keyframes.first ?? .zero
        let outputs = ExportPlanner.plan(selection: ExportSelection(clips: [Clip(range: TimeRange(start: start, end: min(info.duration, start + .seconds(2))))]),
                                         timeline: Timeline(assets: [asset]), stem: asset.stem, sourceExtension: info.containerExtension,
                                         outputDirectory: work, settings: ExportSettings())
        await check("書き出し（FFmpeg・無劣化）") {
            var summary: ExportSummary?
            for await event in engine.run(engine.decide(outputs)) { if case .completed(let result) = event { summary = result } }
            guard let item = summary?.items.first else { throw SelfTestError(L10n.tr("結果がありません")) }
            if let error = item.error { throw SelfTestError(error) }
            return item.method.label
        }
    }

    private static func milliseconds(_ duration: Duration) -> Int {
        Int(duration.components.seconds * 1000 + duration.components.attoseconds / 1_000_000_000_000_000)
    }
}

struct SelfTestError: LocalizedError {
    let message: String
    init(_ message: String) { self.message = message }
    var errorDescription: String? { message }
}
