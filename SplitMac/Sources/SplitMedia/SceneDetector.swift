import Accelerate
@preconcurrency import AVFoundation
import Foundation
import os
import SplitCore

/// 映像トラックを先頭から順にデコードする（解析用）。出力は表示順に並べ直して渡す。
///
/// VideoToolbox のスケーラーで小さく縮小しながらデコードするので、4K でも CPU へ運ぶ画素は少ない。
final class SequentialDecoder {
    let index: SampleIndex
    let reader: SampleReader
    let decoder: VideoDecoder

    init(index: SampleIndex, formatDescription: CMVideoFormatDescription, outputSize: CGSize, pixelFormat: OSType) throws {
        self.index = index
        reader = try SampleReader(index: index, formatDescription: formatDescription)
        decoder = try VideoDecoder(formatDescription: formatDescription, outputSize: outputSize, pixelFormat: pixelFormat)
    }

    /// 全フレームを表示順に handler へ渡す。B フレームの並べ替えは小さな待ち行列で行う。
    func run(handler: (MediaTime, CVPixelBuffer) throws -> Void, progress: ((Double) -> Void)? = nil) throws {
        let pending = DecodedQueue()
        let reorderDepth = 16
        let total = max(1, index.count)
        func flush(keeping: Int) throws {
            for (pts, buffer) in pending.take(keeping: keeping) {
                try handler(index.mapping.toTrack(MediaTime(flicks: pts)), buffer)
            }
        }
        for sample in 0..<index.count {
            try Task.checkCancellation()
            let buffer = try reader.sampleBuffer(at: sample)
            let pts = index.pts[sample]
            try decoder.decode(buffer, asynchronous: false) { status, image, _ in
                guard status == noErr, let image else { return }
                pending.append(pts, image)
            }
            if pending.count > reorderDepth { try flush(keeping: reorderDepth) }
            if sample % 64 == 0 { progress?(Double(sample) / Double(total)) }
        }
        decoder.waitForAsynchronousFrames()
        try flush(keeping: 0)
        progress?(1)
    }
}

/// デコード出力の待ち行列（表示順へ並べ直すため）。
private final class DecodedQueue: @unchecked Sendable {
    private let lock = NSLock()
    private var items: [(Int64, CVPixelBuffer)] = []

    var count: Int { lock.withLock { items.count } }

    func append(_ pts: Int64, _ buffer: CVPixelBuffer) { lock.withLock { items.append((pts, buffer)) } }

    /// 表示時刻の早い順に、末尾 keeping 件を残して取り出す。
    func take(keeping: Int) -> [(Int64, CVPixelBuffer)] {
        lock.withLock {
            items.sort { $0.0 < $1.0 }
            let count = max(0, items.count - keeping)
            let head = Array(items.prefix(count))
            items.removeFirst(count)
            return head
        }
    }
}

/// シーンの切り替わりを検出する（ffmpeg の `select=gt(scene,0.4)` と同じ指標）。
///
/// 指標: 前のフレームとの平均絶対差（全プレーン、0〜255）を mafd、直前の mafd との差を diff として、
/// score = min(mafd, diff) / 100。閾値（既定 0.4）を超えたフレームの時刻を切り替わりとする。
/// 0.5 秒未満の近接はまとめ、先頭・末尾付近は除く。
public enum SceneDetector {
    public static let analysisWidth = 320

    public struct Part: Sendable {
        public var probed: ProbedMedia
        /// 解析に使うファイル（プロキシがあればそれ。時間軸は元と同じ）
        public var analysisURL: URL
        public var timelineStart: MediaTime
        public init(probed: ProbedMedia, analysisURL: URL? = nil, timelineStart: MediaTime = .zero) {
            self.probed = probed
            self.analysisURL = analysisURL ?? probed.url
            self.timelineStart = timelineStart
        }
    }

    /// キャッシュがあれば使い、無ければ解析して保存する（パートごと）。
    /// partial はパートが 1 つ終わるたびに、それまでの結果（タイムライン時間）で呼ばれる。
    public static func detect(parts: [Part], threshold: Double = EditConstants.sceneThreshold, cache: CacheStore = .shared,
                              progress: (@Sendable (Double) -> Void)? = nil,
                              partial: (@Sendable ([MediaTime]) -> Void)? = nil) async throws -> [MediaTime] {
        var all: [MediaTime] = []
        let total = parts.reduce(0.0) { $0 + $1.probed.info.duration.seconds }
        var done = 0.0
        for part in parts {
            try Task.checkCancellation()
            let duration = part.probed.info.duration
            let key = cache.key(.scenes, sources: [part.probed.url], parameters: String(format: "threshold=%.3f;w=%d", threshold, analysisWidth))
            var times: [MediaTime]?
            if let key, let data = cache.readData(.scenes, key: key),
               let values = try? JSONDecoder().decode([Int64].self, from: data) {
                times = values.map { MediaTime(flicks: $0) }
            }
            if times == nil {
                let base = done
                do {
                    times = try await analyze(url: part.analysisURL, duration: duration, threshold: threshold) { ratio in
                        progress?(total > 0 ? (base + ratio * duration.seconds) / total : 0)
                    }
                } catch is CancellationError {
                    throw CancellationError()
                } catch {
                    // 壊れたファイルがあってもそこだけ飛ばす
                    times = []
                }
                if let key, let times, let data = try? JSONEncoder().encode(times.map(\.flicks)) {
                    try? cache.writeData(data, .scenes, key: key)
                }
            }
            all += (times ?? []).map { $0 + part.timelineStart }
            done += duration.seconds
            partial?(all)
        }
        progress?(1)
        return all
    }

    /// 1 ファイルを解析する（キャッシュを使わない）。
    public static func analyze(url: URL, duration: MediaTime, threshold: Double = EditConstants.sceneThreshold,
                               progress: ((Double) -> Void)? = nil) async throws -> [MediaTime] {
        let probed = try await MediaProbe.probe(url)
        guard let asset = probed.asset, let video = probed.video,
              let index = try await SampleIndex.build(asset: asset, video: video) else { return [] }
        let info = probed.info
        let width = min(analysisWidth, max(2, info.width)) / 2 * 2
        let height = max(2, Int((Double(width) * Double(info.height) / Double(max(1, info.width))).rounded()) / 2 * 2)
        let decoder = try SequentialDecoder(index: index, formatDescription: video.formatDescription,
                                            outputSize: CGSize(width: width, height: height),
                                            pixelFormat: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange)
        let signpost = Signposts.signposter.beginInterval("scenes", id: Signposts.signposter.makeSignpostID())
        defer { Signposts.signposter.endInterval("scenes", signpost) }

        var scorer = SceneScorer()
        var times: [MediaTime] = []
        try decoder.run(handler: { time, buffer in
            if let score = scorer.score(buffer), score > threshold { times.append(time) }
        }, progress: progress)
        return SceneNavigation.merge(times, duration: duration)
    }
}

/// フレーム間の差から scene score を計算する（状態として直前のフレームと mafd を持つ）。
struct SceneScorer {
    private var previous: [Float] = []
    private var current: [Float] = []
    private var difference: [Float] = []
    private var previousMAFD: Double = 0

    /// 最初のフレームは比較相手が無いので nil。
    mutating func score(_ buffer: CVPixelBuffer) -> Double? {
        CVPixelBufferLockBaseAddress(buffer, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(buffer, .readOnly) }
        let width = CVPixelBufferGetWidth(buffer), height = CVPixelBufferGetHeight(buffer)
        let planes = CVPixelBufferGetPlaneCount(buffer)
        guard planes >= 2 else { return nil }
        let lumaCount = width * height
        let chromaCount = (width / 2) * (height / 2) * 2
        let count = lumaCount + chromaCount
        if current.count != count {
            current = [Float](repeating: 0, count: count)
            difference = current
            previous = []
        }
        // 各プレーンを詰めて Float へ（行末の余白は飛ばす）
        current.withUnsafeMutableBufferPointer { destination in
            var offset = 0
            for (plane, rowBytes, rows) in [(0, width, height), (1, (width / 2) * 2, height / 2)] {
                guard let base = CVPixelBufferGetBaseAddressOfPlane(buffer, plane) else { continue }
                let stride = CVPixelBufferGetBytesPerRowOfPlane(buffer, plane)
                for row in 0..<rows {
                    vDSP_vfltu8(base.advanced(by: row * stride).assumingMemoryBound(to: UInt8.self), 1,
                                destination.baseAddress! + offset, 1, vDSP_Length(rowBytes))
                    offset += rowBytes
                }
            }
        }
        guard previous.count == count else {
            previous = current
            previousMAFD = 0
            return nil
        }
        var sad: Float = 0
        vDSP_vsub(previous, 1, current, 1, &difference, 1, vDSP_Length(count))
        vDSP_svemg(difference, 1, &sad, vDSP_Length(count))
        let mafd = Double(sad) / Double(count)
        let diff = abs(mafd - previousMAFD)
        previousMAFD = mafd
        swap(&previous, &current)
        return min(1, max(0, min(mafd, diff) / 100))
    }
}
