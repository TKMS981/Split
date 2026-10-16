import CoreMedia
import Foundation
import Testing
@testable import SplitCore
@testable import SplitMedia

/// テスト用の素材を一時フォルダに作る（同じ spec は 1 回だけ作って使い回す）。
actor MediaFixtures {
    static let shared = MediaFixtures()
    private var made: [SyntheticMediaSpec: URL] = [:]
    let directory: URL = {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("split-media-tests-\(ProcessInfo.processInfo.processIdentifier)")
        try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }()

    func url(for spec: SyntheticMediaSpec) async throws -> URL {
        if let url = made[spec] { return url }
        let url = directory.appendingPathComponent("\(UUID().uuidString).\(spec.fileExtension)")
        try await SyntheticMedia.write(spec, to: url)
        made[spec] = url
        return url
    }
}

func spec(_ configure: (inout SyntheticMediaSpec) -> Void = { _ in }) -> SyntheticMediaSpec {
    var value = SyntheticMediaSpec()
    configure(&value)
    return value
}

@Suite("フレーム供給")
struct FrameServerTests {
    func server(for spec: SyntheticMediaSpec) async throws -> (FrameServer, ProbedMedia) {
        let url = try await MediaFixtures.shared.url(for: spec)
        let probed = try await MediaProbe.probe(url)
        let index = try #require(try await SampleIndex.build(asset: probed.asset!, video: probed.video!))
        let server = try #require(try FrameServer.make(probed: probed, index: index))
        return (server, probed)
    }

    @Test(arguments: [false, true])
    func randomSeeksReturnTheExactFrame(bFrames: Bool) async throws {
        let media = spec { $0.allowFrameReordering = bFrames; $0.keyframeInterval = 15 }
        let (server, _) = try await server(for: media)
        defer { server.close() }
        for frame in [0, 37, 12, 59, 1, 30, 29, 45, 44] {
            // フレームの途中の時刻を要求しても、そのフレームが返る
            let time = media.frameRate.time(ofFrame: Int64(frame)) + media.frameRate.frameDuration / 2
            let decoded = try await server.frame(at: time)
            #expect(SyntheticMedia.frameNumber(in: decoded.pixelBuffer) == frame, "frame \(frame) b=\(bFrames)")
            #expect(decoded.time == media.frameRate.time(ofFrame: Int64(frame)))
        }
    }

    @Test func steppingForwardContinuesWithoutRestarting() async throws {
        let media = spec { $0.keyframeInterval = 60; $0.duration = .seconds(2) }
        let (server, _) = try await server(for: media)
        defer { server.close() }
        server.cache.setLimit(0)                       // キャッシュに頼らず続きのデコードを確かめる
        for frame in 10..<20 {
            let decoded = try await server.frame(at: media.frameRate.time(ofFrame: Int64(frame)))
            #expect(SyntheticMedia.frameNumber(in: decoded.pixelBuffer) == frame)
        }
        let stats = server.statistics
        #expect(stats.continuedRuns >= 9)
        #expect(stats.decodedSamples <= 11 + 9)       // 先頭の 11 枚 + 1 枚ずつ
    }

    @Test func newestRequestWinsDuringScrub() async throws {
        let media = spec { $0.keyframeInterval = 60; $0.duration = .seconds(2) }
        let (server, _) = try await server(for: media)
        defer { server.close() }
        server.cache.setLimit(0)
        let targets = Array(stride(from: 5, to: 60, by: 5))
        // 要求が届いた順を確定させるため、1 件ずつ受け付けを確かめてから次を出す
        var tasks: [(Int, Task<Int?, Never>)] = []
        for (order, frame) in targets.enumerated() {
            let task = Task {
                let decoded = try? await server.frame(at: media.frameRate.time(ofFrame: Int64(frame)))
                return decoded.flatMap { SyntheticMedia.frameNumber(in: $0.pixelBuffer) }
            }
            tasks.append((frame, task))
            while server.statistics.requests < order + 1 { await Task.yield() }
        }
        var results: [(Int, Int?)] = []
        for (frame, task) in tasks { results.append((frame, await task.value)) }
        // 最後の要求は必ず正しく返る。途中は打ち切られてよいが、返ったものは正しい
        #expect(results.last?.1 == targets.last!)
        for (requested, got) in results where got != nil { #expect(got == requested) }
        #expect(server.statistics.superseded > 0)
    }

    @Test func hevcTenBitDecodesToP010() async throws {
        let media = spec { $0.codec = .hevc; $0.tenBit = true; $0.width = 1280; $0.height = 720 }
        let (server, probed) = try await server(for: media)
        defer { server.close() }
        #expect(probed.info.bitDepth == 10)
        let decoded = try await server.frame(at: media.frameRate.time(ofFrame: 33))
        #expect(CVPixelBufferGetPixelFormatType(decoded.pixelBuffer) == kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange)
        #expect(SyntheticMedia.frameNumber(in: decoded.pixelBuffer) == 33)
    }

    @Test func variableFrameRateUsesRealTimestamps() async throws {
        let media = spec { $0.variableFrameRate = true }
        let (server, _) = try await server(for: media)
        defer { server.close() }
        #expect(server.index.isVariableFrameRate)
        for frame in [3, 7, 11, 20] {
            let time = media.presentationTime(ofFrame: frame)
            let decoded = try await server.frame(at: time)
            #expect(SyntheticMedia.frameNumber(in: decoded.pixelBuffer) == frame)
            #expect(decoded.time == time)
        }
    }

    @Test func scaledOutputStillReadable() async throws {
        let media = spec { $0.width = 1920; $0.height = 1080 }
        let url = try await MediaFixtures.shared.url(for: media)
        let probed = try await MediaProbe.probe(url)
        let index = try #require(try await SampleIndex.build(asset: probed.asset!, video: probed.video!))
        let server = try #require(try FrameServer.make(probed: probed, index: index, outputSize: CGSize(width: 320, height: 180)))
        defer { server.close() }
        let decoded = try await server.frame(at: media.frameRate.time(ofFrame: 21))
        #expect(decoded.width == 320 && decoded.height == 180)
        #expect(SyntheticMedia.frameNumber(in: decoded.pixelBuffer) == 21)
    }
}
