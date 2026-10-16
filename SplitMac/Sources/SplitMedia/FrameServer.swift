@preconcurrency import AVFoundation
import CoreMedia
import CoreVideo
import Foundation
import os
import SplitCore

public enum FrameRequestError: Error, Equatable {
    /// より新しい要求が来たので打ち切った（スクラブ中は正常な動作）
    case superseded
    /// 該当するフレームが無い
    case noFrame
    case closed
}

/// フレームを供給するもの（元ファイル / プロキシ / AVAssetReader 経路）。
public protocol FrameSource: AnyObject, Sendable {
    /// time（トラック時間）に表示されるフレーム。新しい要求が来たら古い要求は `.superseded` で終わる。
    func frame(at time: MediaTime) async throws -> DecodedFrame
    /// 表示順で隣のフレームの時刻（コマ送り用）。
    func neighborTime(of time: MediaTime, by delta: Int) -> MediaTime?
    func close()
}

/// サンプル直読み + 常駐 VTDecompressionSession によるランダムアクセス。
///
/// - 要求は「最新の 1 件」だけを保持し、古い要求はデコードの合間に打ち切る
/// - 直前にデコードした位置から同じ GOP の中で前へ進む要求は、キーフレームへ戻らず続きからデコードする
/// - 途中でデコードしたフレームは（小さければ）キャッシュし、前後のスクラブに使う
public final class FrameServer: FrameSource, @unchecked Sendable {
    public struct Statistics: Sendable {
        public var requests = 0
        public var cacheHits = 0
        public var decodedSamples = 0
        public var superseded = 0
        public var continuedRuns = 0
    }

    private struct Request {
        let time: MediaTime
        let generation: UInt64
        let continuation: CheckedContinuation<DecodedFrame, Error>
    }

    public let index: SampleIndex
    public let cache: FrameCache
    private let reader: SampleReader
    private let decoder: VideoDecoder
    private let queue: DispatchQueue
    private let lock = OSAllocatedUnfairLock()

    // lock で守る
    private var pending: Request?
    private var generation: UInt64 = 0
    private var running = false
    private var closed = false
    private var stats = Statistics()

    // queue だけが触る
    private var chainStart = -1
    private var lastDecoded = -1
    /// これより大きいフレームは途中経過をキャッシュせず、出力も省く
    private let intermediateCacheLimit: Int

    public init(index: SampleIndex, formatDescription: CMVideoFormatDescription, outputSize: CGSize? = nil,
                cache: FrameCache? = nil, qos: DispatchQoS = .userInteractive, label: String = "frames") throws {
        self.index = index
        self.cache = cache ?? FrameCache(limitBytes: FrameCache.defaultLimit)
        reader = try SampleReader(index: index, formatDescription: formatDescription)
        decoder = try VideoDecoder(formatDescription: formatDescription, outputSize: outputSize)
        queue = DispatchQueue(label: "split.\(label)", qos: qos)
        // 1080p 以下（NV12 で約 3MB）なら途中のフレームも残す
        intermediateCacheLimit = 1920 * 1088
    }

    /// 元ファイルから作る（サンプル直読みできない素材は nil）。
    public static func make(probed: ProbedMedia, index: SampleIndex, outputSize: CGSize? = nil,
                            cache: FrameCache? = nil, qos: DispatchQoS = .userInteractive, label: String = "frames") throws -> FrameServer? {
        guard let video = probed.video else { return nil }
        return try FrameServer(index: index, formatDescription: video.formatDescription, outputSize: outputSize,
                               cache: cache, qos: qos, label: label)
    }

    public var statistics: Statistics { lock.withLock { stats } }

    public func close() {
        let dropped: Request? = lock.withLock {
            closed = true
            defer { pending = nil }
            return pending
        }
        dropped?.continuation.resume(throwing: FrameRequestError.closed)
        queue.async { [decoder] in decoder.invalidate() }
    }

    public func neighborTime(of time: MediaTime, by delta: Int) -> MediaTime? {
        guard let sample = index.sampleIndex(at: time), let neighbor = index.neighbor(of: sample, by: delta) else { return nil }
        return index.presentationTime(ofSample: neighbor)
    }

    public func frame(at time: MediaTime) async throws -> DecodedFrame {
        // キャッシュにあれば待たずに返す
        if let sample = index.sampleIndex(at: time), let hit = cache.frame(for: index.pts[sample]) {
            lock.withLock {
                stats.requests += 1
                stats.cacheHits += 1
            }
            return hit
        }
        return try await withCheckedThrowingContinuation { continuation in
            let (accepted, replaced, shouldStart): (Bool, Request?, Bool) = lock.withLock {
                if closed { return (false, nil, false) }
                generation += 1
                stats.requests += 1
                let replaced = pending
                if replaced != nil { stats.superseded += 1 }
                pending = Request(time: time, generation: generation, continuation: continuation)
                let start = !running
                running = true
                return (true, replaced, start)
            }
            guard accepted else {
                continuation.resume(throwing: FrameRequestError.closed)
                return
            }
            replaced?.continuation.resume(throwing: FrameRequestError.superseded)
            if shouldStart { queue.async { [self] in drain() } }
        }
    }

    // MARK: - デコード（queue 上）

    private func drain() {
        while true {
            let request: Request? = lock.withLock {
                guard let next = pending else {
                    running = false
                    return nil
                }
                pending = nil
                return next
            }
            guard let request else { return }
            do {
                let frame = try process(request)
                request.continuation.resume(returning: frame)
            } catch {
                request.continuation.resume(throwing: error)
            }
        }
    }

    private func isCurrent(_ generation: UInt64) -> Bool {
        lock.withLock { self.generation == generation && !closed }
    }

    private func process(_ request: Request) throws -> DecodedFrame {
        guard let target = index.sampleIndex(at: request.time) else { throw FrameRequestError.noFrame }
        let targetPTS = index.pts[target]
        if let hit = cache.frame(for: targetPTS) {
            lock.withLock { stats.cacheHits += 1 }
            return hit
        }
        let sync = index.syncSample(for: target)
        var start = sync
        if chainStart >= 0 && chainStart <= sync && sync <= lastDecoded + 1 && lastDecoded < target {
            start = lastDecoded + 1            // 同じ GOP の続きからデコードする
            lock.withLock { stats.continuedRuns += 1 }
        } else {
            chainStart = sync
        }

        let signpostID = Signposts.signposter.makeSignpostID()
        let sampleCount = target - start + 1
        let interval = Signposts.signposter.beginInterval("decode", id: signpostID, "\(sampleCount) samples")
        defer { Signposts.signposter.endInterval("decode", interval) }

        let storeIntermediates = decoderOutputPixels <= intermediateCacheLimit
        let box = ResultBox()
        var submitted = start
        while submitted <= target {
            if submitted > start && !isCurrent(request.generation) {
                // 新しい要求が来た。ここまでの状態は保ったまま打ち切る
                decoder.waitForAsynchronousFrames()
                lastDecoded = submitted - 1
                throw FrameRequestError.superseded
            }
            let sample = try reader.sampleBuffer(at: submitted)
            let isTarget = submitted == target
            let samplePTS = index.pts[submitted]
            let duration = MediaTime(flicks: index.durations[submitted])
            let trackTime = index.mapping.toTrack(MediaTime(flicks: samplePTS))
            let cache = self.cache
            try decoder.decode(sample, asynchronous: true, output: isTarget || storeIntermediates) { status, image, _ in
                guard status == noErr, let image else {
                    if isTarget { box.setError(status) }
                    return
                }
                let frame = DecodedFrame(pixelBuffer: image, time: trackTime, duration: duration)
                if isTarget {
                    box.set(frame)
                    cache.insert(frame, for: samplePTS)
                } else if storeIntermediates {
                    cache.insert(frame, for: samplePTS)
                }
            }
            submitted += 1
        }
        decoder.waitForAsynchronousFrames()
        lastDecoded = target
        lock.withLock { stats.decodedSamples += sampleCount }
        if let frame = box.frame { return frame }
        // 先行ピクチャ（RASL）などで目的のフレームが出なかった: キーフレームから厳密にやり直す
        if start != sync {
            chainStart = -1
            return try process(request)
        }
        throw DecoderError.decode(box.status ?? -1)
    }

    private var decoderOutputPixels: Int {
        if let size = decoder.outputSize { return Int(size.width * size.height) }
        let dimensions = CMVideoFormatDescriptionGetDimensions(decoder.formatDescription)
        return Int(dimensions.width) * Int(dimensions.height)
    }
}

private final class ResultBox: @unchecked Sendable {
    private let lock = OSAllocatedUnfairLock()
    private var _frame: DecodedFrame?
    private var _status: OSStatus?

    var frame: DecodedFrame? { lock.withLock { _frame } }
    var status: OSStatus? { lock.withLock { _status } }
    func set(_ frame: DecodedFrame) { lock.withLock { _frame = frame } }
    func setError(_ status: OSStatus) { lock.withLock { _status = status } }
}
