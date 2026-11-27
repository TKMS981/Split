import CoreMedia
import Foundation
import Testing
@testable import SplitCore
@testable import SplitMedia

func temporaryCache() -> CacheStore {
    let url = FileManager.default.temporaryDirectory.appendingPathComponent("split-cache-\(UUID().uuidString)")
    return CacheStore(root: url)
}

@Suite("メタ情報とサンプル索引")
struct ProbeAndIndexTests {
    @Test func probeReportsStreams() async throws {
        let media = spec { $0.width = 1280; $0.height = 720; $0.frameRate = FrameRate(60) }
        let probed = try await MediaProbe.probe(try await MediaFixtures.shared.url(for: media))
        #expect(probed.info.width == 1280 && probed.info.height == 720)
        #expect(probed.info.frameRate == FrameRate(60))
        #expect(probed.info.videoCodec == "avc1")
        #expect(probed.info.hasAudio && probed.info.audioChannels == 2 && probed.info.audioSampleRate == 48_000)
        #expect(abs(probed.info.duration.seconds - 2) < 0.05)
        #expect(!probed.info.isVariableFrameRate)
    }

    @Test func missingAndBrokenFilesAreReported() async throws {
        await #expect(throws: MediaProbeError.notFound("nope.mp4")) {
            try await MediaProbe.probe(URL(fileURLWithPath: "/tmp/definitely/nope.mp4"))
        }
        let garbage = FileManager.default.temporaryDirectory.appendingPathComponent("garbage-\(UUID()).mp4")
        try Data(repeating: 7, count: 4096).write(to: garbage)
        defer { try? FileManager.default.removeItem(at: garbage) }
        await #expect(throws: MediaProbeError.self) { try await MediaProbe.probe(garbage) }
    }

    @Test func keyframesMatchEncoderInterval() async throws {
        let media = spec { $0.keyframeInterval = 15; $0.sceneColors = [[128, 128, 128]] }
        let probed = try await MediaProbe.probe(try await MediaFixtures.shared.url(for: media))
        let index = try #require(try await SampleIndex.build(asset: probed.asset!, video: probed.video!))
        #expect(index.count == 60)
        #expect(index.keyframes.first == .zero)
        // 最大間隔 15 フレーム = 0.5 秒（エンコーダーは追加で入れることはあっても、間隔を超えない）
        for (a, b) in zip(index.keyframes, index.keyframes.dropFirst()) {
            #expect(b - a <= media.frameRate.frameDuration * 15)
        }
    }

    @Test func serializedIndexRoundTripsAndRejectsGarbage() async throws {
        let media = spec { $0.allowFrameReordering = true }
        let probed = try await MediaProbe.probe(try await MediaFixtures.shared.url(for: media))
        let index = try #require(try await SampleIndex.build(asset: probed.asset!, video: probed.video!))
        let restored = try #require(SampleIndex.deserialize(index.serialized()))
        #expect(restored.pts == index.pts && restored.dts == index.dts && restored.isSync == index.isSync)
        #expect(restored.keyframes == index.keyframes)
        #expect(SampleIndex.deserialize(Data(repeating: 1, count: 100)) == nil)
        var truncated = index.serialized()
        truncated.removeLast(3)
        #expect(SampleIndex.deserialize(truncated) == nil)
    }

    @Test func indexCacheIsReused() async throws {
        let cache = temporaryCache()
        defer { try? FileManager.default.removeItem(at: cache.root) }
        let probed = try await MediaProbe.probe(try await MediaFixtures.shared.url(for: spec()))
        let first = try #require(try await SampleIndex.load(probed, cache: cache))
        #expect(cache.usage(.index) > 0)
        let second = try #require(try await SampleIndex.load(probed, cache: cache))
        #expect(first.pts == second.pts)
    }
}

@Suite("キャッシュ")
struct CacheStoreTests {
    @Test func keysCannotEscapeTheCacheFolder() {
        let cache = temporaryCache()
        defer { try? FileManager.default.removeItem(at: cache.root) }
        for key in ["../../evil", "/etc/passwd", "a/b", "..", String(repeating: "A", count: 64)] {
            let url = cache.fileURL(.proxy, key: key)
            #expect(url.deletingLastPathComponent().standardizedFileURL == cache.directory(.proxy).standardizedFileURL)
            #expect(CacheStore.isValidKey(url.deletingPathExtension().lastPathComponent))
        }
        let valid = String(repeating: "0123456789abcdef", count: 4)
        #expect(cache.fileURL(.proxy, key: valid).lastPathComponent == valid + ".mp4")
        // フォルダは本人だけが読み書きできる
        let permissions = (try? FileManager.default.attributesOfItem(atPath: cache.root.path)[.posixPermissions]) as? Int
        #expect(permissions == 0o700)
    }

    func source() throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("src-\(UUID()).bin")
        try Data(repeating: 1, count: 1000).write(to: url)
        return url
    }

    @Test func keyChangesWhenSourceChanges() throws {
        let cache = temporaryCache()
        defer { try? FileManager.default.removeItem(at: cache.root) }
        let url = try source()
        defer { try? FileManager.default.removeItem(at: url) }
        let first = try #require(cache.key(.waveform, sources: [url]))
        #expect(cache.key(.waveform, sources: [url]) == first)
        #expect(cache.key(.waveform, sources: [url], parameters: "x") != first)
        #expect(cache.key(.scenes, sources: [url]) != first)
        // 同じサイズで中身だけ変える（更新日時も戻す）
        let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
        try Data(repeating: 2, count: 1000).write(to: url)
        try FileManager.default.setAttributes([.modificationDate: attributes[.modificationDate]!], ofItemAtPath: url.path)
        #expect(cache.key(.waveform, sources: [url]) != first)
        #expect(cache.key(.waveform, sources: [URL(fileURLWithPath: "/no/such")]) == nil)
    }

    @Test func corruptedEntriesAreDeleted() throws {
        let cache = temporaryCache()
        defer { try? FileManager.default.removeItem(at: cache.root) }
        try cache.writeData(Data("hello".utf8), .scenes, key: "k")
        #expect(cache.readData(.scenes, key: "k") == Data("hello".utf8))
        var raw = try Data(contentsOf: cache.fileURL(.scenes, key: "k"))
        raw[raw.count - 1] ^= 0xff
        try raw.write(to: cache.fileURL(.scenes, key: "k"))
        #expect(cache.readData(.scenes, key: "k") == nil)
        #expect(!FileManager.default.fileExists(atPath: cache.fileURL(.scenes, key: "k").path))
    }

    @Test func lruRespectsLimitAndRetainedKeys() throws {
        let cache = temporaryCache()
        defer { try? FileManager.default.removeItem(at: cache.root) }
        cache.setLimit(3000, for: .thumbnails)
        for (offset, key) in ["a", "b", "c"].enumerated() {
            try cache.writeData(Data(repeating: 0, count: 900), .thumbnails, key: key)
            let date = Date().addingTimeInterval(Double(offset - 10))
            try FileManager.default.setAttributes([.modificationDate: date], ofItemAtPath: cache.fileURL(.thumbnails, key: key).path)
        }
        cache.retain("a")                          // 最も古いが使用中
        try cache.writeData(Data(repeating: 0, count: 900), .thumbnails, key: "d")
        #expect(cache.readData(.thumbnails, key: "a") != nil)
        #expect(cache.readData(.thumbnails, key: "b") == nil)   // 使用中でない最古が消える
        #expect(cache.readData(.thumbnails, key: "d") != nil)
        cache.release("a")
        cache.removeAll(.thumbnails)
        #expect(cache.usage(.thumbnails) == 0)
    }

    @Test func stalePartialsAreRemovedButFreshOnesKept() throws {
        let cache = temporaryCache()
        defer { try? FileManager.default.removeItem(at: cache.root) }
        let old = cache.partialFile(.proxy, key: "a"), fresh = cache.partialFile(.proxy, key: "b")
        try Data("x".utf8).write(to: old)
        try Data("y".utf8).write(to: fresh)
        try FileManager.default.setAttributes([.modificationDate: Date().addingTimeInterval(-3600)], ofItemAtPath: old.path)
        #expect(cache.removeStalePartials() == 1)
        #expect(!FileManager.default.fileExists(atPath: old.path))
        #expect(FileManager.default.fileExists(atPath: fresh.path))
    }

    @Test func partialFilesAreNeverServed() throws {
        let cache = temporaryCache()
        defer { try? FileManager.default.removeItem(at: cache.root) }
        let partial = cache.partialFile(.proxy, key: "p")
        try Data("x".utf8).write(to: partial)
        #expect(cache.existingFile(.proxy, key: "p") == nil)
        try cache.commit(partial, .proxy, key: "p")
        #expect(cache.existingFile(.proxy, key: "p") != nil)
    }
}

@Suite("波形ピラミッド")
struct WaveformTests {
    @Test func levelsShrinkByFactorUntilTop() {
        let pyramid = WaveformPyramid(duration: 3600)
        #expect(pyramid.levelSize(0) == 720_000)
        for level in 1..<pyramid.levelCount {
            #expect(pyramid.levelSize(level) == (pyramid.levelSize(level - 1) + 3) / 4)
        }
        #expect(pyramid.levelSize(pyramid.levelCount - 1) <= 2048)
    }

    @Test func eachLevelIsMaxOfFourBelowAndIncrementalEqualsBatch() {
        var generator = SystemRandomNumberGenerator()
        let values = (0..<10_000).map { _ in UInt8.random(in: 0...255, using: &generator) }
        let batch = WaveformPyramid(duration: 50)
        batch.append(values)
        batch.finish()
        let incremental = WaveformPyramid(duration: 50)
        for chunk in stride(from: 0, to: values.count, by: 777) { incremental.append(Array(values[chunk..<min(values.count, chunk + 777)])) }
        incremental.finish()
        for level in 0..<batch.levelCount { #expect(batch.values(level: level) == incremental.values(level: level)) }
        let level0 = batch.values(level: 0), level1 = batch.values(level: 1)
        for index in 0..<level1.count { #expect(level1[index] == level0[(index * 4)..<min(level0.count, index * 4 + 4)].max()) }
    }

    @Test func growsWhenAudioLongerThanMetadata() {
        let pyramid = WaveformPyramid(duration: 1)
        pyramid.append([UInt8](repeating: 9, count: 500))
        pyramid.finish()
        #expect(pyramid.duration == 2.5)
        #expect(pyramid.levelSize(0) == 500)
    }

    @Test func partialProgressReportsReadyColumns() {
        let pyramid = WaveformPyramid(duration: 10)
        pyramid.append([UInt8](repeating: 100, count: 1000))   // 5 秒ぶん
        let (values, ready) = pyramid.columns(start: 0, end: 10, count: 100)
        #expect(ready == 50)
        #expect(values[0] > 0 && values[60] == 0)
    }

    @Test func levelChoiceAndBracketing() {
        let pyramid = WaveformPyramid(duration: 600)
        pyramid.append((0..<120_000).map { UInt8($0 % 251) })
        pyramid.finish()
        #expect(pyramid.level(forSecondsPerColumn: 0.001) == 0)
        #expect(pyramid.level(forSecondsPerColumn: 0.02) == 1)
        #expect(pyramid.level(forSecondsPerColumn: 0.08) == 2)
        // 各列の値は、その範囲の最細段の最大値以上で、範囲の外側 1 本ぶんを超えない
        let level0 = pyramid.values(level: 0)
        let (values, _) = pyramid.columns(start: 100, end: 160, count: 300)
        for column in 0..<300 {
            let low = Int((100 + 0.2 * Double(column)) * 200), high = Int((100 + 0.2 * Double(column + 1)) * 200)
            let truth = Float(level0[low..<high].max()!) / 255
            #expect(values[column] >= truth)
        }
    }

    @Test func costDependsOnColumnsNotLength() {
        let short = WaveformPyramid(duration: 60), long = WaveformPyramid(duration: 36_000)
        short.append([UInt8](repeating: 1, count: 12_000)); short.finish()
        long.append([UInt8](repeating: 1, count: 7_200_000)); long.finish()
        func measure(_ pyramid: WaveformPyramid) -> Double {
            let start = ContinuousClock.now
            for _ in 0..<50 { _ = pyramid.columns(start: 0, end: pyramid.duration, count: 1400) }
            return (ContinuousClock.now - start) / .milliseconds(1) / 50
        }
        _ = measure(short)
        let a = measure(short), b = measure(long)
        #expect(b < max(a * 5, 0.5))     // 600 倍長くても描画コストはほぼ同じ
    }

    @Test func serializationRoundTrip() throws {
        let pyramid = WaveformPyramid(duration: 30)
        pyramid.append((0..<6000).map { UInt8($0 % 200) })
        pyramid.finish()
        let restored = try #require(WaveformPyramid.deserialize(pyramid.serialized()))
        #expect(restored.isComplete && restored.duration == pyramid.duration)
        for level in 0..<pyramid.levelCount { #expect(restored.values(level: level) == pyramid.values(level: level)) }
        #expect(WaveformPyramid.deserialize(Data([1, 2, 3])) == nil)
    }

    @Test func extractFromMediaFindsSilence() async throws {
        let media = spec { $0.duration = .seconds(4); $0.audio = .init(silentRanges: [TimeRange(seconds: 1, 2)]) }
        let url = try await MediaFixtures.shared.url(for: media)
        let cache = temporaryCache()
        defer { try? FileManager.default.removeItem(at: cache.root) }
        let pyramid = try #require(try await WaveformBuilder.load(parts: [.init(url: url, duration: media.duration)], cache: cache))
        #expect(abs(pyramid.duration - 4) < 0.05)
        let (values, ready) = pyramid.columns(start: 0, end: 4, count: 40)
        #expect(ready >= 39)
        #expect(values[5] > 0.3)                    // 鳴っている
        #expect(values[15] < 0.05)                  // 無音区間
        #expect(cache.usage(.waveform) > 0)
        let again = try #require(try await WaveformBuilder.load(parts: [.init(url: url, duration: media.duration)], cache: cache))
        #expect(again.values(level: 0) == pyramid.values(level: 0))
    }

    @Test func noAudioReturnsNil() async throws {
        let media = spec { $0.audio = nil }
        let url = try await MediaFixtures.shared.url(for: media)
        let pyramid = try await WaveformBuilder.build(parts: [.init(url: url, duration: media.duration)])
        #expect(pyramid == nil)
    }
}

@Suite("シーン検出")
struct SceneDetectionTests {
    @Test func detectsColorCuts() async throws {
        let media = spec { $0.duration = .seconds(4) }   // 1 秒ごとに色が変わる
        let url = try await MediaFixtures.shared.url(for: media)
        let scenes = try await SceneDetector.analyze(url: url, duration: media.duration)
        #expect(scenes == [MediaTime.seconds(1), .seconds(2), .seconds(3)], "\(scenes.map(\.seconds))")
    }

    @Test func staticVideoHasNoScenes() async throws {
        let media = spec { $0.sceneColors = [[90, 90, 90]] }
        let scenes = try await SceneDetector.analyze(url: try await MediaFixtures.shared.url(for: media), duration: media.duration)
        #expect(scenes.isEmpty)
    }

    @Test func partsAreOffsetAndCached() async throws {
        let media = spec { $0.duration = .seconds(3) }
        let url = try await MediaFixtures.shared.url(for: media)
        let probed = try await MediaProbe.probe(url)
        let cache = temporaryCache()
        defer { try? FileManager.default.removeItem(at: cache.root) }
        let parts = [SceneDetector.Part(probed: probed), SceneDetector.Part(probed: probed, timelineStart: probed.info.duration)]
        let scenes = try await SceneDetector.detect(parts: parts, cache: cache)
        #expect(scenes.count == 4)
        #expect(scenes.last! > probed.info.duration)
        #expect(cache.usage(.scenes) > 0)
    }

    @Test func cancellationStops() async throws {
        let media = spec { $0.duration = .seconds(4) }
        let url = try await MediaFixtures.shared.url(for: media)
        let task = Task { try await SceneDetector.analyze(url: url, duration: media.duration) }
        task.cancel()
        await #expect(throws: CancellationError.self) { try await task.value }
    }
}

@Suite("プロキシ")
struct ProxyTests {
    @Test func sizeAndPolicy() {
        #expect(ProxyService.proxySize(width: 3840, height: 2160) == (1280, 720))
        #expect(ProxyService.proxySize(width: 1080, height: 1920) == (404, 720))
        #expect(ProxyService.wanted(MediaInfo(duration: .seconds(1), width: 3840, height: 2160, videoCodec: "hvc1")))
        #expect(!ProxyService.wanted(MediaInfo(duration: .seconds(1), width: 1920, height: 1080, videoCodec: "avc1")))
    }

    @Test func buildsSeekableProxyOnSameTimeline() async throws {
        let media = spec { $0.width = 2560; $0.height = 1440; $0.keyframeInterval = 120; $0.duration = .seconds(3) }
        let url = try await MediaFixtures.shared.url(for: media)
        let probed = try await MediaProbe.probe(url)
        let cache = temporaryCache()
        defer { try? FileManager.default.removeItem(at: cache.root) }
        let proxy = try await ProxyService.make(probed: probed, cache: cache)
        let proxyProbe = try await MediaProbe.probe(proxy)
        #expect(proxyProbe.info.width == 1280 && proxyProbe.info.height == 720)
        let index = try #require(try await SampleIndex.build(asset: proxyProbe.asset!, video: proxyProbe.video!))
        // キーフレーム間隔は 0.25 秒以下、B フレーム無し（デコード順 = 表示順）
        for (a, b) in zip(index.keyframes, index.keyframes.dropFirst()) { #expect(b - a <= MediaTime.milliseconds(260), "\(index.keyframes.map(\.seconds))") }
        #expect(index.pts == index.pts.sorted())
        // 同じ時刻に同じフレームが出る
        let server = try #require(try FrameServer.make(probed: proxyProbe, index: index))
        defer { server.close() }
        for frame in [0, 31, 77] {
            let decoded = try await server.frame(at: media.frameRate.time(ofFrame: Int64(frame)))
            #expect(SyntheticMedia.frameNumber(in: decoded.pixelBuffer) == frame)
        }
        // 2 回目はキャッシュから即座に返る
        let again = try await ProxyService.make(probed: probed, cache: cache)
        #expect(again == proxy)
    }

    /// 作成中のプロキシを何度も途中で中止する（以前は読み込みの中止がサンプルの読み出しと並行して走り、
    /// MediaToolbox の中で NULL 参照を起こしていた。ストレステストの AddressSanitizer で検出）
    @Test func repeatedCancellationIsSafe() async throws {
        let media = spec { $0.width = 2560; $0.height = 1440; $0.duration = .seconds(4) }
        let url = try await MediaFixtures.shared.url(for: media)
        let probed = try await MediaProbe.probe(url)
        for round in 0..<12 {
            let cache = temporaryCache()
            let task = Task { try await ProxyService.make(probed: probed, cache: cache) }
            try await Task.sleep(for: .milliseconds(20 + round * 15))
            task.cancel()
            _ = try? await task.value
            #expect(try FileManager.default.contentsOfDirectory(atPath: cache.directory(.proxy).path).filter { $0.contains("partial") }.isEmpty)
            try? FileManager.default.removeItem(at: cache.root)
        }
    }

    @Test func brokenProxyIsRebuilt() async throws {
        let media = spec { $0.width = 2560; $0.height = 1440 }
        let url = try await MediaFixtures.shared.url(for: media)
        let probed = try await MediaProbe.probe(url)
        let cache = temporaryCache()
        defer { try? FileManager.default.removeItem(at: cache.root) }
        let proxy = try await ProxyService.make(probed: probed, cache: cache)
        try Data(repeating: 0, count: 100).write(to: proxy)       // 壊す
        #expect(await ProxyService.existing(for: url, expected: probed.info.duration, cache: cache) == nil)
        let rebuilt = try await ProxyService.make(probed: probed, cache: cache)
        #expect(await ProxyService.existing(for: url, expected: probed.info.duration, cache: cache) == rebuilt)
    }
}
