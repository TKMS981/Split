@preconcurrency import AVFoundation
import CoreVideo
import Foundation
import SplitCore
import VideoToolbox

/// テスト・ベンチマーク・自己診断用の合成動画を作る。
///
/// 各フレームの上端に「フレーム番号」を白黒のブロック（2 進数）で焼き込むので、
/// デコード結果がどのフレームかを画素から確かめられる（縮小しても読める）。
/// 画面全体はシーンごとに色が変わり（シーン検出の検証用）、縦の帯が動く（動き検出用）。
public struct SyntheticMediaSpec: Sendable, Hashable {
    public enum Codec: String, Sendable, Hashable { case h264, hevc }
    public enum Container: String, Sendable, Hashable { case mp4, mov }

    public struct Audio: Sendable, Hashable {
        public var sampleRate: Double = 48_000
        public var channels: Int = 2
        public var frequency: Double = 440
        /// この範囲は無音にする（波形の検証用）
        public var silentRanges: [TimeRange] = []
        public init(sampleRate: Double = 48_000, channels: Int = 2, frequency: Double = 440, silentRanges: [TimeRange] = []) {
            self.sampleRate = sampleRate
            self.channels = channels
            self.frequency = frequency
            self.silentRanges = silentRanges
        }
    }

    public var width = 640
    public var height = 360
    public var frameRate = FrameRate(30)
    public var duration = MediaTime.seconds(2)
    public var codec = Codec.h264
    public var tenBit = false
    public var container = Container.mp4
    /// キーフレームの最大間隔（フレーム数）
    public var keyframeInterval = 30
    /// B フレーム（フレームの並べ替え）を許すか
    public var allowFrameReordering = false
    /// シーンごとの色（RGB 0-255）とシーンの長さ
    /// 隣り合う色は輝度・色差とも大きく変える（ffmpeg の scene 指標で 0.4 を十分超える）
    public var sceneColors: [[UInt8]] = [[200, 40, 40], [20, 20, 120], [60, 230, 60], [250, 250, 250]]
    public var sceneDuration = MediaTime.seconds(1)
    /// 可変フレームレート（フレーム間隔を 1, 1, 2, 1, 3 倍の繰り返しにする）
    public var variableFrameRate = false
    public var audio: Audio? = Audio()
    public var bitrate: Int?

    public init() {}

    public var frameCount: Int {
        if variableFrameRate {
            var count = 0
            var time = MediaTime.zero
            while time < duration {
                time += frameRate.frameDuration * Int64(Self.vfrPattern[count % Self.vfrPattern.count])
                count += 1
            }
            return count
        }
        return Int(frameRate.frameIndex(at: duration - MediaTime(flicks: 1))) + 1
    }

    static let vfrPattern = [1, 1, 2, 1, 3]

    /// フレーム番号の表示時刻。
    public func presentationTime(ofFrame index: Int) -> MediaTime {
        guard variableFrameRate else { return frameRate.time(ofFrame: Int64(index)) }
        var time = MediaTime.zero
        for step in 0..<index { time += frameRate.frameDuration * Int64(Self.vfrPattern[step % Self.vfrPattern.count]) }
        return time
    }

    public var fileExtension: String { container.rawValue }
}

public enum SyntheticMedia {
    /// フレーム番号を表すビット数（上端の帯に左から MSB で並べる）
    public static let codeBits = 16

    public enum Failure: Error, LocalizedError {
        case writerFailed(String)
        public var errorDescription: String? {
            switch self { case .writerFailed(let reason): L10n.tr("合成動画を書き出せませんでした: %@", reason) }
        }
    }

    /// spec の動画を url に書き出す（既存のファイルは置き換える）。
    public static func write(_ spec: SyntheticMediaSpec, to url: URL) async throws {
        try? FileManager.default.removeItem(at: url)
        let writer = try AVAssetWriter(outputURL: url, fileType: spec.container == .mov ? .mov : .mp4)

        var compression: [String: Any] = [
            AVVideoMaxKeyFrameIntervalKey: spec.keyframeInterval,
            AVVideoAllowFrameReorderingKey: spec.allowFrameReordering,
            AVVideoExpectedSourceFrameRateKey: Int(spec.frameRate.fps.rounded()),
            AVVideoAverageBitRateKey: spec.bitrate ?? max(2_000_000, spec.width * spec.height * 4),
        ]
        if spec.codec == .hevc && spec.tenBit {
            compression[AVVideoProfileLevelKey] = kVTProfileLevel_HEVC_Main10_AutoLevel as String
        } else if spec.codec == .h264 {
            compression[AVVideoProfileLevelKey] = AVVideoProfileLevelH264HighAutoLevel
        }
        let videoSettings: [String: Any] = [
            AVVideoCodecKey: spec.codec == .hevc ? AVVideoCodecType.hevc : AVVideoCodecType.h264,
            AVVideoWidthKey: spec.width,
            AVVideoHeightKey: spec.height,
            AVVideoCompressionPropertiesKey: compression,
            AVVideoColorPropertiesKey: [
                AVVideoColorPrimariesKey: AVVideoColorPrimaries_ITU_R_709_2,
                AVVideoTransferFunctionKey: AVVideoTransferFunction_ITU_R_709_2,
                AVVideoYCbCrMatrixKey: AVVideoYCbCrMatrix_ITU_R_709_2,
            ],
        ]
        let videoInput = AVAssetWriterInput(mediaType: .video, outputSettings: videoSettings)
        videoInput.expectsMediaDataInRealTime = false
        let pixelFormat = spec.tenBit ? kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange
                                      : kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        let adaptor = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: videoInput, sourcePixelBufferAttributes: [
            kCVPixelBufferPixelFormatTypeKey as String: pixelFormat,
            kCVPixelBufferWidthKey as String: spec.width,
            kCVPixelBufferHeightKey as String: spec.height,
            kCVPixelBufferIOSurfacePropertiesKey as String: [:] as [String: Any],
        ])
        writer.add(videoInput)

        var audioInput: AVAssetWriterInput?
        if let audio = spec.audio {
            let input = AVAssetWriterInput(mediaType: .audio, outputSettings: [
                AVFormatIDKey: kAudioFormatMPEG4AAC,
                AVSampleRateKey: audio.sampleRate,
                AVNumberOfChannelsKey: audio.channels,
                AVEncoderBitRateKey: 128_000,
            ])
            input.expectsMediaDataInRealTime = false
            writer.add(input)
            audioInput = input
        }

        guard writer.startWriting() else {
            throw Failure.writerFailed(writer.error?.localizedDescription ?? "startWriting")
        }
        writer.startSession(atSourceTime: .zero)

        let painter = FramePainter(spec: spec)
        let adaptorBox = UncheckedBox(adaptor)
        let videoBox = UncheckedBox(videoInput)
        async let videoDone: Void = feed(input: videoBox.value, label: "video") { index in
            guard index < spec.frameCount else { return false }
            let adaptor = adaptorBox.value
            guard let pool = adaptor.pixelBufferPool else { return false }
            var buffer: CVPixelBuffer?
            CVPixelBufferPoolCreatePixelBuffer(nil, pool, &buffer)
            guard let buffer else { return false }
            painter.paint(frame: index, into: buffer)
            let time = spec.presentationTime(ofFrame: index)
            return adaptor.append(buffer, withPresentationTime: CMTime(value: time.flicks, timescale: Int32(MediaTime.ticksPerSecond)))
        }
        let audioBox = UncheckedBox(audioInput)
        async let audioDone: Void = {
            guard let input = audioBox.value, let audio = spec.audio else { return }
            let tone = ToneGenerator(audio: audio, duration: spec.duration)
            let inputBox = UncheckedBox(input)
            try await feed(input: input, label: "audio") { index in
                guard let buffer = tone.buffer(index: index) else { return false }
                return inputBox.value.append(buffer)
            }
        }()
        try await videoDone
        try await audioDone

        await writer.finishWriting()
        if writer.status != .completed {
            throw Failure.writerFailed(writer.error?.localizedDescription ?? "status \(writer.status.rawValue)")
        }
    }

    /// input の準備ができるたびに produce(通し番号) を呼ぶ。false を返したら終わり。
    private static func feed(input: AVAssetWriterInput, label: String,
                             produce: @escaping @Sendable (Int) -> Bool) async throws {
        let queue = DispatchQueue(label: "split.synthetic.\(label)")
        let box = UncheckedBox(input)
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            nonisolated(unsafe) var index = 0
            nonisolated(unsafe) var finished = false
            box.value.requestMediaDataWhenReady(on: queue) {
                while box.value.isReadyForMoreMediaData && !finished {
                    if produce(index) {
                        index += 1
                    } else {
                        finished = true
                        box.value.markAsFinished()
                        continuation.resume()
                    }
                }
            }
        }
    }

    /// 画素から焼き込んだフレーム番号を読む（NV12 / P010 / BGRA、縮小済みでも可）。
    public static func frameNumber(in buffer: CVPixelBuffer) -> Int? {
        CVPixelBufferLockBaseAddress(buffer, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(buffer, .readOnly) }
        let format = CVPixelBufferGetPixelFormatType(buffer)
        let width = CVPixelBufferGetWidth(buffer)
        let height = CVPixelBufferGetHeight(buffer)
        guard width >= codeBits * 2, height >= 16 else { return nil }
        let y = max(0, height / 16)
        func luma(_ x: Int) -> Int? {
            switch format {
            case kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange, kCVPixelFormatType_420YpCbCr8BiPlanarFullRange:
                guard let base = CVPixelBufferGetBaseAddressOfPlane(buffer, 0) else { return nil }
                let stride = CVPixelBufferGetBytesPerRowOfPlane(buffer, 0)
                return Int(base.load(fromByteOffset: y * stride + x, as: UInt8.self))
            case kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange, kCVPixelFormatType_420YpCbCr10BiPlanarFullRange:
                guard let base = CVPixelBufferGetBaseAddressOfPlane(buffer, 0) else { return nil }
                let stride = CVPixelBufferGetBytesPerRowOfPlane(buffer, 0)
                return Int(base.load(fromByteOffset: y * stride + x * 2, as: UInt16.self) >> 8)
            case kCVPixelFormatType_32BGRA:
                guard let base = CVPixelBufferGetBaseAddress(buffer) else { return nil }
                let stride = CVPixelBufferGetBytesPerRow(buffer)
                return Int(base.load(fromByteOffset: y * stride + x * 4 + 1, as: UInt8.self))
            default:
                return nil
            }
        }
        var value = 0
        for bit in 0..<codeBits {
            let x = (bit * 2 + 1) * width / (codeBits * 2)
            guard let sample = luma(x) else { return nil }
            value = value << 1 | (sample > 128 ? 1 : 0)
        }
        return value
    }
}

final class UncheckedBox<Value>: @unchecked Sendable {
    let value: Value
    init(_ value: Value) { self.value = value }
}

/// 1 フレームぶんの絵を YUV で直接描く。
private struct FramePainter: Sendable {
    let spec: SyntheticMediaSpec
    let sceneYUV: [(y: Int, cb: Int, cr: Int)]

    init(spec: SyntheticMediaSpec) {
        self.spec = spec
        sceneYUV = spec.sceneColors.map { rgb in
            // BT.709 video range
            let r = Double(rgb[0]) / 255, g = Double(rgb[1]) / 255, b = Double(rgb[2]) / 255
            let y = 0.2126 * r + 0.7152 * g + 0.0722 * b
            let cb = (b - y) / 1.8556, cr = (r - y) / 1.5748
            return (Int(16 + 219 * y), Int(128 + 224 * cb), Int(128 + 224 * cr))
        }
    }

    func paint(frame index: Int, into buffer: CVPixelBuffer) {
        CVPixelBufferLockBaseAddress(buffer, [])
        defer { CVPixelBufferUnlockBaseAddress(buffer, []) }
        let width = spec.width, height = spec.height
        let time = spec.presentationTime(ofFrame: index)
        let sceneIndex = Int(time.flicks / max(1, spec.sceneDuration.flicks)) % max(1, sceneYUV.count)
        let scene = sceneYUV[sceneIndex]
        let bandHeight = max(8, height / 8)
        let barWidth = max(4, width / 24)
        let barX = (index * max(1, width / 90)) % max(1, width - barWidth)
        let deep = spec.tenBit

        // 輝度
        var codeRow = [Int](repeating: 16, count: width)
        let bits = SyntheticMedia.codeBits
        for bit in 0..<bits {
            let on = (index >> (bits - 1 - bit)) & 1 == 1
            let start = bit * width / bits, end = (bit + 1) * width / bits
            for x in start..<end { codeRow[x] = on ? 235 : 16 }
        }
        var bodyRow = [Int](repeating: scene.y, count: width)
        for x in barX..<min(width, barX + barWidth) { bodyRow[x] = 235 }
        writePlane(buffer, plane: 0, rows: height, deep: deep) { row in row < bandHeight ? codeRow : bodyRow }

        // 色差（Cb, Cr を交互に並べた半分の解像度）
        let chromaWidth = width / 2
        let neutral = [Int](repeating: 128, count: chromaWidth * 2)
        var colored = [Int](repeating: 0, count: chromaWidth * 2)
        for x in 0..<chromaWidth { colored[x * 2] = scene.cb; colored[x * 2 + 1] = scene.cr }
        writePlane(buffer, plane: 1, rows: height / 2, deep: deep) { row in row * 2 < bandHeight ? neutral : colored }
    }

    private func writePlane(_ buffer: CVPixelBuffer, plane: Int, rows: Int, deep: Bool, row values: (Int) -> [Int]) {
        guard let base = CVPixelBufferGetBaseAddressOfPlane(buffer, plane) else { return }
        let stride = CVPixelBufferGetBytesPerRowOfPlane(buffer, plane)
        var lastSource: [Int] = []
        var encoded8: [UInt8] = []
        var encoded16: [UInt16] = []
        for row in 0..<rows {
            let source = values(row)
            if source != lastSource {
                lastSource = source
                if deep { encoded16 = source.map { UInt16($0 << 2) << 6 } } else { encoded8 = source.map { UInt8(clamping: $0) } }
            }
            let destination = base.advanced(by: row * stride)
            if deep {
                encoded16.withUnsafeBytes { destination.copyMemory(from: $0.baseAddress!, byteCount: $0.count) }
            } else {
                encoded8.withUnsafeBytes { destination.copyMemory(from: $0.baseAddress!, byteCount: $0.count) }
            }
        }
    }
}

/// 正弦波の PCM（Float32 インターリーブ）を 1024 フレームずつ作る。
private struct ToneGenerator: Sendable {
    let audio: SyntheticMediaSpec.Audio
    let totalFrames: Int
    let format: CMAudioFormatDescription
    static let chunk = 1024

    init(audio: SyntheticMediaSpec.Audio, duration: MediaTime) {
        self.audio = audio
        totalFrames = Int((duration.seconds * audio.sampleRate).rounded())
        var description = AudioStreamBasicDescription(
            mSampleRate: audio.sampleRate, mFormatID: kAudioFormatLinearPCM,
            mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
            mBytesPerPacket: UInt32(4 * audio.channels), mFramesPerPacket: 1,
            mBytesPerFrame: UInt32(4 * audio.channels), mChannelsPerFrame: UInt32(audio.channels),
            mBitsPerChannel: 32, mReserved: 0)
        var format: CMAudioFormatDescription?
        CMAudioFormatDescriptionCreate(allocator: nil, asbd: &description, layoutSize: 0, layout: nil,
                                       magicCookieSize: 0, magicCookie: nil, extensions: nil, formatDescriptionOut: &format)
        self.format = format!
    }

    func buffer(index: Int) -> CMSampleBuffer? {
        let start = index * Self.chunk
        guard start < totalFrames else { return nil }
        let frames = min(Self.chunk, totalFrames - start)
        let channels = audio.channels
        let byteCount = frames * channels * 4
        guard let memory = malloc(byteCount) else { return nil }
        let samples = memory.bindMemory(to: Float.self, capacity: frames * channels)
        for frame in 0..<frames {
            let sampleIndex = start + frame
            let time = MediaTime(seconds: Double(sampleIndex) / audio.sampleRate)
            let silent = audio.silentRanges.contains { $0.contains(time) }
            let value = silent ? 0 : Float(0.6 * sin(2 * Double.pi * audio.frequency * Double(sampleIndex) / audio.sampleRate))
            for channel in 0..<channels { samples[frame * channels + channel] = value }
        }
        var block: CMBlockBuffer?
        CMBlockBufferCreateWithMemoryBlock(allocator: nil, memoryBlock: memory, blockLength: byteCount,
                                           blockAllocator: kCFAllocatorMalloc, customBlockSource: nil,
                                           offsetToData: 0, dataLength: byteCount, flags: 0, blockBufferOut: &block)
        guard let block else { free(memory); return nil }
        var timing = CMSampleTimingInfo(duration: CMTime(value: 1, timescale: Int32(audio.sampleRate)),
                                        presentationTimeStamp: CMTime(value: Int64(start), timescale: Int32(audio.sampleRate)),
                                        decodeTimeStamp: .invalid)
        var sampleSize = channels * 4
        var buffer: CMSampleBuffer?
        CMSampleBufferCreate(allocator: nil, dataBuffer: block, dataReady: true, makeDataReadyCallback: nil, refcon: nil,
                             formatDescription: format, sampleCount: frames, sampleTimingEntryCount: 1,
                             sampleTimingArray: &timing, sampleSizeEntryCount: 1, sampleSizeArray: &sampleSize,
                             sampleBufferOut: &buffer)
        return buffer
    }
}
