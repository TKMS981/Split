@preconcurrency import AVFoundation
import CoreMedia
import Foundation
import os
import SplitCore

/// 再生に使うパート（連結タイムラインの 1 ファイル）。
///
/// 映像はプレビュー用（プロキシがあればプロキシ）、音声は常に元ファイルから取る。
public struct PlaybackPart: @unchecked Sendable {
    public var timelineStart: MediaTime
    public var duration: MediaTime
    public var videoIndex: SampleIndex?
    public var videoFormat: CMVideoFormatDescription?
    /// 元ファイルの音声トラック（読み込み済みのもの）
    public var audioAsset: AVURLAsset?
    public var audioTrack: AVAssetTrack?

    public init(timelineStart: MediaTime, duration: MediaTime, videoIndex: SampleIndex?, videoFormat: CMVideoFormatDescription?,
                audioAsset: AVURLAsset?, audioTrack: AVAssetTrack?) {
        self.timelineStart = timelineStart
        self.duration = duration
        self.videoIndex = videoIndex
        self.videoFormat = videoFormat
        self.audioAsset = audioAsset
        self.audioTrack = audioTrack
    }

    /// プレビュー用の映像（プロキシ等）と元ファイルの音声から作る。
    public static func make(timelineStart: MediaTime, original: ProbedMedia, preview: ProbedMedia?,
                            previewIndex: SampleIndex?) async -> PlaybackPart {
        let video = preview ?? original
        var track: AVAssetTrack?
        if let asset = original.asset { track = try? await asset.loadTracks(withMediaType: .audio).first }
        return PlaybackPart(timelineStart: timelineStart, duration: original.info.duration, videoIndex: previewIndex,
                            videoFormat: video.video?.formatDescription, audioAsset: track == nil ? nil : original.asset,
                            audioTrack: track)
    }

    public var hasAudio: Bool { audioTrack != nil }

    var end: MediaTime { timelineStart + duration }
}

// MARK: - 映像の先読み

/// 再生用の映像パイプライン。専用スレッドがデコード順に先読みし、表示順に並べ直して小さなリングへ溜める。
///
/// リングが一杯になればスレッドは待つ（busy wait しない）。表示側が取り出すと起きる。
/// シーク・停止は世代番号で即座に打ち切る。パートの終わりで次のパートへ続けてデコードする。
final class VideoPipeline: @unchecked Sendable {
    private let parts: [PlaybackPart]
    private let capacity: Int
    private let condition = NSCondition()
    // condition で守る
    private var ring: [DecodedFrame] = []
    private var generation: UInt64 = 0
    private var startTime: MediaTime = .zero
    private var running = false
    private var alive = true
    private var lastHanded: MediaTime?
    private(set) var reachedEnd = false
    private var thread: Thread?

    init(parts: [PlaybackPart], capacity: Int) {
        self.parts = parts
        self.capacity = max(2, capacity)
    }

    deinit { shutdown() }

    func start(at time: MediaTime) {
        condition.lock()
        generation &+= 1
        startTime = time
        ring.removeAll()
        lastHanded = nil
        reachedEnd = false
        running = true
        condition.broadcast()
        condition.unlock()
        if thread == nil {
            let thread = Thread { [weak self] in self?.produce() }
            thread.name = "split.playback.video"
            thread.qualityOfService = .userInteractive
            self.thread = thread
            thread.start()
        }
    }

    func stop() {
        condition.lock()
        generation &+= 1
        running = false
        ring.removeAll()
        condition.broadcast()
        condition.unlock()
    }

    func shutdown() {
        condition.lock()
        alive = false
        running = false
        generation &+= 1
        condition.broadcast()
        condition.unlock()
    }

    /// 最初のフレームが届いているか。
    var hasFrame: Bool { condition.withLock { !ring.isEmpty } }

    /// time 以下で最新のフレーム（前回渡したものと同じなら nil）。古いフレームは捨てて先読みの空きを作る。
    func frame(at time: MediaTime) -> DecodedFrame? {
        condition.lock()
        defer { condition.unlock() }
        var dropped = false
        while ring.count >= 2 && ring[1].time <= time {
            ring.removeFirst()
            dropped = true
        }
        if dropped { condition.broadcast() }
        guard let first = ring.first, first.time <= time else { return nil }
        if lastHanded == first.time { return nil }
        lastHanded = first.time
        return first
    }

    // MARK: - デコードスレッド

    private func produce() {
        while true {
            condition.lock()
            while alive && !running { condition.wait() }
            if !alive { condition.unlock(); return }
            let myGeneration = generation
            let target = startTime
            condition.unlock()
            decodeFrom(target, generation: myGeneration)
            condition.lock()
            if generation == myGeneration {
                reachedEnd = true
                running = false
            }
            condition.unlock()
        }
    }

    private func isCurrent(_ generation: UInt64) -> Bool { condition.withLock { self.generation == generation } }

    private func decodeFrom(_ target: MediaTime, generation: UInt64) {
        guard let firstPart = parts.firstIndex(where: { target < $0.end }) ?? (parts.isEmpty ? nil : parts.count - 1) else { return }
        var reorder: [DecodedFrame] = []
        let reorderDepth = 8
        for partIndex in firstPart..<parts.count {
            let part = parts[partIndex]
            guard let index = part.videoIndex, let format = part.videoFormat,
                  let reader = try? SampleReader(index: index, formatDescription: format),
                  let decoder = try? VideoDecoder(formatDescription: format) else { continue }
            var startSample = 0
            if partIndex == firstPart, let sample = index.sampleIndex(at: target - part.timelineStart) {
                startSample = index.syncSample(for: sample)
            }
            for sample in startSample..<index.count {
                guard isCurrent(generation) else { return }
                guard let buffer = try? reader.sampleBuffer(at: sample) else { continue }
                let time = part.timelineStart + index.presentationTime(ofSample: sample)
                let duration = MediaTime(flicks: index.durations[sample])
                let box = UncheckedBox(OSAllocatedUnfairLock<DecodedFrame?>(uncheckedState: nil))
                try? decoder.decode(buffer, asynchronous: false) { status, image, _ in
                    guard status == noErr, let image else { return }
                    let frame = DecodedFrame(pixelBuffer: image, time: time, duration: duration)
                    box.value.withLockUnchecked { $0 = frame }
                }
                if let frame = box.value.withLockUnchecked({ $0 }) { reorder.append(frame) }
                if reorder.count > reorderDepth {
                    reorder.sort { $0.time < $1.time }
                    if !push(reorder.removeFirst(), target: target, generation: generation) { return }
                }
            }
            // パートの終わり: 残りを表示順に流す（次のパートの時刻とは重ならない）
            reorder.sort { $0.time < $1.time }
            for frame in reorder where !push(frame, target: target, generation: generation) { return }
            reorder.removeAll()
            decoder.invalidate()
        }
    }

    /// リングへ入れる。開始位置より前のフレームは、開始位置を表示するもの以外は捨てる。
    private func push(_ frame: DecodedFrame, target: MediaTime, generation: UInt64) -> Bool {
        if frame.time + frame.duration <= target { return true }
        condition.lock()
        defer { condition.unlock() }
        while ring.count >= capacity && self.generation == generation && alive { condition.wait() }
        guard self.generation == generation && alive else { return false }
        ring.append(frame)
        return true
    }
}

// MARK: - 音声

/// 元ファイルの音声を AVSampleBufferAudioRenderer へ流す。音声の無いパートは無音で埋める。
final class AudioFeeder: @unchecked Sendable {
    let renderer: AVSampleBufferAudioRenderer
    private let parts: [PlaybackPart]
    private let queue = DispatchQueue(label: "split.playback.audio", qos: .userInteractive)
    private let lock = NSLock()
    // queue だけが触る
    private var partIndex = 0
    private var reader: AVAssetReader?
    private var output: AVAssetReaderTrackOutput?
    private var silenceCursor: MediaTime = .zero
    private var generation: UInt64 = 0
    private var enqueuedUntil: MediaTime = .zero
    private let sampleRate: Double
    private let channels: Int

    init(parts: [PlaybackPart], sampleRate: Double, channels: Int) {
        self.parts = parts
        self.sampleRate = sampleRate > 0 ? sampleRate : 48_000
        self.channels = max(1, min(channels, 8))
        renderer = AVSampleBufferAudioRenderer()
    }

    /// 先読みできている位置（再生開始の準備ができたかの判断用）。
    var bufferedUntil: MediaTime { queue.sync { enqueuedUntil } }

    func start(at time: MediaTime) {
        queue.sync {
            generation &+= 1
            renderer.stopRequestingMediaData()
            renderer.flush()
            partIndex = parts.firstIndex { time < $0.end } ?? max(0, parts.count - 1)
            enqueuedUntil = time
            openPart(at: time)
            let current = generation
            renderer.requestMediaDataWhenReady(on: queue) { [weak self] in self?.feed(generation: current) }
        }
    }

    func stop() {
        queue.sync {
            generation &+= 1
            renderer.stopRequestingMediaData()
            renderer.flush()
            reader?.cancelReading()
            reader = nil
        }
    }

    private func openPart(at time: MediaTime) {
        reader?.cancelReading()
        reader = nil
        output = nil
        guard parts.indices.contains(partIndex) else { return }
        let part = parts[partIndex]
        let local = max(.zero, time - part.timelineStart)
        silenceCursor = part.timelineStart + local
        // 読めなければ無音で埋める
        guard let asset = part.audioAsset, let track = part.audioTrack, let reader = try? AVAssetReader(asset: asset) else { return }
        let output = AVAssetReaderTrackOutput(track: track, outputSettings: [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVLinearPCMBitDepthKey: 32,
            AVLinearPCMIsFloatKey: true,
            AVLinearPCMIsNonInterleaved: false,
            AVLinearPCMIsBigEndianKey: false,
            AVSampleRateKey: sampleRate,
            AVNumberOfChannelsKey: channels,
        ])
        output.alwaysCopiesSampleData = false
        reader.timeRange = CMTimeRange(start: local.cmTime, end: part.duration.cmTime)
        guard reader.canAdd(output) else { return }
        reader.add(output)
        guard reader.startReading() else { return }
        self.reader = reader
        self.output = output
    }

    private func feed(generation current: UInt64) {
        while renderer.isReadyForMoreMediaData {
            guard current == generation, parts.indices.contains(partIndex) else {
                renderer.stopRequestingMediaData()
                return
            }
            let part = parts[partIndex]
            if let output, let sample = output.copyNextSampleBuffer() {
                let pts = MediaTime(CMSampleBufferGetPresentationTimeStamp(sample)) + part.timelineStart
                if let shifted = retimed(sample, to: pts) {
                    renderer.enqueue(shifted)
                    enqueuedUntil = pts + MediaTime(CMSampleBufferGetDuration(sample))
                    silenceCursor = enqueuedUntil
                }
                continue
            }
            // 音声が尽きた（または無い）: パートの終わりまで無音で埋めてから次へ
            if silenceCursor < part.end - MediaTime.milliseconds(1) {
                let length = min(MediaTime.milliseconds(100), part.end - silenceCursor)
                if let silence = makeSilence(at: silenceCursor, duration: length) { renderer.enqueue(silence) }
                silenceCursor += length
                enqueuedUntil = silenceCursor
                continue
            }
            partIndex += 1
            guard parts.indices.contains(partIndex) else {
                renderer.stopRequestingMediaData()
                return
            }
            openPart(at: parts[partIndex].timelineStart)
        }
    }

    private func retimed(_ sample: CMSampleBuffer, to pts: MediaTime) -> CMSampleBuffer? {
        var timing = CMSampleTimingInfo(duration: CMSampleBufferGetDuration(sample), presentationTimeStamp: pts.cmTime, decodeTimeStamp: .invalid)
        var count: CMItemCount = 0
        CMSampleBufferGetSampleTimingInfoArray(sample, entryCount: 0, arrayToFill: nil, entriesNeededOut: &count)
        if count == 1 {
            var original = CMSampleTimingInfo()
            CMSampleBufferGetSampleTimingInfoArray(sample, entryCount: 1, arrayToFill: &original, entriesNeededOut: nil)
            timing.duration = original.duration
        }
        var copy: CMSampleBuffer?
        CMSampleBufferCreateCopyWithNewTiming(allocator: nil, sampleBuffer: sample, sampleTimingEntryCount: 1,
                                              sampleTimingArray: &timing, sampleBufferOut: &copy)
        return copy
    }

    private func makeSilence(at time: MediaTime, duration: MediaTime) -> CMSampleBuffer? {
        let frames = max(1, Int((duration.seconds * sampleRate).rounded()))
        let bytes = frames * channels * 4
        guard let memory = calloc(bytes, 1) else { return nil }
        var block: CMBlockBuffer?
        CMBlockBufferCreateWithMemoryBlock(allocator: nil, memoryBlock: memory, blockLength: bytes, blockAllocator: kCFAllocatorMalloc,
                                           customBlockSource: nil, offsetToData: 0, dataLength: bytes, flags: 0, blockBufferOut: &block)
        guard let block else { free(memory); return nil }
        var description = AudioStreamBasicDescription(
            mSampleRate: sampleRate, mFormatID: kAudioFormatLinearPCM, mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
            mBytesPerPacket: UInt32(4 * channels), mFramesPerPacket: 1, mBytesPerFrame: UInt32(4 * channels),
            mChannelsPerFrame: UInt32(channels), mBitsPerChannel: 32, mReserved: 0)
        var format: CMAudioFormatDescription?
        CMAudioFormatDescriptionCreate(allocator: nil, asbd: &description, layoutSize: 0, layout: nil, magicCookieSize: 0,
                                       magicCookie: nil, extensions: nil, formatDescriptionOut: &format)
        var buffer: CMSampleBuffer?
        CMAudioSampleBufferCreateReadyWithPacketDescriptions(allocator: nil, dataBuffer: block, formatDescription: format!,
                                                             sampleCount: frames, presentationTimeStamp: time.cmTime,
                                                             packetDescriptions: nil, sampleBufferOut: &buffer)
        return buffer
    }
}

// MARK: - 再生エンジン

/// 再生エンジン。音声を鳴らす同期子（AVSampleBufferRenderSynchronizer）をマスタークロックにし、
/// 映像はディスプレイリンクの時刻に合わせて先読み済みのフレームから選ぶ。
///
/// 停止中は何も動かさない（デコードスレッドも待機、クロックも停止）。
@MainActor
public final class PlaybackEngine {
    public private(set) var isPlaying = false
    public private(set) var duration: MediaTime
    /// 再生がこの時刻に達したら呼ばれる（ループ・確認再生・末尾で止める）
    public var onBoundary: ((MediaTime) -> Void)?

    private let synchronizer = AVSampleBufferRenderSynchronizer()
    private let video: VideoPipeline
    private let audio: AudioFeeder?
    private var pausedTime: MediaTime = .zero
    private var boundaryObserver: Any?
    private let logger = Logger(subsystem: "app.split", category: "playback")

    public init(parts: [PlaybackPart], audioSampleRate: Double = 48_000, audioChannels: Int = 2) {
        duration = parts.last?.end ?? .zero
        // 4K は 1 枚約 12MB なので先読みを少なめに
        let largest = parts.compactMap { $0.videoFormat }.map { CMVideoFormatDescriptionGetDimensions($0) }
            .map { Int($0.width) * Int($0.height) }.max() ?? 0
        video = VideoPipeline(parts: parts, capacity: largest > 1920 * 1088 ? 6 : 12)
        if parts.contains(where: \.hasAudio) {
            let feeder = AudioFeeder(parts: parts, sampleRate: audioSampleRate, channels: audioChannels)
            synchronizer.addRenderer(feeder.renderer)
            audio = feeder
        } else {
            audio = nil
        }
    }

    deinit {
        video.shutdown()
    }

    /// いまの再生位置（停止中は止めた位置）。
    public var currentTime: MediaTime {
        isPlaying ? MediaTime(synchronizer.currentTime()) : pausedTime
    }

    public var volume: Float {
        get { audio?.renderer.volume ?? 0 }
        set { audio?.renderer.volume = max(0, min(1, newValue)) }
    }

    public var isMuted: Bool {
        get { audio?.renderer.isMuted ?? true }
        set { audio?.renderer.isMuted = newValue }
    }

    public var hasAudio: Bool { audio != nil }

    /// time から再生する。音声と最初のフレームの準備ができてから（最大 0.3 秒待って）時計を進める。
    public func play(from time: MediaTime, stopAt boundary: MediaTime? = nil) async {
        let start = time.clamped(.zero, max(.zero, duration - MediaTime.milliseconds(1)))
        synchronizer.setRate(0, time: start.cmTime)
        video.start(at: start)
        audio?.start(at: start)
        let deadline = ContinuousClock.now + .milliseconds(300)
        while ContinuousClock.now < deadline {
            let audioReady = audio.map { $0.bufferedUntil >= start + MediaTime.milliseconds(100) } ?? true
            if video.hasFrame && audioReady { break }
            try? await Task.sleep(for: .milliseconds(4))
        }
        setBoundary(boundary ?? duration)
        isPlaying = true
        synchronizer.setRate(1, time: start.cmTime)
    }

    @discardableResult
    public func pause() -> MediaTime {
        guard isPlaying else { return pausedTime }
        pausedTime = MediaTime(synchronizer.currentTime()).clamped(.zero, duration)
        synchronizer.setRate(0, time: pausedTime.cmTime)
        isPlaying = false
        video.stop()
        audio?.stop()
        removeBoundary()
        return pausedTime
    }

    /// 停止中の位置を変える（再生中はその位置から再生し直す）。
    public func seek(to time: MediaTime) async {
        if isPlaying {
            await play(from: time)
        } else {
            pausedTime = time.clamped(.zero, duration)
        }
    }

    /// 表示するフレーム（ディスプレイリンクから呼ぶ）。hostLead はこれから画面に出るまでの時間。
    public func frameForDisplay(hostLead: MediaTime = .zero) -> DecodedFrame? {
        guard isPlaying else { return nil }
        return video.frame(at: MediaTime(synchronizer.currentTime()) + hostLead)
    }

    public var reachedEnd: Bool { video.reachedEnd }

    private func setBoundary(_ time: MediaTime) {
        removeBoundary()
        boundaryObserver = synchronizer.addBoundaryTimeObserver(forTimes: [NSValue(time: time.cmTime)], queue: .main) { [weak self] in
            MainActor.assumeIsolated {
                guard let self, self.isPlaying else { return }
                self.onBoundary?(time)
            }
        }
    }

    private func removeBoundary() {
        if let boundaryObserver { synchronizer.removeTimeObserver(boundaryObserver) }
        boundaryObserver = nil
    }

    public func shutdown() {
        pause()
        video.shutdown()
    }
}
