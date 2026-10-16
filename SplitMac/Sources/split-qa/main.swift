@preconcurrency import AVFoundation
import CoreImage
import Foundation
import SplitCore
import SplitMedia
import Metal
import SplitRender

// 実素材での検証ツール（配布物には含めない）。
//
//   swift run -c release --scratch-path .build-release split-qa 動画.mp4 [動画2 ...] [--concat] [--json 出力.json]
//
// 各ファイルについて、
//   - 初回表示までの時間、ランダムシーク・前後のコマ送り・高速スクラブの時間
//   - デコード結果が AVFoundation の厳密なフレーム（許容 0）と一致するか
//   - プロキシの時間軸が元と一致するか
//   - 再生（同期子クロック）で表示順・欠落・時計とのずれ
//   - 書き出し 3 方式（フレーム一致の無劣化 / キーフレーム丸め / 再エンコード）の判定と、
//     出力ファイルを再解析した結果（圧縮サンプルのバイト一致・先頭フレーム・尺・コーデック）
// を確かめる。元ファイルは読むだけで変更しない。出力は一時フォルダに作って最後に消す。

nonisolated(unsafe) var failures: [String] = []
nonisolated(unsafe) var report: [[String: Any]] = []

func ok(_ name: String, _ pass: Bool, _ detail: String) {
    if !pass { failures.append(name + ": " + detail) }
    print("\(pass ? "OK  " : "NG  ") \(name)  — \(detail)")
}

func ms(_ duration: Duration) -> Double {
    Double(duration.components.seconds) * 1000 + Double(duration.components.attoseconds) / 1e15
}

func percentile(_ values: [Double], _ p: Double) -> Double {
    guard !values.isEmpty else { return 0 }
    let sorted = values.sorted()
    return sorted[min(sorted.count - 1, Int(Double(sorted.count) * p))]
}

func stats(_ values: [Double]) -> String {
    String(format: "p50 %.1fms / p95 %.1fms / max %.1fms (n=%d)", percentile(values, 0.5), percentile(values, 0.95), values.max() ?? 0, values.count)
}

// MARK: - 画像の比較（64×36 の輝度で平均絶対差）

let ciContext = CIContext(options: [.cacheIntermediates: false])

func gray(_ image: CGImage) -> [UInt8] {
    var pixels = [UInt8](repeating: 0, count: 64 * 36)
    let context = CGContext(data: &pixels, width: 64, height: 36, bitsPerComponent: 8, bytesPerRow: 64,
                            space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue)!
    context.interpolationQuality = .medium
    context.draw(image, in: CGRect(x: 0, y: 0, width: 64, height: 36))
    return pixels
}

func gray(_ buffer: CVPixelBuffer) -> [UInt8] {
    let image = CIImage(cvPixelBuffer: buffer)
    return gray(ciContext.createCGImage(image, from: image.extent)!)
}

/// 平均の明るさの差を除いた平均絶対差。HDR（HLG）を SDR へ変換する方法が比較元によって違い、
/// 全体の明るさがずれるため（フレームの取り違えは明るさの一様なずれでは表れない）。
func mad(_ a: [UInt8], _ b: [UInt8]) -> Double {
    let offset = (a.reduce(0.0) { $0 + Double($1) } - b.reduce(0.0) { $0 + Double($1) }) / Double(a.count)
    return zip(a, b).reduce(0.0) { $0 + abs(Double($1.0) - Double($1.1) - offset) } / Double(a.count)
}

/// AVFoundation が返す厳密なフレーム（時刻 t に表示されるもの）。
func referenceFrame(_ asset: AVURLAsset, at time: MediaTime) async throws -> [UInt8] {
    let generator = AVAssetImageGenerator(asset: asset)
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero
    generator.appliesPreferredTrackTransform = false
    generator.maximumSize = CGSize(width: 640, height: 640)
    let (image, _) = try await generator.image(at: time.cmTime)
    return gray(image)
}

// MARK: - 圧縮サンプルの比較（無劣化コピーの確認）

/// 先頭から count 個の映像サンプル（デコード順）の圧縮データ。
func compressedSamples(_ url: URL, from start: MediaTime, count: Int) async throws -> [Data] {
    let asset = AVURLAsset(url: url)
    guard let track = try await asset.loadTracks(withMediaType: .video).first else { return [] }
    let reader = try AVAssetReader(asset: asset)
    let output = AVAssetReaderTrackOutput(track: track, outputSettings: nil)
    reader.timeRange = CMTimeRange(start: start.cmTime, duration: .positiveInfinity)
    reader.add(output)
    reader.startReading()
    var samples: [Data] = []
    while samples.count < count, let sample = output.copyNextSampleBuffer() {
        guard let block = CMSampleBufferGetDataBuffer(sample) else { continue }
        let length = CMBlockBufferGetDataLength(block)
        var data = Data(count: length)
        data.withUnsafeMutableBytes { _ = CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: length, destination: $0.baseAddress!) }
        samples.append(data)
    }
    reader.cancelReading()
    return samples
}

/// サンプルテーブルから直接読む（AVAssetReader は B フレームのある素材で 1 つ前の GOP から返すことがあるため、
/// 基準には使えない）。PTS が from のサンプルからデコード順に count 個（表示が from より前のものは除く）。
func rawSamples(_ index: SampleIndex, fromPresentation start: MediaTime, count: Int) -> [Data] {
    guard let first = index.sampleIndex(at: start) else { return [] }
    var result: [Data] = []
    let startPTS = index.pts[first]
    // デコード順でキーフレームの後ろにあっても、表示がキーフレームより前の先行ピクチャ（範囲外）は除く
    for sample in first..<index.count where index.pts[sample] >= startPTS {
        if result.count >= count { break }
        guard let handle = try? FileHandle(forReadingFrom: index.urls[Int(index.urlIndices[sample])]) else { break }
        try? handle.seek(toOffset: UInt64(index.offsets[sample]))
        result.append((try? handle.read(upToCount: Int(index.sizes[sample]))) ?? Data())
        try? handle.close()
    }
    return result
}

// MARK: - ファイルごとの検証

func verify(_ url: URL, work: URL, cache: CacheStore) async throws {
    print("\n=== \(url.lastPathComponent)")
    var entry: [String: Any] = ["file": url.lastPathComponent]

    // 初回表示: 調べる → 索引 → 最初のフレーム（キャッシュ無し）
    let coldStart = ContinuousClock.now
    let probed = try await MediaProbe.probe(url)
    let probeTime = ms(ContinuousClock.now - coldStart)
    let info = probed.info
    guard let asset = probed.asset, let video = probed.video,
          let index = try await SampleIndex.build(asset: asset, video: video),
          let server = try FrameServer.make(probed: probed, index: index) else {
        ok("読み込み", false, "AVFoundation で開けない / サンプル直読み不可")
        return
    }
    let indexTime = ms(ContinuousClock.now - coldStart) - probeTime
    _ = try await server.frame(at: .zero)
    let firstFrame = ms(ContinuousClock.now - coldStart)
    print(String(format: "情報  %dx%d %@fps %@ %dbit %@ %@ 尺 %@ / %d フレーム / KF %d 個 / 回転 %d",
                 info.width, info.height, info.frameRate.map { String(format: "%.3f", $0.fps) } ?? "?", info.videoCodec,
                 info.bitDepth, info.dynamicRange.rawValue, index.isVariableFrameRate ? "VFR" : "CFR",
                 Timecode.format(info.duration), index.count, index.keyframes.count, info.rotation))
    ok("初回表示", firstFrame < 1000, String(format: "%.0fms（probe %.0f / 索引 %.0f / 1 枚目 %.0f）",
                                         firstFrame, probeTime, indexTime, firstFrame - probeTime - indexTime))
    entry["firstFrameMs"] = firstFrame
    entry["vfr"] = index.isVariableFrameRate

    let frameTimes = index.frameTimes
    var generator = SystemRandomNumberGenerator()

    // 正しさ: 厳密なフレームと一致するか
    var mismatches: [String] = []
    var sameScores: [Double] = []
    for _ in 0..<10 {
        let position = Int.random(in: 1..<(frameTimes.count - 2), using: &generator)
        let time = frameTimes[position] + MediaTime(flicks: (frameTimes[position + 1] - frameTimes[position]).flicks / 2)
        let frame = try await server.frame(at: time)
        let mine = gray(frame.pixelBuffer)
        let reference = try await referenceFrame(asset, at: time)
        let neighbor = try await referenceFrame(asset, at: frameTimes[position + 1])
        let same = mad(mine, reference), other = mad(mine, neighbor)
        sameScores.append(same)
        if frame.time != frameTimes[position] || (same > 3 && same >= other * 0.6) {
            mismatches.append(String(format: "%@ 自=%.2f 隣=%.2f", Timecode.format(time), same, other))
        }
    }
    ok("フレームの正しさ（厳密デコードと比較）", mismatches.isEmpty,
       mismatches.isEmpty ? String(format: "10 箇所一致（平均差 %.2f/255）", sameScores.reduce(0, +) / Double(sameScores.count))
                          : mismatches.joined(separator: ", "))

    // ランダムシーク
    server.cache.setLimit(0)
    var seeks: [Double] = []
    for _ in 0..<30 {
        let time = MediaTime(flicks: Int64.random(in: 0..<info.duration.flicks, using: &generator))
        let start = ContinuousClock.now
        _ = try await server.frame(at: time)
        seeks.append(ms(ContinuousClock.now - start))
    }
    ok("ランダムシーク（元ファイル）", true, stats(seeks))
    entry["seekP50"] = percentile(seeks, 0.5); entry["seekP95"] = percentile(seeks, 0.95)

    // 前後のコマ送り
    server.cache.setLimit(FrameCache.defaultLimit)
    server.cache.removeAll()
    var forward: [Double] = [], backward: [Double] = []
    var time = frameTimes[frameTimes.count / 3]
    var stepErrors = 0
    for _ in 0..<60 {
        guard let next = server.neighborTime(of: time, by: 1) else { break }
        let start = ContinuousClock.now
        let frame = try await server.frame(at: next)
        forward.append(ms(ContinuousClock.now - start))
        if frame.time != next { stepErrors += 1 }
        time = next
    }
    for _ in 0..<30 {
        guard let previous = server.neighborTime(of: time, by: -1) else { break }
        let start = ContinuousClock.now
        let frame = try await server.frame(at: previous)
        backward.append(ms(ContinuousClock.now - start))
        if frame.time != previous { stepErrors += 1 }
        time = previous
    }
    ok("コマ送り（→）", stepErrors == 0, stats(forward))
    ok("コマ戻し（←）", stepErrors == 0, stats(backward))
    entry["stepForwardP50"] = percentile(forward, 0.5); entry["stepBackwardP95"] = percentile(backward, 0.95)

    // 高速スクラブ: 2ms 間隔で 150 回要求し、最後の要求が正しく、速く返るか
    server.cache.setLimit(0)
    var tasks: [Task<DecodedFrame?, Never>] = []
    var scrubTimes: [MediaTime] = []
    let scrubStart = ContinuousClock.now
    for step in 0..<150 {
        let target = MediaTime(seconds: info.duration.seconds * Double(step) / 160)
        scrubTimes.append(target)
        tasks.append(Task { try? await server.frame(at: target) })
        try await Task.sleep(for: .milliseconds(2))
    }
    let lastIssued = ContinuousClock.now
    let last = await tasks.last!.value
    let lastLatency = ms(ContinuousClock.now - lastIssued)
    var completed = 0
    for task in tasks.dropLast() where await task.value != nil { completed += 1 }
    let expected = index.sampleIndex(at: scrubTimes.last!).map { index.presentationTime(ofSample: $0) }
    ok("高速スクラブ（150 要求/0.3 秒）", last?.time == expected,
       String(format: "最後の要求まで %.1fms、途中で返った %d 件（残りは打ち切り）、全体 %.0fms",
              lastLatency, completed, ms(ContinuousClock.now - scrubStart)))
    entry["scrubFinalMs"] = lastLatency
    server.cache.setLimit(FrameCache.defaultLimit)
    server.close()

    // プロキシ: 時間軸が一致するか
    var proxyServer: FrameServer?
    if ProxyService.wanted(info) {
        let start = ContinuousClock.now
        let proxyURL = try await ProxyService.make(probed: probed, cache: cache)
        let seconds = ms(ContinuousClock.now - start) / 1000
        let proxyProbe = try await MediaProbe.probe(proxyURL)
        let proxyIndex = try await SampleIndex.build(asset: proxyProbe.asset!, video: proxyProbe.video!)!
        proxyServer = try FrameServer.make(probed: proxyProbe, index: proxyIndex)
        var misaligned: [String] = []
        // 先頭（映像が 0 より後ろから始まる素材でも、元に無いフレームが入っていないか）
        let firstProxy = try await proxyServer!.frame(at: frameTimes[0])
        let firstScore = mad(gray(firstProxy.pixelBuffer), try await referenceFrame(asset, at: frameTimes[0]))
        if firstScore > 6 { misaligned.append(String(format: "先頭 %@ 差=%.1f", Timecode.format(frameTimes[0]), firstScore)) }
        if (try? await proxyServer!.frame(at: .zero))?.time ?? .zero > frameTimes[0] { misaligned.append("0 秒のフレームが無い") }
        for _ in 0..<8 {
            let position = Int.random(in: 4..<(frameTimes.count - 4), using: &generator)
            let at = frameTimes[position]
            let proxyFrame = gray(try await proxyServer!.frame(at: at).pixelBuffer)
            let same = mad(proxyFrame, try await referenceFrame(asset, at: at))
            let off = mad(proxyFrame, try await referenceFrame(asset, at: frameTimes[position + 3]))
            if same > 6 && same >= off * 0.7 { misaligned.append(String(format: "%@ 同=%.1f 3 先=%.1f", Timecode.format(at), same, off)) }
        }
        ok("プロキシ作成", proxyProbe.info.dynamicRange == info.dynamicRange,
           String(format: "%.1f 秒（%.1f 倍速）%@ %@", seconds, info.duration.seconds / seconds, proxyProbe.info.videoCodec,
                  proxyProbe.info.dynamicRange == info.dynamicRange ? "色域・HDR 種別は元と同じ" : "HDR 種別が元と違う: \(proxyProbe.info.dynamicRange.rawValue)"))
        ok("プロキシの時間軸", misaligned.isEmpty, misaligned.isEmpty ? "8 箇所で元と同じフレーム" : misaligned.joined(separator: ", "))
        proxyServer!.cache.setLimit(0)
        var proxySeeks: [Double] = []
        for _ in 0..<30 {
            let at = MediaTime(flicks: Int64.random(in: 0..<info.duration.flicks, using: &generator))
            let begin = ContinuousClock.now
            _ = try await proxyServer!.frame(at: at)
            proxySeeks.append(ms(ContinuousClock.now - begin))
        }
        ok("ランダムシーク（プロキシ）", true, stats(proxySeeks))
        entry["proxySeekP50"] = percentile(proxySeeks, 0.5); entry["proxySeekP95"] = percentile(proxySeeks, 0.95)
        entry["proxySpeed"] = info.duration.seconds / seconds
        proxyServer?.close()
    }

    // 再生（ヘッドレス）: 表示順・欠落・時計とのずれ
    let playbackResult = await MainActor.run { () -> Task<String, Never> in
        Task { @MainActor in
            let part = await PlaybackPart.make(timelineStart: .zero, original: probed, preview: nil, previewIndex: index)
            let engine = PlaybackEngine(parts: [part], audioSampleRate: info.audioSampleRate > 0 ? info.audioSampleRate : 48_000,
                                        audioChannels: max(1, min(2, info.audioChannels)))
            let from = MediaTime(seconds: min(10, info.duration.seconds / 3))
            await engine.play(from: from)
            var shown: [(clock: MediaTime, frame: MediaTime)] = []
            let end = ContinuousClock.now + .seconds(3)
            while ContinuousClock.now < end {
                if let frame = engine.frameForDisplay() { shown.append((engine.currentTime, frame.time)) }
                try? await Task.sleep(for: .milliseconds(4))
            }
            let played = engine.pause()
            engine.shutdown()
            let ordered = zip(shown, shown.dropFirst()).allSatisfy { $0.frame < $1.frame }
            let lag = shown.map { ($0.clock - $0.frame).seconds * 1000 }
            let frameDuration = info.frameDuration.seconds
            var skipped = 0
            for (a, b) in zip(shown, shown.dropFirst()) { skipped += max(0, Int(((b.frame - a.frame).seconds / frameDuration).rounded()) - 1) }
            let rate = Double(shown.count) / 3
            return String(format: "%@|表示 %.1f fps（素材 %.2f fps）/ 飛ばし %d 枚 / 時計との差 最大 %.1fms / 進み %.2f 秒 / 順序 %@",
                          ordered && (played - from).seconds > 2.7 ? "ok" : "ng", rate, info.frameRate?.fps ?? 0, skipped,
                          lag.max() ?? 0, (played - from).seconds, ordered ? "正" : "乱れ")
        }
    }.value
    let parts = playbackResult.split(separator: "|", maxSplits: 1)
    ok("再生（4ms ごとに取り出し）", parts[0] == "ok", String(parts[1]))

    // 書き出し 3 方式
    try await verifyExports(url: url, probed: probed, index: index, work: work)
    report.append(entry)
}

func verifyExports(url: URL, probed: ProbedMedia, index: SampleIndex, work: URL) async throws {
    let info = probed.info
    let keyframes = index.keyframes
    let frameTimes = index.frameTimes
    guard keyframes.count >= 2 else {
        ok("書き出し", false, "キーフレームが 1 つしかない")
        return
    }
    let assetModel = MediaAsset(url: url, info: info)
    let timeline = Timeline(assets: [assetModel])
    let kf = keyframes[keyframes.count / 2]
    guard let kfPosition = frameTimes.firstIndex(of: kf), kfPosition + 10 < frameTimes.count else { return }
    let offKeyframe = frameTimes[kfPosition + 10]
    let end = min(info.duration, kf + MediaTime.seconds(3))
    let source = AVURLAsset(url: url)

    struct Case { let name: String; let start: MediaTime; let accuracy: ExportSettings.CutAccuracy; let expectCopy: Bool; let expectedFirst: MediaTime }
    let cases = [
        Case(name: "無劣化（フレーム一致）", start: kf, accuracy: .roundToKeyframe, expectCopy: true, expectedFirst: kf),
        Case(name: "無劣化（キーフレーム丸め）", start: offKeyframe, accuracy: .roundToKeyframe, expectCopy: true, expectedFirst: kf),
        Case(name: "再エンコード（正確さ優先）", start: offKeyframe, accuracy: .exact, expectCopy: false, expectedFirst: offKeyframe),
    ]
    for (number, item) in cases.enumerated() {
        var settings = ExportSettings()
        settings.cutAccuracy = item.accuracy
        settings.nameTemplate = "qa_\(number)_{stem}"
        let engine = ExportEngine(sources: [assetModel.id: .init(probed: probed, keyframes: keyframes)], settings: settings)
        let outputs = ExportPlanner.plan(selection: ExportSelection(clips: [Clip(range: TimeRange(start: item.start, end: end))]),
                                         timeline: timeline, stem: assetModel.stem, sourceExtension: info.containerExtension,
                                         outputDirectory: work, settings: settings)
        let decision = engine.decide(outputs)
        let planned = decision[0].method
        let begin = ContinuousClock.now
        var summary: ExportSummary?
        for await event in engine.run(decision) { if case .completed(let result) = event { summary = result } }
        let elapsed = ms(ContinuousClock.now - begin) / 1000
        guard let result = summary?.items.first else { ok(item.name, false, "結果なし"); continue }
        if let error = result.error { ok(item.name, false, error); continue }

        // 出力を再解析する
        let output = try await MediaProbe.probe(result.destination)
        let outDuration = output.info.duration.seconds
        let expectedDuration = (end - item.expectedFirst).seconds
        let firstOut = try await referenceFrame(AVURLAsset(url: result.destination), at: .zero)
        let firstScore = mad(firstOut, try await referenceFrame(source, at: item.expectedFirst))
        let wrongScore = mad(firstOut, try await referenceFrame(source, at: item.expectedFirst == kf ? offKeyframe : kf))
        let sourceSamples = rawSamples(index, fromPresentation: kf, count: 8)
        let outputSamples = try await compressedSamples(result.destination, from: .zero, count: 8)
        let bytesIdentical = !outputSamples.isEmpty && outputSamples == Array(sourceSamples.prefix(outputSamples.count))
        var problems: [String] = []
        if planned != result.method { problems.append("計画 \(planned.label) と結果 \(result.method.label) が違う") }
        if result.method.isPassthrough != item.expectCopy { problems.append("方式が想定外: \(result.method.label)") }
        if item.expectCopy && !bytesIdentical {
            problems.append("圧縮データが元と一致しない: 元 \(sourceSamples.map(\.count)) / 出力 \(outputSamples.map(\.count))")
        }
        if !item.expectCopy && bytesIdentical { problems.append("再エンコードのはずが元と同じデータ") }
        if item.expectCopy && output.info.videoCodec != info.videoCodec { problems.append("コーデックが変わった \(output.info.videoCodec)") }
        if !item.expectCopy {
            let label = result.encoder
            let expectedCodec = label.hasPrefix("HEVC") ? ["hvc1", "hev1"] : ["avc1", "avc3"]
            if !expectedCodec.contains(output.info.videoCodec) { problems.append("表示 \(label) と出力 \(output.info.videoCodec) が違う") }
            if info.dynamicRange != .sdr && output.info.dynamicRange != info.dynamicRange {
                problems.append("HDR（\(info.dynamicRange.rawValue)）が出力で \(output.info.dynamicRange.rawValue) になった")
            }
        }
        if abs(outDuration - expectedDuration) > info.frameDuration.seconds * 2 + 0.05 {
            problems.append(String(format: "尺 %.3f 秒（期待 %.3f）", outDuration, expectedDuration))
        }
        if firstScore > 4 && firstScore >= wrongScore * 0.7 {
            problems.append(String(format: "先頭フレームが違う（差 %.1f / 別候補 %.1f）", firstScore, wrongScore))
        }
        if case .passthroughRounded(let shift) = result.method, shift != item.start - kf {
            problems.append("表示した丸め量 \(shift.seconds) と実際 \((item.start - kf).seconds) が違う")
        }
        ok("書き出し " + item.name, problems.isEmpty,
           problems.isEmpty ? String(format: "%@%@ / 尺 %.3f 秒 / 先頭フレーム差 %.2f / 圧縮データ%@ / %.1f 秒",
                                     result.method.label, result.encoder.isEmpty ? "" : " · " + result.encoder, outDuration, firstScore,
                                     bytesIdentical ? "一致" : "再生成", elapsed)
                            : problems.joined(separator: "; "))
        try? FileManager.default.removeItem(at: result.destination)
    }
}

/// 連続撮影の分割ファイルを 1 本のタイムラインとして、またいだ範囲を無劣化で書き出す。
func verifyConcat(_ urls: [URL], work: URL) async throws {
    print("\n=== 連結タイムライン（\(urls.count) 本）")
    var assets: [MediaAsset] = []
    var sources: [UUID: ExportEngine.Source] = [:]
    for url in urls {
        let probed = try await MediaProbe.probe(url)
        let index = try await SampleIndex.build(asset: probed.asset!, video: probed.video!)!
        let asset = MediaAsset(url: url, info: probed.info)
        assets.append(asset)
        sources[asset.id] = .init(probed: probed, keyframes: index.keyframes)
    }
    let timeline = Timeline(assets: assets)
    let seam = timeline.parts[1].start
    let start = seam - MediaTime.seconds(2)
    let clip = Clip(range: TimeRange(start: start, end: seam + .seconds(2)))
    let engine = ExportEngine(sources: sources, settings: ExportSettings())
    let outputs = ExportPlanner.plan(selection: ExportSelection(clips: [clip]), timeline: timeline, stem: "qa_concat",
                                     sourceExtension: ".mp4", outputDirectory: work, settings: ExportSettings())
    let decision = engine.decide(outputs)
    var summary: ExportSummary?
    for await event in engine.run(decision) { if case .completed(let result) = event { summary = result } }
    guard let item = summary?.items.first else { return }
    let duration = item.ok ? try await MediaProbe.probe(item.destination).info.duration.seconds : 0
    let expected = decision[0].segments.reduce(0.0) { $0 + $1.actualRange.duration.seconds }
    ok("継ぎ目をまたぐ書き出し", item.ok && abs(duration - expected) < 0.1,
       "\(item.method.label) / 区間 \(decision[0].segments.count) 個 / 尺 \(String(format: "%.3f", duration)) 秒（期待 \(String(format: "%.3f", expected))）\(item.error ?? "")")
    try? FileManager.default.removeItem(at: item.destination)
}

// MARK: - 実行

var arguments = Array(CommandLine.arguments.dropFirst())
var jsonPath: String?
if let flag = arguments.firstIndex(of: "--json"), flag + 1 < arguments.count {
    jsonPath = arguments[flag + 1]
    arguments.removeSubrange(flag...(flag + 1))
}
let concat = arguments.contains("--concat")
let files = arguments.filter { !$0.hasPrefix("--") }.map { URL(fileURLWithPath: $0) }
let work = FileManager.default.temporaryDirectory.appendingPathComponent("split-qa-\(UUID().uuidString)")
try FileManager.default.createDirectory(at: work, withIntermediateDirectories: true)
let cache = CacheStore(root: FileManager.default.temporaryDirectory.appendingPathComponent("split-qa-cache"))

if arguments.contains("--attachments") {
    // デコード出力に色の属性（行列・原色・伝達関数）が付いているか
    for file in files {
        let probed = try await MediaProbe.probe(file)
        let index = try await SampleIndex.build(asset: probed.asset!, video: probed.video!)!
        let server = try FrameServer.make(probed: probed, index: index)!
        let frame = try await server.frame(at: .seconds(1))
        let keys = [kCVImageBufferYCbCrMatrixKey, kCVImageBufferColorPrimariesKey, kCVImageBufferTransferFunctionKey]
        let values = keys.map { (CVBufferCopyAttachment(frame.pixelBuffer, $0, nil) as? String) ?? "なし" }
        print("\(file.lastPathComponent): \(CVPixelBufferGetPixelFormatType(frame.pixelBuffer)) 行列=\(values[0]) 原色=\(values[1]) 伝達=\(values[2])")
        server.close()
    }
    exit(0)
}

if let flag = arguments.firstIndex(of: "--frame"), flag + 1 < arguments.count, let seconds = Double(arguments[flag + 1]) {
    // 指定時刻のデコード結果を厳密なフレームと比べる（平均輝度・差）
    for file in files where file.lastPathComponent != arguments[flag + 1] {
        let probed = try await MediaProbe.probe(file)
        let index = try await SampleIndex.build(asset: probed.asset!, video: probed.video!)!
        let server = try FrameServer.make(probed: probed, index: index)!
        let frame = try await server.frame(at: .seconds(seconds))
        let mine = gray(frame.pixelBuffer)
        let referenceTime = max(MediaTime.seconds(seconds), index.frameTimes.first!)
        let reference = try await referenceFrame(probed.asset!, at: referenceTime)
        let mean = { (values: [UInt8]) in values.reduce(0.0) { $0 + Double($1) } / Double(values.count) }
        print("\(file.lastPathComponent) t=\(seconds): 自 平均輝度 \(mean(mine)) / 基準 \(mean(reference)) / 差 \(mad(mine, reference)) / 返った時刻 \(frame.time.seconds) / 先頭サンプル PTS \(index.presentationTime(ofSample: 0).seconds) / 最初の表示 \(index.frameTimes.first!.seconds)")
        server.close()
    }
    exit(0)
}

if arguments.contains("--hdr-check") {
    // Metal の表示経路（VideoRenderer）の色変換を Core Image の変換（Apple の基準）と数値で比べる。
    // 出力の色空間は VideoRenderer.outputMode が選ぶもの（SDR は BT.709、PQ / HLG は BT.2100）。
    let renderer = try VideoRenderer()
    for file in files {
        let probed = try await MediaProbe.probe(file)
        let index = try await SampleIndex.build(asset: probed.asset!, video: probed.video!)!
        let server = try FrameServer.make(probed: probed, index: index)!
        let frame = try await server.frame(at: .seconds(min(2, probed.info.duration.seconds / 2)))
        let buffer = frame.pixelBuffer
        let mode = VideoRenderer.outputMode(for: buffer)
        let width = CVPixelBufferGetWidth(buffer) / 4, height = CVPixelBufferGetHeight(buffer) / 4
        let descriptor = MTLTextureDescriptor.texture2DDescriptor(pixelFormat: .rgba16Float, width: width, height: height, mipmapped: false)
        descriptor.usage = [.renderTarget, .shaderRead]
        descriptor.storageMode = .shared
        let texture = renderer.device.makeTexture(descriptor: descriptor)!
        await withCheckedContinuation { (done: CheckedContinuation<Void, Never>) in
            if !renderer.render(buffer, to: texture, completion: { done.resume() }) { done.resume() }
        }
        var mine = [Float16](repeating: 0, count: width * height * 4)
        texture.getBytes(&mine, bytesPerRow: width * 8, from: MTLRegionMake2D(0, 0, width, height), mipmapLevel: 0)
        // Core Image: 同じ色空間（符号化された値のまま）で描く
        let attachmentSpace = CVImageBufferCreateColorSpaceFromAttachments(CVBufferCopyAttachments(buffer, .shouldPropagate)!)?.takeRetainedValue()
        let useAttachment = arguments.contains("--attachment-space")
        let space = useAttachment && mode == .sdr ? attachmentSpace! : mode.colorSpace!
        if useAttachment { print("比較の色空間: \(space.name.map { $0 as String } ?? String(describing: space))") }
        let image = CIImage(cvPixelBuffer: buffer).transformed(by: CGAffineTransform(scaleX: 0.25, y: 0.25))
        var reference = [Float](repeating: 0, count: width * height * 4)
        let context = CIContext(options: [.workingColorSpace: CGColorSpace(name: CGColorSpace.extendedLinearITUR_2020)!])
        context.render(image, toBitmap: &reference, rowBytes: width * 16, bounds: CGRect(x: 0, y: 0, width: width, height: height),
                       format: .RGBAf, colorSpace: space)
        var total = 0.0, maxDiff = 0.0, meanMine = 0.0, meanRef = 0.0
        for y in 0..<height {
            for x in 0..<width {
                // Metal のテクスチャは上から、CIImage は下から並ぶ
                let m = (y * width + x) * 4, r = (y * width + x) * 4
                for c in 0..<3 {
                    let a = Double(mine[m + c]), b = Double(reference[r + c])
                    total += abs(a - b); maxDiff = max(maxDiff, abs(a - b)); meanMine += a; meanRef += b
                }
            }
        }
        let n = Double(width * height * 3)
        print(String(format: "%@ [%@] 平均差 %.4f / 最大差 %.4f / 平均値 自 %.4f 基準 %.4f（0〜1 の符号化値）",
                     file.lastPathComponent, String(describing: mode), total / n, maxDiff, meanMine / n, meanRef / n))
        server.close()
    }
    exit(0)
}

if concat {
    try await verifyConcat(files, work: work)
} else {
    for file in files {
        do { try await verify(file, work: work, cache: cache) } catch { ok(file.lastPathComponent, false, error.localizedDescription) }
    }
}
try? FileManager.default.removeItem(at: work)
print(failures.isEmpty ? "\nすべて合格" : "\n不合格 \(failures.count) 件:\n" + failures.joined(separator: "\n"))
if let jsonPath, let data = try? JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys]) {
    try? data.write(to: URL(fileURLWithPath: jsonPath))
}
exit(failures.isEmpty ? 0 : 1)
