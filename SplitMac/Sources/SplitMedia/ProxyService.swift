@preconcurrency import AVFoundation
import Foundation
import os
import SplitCore
import VideoToolbox

/// プレビュー専用の軽量プロキシ（720p。SDR は H.264、HDR は HEVC Main10 で HDR のまま。キーフレーム間隔 0.25 秒、B フレーム無し）。
///
/// フル HD を超える動画は、シークのたびに長い GOP をデコードし直すため重い。
/// 裏でプロキシを作り、できしだいプレビューをそちらへ切り替える。
/// **プロキシはプレビューにしか使わない。** 音声・キーフレーム・波形・クロップ座標・書き出しは
/// 常に元ファイルを参照する。時間軸は元と同じで、尺が食い違うプロキシは使わずに捨てる。
public enum ProxyService {
    public static let triggerPixels = 1920 * 1080
    public static let maxWidth = 1280
    public static let maxHeight = 720
    public static let gopSeconds = 0.25

    /// SPLIT_PROXY=off で無効にできる（不具合の切り分け用）。
    public static var isEnabled: Bool {
        let value = ProcessInfo.processInfo.environment["SPLIT_PROXY"]?.lowercased() ?? ""
        return !["0", "off", "no"].contains(value)
    }

    /// この動画にプロキシを作る価値があるか。
    public static func wanted(_ info: MediaInfo) -> Bool {
        guard isEnabled, info.duration > .zero, info.hasVideo else { return false }
        return info.requiresTranscodeForPreview || info.pixelCount > triggerPixels
    }

    /// 縦横比を保ったまま上限に収めた偶数の大きさ。
    public static func proxySize(width: Int, height: Int) -> (width: Int, height: Int) {
        let scale = min(Double(maxWidth) / Double(width), Double(maxHeight) / Double(height), 1)
        return (max(2, Int(Double(width) * scale) / 2 * 2), max(2, Int(Double(height) * scale) / 2 * 2))
    }

    static func cacheKey(_ url: URL, cache: CacheStore) -> String? {
        cache.key(.proxy, sources: [url], parameters: "\(maxWidth)x\(maxHeight);gop=\(gopSeconds);h264")
    }

    /// 作成済みで尺も正しいプロキシ（無ければ nil。壊れていれば消す）。
    public static func existing(for url: URL, expected: MediaTime, cache: CacheStore = .shared) async -> URL? {
        guard let key = cacheKey(url, cache: cache), let file = cache.existingFile(.proxy, key: key) else { return nil }
        if await durationMatches(file, expected: expected) { return file }
        cache.remove(.proxy, key: key)
        return nil
    }

    /// プロキシを作る（既にあればそれを返す）。progress は 0〜1。キャンセル可能。
    public static func make(probed: ProbedMedia, cache: CacheStore = .shared,
                            progress: (@Sendable (Double) -> Void)? = nil) async throws -> URL {
        guard let key = cacheKey(probed.url, cache: cache) else { throw MediaProbeError.notFound(probed.url.lastPathComponent) }
        if let ready = await existing(for: probed.url, expected: probed.info.duration, cache: cache) { return ready }
        cache.retain(key)
        defer { cache.release(key) }
        let partial = cache.partialFile(.proxy, key: key)
        defer { cache.finishPartial(partial) }

        let signpost = Signposts.signposter.beginInterval("proxy", id: Signposts.signposter.makeSignpostID())
        defer { Signposts.signposter.endInterval("proxy", signpost) }

        if probed.asset == nil || probed.info.requiresTranscodeForPreview {
            try await FFmpegTool.makeProxy(source: probed.url, info: probed.info, output: partial, progress: progress)
        } else {
            do {
                try await transcode(probed: probed, output: partial, requireHardware: true, progress: progress)
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                // ハードウェアエンコーダーが使えない状況（セッション数の上限など）ではソフトウェアで作る
                try await transcode(probed: probed, output: partial, requireHardware: false, progress: progress)
            }
        }
        guard await durationMatches(partial, expected: probed.info.duration) else {
            throw ProxyError.durationMismatch
        }
        return try cache.commit(partial, .proxy, key: key)
    }

    public enum ProxyError: Error, LocalizedError {
        case noVideo, writer(String), durationMismatch
        public var errorDescription: String? {
            switch self {
            case .noVideo: L10n.tr("映像トラックがありません")
            case .writer(let reason): L10n.tr("プロキシを書き出せませんでした: %@", reason)
            case .durationMismatch: L10n.tr("プロキシの尺が元と合わないため使いません")
            }
        }
    }

    static func transcode(probed: ProbedMedia, output: URL, requireHardware: Bool,
                          progress: (@Sendable (Double) -> Void)?) async throws {
        guard let asset = probed.asset, let video = probed.video,
              let track = try await asset.loadTrack(withTrackID: video.trackID) else { throw ProxyError.noVideo }
        let info = probed.info
        let size = proxySize(width: info.width, height: info.height)
        let (minFrame, fullRange) = try await track.load(.minFrameDuration, .timeRange)
        // トラックの範囲は 0 秒から始まっていても、先頭が空の編集（映像が無い区間）のことがある。
        // 最初のフレームが現れる位置（空でない最初の編集）から描く
        let firstFrame = max(fullRange.start, video.mapping.trackStart.cmTime)
        let trackRange = CMTimeRange(start: firstFrame, end: fullRange.end)
        let fps = info.frameRate?.fps ?? 30
        let frameDuration = minFrame.isValid && minFrame.seconds > 0 ? minFrame : CMTime(value: 1, timescale: CMTimeScale(max(1, fps.rounded())))

        // 向き（回転）は掛けずに縮小だけする。表示時の回転は元ファイルと同じく描画側で行う
        let composition = AVMutableVideoComposition()
        composition.renderSize = CGSize(width: size.width, height: size.height)
        composition.frameDuration = frameDuration
        // HDR の素材は HDR のまま（BT.2020 / PQ・HLG、10bit）プロキシにする。SDR へ落とすと、停止中（元ファイル）と
        // 再生・スクラブ中（プロキシ）で色と明るさが変わってしまう
        let hdr = info.dynamicRange != .sdr
        if hdr {
            composition.colorPrimaries = AVVideoColorPrimaries_ITU_R_2020
            composition.colorYCbCrMatrix = AVVideoYCbCrMatrix_ITU_R_2020
            composition.colorTransferFunction = info.dynamicRange == .pq ? AVVideoTransferFunction_SMPTE_ST_2084_PQ
                                                                         : AVVideoTransferFunction_ITU_R_2100_HLG
        }
        let instruction = AVMutableVideoCompositionInstruction()
        // 映像が実際にある範囲だけを描く。先頭が 0 より後ろから始まる素材（DJI は 0.01 秒）で、
        // 0 秒から描くと元に無い黒いフレームがプロキシの先頭に入る。書き出し側は 0 秒から始めるので、
        // 先頭の空白は空の編集として残り、時間軸は元と同じになる
        instruction.timeRange = trackRange
        let layer = AVMutableVideoCompositionLayerInstruction(assetTrack: track)
        layer.setTransform(CGAffineTransform(scaleX: CGFloat(size.width) / CGFloat(info.width),
                                             y: CGFloat(size.height) / CGFloat(info.height)), at: .zero)
        instruction.layerInstructions = [layer]
        composition.instructions = [instruction]

        let reader = try AVAssetReader(asset: asset)
        reader.timeRange = trackRange
        let readerOutput = AVAssetReaderVideoCompositionOutput(videoTracks: [track], videoSettings: [
            kCVPixelBufferPixelFormatTypeKey as String: hdr ? kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange
                                                            : kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
            kCVPixelBufferIOSurfacePropertiesKey as String: [:] as [String: Any],
        ])
        readerOutput.videoComposition = composition
        readerOutput.alwaysCopiesSampleData = false
        reader.add(readerOutput)

        let writer = try AVAssetWriter(outputURL: output, fileType: .mp4)
        writer.shouldOptimizeForNetworkUse = true
        // 切り捨てて、キーフレーム間隔が必ず 0.25 秒以下になるようにする
        let gop = max(1, Int((fps * gopSeconds).rounded(.down)))
        var settings: [String: Any] = [
            AVVideoCodecKey: hdr ? AVVideoCodecType.hevc : AVVideoCodecType.h264,
            AVVideoWidthKey: size.width,
            AVVideoHeightKey: size.height,
            AVVideoCompressionPropertiesKey: [
                AVVideoMaxKeyFrameIntervalKey: gop,
                AVVideoAllowFrameReorderingKey: false,
                AVVideoAverageBitRateKey: max(2_000_000, Int(Double(size.width * size.height) * min(fps, 60) * 0.1)),
                AVVideoProfileLevelKey: hdr ? kVTProfileLevel_HEVC_Main10_AutoLevel as String : AVVideoProfileLevelH264HighAutoLevel,
                AVVideoExpectedSourceFrameRateKey: Int(fps.rounded()),
            ] as [String: Any],
        ]
        if hdr, let primaries = composition.colorPrimaries, let transfer = composition.colorTransferFunction,
           let matrix = composition.colorYCbCrMatrix {
            settings[AVVideoColorPropertiesKey] = [AVVideoColorPrimariesKey: primaries, AVVideoTransferFunctionKey: transfer,
                                                   AVVideoYCbCrMatrixKey: matrix]
        }
        if requireHardware {
            settings[AVVideoEncoderSpecificationKey] = [
                kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder as String: true,
            ]
        }
        let writerInput = AVAssetWriterInput(mediaType: .video, outputSettings: settings)
        writerInput.expectsMediaDataInRealTime = false
        guard writer.canAdd(writerInput) else { throw ProxyError.writer(L10n.tr("入力を追加できません")) }
        writer.add(writerInput)

        guard reader.startReading() else { throw ProxyError.writer(reader.error?.localizedDescription ?? "reader") }
        guard writer.startWriting() else {
            reader.cancelReading()
            throw ProxyError.writer(writer.error?.localizedDescription ?? "writer")
        }
        writer.startSession(atSourceTime: .zero)

        let total = max(0.001, info.duration.seconds)
        let lastReport = OSAllocatedUnfairLock(initialState: -1.0)
        let stop = CancellationFlag()
        let pump = AssetPump(output: readerOutput, input: writerInput, label: "proxy",
                             isCancelled: { stop.isSet }) { sample in
            guard let progress else { return }
            let ratio = min(1, CMSampleBufferGetPresentationTimeStamp(sample).seconds / total)
            let report = lastReport.withLock { last -> Bool in
                guard ratio - last >= 0.01 else { return false }
                last = ratio
                return true
            }
            if report { progress(ratio) }
        }
        let cancelled = { Task.isCancelled || stop.isSet }
        let ok = await withTaskCancellationHandler {
            await pump.run()
        } onCancel: {
            stop.set()
        }
        if cancelled() || !ok || reader.status == .failed {
            // ポンプが止まってから読み込みを止める（並行して呼ばない）
            reader.cancelReading()
            writer.cancelWriting()
            if cancelled() { throw CancellationError() }
            throw ProxyError.writer(writer.error?.localizedDescription ?? reader.error?.localizedDescription ?? "append")
        }
        await writer.finishWriting()
        guard writer.status == .completed else {
            throw ProxyError.writer(writer.error?.localizedDescription ?? "finish")
        }
        progress?(1)
    }

    static func durationMatches(_ url: URL, expected: MediaTime) async -> Bool {
        let asset = AVURLAsset(url: url)
        guard let duration = try? await asset.load(.duration) else { return false }
        let actual = duration.seconds
        let target = expected.seconds
        return actual > 0 && abs(actual - target) <= max(1.0, target * 0.01)
    }
}
