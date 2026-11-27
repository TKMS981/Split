@preconcurrency import AVFoundation
import Foundation
import os
import SplitCore

/// 波形ピラミッドを作る（AVAssetReader でモノラル 8kHz の PCM に変換しながら読む）。
///
/// 連結タイムラインはパートの順に書き足す。音声の無いパートや、映像より音声が短い
/// パートは無音で埋めて、タイムラインの時間軸と揃える。
public enum WaveformBuilder {
    public static let sampleRate = 8_000.0

    public struct Part: Sendable {
        public var url: URL
        public var duration: MediaTime
        public init(url: URL, duration: MediaTime) {
            self.url = url
            self.duration = duration
        }
    }

    /// キャッシュがあればそれを返し、無ければ作って保存する。
    /// progress は約 0.25 秒ごとに同じオブジェクトで呼ばれる（途中経過の描画用）。
    /// どのパートにも音声が無ければ nil。
    public static func load(parts: [Part], cache: CacheStore = .shared,
                            progress: (@Sendable (WaveformPyramid) -> Void)? = nil) async throws -> WaveformPyramid? {
        let key = cache.key(.waveform, sources: parts.map(\.url),
                            parameters: "rate=\(sampleRate);base=\(WaveformPyramid.defaultBaseRate)")
        if let key, let data = cache.readData(.waveform, key: key), let cached = WaveformPyramid.deserialize(data) {
            return cached
        }
        guard let pyramid = try await build(parts: parts, progress: progress) else { return nil }
        if let key { try? cache.writeData(pyramid.serialized(), .waveform, key: key) }
        return pyramid
    }

    public static func build(parts: [Part], progress: (@Sendable (WaveformPyramid) -> Void)? = nil) async throws -> WaveformPyramid? {
        let total = parts.reduce(MediaTime.zero) { $0 + $1.duration }
        let pyramid = WaveformPyramid(duration: total.seconds)
        let perBucket = Int((sampleRate / pyramid.baseRate).rounded())
        var anyAudio = false
        var lastEmit = Date.distantPast

        for part in parts {
            try Task.checkCancellation()
            let expectedBuckets = Int((part.duration.seconds * pyramid.baseRate).rounded())
            var written = 0
            var residue: [Float] = []
            // サンプルを 5ms ごとのピークへ畳み込む（AVFoundation と FFmpeg のどちらの経路も同じ処理）
            func consume(_ samples: [Float]) {
                residue.append(contentsOf: samples)
                let whole = residue.count / perBucket
                if whole > 0 {
                    var peaks = residue.withUnsafeBufferPointer { WaveformPyramid.peaks(from: $0, perBucket: perBucket) }
                    // パートの尺を超えた分は次のパートの位置を狂わせるので捨てる
                    if written + peaks.count > expectedBuckets { peaks = Array(peaks.prefix(max(0, expectedBuckets - written))) }
                    pyramid.append(peaks)
                    written += peaks.count
                    residue.removeFirst(whole * perBucket)
                }
                if let progress, Date().timeIntervalSince(lastEmit) >= 0.25 {
                    lastEmit = Date()
                    progress(pyramid)
                }
            }

            let asset = AVURLAsset(url: part.url)
            let readable = (try? await asset.load(.isReadable)) ?? false
            if readable, let track = try? await asset.loadTracks(withMediaType: .audio).first,
               let reader = try? AVAssetReader(asset: asset) {
                let output = AVAssetReaderTrackOutput(track: track, outputSettings: [
                    AVFormatIDKey: kAudioFormatLinearPCM,
                    AVLinearPCMBitDepthKey: 32,
                    AVLinearPCMIsFloatKey: true,
                    AVLinearPCMIsNonInterleaved: false,
                    AVLinearPCMIsBigEndianKey: false,
                    AVSampleRateKey: sampleRate,
                    AVNumberOfChannelsKey: 1,
                ])
                output.alwaysCopiesSampleData = false
                if reader.canAdd(output) {
                    reader.add(output)
                    if reader.startReading() {
                        anyAudio = true
                        while let buffer = output.copyNextSampleBuffer() {
                            if Task.isCancelled {
                                reader.cancelReading()
                                throw CancellationError()
                            }
                            var samples: [Float] = []
                            appendSamples(of: buffer, to: &samples)
                            consume(samples)
                        }
                    }
                }
            } else if !readable, FFmpegTool.isAvailable {
                // AVFoundation で開けない形式（MKV / WebM / AVI 等）は FFmpeg で同じ PCM にしてから読む
                anyAudio = try await consumeViaFFmpeg(part.url, chunk: consume) || anyAudio
            }
            if !residue.isEmpty && written < expectedBuckets {
                let tail = residue.withUnsafeBufferPointer { WaveformPyramid.peaks(from: $0, perBucket: $0.count) }
                pyramid.append(tail)
                written += tail.count
            }
            if written < expectedBuckets {
                pyramid.append([UInt8](repeating: 0, count: expectedBuckets - written))
            }
        }
        guard anyAudio else { return nil }
        pyramid.finish()
        progress?(pyramid)
        return pyramid
    }

    /// FFmpeg でモノラル 8kHz の Float PCM を一時ファイルへ書き出し、少しずつ読んで渡す。音声が無ければ false。
    private static func consumeViaFFmpeg(_ url: URL, chunk: ([Float]) -> Void) async throws -> Bool {
        let temp = FileManager.default.temporaryDirectory.appendingPathComponent("split-wave-\(UUID().uuidString).f32")
        defer { try? FileManager.default.removeItem(at: temp) }
        do {
            try await FFmpegTool.run(["-y"] + FFmpegTool.inputArguments(url) + ["-vn", "-sn", "-dn", "-map", "0:a:0", "-ac", "1",
                                      "-ar", String(Int(sampleRate)), "-f", "f32le", FFmpegTool.fileArgument(temp)])
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            return false      // 音声トラックが無い
        }
        guard let handle = try? FileHandle(forReadingFrom: temp) else { return false }
        defer { try? handle.close() }
        var any = false
        while let data = try handle.read(upToCount: 1 << 18), !data.isEmpty {
            try Task.checkCancellation()
            let count = data.count / 4
            chunk(data.withUnsafeBytes { Array($0.bindMemory(to: Float.self).prefix(count)) })
            any = true
        }
        return any
    }

    private static func appendSamples(of buffer: CMSampleBuffer, to residue: inout [Float]) {
        guard let block = CMSampleBufferGetDataBuffer(buffer) else { return }
        var length = 0
        var pointer: UnsafeMutablePointer<CChar>?
        guard CMBlockBufferGetDataPointer(block, atOffset: 0, lengthAtOffsetOut: nil, totalLengthOut: &length,
                                          dataPointerOut: &pointer) == noErr, let pointer else { return }
        let total = CMBlockBufferGetDataLength(block)
        if length == total {
            pointer.withMemoryRebound(to: Float.self, capacity: total / 4) {
                residue.append(contentsOf: UnsafeBufferPointer(start: $0, count: total / 4))
            }
        } else {
            // 連続していないブロック: 一度コピーする
            var data = [Float](repeating: 0, count: total / 4)
            data.withUnsafeMutableBytes { _ = CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: total, destination: $0.baseAddress!) }
            residue.append(contentsOf: data)
        }
    }
}
