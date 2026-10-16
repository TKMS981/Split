import CoreMedia
import Foundation
import Testing
@testable import SplitCore
@testable import SplitMedia

@Suite("再生")
@MainActor
struct PlaybackTests {
    func engine(for media: SyntheticMediaSpec, parts count: Int = 1) async throws -> PlaybackEngine {
        let url = try await MediaFixtures.shared.url(for: media)
        let probed = try await MediaProbe.probe(url)
        let index = try #require(try await SampleIndex.build(asset: probed.asset!, video: probed.video!))
        var parts: [PlaybackPart] = []
        for part in 0..<count {
            parts.append(await PlaybackPart.make(timelineStart: probed.info.duration * Int64(part), original: probed,
                                                 preview: nil, previewIndex: index))
        }
        return PlaybackEngine(parts: parts)
    }

    /// 再生しながら、ディスプレイリンクの代わりに 4ms ごとにフレームを取り出す。
    func collect(_ engine: PlaybackEngine, for duration: Duration) async -> [(MediaTime, MediaTime, Int?)] {
        var frames: [(MediaTime, MediaTime, Int?)] = []
        let end = ContinuousClock.now + duration
        while ContinuousClock.now < end {
            if let frame = engine.frameForDisplay() {
                frames.append((engine.currentTime, frame.time, SyntheticMedia.frameNumber(in: frame.pixelBuffer)))
            }
            try? await Task.sleep(for: .milliseconds(4))
        }
        return frames
    }

    @Test(arguments: [false, true])
    func playsInOrderAndInSync(bFrames: Bool) async throws {
        let media = spec { $0.allowFrameReordering = bFrames; $0.duration = .seconds(2) }
        let engine = try await engine(for: media)
        defer { engine.shutdown() }
        #expect(engine.hasAudio)
        await engine.play(from: .seconds(0.5))
        let frames = await collect(engine, for: .milliseconds(600))
        let stopped = engine.pause()
        #expect(frames.count >= 12)                                   // 30fps で 0.6 秒
        // 表示順に並び、画素の番号と時刻が一致する
        for (a, b) in zip(frames, frames.dropFirst()) { #expect(a.1 < b.1) }
        for (_, time, number) in frames { #expect(number == Int(media.frameRate.frameIndex(at: time))) }
        // 時計と表示フレームのずれは 1 フレーム + 取り出し間隔以内
        for (clock, time, _) in frames { #expect((clock - time).magnitude <= media.frameRate.frameDuration + .milliseconds(12)) }
        #expect(stopped > .seconds(0.9) && stopped < .seconds(1.4))
        #expect(!engine.isPlaying)
        #expect(engine.frameForDisplay() == nil)                      // 停止中は何も出さない
    }

    @Test func crossesPartBoundaryOnConcatenatedTimeline() async throws {
        let media = spec { $0.duration = .seconds(1) }
        let engine = try await engine(for: media, parts: 2)
        defer { engine.shutdown() }
        await engine.play(from: .seconds(0.8))
        let frames = await collect(engine, for: .milliseconds(500))
        engine.pause()
        let times = frames.map(\.1)
        #expect(times.contains { $0 < .seconds(1) } && times.contains { $0 > .seconds(1.1) })
        for (_, time, number) in frames {
            // 2 本目は番号が 0 から始まる
            let local = time >= .seconds(1) ? time - .seconds(1) : time
            #expect(number == Int(media.frameRate.frameIndex(at: local)))
        }
    }

    @Test func boundaryCallbackFires() async throws {
        let engine = try await engine(for: spec { $0.duration = .seconds(2) })
        defer { engine.shutdown() }
        var hit: MediaTime?
        engine.onBoundary = { time in hit = time; engine.pause() }
        await engine.play(from: .seconds(1.0), stopAt: .seconds(1.2))
        try await Task.sleep(for: .milliseconds(500))
        #expect(hit == .seconds(1.2))
        #expect(!engine.isPlaying)
    }

    @Test func silentVideoStillAdvances() async throws {
        let engine = try await engine(for: spec { $0.audio = nil })
        defer { engine.shutdown() }
        #expect(!engine.hasAudio)
        await engine.play(from: .zero)
        try await Task.sleep(for: .milliseconds(300))
        #expect(engine.currentTime > .seconds(0.2))
        engine.pause()
    }
}
