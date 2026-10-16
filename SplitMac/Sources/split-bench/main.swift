import Foundation
import SplitCore
import SplitMedia

// 使い方:
//   swift run -c release split-bench                 合成素材（4K60 HEVC 10bit ほか）で計測
//   swift run -c release split-bench 動画.mp4 ...     指定した動画で計測（複数なら連結タイムラインも）
// 結果は表と JSON（--json）で出す。

struct Stats: Codable {
    var count: Int
    var p50: Double
    var p95: Double
    var max: Double
    var mean: Double

    init(_ samples: [Double]) {
        let sorted = samples.sorted()
        count = sorted.count
        p50 = sorted.isEmpty ? 0 : sorted[sorted.count / 2]
        p95 = sorted.isEmpty ? 0 : sorted[min(sorted.count - 1, Int(Double(sorted.count) * 0.95))]
        max = sorted.last ?? 0
        mean = sorted.isEmpty ? 0 : sorted.reduce(0, +) / Double(sorted.count)
    }

    var text: String { String(format: "p50 %7.2f ms  p95 %7.2f ms  max %7.2f ms  (n=%d)", p50, p95, max, count) }
}

var results: [String: Stats] = [:]
var notes: [String: Double] = [:]

func milliseconds(_ duration: Duration) -> Double { Double(duration.components.attoseconds) / 1e15 + Double(duration.components.seconds) * 1000 }

@MainActor func record(_ name: String, _ samples: [Double]) {
    let stats = Stats(samples)
    results[name] = stats
    print(String(format: "%-44@ %@", name as NSString, stats.text))
}

/// ランダムな位置へのシーク（キャッシュ無し、表示可能なフレームが返るまで）。
@MainActor func benchSeek(_ name: String, server: FrameServer, duration: MediaTime, count: Int = 40) async throws {
    server.cache.setLimit(0)
    var generator = SystemRandomNumberGenerator()
    var samples: [Double] = []
    _ = try await server.frame(at: .zero)        // セッションの立ち上げは計測から外す
    for _ in 0..<count {
        let time = MediaTime(flicks: Int64.random(in: 0..<duration.flicks, using: &generator))
        let start = ContinuousClock.now
        _ = try await server.frame(at: time)
        samples.append(milliseconds(ContinuousClock.now - start))
    }
    record(name, samples)
    server.cache.setLimit(FrameCache.defaultLimit)
}

/// スクラブ: 1 フレームずつ前へ進む / 小刻みに行き来する。
@MainActor func benchScrub(_ name: String, server: FrameServer, from start: MediaTime, frameDuration: MediaTime, steps: Int = 120) async throws {
    server.cache.removeAll()
    var samples: [Double] = []
    var time = start
    for step in 0..<steps {
        time = start + frameDuration * Int64(step)
        let begin = ContinuousClock.now
        _ = try await server.frame(at: time)
        samples.append(milliseconds(ContinuousClock.now - begin))
    }
    record(name, samples)
}

/// 連結タイムライン（3 パート）上のランダムシーク。パートを特定してそのパートのサーバーへ要求する。
@MainActor func benchTimelineSeek(_ name: String, servers: [UUID: FrameServer], timeline: Timeline, count: Int = 40) async throws {
    servers.values.forEach { $0.cache.setLimit(0) }
    var generator = SystemRandomNumberGenerator()
    var samples: [Double] = []
    for _ in 0..<count {
        let time = MediaTime(flicks: Int64.random(in: 0..<timeline.duration.flicks, using: &generator))
        let begin = ContinuousClock.now
        guard let located = timeline.locate(time), let server = servers[located.part.assetID] else { continue }
        _ = try await server.frame(at: located.local)
        samples.append(milliseconds(ContinuousClock.now - begin))
    }
    record(name, samples)
}

@MainActor func benchWaveform() {
    let pyramid = WaveformPyramid(duration: 3600)
    pyramid.append((0..<720_000).map { UInt8($0 % 256) })
    pyramid.finish()
    var samples: [Double] = []
    for zoom in [1.0, 8, 64, 512, 4096] {
        for _ in 0..<20 {
            let span = 3600 / zoom
            let begin = ContinuousClock.now
            _ = pyramid.columns(start: 100, end: 100 + span, count: 1400)
            samples.append(milliseconds(ContinuousClock.now - begin))
        }
    }
    record("waveform columns (1h, 1400 cols, all zooms)", samples)
}

@MainActor func benchTimelineMath() {
    var viewport = TimelineViewport(duration: .seconds(3600), width: 1400)
    viewport.setView(start: .seconds(1000), span: .seconds(60))
    let keyframes = stride(from: 0.0, to: 3600, by: 1.0 / 60).map(MediaTime.init(seconds:))
    var samples: [Double] = []
    for _ in 0..<50 {
        let begin = ContinuousClock.now
        _ = viewport.thinnedPositions(keyframes)
        _ = viewport.ticks()
        samples.append(milliseconds(ContinuousClock.now - begin))
    }
    record("timeline layout (216k keyframes visible slice)", samples)
}

@MainActor func open(_ url: URL) async throws -> (ProbedMedia, SampleIndex, FrameServer) {
    let probed = try await MediaProbe.probe(url)
    let begin = ContinuousClock.now
    guard let index = try await SampleIndex.build(asset: probed.asset!, video: probed.video!) else {
        throw NSError(domain: "bench", code: 1, userInfo: [NSLocalizedDescriptionKey: "サンプル索引を作れません"])
    }
    notes["index build \(url.lastPathComponent) (ms)"] = milliseconds(ContinuousClock.now - begin)
    guard let server = try FrameServer.make(probed: probed, index: index) else {
        throw NSError(domain: "bench", code: 2)
    }
    return (probed, index, server)
}

let arguments = CommandLine.arguments.dropFirst().filter { !$0.hasPrefix("--") }
let wantJSON = CommandLine.arguments.contains("--json")
let workDirectory = FileManager.default.temporaryDirectory.appendingPathComponent("split-bench")
try? FileManager.default.createDirectory(at: workDirectory, withIntermediateDirectories: true)
let cache = CacheStore(root: workDirectory.appendingPathComponent("cache"))

var sources: [URL] = arguments.map { URL(fileURLWithPath: $0) }
if sources.isEmpty {
    // DJI の 4K60 撮影に近い素材: HEVC 10bit、キーフレーム 1 秒間隔、B フレームあり
    var spec = SyntheticMediaSpec()
    spec.width = 3840; spec.height = 2160; spec.frameRate = FrameRate(60); spec.duration = .seconds(20)
    spec.codec = .hevc; spec.tenBit = true; spec.keyframeInterval = 60; spec.allowFrameReordering = true
    spec.sceneDuration = .seconds(3); spec.bitrate = 100_000_000
    for part in 0..<3 {
        let url = workDirectory.appendingPathComponent("synthetic-4k60-hevc10-\(part).mp4")
        if !FileManager.default.fileExists(atPath: url.path) {
            print("合成素材を作成中: \(url.lastPathComponent)")
            try await SyntheticMedia.write(spec, to: url)
        }
        sources.append(url)
    }
}

print("== Split bench (\(ProcessInfo.processInfo.hostName)) ==")
let (probed, index, original) = try await open(sources[0])
let info = probed.info
print("source: \(sources[0].lastPathComponent) \(info.width)x\(info.height) \(info.frameRate?.fps ?? 0)fps \(info.videoCodec) \(info.bitDepth)bit, \(index.count) frames, \(index.keyframes.count) keyframes")

try await benchSeek("seek original (random, no cache)", server: original, duration: info.duration)
try await benchScrub("scrub original (+1 frame steps)", server: original, from: .seconds(2.5), frameDuration: info.frameDuration)

if ProxyService.wanted(info) {
    let begin = ContinuousClock.now
    let proxyURL = try await ProxyService.make(probed: probed, cache: cache)
    let seconds = milliseconds(ContinuousClock.now - begin) / 1000
    notes["proxy build (s)"] = seconds
    notes["proxy speed (x realtime)"] = info.duration.seconds / seconds
    print(String(format: "proxy build: %.2f s (%.1fx realtime)", seconds, info.duration.seconds / seconds))
    let (_, _, proxy) = try await open(proxyURL)
    try await benchSeek("seek proxy (random, no cache)", server: proxy, duration: info.duration)
    try await benchScrub("scrub proxy (+1 frame steps)", server: proxy, from: .seconds(2.5), frameDuration: info.frameDuration)
    proxy.close()
}

if sources.count > 1 {
    var assets: [MediaAsset] = []
    var servers: [UUID: FrameServer] = [:]
    for url in sources {
        let (probedPart, _, server) = try await open(url)
        let asset = MediaAsset(url: url, info: probedPart.info)
        assets.append(asset)
        servers[asset.id] = server
    }
    try await benchTimelineSeek("seek concatenated timeline (\(sources.count) parts)", servers: servers, timeline: Timeline(assets: assets))
    servers.values.forEach { $0.close() }
}
original.close()

benchWaveform()
benchTimelineMath()

for (name, value) in notes.sorted(by: { $0.key < $1.key }) { print(String(format: "%-44@ %.2f", name as NSString, value)) }
if wantJSON {
    let payload: [String: Any] = [
        "results": results.mapValues { ["p50": $0.p50, "p95": $0.p95, "max": $0.max, "mean": $0.mean, "count": $0.count] },
        "notes": notes,
    ]
    let data = try JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys])
    print(String(decoding: data, as: UTF8.self))
}
