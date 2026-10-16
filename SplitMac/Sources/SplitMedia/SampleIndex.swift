@preconcurrency import AVFoundation
import CoreMedia
import Foundation
import SplitCore

/// 映像トラックのサンプルテーブル（デコード順の配列）。
///
/// 映像をデコードせずに、各サンプルの表示時刻・デコード時刻・長さ・キーフレームか・
/// ファイル内の格納位置を持つ。キーフレーム吸着、無劣化判定、ランダムアクセス
/// （どのサンプルから何枚デコードすれば目的のフレームが出るか）に使う。
/// 時刻はメディア時間（編集リスト適用前）。トラック時間へは `mapping` で変換する。
public struct SampleIndex: Sendable {
    public let mapping: TimeMapping
    /// デコード順
    public let pts: [Int64]
    public let dts: [Int64]
    public let durations: [Int64]
    public let offsets: [Int64]
    public let sizes: [Int32]
    public let isSync: [Bool]
    /// 各サンプルの格納先（urls への番号）
    public let urlIndices: [UInt16]
    public let urls: [URL]

    /// 表示順に並べたデコード順の番号
    public let presentationOrder: [Int32]
    /// キーフレームの表示時刻（メディア時間、昇順）とそのデコード順の番号
    let syncPTS: [Int64]
    let syncDecodeIndex: [Int32]

    public var count: Int { pts.count }

    init(mapping: TimeMapping, pts: [Int64], dts: [Int64], durations: [Int64], offsets: [Int64], sizes: [Int32],
         isSync: [Bool], urlIndices: [UInt16], urls: [URL]) {
        self.mapping = mapping
        self.pts = pts
        self.dts = dts
        self.durations = durations
        self.offsets = offsets
        self.sizes = sizes
        self.isSync = isSync
        self.urlIndices = urlIndices
        self.urls = urls
        presentationOrder = pts.indices.sorted { pts[$0] < pts[$1] || (pts[$0] == pts[$1] && $0 < $1) }.map { Int32($0) }
        var syncs: [(Int64, Int32)] = []
        for index in pts.indices where isSync[index] { syncs.append((pts[index], Int32(index))) }
        syncs.sort { $0.0 < $1.0 }
        syncPTS = syncs.map(\.0)
        syncDecodeIndex = syncs.map(\.1)
    }

    // MARK: - 参照

    /// キーフレームの表示時刻（トラック時間、昇順）。
    public var keyframes: [MediaTime] {
        syncPTS.map { mapping.toTrack(MediaTime(flicks: $0)) }
    }

    /// サンプルの表示時刻（トラック時間）。
    public func presentationTime(ofSample index: Int) -> MediaTime { mapping.toTrack(MediaTime(flicks: pts[index])) }

    /// 最初に表示されるフレームの時刻（トラック時間）。0 より後ろから始まる素材がある（DJI は 0.01 秒）。
    public var firstFrameTime: MediaTime? {
        presentationOrder.first.map { presentationTime(ofSample: Int($0)) }
    }

    /// 表示順で並べたフレームの表示時刻（トラック時間）。
    public var frameTimes: [MediaTime] { presentationOrder.map { presentationTime(ofSample: Int($0)) } }

    /// トラック時間 t に表示されているサンプル（表示時刻が t 以下で最大のもの）のデコード順の番号。
    public func sampleIndex(at time: MediaTime) -> Int? {
        guard !pts.isEmpty else { return nil }
        let media = mapping.toMedia(time).flicks
        var low = 0, high = presentationOrder.count
        while low < high {
            let mid = (low + high) / 2
            if pts[Int(presentationOrder[mid])] <= media { low = mid + 1 } else { high = mid }
        }
        return Int(presentationOrder[max(0, low - 1)])
    }

    /// 表示順で delta だけ隣のサンプル（コマ送り用）。
    public func neighbor(of sample: Int, by delta: Int) -> Int? {
        guard let position = presentationOrder.firstIndex(of: Int32(sample)) else { return nil }
        let target = position + delta
        guard presentationOrder.indices.contains(target) else { return nil }
        return Int(presentationOrder[target])
    }

    /// sample を表示するためにデコードを始めるべきキーフレーム（デコード順の番号）。
    ///
    /// 表示時刻が目的以下で最後のキーフレームから始める。オープン GOP の先行ピクチャ
    /// （キーフレームより前に表示されるが後にデコードされる）が目的のときも、
    /// 1 つ前のキーフレームから始まるので参照が揃う。
    public func syncSample(for sample: Int) -> Int {
        let target = pts[sample]
        var low = 0, high = syncPTS.count
        while low < high {
            let mid = (low + high) / 2
            if syncPTS[mid] <= target { low = mid + 1 } else { high = mid }
        }
        var position = low - 1
        // デコード順で目的より後ろのキーフレームは使えない
        while position >= 0 && Int(syncDecodeIndex[position]) > sample { position -= 1 }
        return position >= 0 ? Int(syncDecodeIndex[position]) : 0
    }

    /// 実測のフレーム間隔がばらつくか（可変フレームレート）。
    public var isVariableFrameRate: Bool {
        guard presentationOrder.count > 2 else { return false }
        var gaps: [Int64] = []
        gaps.reserveCapacity(presentationOrder.count)
        for (a, b) in zip(presentationOrder, presentationOrder.dropFirst()) {
            gaps.append(pts[Int(b)] - pts[Int(a)])
        }
        gaps.sort()
        let median = gaps[gaps.count / 2]
        guard median > 0 else { return false }
        return Double(gaps.last! - gaps.first!) > Double(median) * 0.1
    }

    // MARK: - 作成

    /// AVSampleCursor でサンプルテーブルを 1 回だけ走査して作る。使えない素材なら nil。
    public static func build(asset: AVURLAsset, video: VideoTrackInfo) async throws -> SampleIndex? {
        guard video.canProvideSampleCursors, video.mapping.isSimple else { return nil }
        guard let track = try await asset.loadTrack(withTrackID: video.trackID) else { return nil }
        return try scan(track: track, mapping: video.mapping)
    }

    static func scan(track: AVAssetTrack, mapping: TimeMapping) throws -> SampleIndex? {
        guard let cursor = track.makeSampleCursorAtFirstSampleInDecodeOrder() else { return nil }
        var pts: [Int64] = [], dts: [Int64] = [], durations: [Int64] = []
        var offsets: [Int64] = [], sizes: [Int32] = [], sync: [Bool] = [], urlIndices: [UInt16] = []
        var urls: [URL] = []
        var urlLookup: [URL: UInt16] = [:]
        var lastURL: URL?
        var lastURLIndex: UInt16 = 0
        repeat {
            try Task.checkCancellation()
            let range = cursor.currentSampleStorageRange
            guard range.offset >= 0, range.length > 0, let url = cursor.currentChunkStorageURL else { return nil }
            if url != lastURL {
                if let known = urlLookup[url] { lastURLIndex = known } else {
                    lastURLIndex = UInt16(urls.count)
                    urls.append(url)
                    urlLookup[url] = lastURLIndex
                }
                lastURL = url
            }
            let presentation = cursor.presentationTimeStamp
            let decode = cursor.decodeTimeStamp
            pts.append(MediaTime(presentation).flicks)
            dts.append(decode.isValid ? MediaTime(decode).flicks : MediaTime(presentation).flicks)
            durations.append(MediaTime(cursor.currentSampleDuration).flicks)
            offsets.append(range.offset)
            sizes.append(Int32(clamping: range.length))
            sync.append(cursor.currentSampleSyncInfo.sampleIsFullSync.boolValue)
            urlIndices.append(lastURLIndex)
        } while cursor.stepInDecodeOrder(byCount: 1) == 1
        guard !pts.isEmpty else { return nil }
        // 先頭はキーフレームのはず。sync 情報が無い（全サンプルが sync）素材もそのまま扱える
        return SampleIndex(mapping: mapping, pts: pts, dts: dts, durations: durations, offsets: offsets,
                           sizes: sizes, isSync: sync, urlIndices: urlIndices, urls: urls)
    }

    // MARK: - キャッシュ用の直列化

    static let magic: UInt32 = 0x5844_4953 // "SIDX"
    static let version: UInt32 = 1

    public func serialized() -> Data {
        var data = Data()
        func append<T>(_ value: T) { withUnsafeBytes(of: value) { data.append(contentsOf: $0) } }
        func appendArray<T>(_ values: [T]) { values.withUnsafeBytes { data.append(contentsOf: $0) } }
        append(Self.magic)
        append(Self.version)
        append(UInt64(count))
        append(mapping.mediaStart.flicks)
        append(mapping.trackStart.flicks)
        append(mapping.duration.flicks)
        let urlBlob = (try? JSONSerialization.data(withJSONObject: urls.map(\.path))) ?? Data("[]".utf8)
        append(UInt64(urlBlob.count))
        data.append(urlBlob)
        appendArray(pts); appendArray(dts); appendArray(durations); appendArray(offsets)
        appendArray(sizes)
        appendArray(isSync.map { $0 ? UInt8(1) : 0 })
        appendArray(urlIndices)
        return data
    }

    public static func deserialize(_ data: Data) -> SampleIndex? {
        var cursor = 0
        func read<T>(_ type: T.Type) -> T? {
            let size = MemoryLayout<T>.size
            guard cursor + size <= data.count else { return nil }
            defer { cursor += size }
            return data.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: cursor, as: T.self) }
        }
        func readArray<T>(_ type: T.Type, count: Int) -> [T]? {
            let size = MemoryLayout<T>.stride * count
            guard count >= 0, cursor + size <= data.count else { return nil }
            defer { cursor += size }
            return data.withUnsafeBytes { raw in
                (0..<count).map { raw.loadUnaligned(fromByteOffset: cursor + $0 * MemoryLayout<T>.stride, as: T.self) }
            }
        }
        guard read(UInt32.self) == magic, read(UInt32.self) == version,
              let count64 = read(UInt64.self), count64 < 50_000_000,
              let mediaStart = read(Int64.self), let trackStart = read(Int64.self), let duration = read(Int64.self),
              let blobSize = read(UInt64.self), cursor + Int(blobSize) <= data.count else { return nil }
        let count = Int(count64)
        let blob = data.subdata(in: cursor..<(cursor + Int(blobSize)))
        cursor += Int(blobSize)
        guard let paths = (try? JSONSerialization.jsonObject(with: blob)) as? [String],
              let pts = readArray(Int64.self, count: count), let dts = readArray(Int64.self, count: count),
              let durations = readArray(Int64.self, count: count), let offsets = readArray(Int64.self, count: count),
              let sizes = readArray(Int32.self, count: count), let sync = readArray(UInt8.self, count: count),
              let urlIndices = readArray(UInt16.self, count: count), cursor == data.count,
              urlIndices.allSatisfy({ Int($0) < paths.count }) else { return nil }
        return SampleIndex(mapping: TimeMapping(mediaStart: MediaTime(flicks: mediaStart), trackStart: MediaTime(flicks: trackStart),
                                                duration: MediaTime(flicks: duration), isSimple: true),
                           pts: pts, dts: dts, durations: durations, offsets: offsets, sizes: sizes,
                           isSync: sync.map { $0 != 0 }, urlIndices: urlIndices, urls: paths.map { URL(fileURLWithPath: $0) })
    }
}

public extension SampleIndex {
    /// キャッシュがあればそれを、無ければ走査して保存する。サンプル直読みできない素材は nil。
    static func load(_ probed: ProbedMedia, cache: CacheStore = .shared) async throws -> SampleIndex? {
        guard let asset = probed.asset, let video = probed.video else { return nil }
        let key = cache.key(.index, sources: [probed.url], parameters: "track=\(video.trackID)")
        if let key, let data = cache.readData(.index, key: key), let cached = SampleIndex.deserialize(data),
           cached.mapping.mediaStart == video.mapping.mediaStart, cached.mapping.trackStart == video.mapping.trackStart {
            return cached
        }
        guard let index = try await build(asset: asset, video: video) else { return nil }
        if let key { try? cache.writeData(index.serialized(), .index, key: key) }
        return index
    }
}
