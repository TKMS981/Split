@preconcurrency import AVFoundation
import CoreMedia
import Foundation
import SplitCore

/// メディア時間（サンプルテーブル上の時刻）とトラック時間（編集リスト適用後）の対応。
///
/// 多くの素材は「先頭をずらすだけ」の 1 区間で表せる（B フレームの合成オフセットを
/// 打ち消す編集リストなど）。複数区間の編集リストは `isSimple == false` とし、
/// サンプル直読みの経路を使わない（AVAssetReader に任せる）。
public struct TimeMapping: Sendable, Hashable {
    public var mediaStart: MediaTime
    public var trackStart: MediaTime
    public var duration: MediaTime
    public var isSimple: Bool

    public static let identity = TimeMapping(mediaStart: .zero, trackStart: .zero, duration: MediaTime(flicks: .max / 4), isSimple: true)

    public func toTrack(_ media: MediaTime) -> MediaTime { media - mediaStart + trackStart }
    public func toMedia(_ track: MediaTime) -> MediaTime { track - trackStart + mediaStart }
}

/// 映像トラックの情報（デコードに必要なもの）。
public struct VideoTrackInfo: @unchecked Sendable {
    public let trackID: CMPersistentTrackID
    public let formatDescription: CMVideoFormatDescription
    public let mapping: TimeMapping
    public let canProvideSampleCursors: Bool
    public let nominalFrameRate: Float
    public let timeScale: CMTimeScale
}

/// 調べた結果。`asset` は AVFoundation で開けた場合だけ持つ。
public struct ProbedMedia: @unchecked Sendable {
    public let url: URL
    public let info: MediaInfo
    public let asset: AVURLAsset?
    public let video: VideoTrackInfo?
    public let fingerprint: SourceFingerprint?

    public init(url: URL, info: MediaInfo, asset: AVURLAsset?, video: VideoTrackInfo?, fingerprint: SourceFingerprint?) {
        self.url = url
        self.info = info
        self.asset = asset
        self.video = video
        self.fingerprint = fingerprint
    }

    public var isAVFoundationReadable: Bool { asset != nil }
}

public enum MediaProbeError: Error, LocalizedError, Equatable {
    case notFound(String)
    case unreadable(String)
    case noMediaTracks(String)

    public var errorDescription: String? {
        switch self {
        case .notFound(let name): L10n.tr("ファイルが見つかりません: %@", name)
        case .unreadable(let name): L10n.tr("この形式は開けません: %@", name)
        case .noMediaTracks(let name): L10n.tr("映像も音声も含まれていません: %@", name)
        }
    }
}

public enum MediaProbe {
    /// AVFoundation で調べる。開けない形式は `.unreadable`（呼び出し側が FFmpeg 経路へ切り替える）。
    public static func probe(_ url: URL) async throws -> ProbedMedia {
        guard FileManager.default.fileExists(atPath: url.path) else { throw MediaProbeError.notFound(url.lastPathComponent) }
        let asset = AVURLAsset(url: url, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
        let readable: Bool
        let duration: CMTime
        do {
            (readable, duration) = try await asset.load(.isReadable, .duration)
        } catch {
            throw MediaProbeError.unreadable(url.lastPathComponent)
        }
        guard readable else { throw MediaProbeError.unreadable(url.lastPathComponent) }

        let videoTracks = try await asset.loadTracks(withMediaType: .video)
        let audioTracks = try await asset.loadTracks(withMediaType: .audio)
        guard !videoTracks.isEmpty || !audioTracks.isEmpty else { throw MediaProbeError.noMediaTracks(url.lastPathComponent) }

        var info = MediaInfo(duration: MediaTime(duration), containerExtension: "." + url.pathExtension.lowercased())
        var videoInfo: VideoTrackInfo?

        if let track = videoTracks.first {
            let (size, transform, fps, minFrame, formats, segments, cursors, timeScale) = try await track.load(
                .naturalSize, .preferredTransform, .nominalFrameRate, .minFrameDuration, .formatDescriptions,
                .segments, .canProvideSampleCursors, .naturalTimeScale)
            info.width = Self.pixelDimension(Double(size.width))
            info.height = Self.pixelDimension(Double(size.height))
            info.rotation = rotationDegrees(transform)
            if fps > 0 { info.frameRate = FrameRate(approximately: Double(fps)) }
            if minFrame.isValid && minFrame.seconds > 0 && fps > 0 {
                // 最短のフレーム間隔が公称 fps と大きく違えば可変フレームレート
                info.isVariableFrameRate = abs(1 / minFrame.seconds - Double(fps)) > max(0.5, Double(fps) * 0.02)
            }
            if let format = formats.first {
                info.videoCodec = fourCC(CMFormatDescriptionGetMediaSubType(format))
                info.bitDepth = bitDepth(format)
                info.dynamicRange = dynamicRange(format)
                videoInfo = VideoTrackInfo(trackID: track.trackID, formatDescription: format,
                                           mapping: mapping(segments), canProvideSampleCursors: cursors && formats.count == 1,
                                           nominalFrameRate: fps, timeScale: timeScale)
            }
        }

        if let track = audioTracks.first {
            info.audioTrackCount = audioTracks.count
            let formats = try await track.load(.formatDescriptions)
            if let format = formats.first {
                info.audioCodec = fourCC(CMFormatDescriptionGetMediaSubType(format))
                if let asbd = CMAudioFormatDescriptionGetStreamBasicDescription(format)?.pointee {
                    info.audioSampleRate = asbd.mSampleRate
                    info.audioChannels = Int(asbd.mChannelsPerFrame)
                }
            }
        }

        return ProbedMedia(url: url, info: info, asset: asset, video: videoInfo, fingerprint: SourceFingerprint.read(url))
    }

    static func mapping(_ segments: [AVAssetTrackSegment]) -> TimeMapping {
        let filled = segments.filter { !$0.isEmpty }
        guard let first = filled.first else { return .identity }
        let source = first.timeMapping.source, target = first.timeMapping.target
        // 速度変更（source と target の長さが違う）や複数区間はサンプル直読みでは扱わない
        let sameSpeed = abs(source.duration.seconds - target.duration.seconds) < 0.001
        return TimeMapping(mediaStart: MediaTime(source.start), trackStart: MediaTime(target.start),
                           duration: MediaTime(target.duration), isSimple: filled.count == 1 && sameSpeed)
    }

    /// 素材に書かれた寸法をピクセル数にする。NaN・無限大は 0、巨大な値は maxPixelDimension に止める
    /// （Int への変換で落ちず、後の縮小・切り抜きの計算も現実的な範囲に収める）。
    static func pixelDimension(_ value: Double) -> Int {
        guard value.isFinite else { return 0 }
        return Int(min(abs(value), Double(maxPixelDimension)).rounded())
    }

    /// 寸法の上限（16K の 4 倍。これを超える映像は実在しない）
    static let maxPixelDimension = 65_536

    static func rotationDegrees(_ transform: CGAffineTransform) -> Int {
        let angle = atan2(transform.b, transform.a) * 180 / .pi
        guard angle.isFinite else { return 0 }
        let degrees = Int(angle.rounded())
        return ((degrees % 360) + 360) % 360
    }

    static func fourCC(_ code: FourCharCode) -> String {
        let bytes = [UInt8(code >> 24 & 0xff), UInt8(code >> 16 & 0xff), UInt8(code >> 8 & 0xff), UInt8(code & 0xff)]
        return String(decoding: bytes, as: UTF8.self).trimmingCharacters(in: .whitespaces)
    }

    static func bitDepth(_ format: CMFormatDescription) -> Int {
        if let bits = CMFormatDescriptionGetExtension(format, extensionKey: kCMFormatDescriptionExtension_BitsPerComponent) as? Int {
            return bits
        }
        // HEVC の Main10 などは hvcC の中にある。拡張に無ければ 8 とみなす
        if let atoms = CMFormatDescriptionGetExtension(format, extensionKey: kCMFormatDescriptionExtension_SampleDescriptionExtensionAtoms) as? [String: Any],
           let hvcC = atoms["hvcC"] as? Data, hvcC.count > 18 {
            // HEVCDecoderConfigurationRecord: bitDepthLumaMinus8 は 17 バイト目の下位 3 ビット
            return Int(hvcC[hvcC.startIndex + 17] & 0x07) + 8
        }
        return 8
    }

    static func dynamicRange(_ format: CMFormatDescription) -> DynamicRange {
        guard let transfer = CMFormatDescriptionGetExtension(format, extensionKey: kCMFormatDescriptionExtension_TransferFunction) as? String else {
            return .sdr
        }
        if transfer == (kCMFormatDescriptionTransferFunction_SMPTE_ST_2084_PQ as String) { return .pq }
        if transfer == (kCMFormatDescriptionTransferFunction_ITU_R_2100_HLG as String) { return .hlg }
        return .sdr
    }
}

public extension MediaTime {
    /// CMTime から作る（無効値・無限大は 0）。
    init(_ time: CMTime) {
        guard time.isValid, time.isNumeric, time.timescale > 0 else { self = .zero; return }
        self.init(value: time.value, timescale: time.timescale)
    }

    var cmTime: CMTime { CMTime(value: flicks, timescale: Int32(MediaTime.ticksPerSecond)) }
}

public extension TimeRange {
    var cmTimeRange: CMTimeRange { CMTimeRange(start: start.cmTime, end: end.cmTime) }
}
