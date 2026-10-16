import CoreMedia
import CoreVideo
import Foundation
import os
import SplitCore
import VideoToolbox

/// デコード済みの 1 フレーム。`pixelBuffer` は IOSurface 付き（Metal へゼロコピーで渡せる）。
public struct DecodedFrame: @unchecked Sendable {
    public let pixelBuffer: CVPixelBuffer
    /// 表示時刻（トラック時間）
    public let time: MediaTime
    public let duration: MediaTime

    public init(pixelBuffer: CVPixelBuffer, time: MediaTime, duration: MediaTime) {
        self.pixelBuffer = pixelBuffer
        self.time = time
        self.duration = duration
    }

    public var width: Int { CVPixelBufferGetWidth(pixelBuffer) }
    public var height: Int { CVPixelBufferGetHeight(pixelBuffer) }
    /// 保持に使うおおよそのバイト数（キャッシュの上限計算用）
    public var byteCount: Int { CVPixelBufferGetDataSize(pixelBuffer) }
}

public enum DecoderError: Error, LocalizedError {
    case sessionCreation(OSStatus)
    case decode(OSStatus)
    case read(String)

    public var errorDescription: String? {
        switch self {
        case .sessionCreation(let status): L10n.tr("デコーダーを作れませんでした (%@)", String(status))
        case .decode(let status): L10n.tr("デコードに失敗しました (%@)", String(status))
        case .read(let reason): L10n.tr("サンプルを読めませんでした: %@", reason)
        }
    }
}

/// VTDecompressionSession の薄いラッパー（ハードウェアデコード、IOSurface 出力）。
///
/// 出力サイズを指定すると VideoToolbox がデコードと同時に縮小する（GPU のスケーラー）。
/// スレッド安全ではない。1 つの直列キュー（または 1 本のスレッド）からだけ使う。
/// 片付けのために別のキューへ渡すことがあるので Sendable として扱う（同時には触らない）。
final class VideoDecoder: @unchecked Sendable {
    let formatDescription: CMVideoFormatDescription
    private(set) var session: VTDecompressionSession?
    let outputSize: CGSize?
    let pixelFormat: OSType

    init(formatDescription: CMVideoFormatDescription, outputSize: CGSize? = nil, pixelFormat: OSType? = nil) throws {
        self.formatDescription = formatDescription
        self.outputSize = outputSize
        // 10bit 以上の素材は P010 で受ける（8bit へ落とさない）。解析用などで明示されればそれに従う
        let bits = MediaProbe.bitDepth(formatDescription)
        self.pixelFormat = pixelFormat ?? (bits > 8 ? kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange
                                                    : kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange)
        try createSession()
    }

    deinit { invalidate() }

    private func createSession() throws {
        var attributes: [String: Any] = [
            kCVPixelBufferPixelFormatTypeKey as String: pixelFormat,
            kCVPixelBufferIOSurfacePropertiesKey as String: [:] as [String: Any],
            kCVPixelBufferMetalCompatibilityKey as String: true,
        ]
        if let outputSize {
            attributes[kCVPixelBufferWidthKey as String] = Int(outputSize.width)
            attributes[kCVPixelBufferHeightKey as String] = Int(outputSize.height)
        }
        let specification: [String: Any] = [
            kVTVideoDecoderSpecification_EnableHardwareAcceleratedVideoDecoder as String: true,
        ]
        var created: VTDecompressionSession?
        let status = VTDecompressionSessionCreate(allocator: nil, formatDescription: formatDescription,
                                                  decoderSpecification: specification as CFDictionary,
                                                  imageBufferAttributes: attributes as CFDictionary,
                                                  outputCallback: nil, decompressionSessionOut: &created)
        guard status == noErr, let created else { throw DecoderError.sessionCreation(status) }
        VTSessionSetProperty(created, key: kVTDecompressionPropertyKey_RealTime, value: kCFBooleanTrue)
        session = created
    }

    /// サンプルをデコードする。出力はデコード順に handler へ届く（並べ替えはしない）。
    /// discard が true のフレームは参照のためだけにデコードし、出力の作成を省けることを VT へ伝える。
    func decode(_ sample: CMSampleBuffer, asynchronous: Bool, output: Bool = true,
                handler: @escaping @Sendable (OSStatus, CVImageBuffer?, CMTime) -> Void) throws {
        guard let session else { throw DecoderError.decode(kVTInvalidSessionErr) }
        var flags: VTDecodeFrameFlags = []
        if asynchronous { flags.insert(._EnableAsynchronousDecompression) }
        // 参照のためだけにデコードするフレームは、出力画像を作らせない
        if !output { flags.insert(._DoNotOutputFrame) }
        var info = VTDecodeInfoFlags()
        let status = VTDecompressionSessionDecodeFrame(session, sampleBuffer: sample, flags: flags, infoFlagsOut: &info) {
            status, _, image, presentation, _ in
            handler(status, image, presentation)
        }
        if status == kVTInvalidSessionErr {
            // スリープ復帰などでセッションが無効になった: 作り直して 1 回だけやり直す
            invalidate()
            try createSession()
            try decode(sample, asynchronous: asynchronous, output: output, handler: handler)
            return
        }
        guard status == noErr else { throw DecoderError.decode(status) }
    }

    /// 非同期に投げたデコードの完了を待つ。
    func waitForAsynchronousFrames() {
        guard let session else { return }
        VTDecompressionSessionWaitForAsynchronousFrames(session)
    }

    func invalidate() {
        if let session { VTDecompressionSessionInvalidate(session) }
        session = nil
    }
}

/// ファイルから圧縮サンプルを読み、CMSampleBuffer にする。
final class SampleReader {
    private var handles: [Int32] = []
    let index: SampleIndex
    let formatDescription: CMVideoFormatDescription

    init(index: SampleIndex, formatDescription: CMVideoFormatDescription) throws {
        self.index = index
        self.formatDescription = formatDescription
        for url in index.urls {
            let fd = open(url.path, O_RDONLY)
            guard fd >= 0 else {
                handles.forEach { close($0) }
                throw DecoderError.read(url.lastPathComponent)
            }
            // 先読みはサンプル単位で行うので、OS の連続読み出しの先読みは控えめでよい
            _ = fcntl(fd, F_RDAHEAD, 1)
            handles.append(fd)
        }
    }

    deinit { handles.forEach { close($0) } }

    func sampleBuffer(at sample: Int) throws -> CMSampleBuffer {
        let size = Int(index.sizes[sample])
        guard let memory = malloc(size) else { throw DecoderError.read(L10n.tr("メモリ不足")) }
        let fd = handles[Int(index.urlIndices[sample])]
        var done = 0
        while done < size {
            let count = pread(fd, memory.advanced(by: done), size - done, off_t(index.offsets[sample]) + off_t(done))
            if count <= 0 {
                free(memory)
                throw DecoderError.read(String(cString: strerror(errno)))
            }
            done += count
        }
        var block: CMBlockBuffer?
        var status = CMBlockBufferCreateWithMemoryBlock(allocator: nil, memoryBlock: memory, blockLength: size,
                                                        blockAllocator: kCFAllocatorMalloc, customBlockSource: nil,
                                                        offsetToData: 0, dataLength: size, flags: 0, blockBufferOut: &block)
        guard status == noErr, let block else {
            free(memory)
            throw DecoderError.read("CMBlockBuffer (\(status))")
        }
        let scale = Int32(MediaTime.ticksPerSecond)
        var timing = CMSampleTimingInfo(duration: CMTime(value: index.durations[sample], timescale: scale),
                                        presentationTimeStamp: CMTime(value: index.pts[sample], timescale: scale),
                                        decodeTimeStamp: CMTime(value: index.dts[sample], timescale: scale))
        var sampleSize = size
        var buffer: CMSampleBuffer?
        status = CMSampleBufferCreateReady(allocator: nil, dataBuffer: block, formatDescription: formatDescription,
                                           sampleCount: 1, sampleTimingEntryCount: 1, sampleTimingArray: &timing,
                                           sampleSizeEntryCount: 1, sampleSizeArray: &sampleSize, sampleBufferOut: &buffer)
        guard status == noErr, let buffer else { throw DecoderError.read("CMSampleBuffer (\(status))") }
        return buffer
    }
}

enum Signposts {
    static let log = OSLog(subsystem: "app.split", category: .pointsOfInterest)
    static let signposter = OSSignposter(subsystem: "app.split", category: .pointsOfInterest)
}
