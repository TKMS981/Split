@preconcurrency import AVFoundation
import CoreImage
import Foundation
import ImageIO
import os
import SplitCore
import UniformTypeIdentifiers
import VideoToolbox

/// 書き出しの進み具合。
public enum ExportEvent: Sendable {
    /// 出力 index（0 始まり）を始めた。method は実際の方式（表示はこれから作る）
    case started(index: Int, total: Int, filename: String, method: ExportMethod)
    case progress(index: Int, fraction: Double, overall: Double)
    /// ハードウェアエンコーダーが使えずソフトウェアへ切り替えた
    case encoderFallback(index: Int, reason: String)
    /// 無劣化コピーに失敗して再エンコードでやり直した（結果にも記録する）
    case passthroughFallback(index: Int, reason: String)
    case finished(index: Int, result: ExportItemResult)
    case completed(ExportSummary)
}

public struct ExportItemResult: Sendable, Hashable {
    public var filename: String
    public var destination: URL
    public var method: ExportMethod
    public var encoder: String
    public var error: String?
    public var ok: Bool { error == nil }
}

public struct ExportSummary: Sendable {
    public var items: [ExportItemResult] = []
    public var cancelled = false
    public var elapsed: TimeInterval = 0
    public var succeeded: [ExportItemResult] { items.filter(\.ok) }
    public var failed: [ExportItemResult] { items.filter { !$0.ok } }
    public var ok: Bool { !cancelled && failed.isEmpty }

    /// 書き出しログ（結果ダイアログの「ログを保存…」用）。
    public func logText(settings: ExportSettings, sources: [URL]) -> String {
        var lines = [L10n.tr("Split 書き出しログ"), L10n.tr("日時: %@", ISO8601DateFormatter().string(from: Date())),
                     L10n.tr("入力: %@", sources.map(\.path).joined(separator: ", ")), L10n.tr("設定: %@", settings.summary),
                     L10n.tr("所要時間: %.1f 秒", elapsed), ""]
        for item in items {
            let status = L10n.tr(item.ok ? "成功" : "失敗")
            lines.append("\(status)  \(item.filename)  \(item.method.label)  \(item.encoder)")
            if let error = item.error { lines.append("    \(error)") }
        }
        if cancelled { lines.append(L10n.tr("（中止しました）")) }
        return lines.joined(separator: "\n")
    }
}

/// 書き出しエンジン。
///
/// 方式は `ExportStrategy` が事前に決めたもの（`OutputDecision`）に従う。表示と実際が食い違わないよう、
/// 実行時に方式を変えた場合（無劣化コピーの失敗 → 再エンコード、HW → SW）はイベントと結果に残す。
public final class ExportEngine: @unchecked Sendable {
    public struct Source: @unchecked Sendable {
        public var probed: ProbedMedia
        public var keyframes: [MediaTime]
        public init(probed: ProbedMedia, keyframes: [MediaTime]) {
            self.probed = probed
            self.keyframes = keyframes
        }
    }

    public enum Failure: Error, LocalizedError {
        case noTracks, unsupported(String), writer(String), notWritten
        /// 保存先に書き込めない（始める前の確認で分かったもの。方式を変えてやり直さない）
        case destination(String)
        public var errorDescription: String? {
            switch self {
            case .noTracks: L10n.tr("書き出せるトラックがありません")
            case .unsupported(let reason): reason
            case .writer(let reason): reason
            case .destination(let reason): reason
            case .notWritten: L10n.tr("ファイルが作られませんでした")
            }
        }
    }

    let sources: [UUID: Source]
    let settings: ExportSettings
    private let logger = Logger(subsystem: "app.split", category: "export")

    public init(sources: [UUID: Source], settings: ExportSettings) {
        self.sources = sources
        self.settings = settings
    }

    // MARK: - 方式の判定

    /// 出力の無劣化コピーが可能か（コーデック・寸法の一致とコンテナの互換性）。
    public func capability(for output: PlannedOutput) -> PassthroughCapability {
        let ext = output.destination.pathExtension.lowercased()
        let involved = Set(output.segments.map(\.assetID)).compactMap { sources[$0]?.probed }
        guard let first = involved.first else { return PassthroughCapability(supported: false, reason: L10n.tr("入力がありません")) }
        if ext == "webm" { return PassthroughCapability(supported: false, reason: L10n.tr("WebM は VP9 へ変換")) }
        let readable = involved.allSatisfy(\.isAVFoundationReadable)
        if !readable {
            // FFmpeg 経路の無劣化コピーは 1 ファイル内の区間だけ
            return involved.count == 1 && FFmpegTool.isAvailable ? .supported
                : PassthroughCapability(supported: false, reason: L10n.tr("形式の異なるファイルの結合"))
        }
        let signature = { (info: MediaInfo) in "\(info.videoCodec)|\(info.width)x\(info.height)|\(info.audioCodec)|\(info.audioChannels)" }
        if Set(involved.map { signature($0.info) }).count > 1 {
            return PassthroughCapability(supported: false, reason: L10n.tr("形式の異なるファイルの結合"))
        }
        if ext == "mp4" || ext == "m4v" {
            let videoOK = ["avc1", "avc3", "hvc1", "hev1", "dvh1", "dvhe", "mp4v", ""].contains(first.info.videoCodec)
            if !videoOK { return PassthroughCapability(supported: false, reason: L10n.tr("%@ は MP4 に入れられません", first.info.videoCodec)) }
            let audioOK = !first.info.hasAudio || settings.audioMode == .videoOnly || ["aac", "ac-3", "ec-3", "alac", "mp4a", ".mp3"].contains(first.info.audioCodec)
            if !audioOK { return PassthroughCapability(supported: false, reason: L10n.tr("音声 %@ は MP4 に入れられません", first.info.audioCodec)) }
        }
        return .supported
    }

    /// 計画から方式を決める。
    public func decide(_ outputs: [PlannedOutput]) -> [OutputDecision] {
        outputs.map { output in
            ExportStrategy.decide(output, keyframes: { self.sources[$0]?.keyframes ?? [] }, settings: settings,
                                  capability: capability(for: output))
        }
    }

    // MARK: - 実行

    /// 順に書き出す。キャンセルは Task のキャンセルで行う（作りかけのファイルは消す）。
    public func run(_ decisions: [OutputDecision]) -> AsyncStream<ExportEvent> {
        AsyncStream { continuation in
            let task = Task.detached(priority: .userInitiated) { [self] in
                let activity = ProcessInfo.processInfo.beginActivity(
                    options: [.userInitiated, .idleSystemSleepDisabled], reason: L10n.tr("Split: 書き出し中"))
                defer { ProcessInfo.processInfo.endActivity(activity) }
                let started = Date()
                var summary = ExportSummary()
                for (index, decision) in decisions.enumerated() {
                    if Task.isCancelled { summary.cancelled = true; break }
                    let total = decisions.count
                    continuation.yield(.started(index: index, total: total, filename: decision.output.filename, method: decision.method))
                    let result = await exportOne(decision, index: index) { fraction in
                        continuation.yield(.progress(index: index, fraction: fraction,
                                                     overall: (Double(index) + min(1, max(0, fraction))) / Double(total)))
                    } note: { event in
                        continuation.yield(event)
                    }
                    if Task.isCancelled {
                        Self.removeOutput(decision.output.destination)
                        summary.cancelled = true
                        break
                    }
                    summary.items.append(result)
                    continuation.yield(.finished(index: index, result: result))
                }
                summary.elapsed = Date().timeIntervalSince(started)
                continuation.yield(.completed(summary))
                continuation.finish()
            }
            continuation.onTermination = { reason in
                if case .cancelled = reason { task.cancel() }
            }
        }
    }

    private func exportOne(_ decision: OutputDecision, index: Int, progress: @escaping @Sendable (Double) -> Void,
                           note: @escaping @Sendable (ExportEvent) -> Void) async -> ExportItemResult {
        let output = decision.output
        var method = decision.method
        var encoder = ""
        do {
            try FileManager.default.createDirectory(at: output.destination.deletingLastPathComponent(), withIntermediateDirectories: true)
            // 保存先に書けないなら始める前に止める（途中まで処理してから失敗させない）
            guard FileManager.default.isWritableFile(atPath: output.destination.deletingLastPathComponent().path) else {
                throw Failure.destination(L10n.tr("保存先のフォルダに書き込めません（アクセス権を確認してください）: %@",
                                                  output.destination.deletingLastPathComponent().path))
            }
            Self.removeOutput(output.destination)
            do {
                encoder = try await produce(decision, method: method, progress: progress) { reason in
                    note(.encoderFallback(index: index, reason: reason))
                }
            } catch let error where method.isPassthrough && !(error is CancellationError) && !Task.isCancelled
                                    && !Self.isDestinationError(error) {
                // 無劣化コピーに失敗: 指定どおりの範囲で再エンコードしてやり直す（結果に明記する）
                let reason = error.localizedDescription
                logger.warning("passthrough failed, re-encoding: \(reason, privacy: .public)")
                note(.passthroughFallback(index: index, reason: reason))
                method = .reencode(reason: L10n.tr("無劣化コピーに失敗したため"))
                var retry = decision
                retry.segments = decision.segments.map { SegmentDecision(source: $0.source, method: method, actualRange: $0.source.range) }
                Self.removeOutput(output.destination)
                encoder = try await produce(retry, method: method, progress: progress) { reason in
                    note(.encoderFallback(index: index, reason: reason))
                }
            }
            guard Self.written(output.destination) else { throw Failure.notWritten }
            progress(1)
            return ExportItemResult(filename: output.filename, destination: output.destination, method: method, encoder: encoder, error: nil)
        } catch {
            Self.removeOutput(output.destination)
            let message = Task.isCancelled ? L10n.tr("中止しました") : error.localizedDescription
            return ExportItemResult(filename: output.filename, destination: output.destination, method: method, encoder: encoder, error: message)
        }
    }

    /// 保存先側の失敗（権限・空き容量など）。方式を変えてやり直しても同じなので、再エンコードへ切り替えない。
    static func isDestinationError(_ error: Error) -> Bool {
        var current: Error? = error
        while let error = current as NSError? {
            if error.domain == NSCocoaErrorDomain,
               [NSFileWriteNoPermissionError, NSFileWriteOutOfSpaceError, NSFileWriteVolumeReadOnlyError,
                NSFileWriteFileExistsError].contains(error.code) { return true }
            if error.domain == NSPOSIXErrorDomain, [Int(ENOSPC), Int(EACCES), Int(EPERM), Int(EROFS), Int(EDQUOT)].contains(error.code) { return true }
            if error.domain == AVFoundationErrorDomain,
               error.code == AVError.diskFull.rawValue { return true }
            current = error.userInfo[NSUnderlyingErrorKey] as? Error
        }
        if case Failure.destination = error { return true }
        if case Failure.writer(let message) = error, message.contains("保存先") { return true }  // l10n-ignore: 判定用（表示しない）
        return false
    }

    /// 書き出し先の古いファイル・作りかけを消す。フォルダは消さない（同じ名前のフォルダがあっても中身ごと消さない）。
    static func removeOutput(_ url: URL) {
        guard let type = try? FileManager.default.attributesOfItem(atPath: url.path)[.type] as? FileAttributeType,
              type != .typeDirectory else { return }
        try? FileManager.default.removeItem(at: url)
    }

    static func written(_ url: URL) -> Bool {
        ((try? FileManager.default.attributesOfItem(atPath: url.path)[.size] as? Int) ?? 0) > 0
    }

    /// 1 本を作る。使ったエンコーダーの説明を返す（無劣化なら空）。
    private func produce(_ decision: OutputDecision, method: ExportMethod, progress: @escaping @Sendable (Double) -> Void,
                         fallback: @escaping @Sendable (String) -> Void) async throws -> String {
        let destination = decision.output.destination
        let ext = destination.pathExtension.lowercased()
        let readable = decision.segments.allSatisfy { sources[$0.source.assetID]?.probed.isAVFoundationReadable == true }
        guard readable else { return try await FFmpegExport.run(decision, sources: sources, settings: settings, progress: progress) }

        // AVFoundation で書けない形式は、いったん MOV / WAV を作ってから FFmpeg で変換する
        let needsFFmpeg = ["mkv", "webm", "mp3"].contains(ext)
        if needsFFmpeg {
            let intermediateExt = ext == "mp3" ? "wav" : "mov"
            let temp = FileManager.default.temporaryDirectory.appendingPathComponent("split-\(UUID().uuidString).\(intermediateExt)")
            defer { try? FileManager.default.removeItem(at: temp) }
            var staged = decision
            staged.output.destination = temp
            let encoder = try await produce(staged, method: method, progress: { progress($0 * 0.7) }, fallback: fallback)
            try await FFmpegExport.convert(temp, to: destination, settings: settings, passthrough: method.isPassthrough,
                                           duration: decision.segments.reduce(.zero) { $0 + $1.actualRange.duration }) {
                progress(0.7 + $0 * 0.3)
            }
            return ext == "mp3" ? "libmp3lame (FFmpeg)" : (method.isPassthrough ? encoder : "FFmpeg")
        }

        let composition = try await makeComposition(decision.segments, includeAudio: settings.audioMode != .videoOnly,
                                                    includeVideo: !settings.audioMode.isAudioOnly)
        if settings.audioMode.isAudioOnly {
            try await writeAudioOnly(composition, to: destination, progress: progress)
            return ""
        }
        if settings.isGIF {
            try await writeGIF(composition, to: destination, progress: progress)
            return "ImageIO (GIF)"
        }
        if method.isPassthrough {
            try await passthrough(composition, to: destination, progress: progress)
            return ""
        }
        return try await reencode(composition, segments: decision.segments, to: destination, progress: progress, fallback: fallback)
    }

    // MARK: - コンポジション（区間を時間軸上に並べる。データは複製しない）

    struct Composition: @unchecked Sendable {
        let asset: AVMutableComposition
        let videoTrack: AVMutableCompositionTrack?
        let audioTrack: AVMutableCompositionTrack?
        let sourceInfo: MediaInfo
        let naturalSize: CGSize
        let minFrameDuration: CMTime
        let formatHint: CMFormatDescription?
        var duration: MediaTime { MediaTime(asset.duration) }
    }

    private func makeComposition(_ segments: [SegmentDecision], includeAudio: Bool, includeVideo: Bool) async throws -> Composition {
        let composition = AVMutableComposition()
        var videoTrack: AVMutableCompositionTrack?
        var audioTrack: AVMutableCompositionTrack?
        var cursor = CMTime.zero
        var info: MediaInfo?
        var naturalSize = CGSize.zero
        var minFrame = CMTime.invalid
        var formatHint: CMFormatDescription?
        for segment in segments {
            guard let source = sources[segment.source.assetID], let asset = source.probed.asset else { throw Failure.noTracks }
            info = info ?? source.probed.info
            let range = segment.actualRange.cmTimeRange
            if includeVideo, let track = try await asset.loadTracks(withMediaType: .video).first {
                if videoTrack == nil {
                    videoTrack = composition.addMutableTrack(withMediaType: .video, preferredTrackID: kCMPersistentTrackID_Invalid)
                    let (size, transform, frame, formats) = try await track.load(.naturalSize, .preferredTransform, .minFrameDuration, .formatDescriptions)
                    naturalSize = size
                    minFrame = frame
                    formatHint = formats.first
                    videoTrack?.preferredTransform = transform
                }
                try videoTrack?.insertTimeRange(range, of: track, at: cursor)
            }
            if includeAudio, let track = try await asset.loadTracks(withMediaType: .audio).first {
                if audioTrack == nil {
                    audioTrack = composition.addMutableTrack(withMediaType: .audio, preferredTrackID: kCMPersistentTrackID_Invalid)
                }
                try audioTrack?.insertTimeRange(range, of: track, at: cursor)
            }
            cursor = cursor + range.duration
        }
        guard let info, videoTrack != nil || audioTrack != nil else { throw Failure.noTracks }
        return Composition(asset: composition, videoTrack: videoTrack, audioTrack: audioTrack, sourceInfo: info,
                           naturalSize: naturalSize, minFrameDuration: minFrame, formatHint: formatHint)
    }

    // MARK: - 無劣化コピー

    private func passthrough(_ composition: Composition, to destination: URL, progress: @escaping @Sendable (Double) -> Void) async throws {
        guard let session = AVAssetExportSession(asset: composition.asset, presetName: AVAssetExportPresetPassthrough) else {
            throw Failure.unsupported(L10n.tr("無劣化コピーを開始できません"))
        }
        session.shouldOptimizeForNetworkUse = true
        let fileType = Self.fileType(for: destination)
        let box = UncheckedBox(session)
        let watcher = Task {
            for await state in box.value.states(updateInterval: 0.2) {
                if case .exporting(let report) = state { progress(report.fractionCompleted) }
            }
        }
        defer { watcher.cancel() }
        try await session.export(to: destination, as: fileType)
    }

    static func fileType(for url: URL) -> AVFileType {
        switch url.pathExtension.lowercased() {
        case "mov": .mov
        case "m4v": .m4v
        case "m4a": .m4a
        case "wav": .wav
        default: .mp4
        }
    }

    // MARK: - 再エンコード

    /// 出力の映像の大きさと、元の映像（回転前）からの変換。
    private func videoGeometry(_ composition: Composition) -> (size: CGSize, transform: CGAffineTransform) {
        let width = Int(composition.naturalSize.width), height = Int(composition.naturalSize.height)
        var transform = CGAffineTransform.identity
        var cropWidth = width, cropHeight = height
        if let rect = settings.hasCrop ? settings.crop?.pixelRect(frameWidth: width, frameHeight: height) : nil {
            transform = transform.concatenating(CGAffineTransform(translationX: CGFloat(-rect.x), y: CGFloat(-rect.y)))
            cropWidth = rect.width
            cropHeight = rect.height
        }
        let target = settings.outputSize(frameWidth: width, frameHeight: height)
        let scaleX = CGFloat(target.width) / CGFloat(max(1, cropWidth)), scaleY = CGFloat(target.height) / CGFloat(max(1, cropHeight))
        transform = transform.concatenating(CGAffineTransform(scaleX: scaleX, y: scaleY))
        return (CGSize(width: target.width, height: target.height), transform)
    }

    private func videoComposition(_ composition: Composition, frameDuration: CMTime? = nil) -> AVMutableVideoComposition? {
        guard let track = composition.videoTrack else { return nil }
        let geometry = videoGeometry(composition)
        let video = AVMutableVideoComposition()
        video.renderSize = geometry.size
        let fallback = CMTime(value: 1, timescale: CMTimeScale(max(1, (composition.sourceInfo.frameRate?.fps ?? 30).rounded())))
        video.frameDuration = frameDuration ?? (composition.minFrameDuration.isValid && composition.minFrameDuration.seconds > 0
                                                ? composition.minFrameDuration : fallback)
        let instruction = AVMutableVideoCompositionInstruction()
        instruction.timeRange = CMTimeRange(start: .zero, duration: composition.asset.duration)
        let layer = AVMutableVideoCompositionLayerInstruction(assetTrack: track)
        layer.setTransform(geometry.transform, at: .zero)
        instruction.layerInstructions = [layer]
        video.instructions = [instruction]
        if composition.sourceInfo.dynamicRange != .sdr {
            video.colorPrimaries = AVVideoColorPrimaries_ITU_R_2020
            video.colorYCbCrMatrix = AVVideoYCbCrMatrix_ITU_R_2020
            video.colorTransferFunction = composition.sourceInfo.dynamicRange == .pq ? AVVideoTransferFunction_SMPTE_ST_2084_PQ
                                                                                      : AVVideoTransferFunction_ITU_R_2100_HLG
        }
        return video
    }

    private func reencode(_ composition: Composition, segments: [SegmentDecision], to destination: URL,
                          progress: @escaping @Sendable (Double) -> Void, fallback: @escaping @Sendable (String) -> Void) async throws -> String {
        let wantHardware = settings.encoder == .hardware
        do {
            try await reencodeOnce(composition, to: destination, requireHardware: wantHardware, progress: progress)
            let codec = codecLabel(composition)
            return wantHardware ? L10n.tr("%@ VideoToolbox (ハードウェア)", codec) : L10n.tr("%@ (ソフトウェア)", codec)
        } catch let error where wantHardware && !(error is CancellationError) && !Task.isCancelled {
            // ハードウェアのセッション数の上限や対応外の解像度: ソフトウェアで 1 度だけやり直す
            fallback(error.localizedDescription)
            try? FileManager.default.removeItem(at: destination)
            try await reencodeOnce(composition, to: destination, requireHardware: false, progress: progress)
            return L10n.tr("%@ (ソフトウェア、ハードウェア失敗のため)", codecLabel(composition))
        }
    }

    /// 実際に使うコーデックの表示名。HDR の素材は HDR を保つため常に HEVC Main10 で書き出す。
    private func codecLabel(_ composition: Composition) -> String {
        if composition.sourceInfo.dynamicRange != .sdr { return L10n.tr("HEVC Main10（HDR を保持）") }
        return settings.codec.rawValue
    }

    private func reencodeOnce(_ composition: Composition, to destination: URL, requireHardware: Bool,
                              progress: @escaping @Sendable (Double) -> Void) async throws {
        let reader = try AVAssetReader(asset: composition.asset)
        let writer = try AVAssetWriter(outputURL: destination, fileType: Self.fileType(for: destination))
        writer.shouldOptimizeForNetworkUse = true
        let stop = CancellationFlag()
        let hdr = composition.sourceInfo.dynamicRange != .sdr
        var pumps: [AssetPump] = []
        let total = max(0.001, composition.duration.seconds)
        let progressLock = OSAllocatedUnfairLock(initialState: -1.0)
        let report: @Sendable (CMSampleBuffer) -> Void = { sample in
            let ratio = min(1, CMSampleBufferGetPresentationTimeStamp(sample).seconds / total)
            if progressLock.withLock({ last -> Bool in
                guard ratio - last >= 0.005 else { return false }
                last = ratio
                return true
            }) { progress(ratio) }
        }

        if let track = composition.videoTrack, let video = videoComposition(composition) {
            let output = AVAssetReaderVideoCompositionOutput(videoTracks: [track], videoSettings: [
                kCVPixelBufferPixelFormatTypeKey as String: hdr ? kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange
                                                                : kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
                kCVPixelBufferIOSurfacePropertiesKey as String: [:] as [String: Any],
            ])
            output.videoComposition = video
            output.alwaysCopiesSampleData = false
            guard reader.canAdd(output) else { throw Failure.writer(L10n.tr("映像を読めません")) }
            reader.add(output)
            let size = video.renderSize
            let fps = composition.sourceInfo.frameRate?.fps ?? 30
            // 1 画素・1 秒あたり約 5 ビット（1080p30 で約 10Mbps。旧版の目安と同じ）
            let bitrate = max(1_000_000, Int(size.width * size.height * 5 * max(1, fps / 30)))
            let codec: AVVideoCodecType = hdr || settings.codec == .hevc ? .hevc : .h264
            var compression: [String: Any] = [
                AVVideoAverageBitRateKey: bitrate,
                AVVideoExpectedSourceFrameRateKey: Int(fps.rounded()),
                AVVideoAllowFrameReorderingKey: true,
            ]
            if codec == .h264 { compression[AVVideoProfileLevelKey] = AVVideoProfileLevelH264HighAutoLevel }
            if hdr { compression[AVVideoProfileLevelKey] = kVTProfileLevel_HEVC_Main10_AutoLevel as String }
            var settingsDictionary: [String: Any] = [
                AVVideoCodecKey: codec, AVVideoWidthKey: Int(size.width), AVVideoHeightKey: Int(size.height),
                AVVideoCompressionPropertiesKey: compression,
            ]
            if requireHardware {
                settingsDictionary[AVVideoEncoderSpecificationKey] = [
                    kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder as String: true,
                ]
            }
            if hdr, let primaries = video.colorPrimaries, let transfer = video.colorTransferFunction, let matrix = video.colorYCbCrMatrix {
                settingsDictionary[AVVideoColorPropertiesKey] = [AVVideoColorPrimariesKey: primaries, AVVideoTransferFunctionKey: transfer,
                                                                 AVVideoYCbCrMatrixKey: matrix]
            }
            let input = AVAssetWriterInput(mediaType: .video, outputSettings: settingsDictionary)
            input.expectsMediaDataInRealTime = false
            guard writer.canAdd(input) else { throw Failure.writer(L10n.tr("この設定では映像を書き出せません")) }
            writer.add(input)
            pumps.append(AssetPump(output: output, input: input, label: "export-video", isCancelled: { stop.isSet }, onSample: report))
        }
        if let track = composition.audioTrack, settings.audioMode != .videoOnly {
            let output = AVAssetReaderAudioMixOutput(audioTracks: [track], audioSettings: [AVFormatIDKey: kAudioFormatLinearPCM])
            output.alwaysCopiesSampleData = false
            if reader.canAdd(output) {
                reader.add(output)
                let input = AVAssetWriterInput(mediaType: .audio, outputSettings: Self.aacSettings(for: composition.sourceInfo))
                input.expectsMediaDataInRealTime = false
                if writer.canAdd(input) {
                    writer.add(input)
                    pumps.append(AssetPump(output: output, input: input, label: "export-audio", isCancelled: { stop.isSet },
                                           onSample: composition.videoTrack == nil ? report : nil))
                }
            }
        }
        try await runPumps(pumps, reader: reader, writer: writer, stop: stop)
    }

    private func runPumps(_ pumps: [AssetPump], reader: AVAssetReader, writer: AVAssetWriter, stop: CancellationFlag) async throws {
        guard !pumps.isEmpty else { throw Failure.noTracks }
        guard reader.startReading() else { throw Failure.writer(reader.error?.localizedDescription ?? L10n.tr("読み込みを開始できません")) }
        guard writer.startWriting() else {
            reader.cancelReading()
            throw Failure.writer(writer.error?.localizedDescription ?? L10n.tr("書き込みを開始できません"))
        }
        writer.startSession(atSourceTime: .zero)
        let results = await withTaskCancellationHandler {
            await withTaskGroup(of: Bool.self) { group in
                for pump in pumps { group.addTask { await pump.run() } }
                return await group.reduce(into: [Bool]()) { $0.append($1) }
            }
        } onCancel: {
            stop.set()
        }
        if Task.isCancelled || stop.isSet {
            // すべてのポンプが止まってから読み込みを止める（copyNextSampleBuffer と並行して呼ばない）
            reader.cancelReading()
            writer.cancelWriting()
            throw CancellationError()
        }
        guard results.allSatisfy({ $0 }), reader.status != .failed else {
            writer.cancelWriting()
            throw Failure.writer(writer.error?.localizedDescription ?? reader.error?.localizedDescription ?? L10n.tr("書き込みに失敗しました"))
        }
        await writer.finishWriting()
        guard writer.status == .completed else { throw Failure.writer(writer.error?.localizedDescription ?? L10n.tr("書き込みを完了できません")) }
    }

    // MARK: - AAC の設定

    /// AAC-LC が受け付けるサンプリングレート（8〜48kHz）へ丸める。
    static func aacSampleRate(_ rate: Double) -> Double {
        let supported: [Double] = [8_000, 11_025, 12_000, 16_000, 22_050, 24_000, 32_000, 44_100, 48_000]
        guard rate > 0 else { return 48_000 }
        return supported.min { abs($0 - rate) < abs($1 - rate) }!
    }

    /// 元の音声に合わせた AAC の設定。ビットレートはチャンネル・レートに応じて上限を抑える
    /// （24kHz モノラルに 192kbps を指定すると「Cannot Encode Media」で失敗する）。
    static func aacSettings(for info: MediaInfo) -> [String: Any] {
        let channels = max(1, min(2, info.audioChannels))
        let rate = aacSampleRate(info.audioSampleRate)
        let bitrate = min(192_000, max(32_000, Int(rate) * channels * 2))
        return [AVFormatIDKey: kAudioFormatMPEG4AAC, AVSampleRateKey: rate, AVNumberOfChannelsKey: channels, AVEncoderBitRateKey: bitrate]
    }

    // MARK: - 音声のみ

    private func writeAudioOnly(_ composition: Composition, to destination: URL, progress: @escaping @Sendable (Double) -> Void) async throws {
        guard let track = composition.audioTrack else { throw Failure.unsupported(L10n.tr("音声トラックがありません")) }
        let reader = try AVAssetReader(asset: composition.asset)
        let ext = destination.pathExtension.lowercased()
        let sampleRate = Self.aacSampleRate(composition.sourceInfo.audioSampleRate)
        let channels = max(1, min(2, composition.sourceInfo.audioChannels))
        let output = AVAssetReaderAudioMixOutput(audioTracks: [track], audioSettings: [AVFormatIDKey: kAudioFormatLinearPCM])
        reader.add(output)
        let writer = try AVAssetWriter(outputURL: destination, fileType: ext == "wav" ? .wav : .m4a)
        let audioSettings: [String: Any] = ext == "wav"
            ? [AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: sampleRate, AVNumberOfChannelsKey: channels,
               AVLinearPCMBitDepthKey: 16, AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false, AVLinearPCMIsNonInterleaved: false]
            : Self.aacSettings(for: composition.sourceInfo)
        let input = AVAssetWriterInput(mediaType: .audio, outputSettings: audioSettings)
        writer.add(input)
        let total = max(0.001, composition.duration.seconds)
        let stop = CancellationFlag()
        let pump = AssetPump(output: output, input: input, label: "export-audio-only", isCancelled: { stop.isSet }) { sample in
            progress(min(1, CMSampleBufferGetPresentationTimeStamp(sample).seconds / total))
        }
        try await runPumps([pump], reader: reader, writer: writer, stop: stop)
    }

    // MARK: - GIF

    public static let gifFrameRate = 12
    public static let gifMaxSeconds = 30.0

    private func writeGIF(_ composition: Composition, to destination: URL, progress: @escaping @Sendable (Double) -> Void) async throws {
        guard let track = composition.videoTrack,
              let video = videoComposition(composition, frameDuration: CMTime(value: 1, timescale: CMTimeScale(Self.gifFrameRate))) else {
            throw Failure.noTracks
        }
        let reader = try AVAssetReader(asset: composition.asset)
        let output = AVAssetReaderVideoCompositionOutput(videoTracks: [track], videoSettings: [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
        ])
        output.videoComposition = video
        reader.add(output)
        guard reader.startReading() else { throw Failure.writer(reader.error?.localizedDescription ?? "GIF") }
        let frameCount = max(1, Int((composition.duration.seconds * Double(Self.gifFrameRate)).rounded(.up)))
        guard let gif = CGImageDestinationCreateWithURL(destination as CFURL, UTType.gif.identifier as CFString, frameCount, nil) else {
            throw Failure.writer(L10n.tr("GIF を作れません"))
        }
        CGImageDestinationSetProperties(gif, [kCGImagePropertyGIFDictionary: [kCGImagePropertyGIFLoopCount: 0]] as CFDictionary)
        let context = CIContext(options: [.workingColorSpace: CGColorSpace(name: CGColorSpace.sRGB)!])
        let frameProperties = [kCGImagePropertyGIFDictionary: [kCGImagePropertyGIFDelayTime: 1.0 / Double(Self.gifFrameRate)]] as CFDictionary
        var written = 0
        while let sample = output.copyNextSampleBuffer() {
            if Task.isCancelled {
                reader.cancelReading()
                throw CancellationError()
            }
            guard let buffer = CMSampleBufferGetImageBuffer(sample) else { continue }
            let image = CIImage(cvPixelBuffer: buffer)
            if let cgImage = context.createCGImage(image, from: image.extent) {
                CGImageDestinationAddImage(gif, cgImage, frameProperties)
                written += 1
                progress(min(0.95, Double(written) / Double(frameCount)))
            }
        }
        guard written > 0, CGImageDestinationFinalize(gif) else { throw Failure.writer(L10n.tr("GIF を書き出せませんでした")) }
    }
}
