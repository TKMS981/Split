import Foundation

/// 元ファイルの識別情報。内容が変わればキャッシュのキーも変わる。
public struct SourceFingerprint: Hashable, Sendable, Codable {
    public var path: String
    public var size: Int64
    /// 更新日時（ナノ秒）
    public var modified: Int64
    public var inode: UInt64

    public init(path: String, size: Int64, modified: Int64, inode: UInt64 = 0) {
        self.path = path
        self.size = size
        self.modified = modified
        self.inode = inode
    }

    /// ファイルシステムから読む（無ければ nil）。
    public static func read(_ url: URL) -> SourceFingerprint? {
        var info = stat()
        guard stat(url.path, &info) == 0 else { return nil }
        let modified = Int64(info.st_mtimespec.tv_sec) * 1_000_000_000 + Int64(info.st_mtimespec.tv_nsec)
        return SourceFingerprint(path: url.standardizedFileURL.path, size: Int64(info.st_size),
                                 modified: modified, inode: UInt64(info.st_ino))
    }

    /// キャッシュキーの材料にする文字列。
    public var token: String { "\(path)|\(size)|\(modified)|\(inode)" }
}

/// 色・HDR の種別。
public enum DynamicRange: String, Sendable, Codable, Hashable {
    case sdr, hlg, pq
}

/// メディアの性質（AVFoundation / FFmpeg から調べた値を、依存の無い形で持つ）。
public struct MediaInfo: Hashable, Sendable, Codable {
    public var duration: MediaTime
    public var width: Int
    public var height: Int
    /// 表示時の回転（度）
    public var rotation: Int
    public var frameRate: FrameRate?
    /// 可変フレームレートか（実測の間隔がばらつく）
    public var isVariableFrameRate: Bool
    /// "avc1" / "hvc1" / "apcn" など（FourCC）。音声のみなら空
    public var videoCodec: String
    public var bitDepth: Int
    public var dynamicRange: DynamicRange
    public var audioCodec: String
    public var audioTrackCount: Int
    public var audioSampleRate: Double
    public var audioChannels: Int
    /// コンテナの拡張子（".mp4" など）
    public var containerExtension: String
    /// AVFoundation で開けない（MKV / WebM / AVI 等）。プレビューにはプロキシが必須
    public var requiresTranscodeForPreview: Bool

    public init(duration: MediaTime, width: Int = 0, height: Int = 0, rotation: Int = 0,
                frameRate: FrameRate? = nil, isVariableFrameRate: Bool = false, videoCodec: String = "",
                bitDepth: Int = 8, dynamicRange: DynamicRange = .sdr, audioCodec: String = "",
                audioTrackCount: Int = 0, audioSampleRate: Double = 0, audioChannels: Int = 0,
                containerExtension: String = ".mp4", requiresTranscodeForPreview: Bool = false) {
        self.duration = duration
        self.width = width
        self.height = height
        self.rotation = rotation
        self.frameRate = frameRate
        self.isVariableFrameRate = isVariableFrameRate
        self.videoCodec = videoCodec
        self.bitDepth = bitDepth
        self.dynamicRange = dynamicRange
        self.audioCodec = audioCodec
        self.audioTrackCount = audioTrackCount
        self.audioSampleRate = audioSampleRate
        self.audioChannels = audioChannels
        self.containerExtension = containerExtension
        self.requiresTranscodeForPreview = requiresTranscodeForPreview
    }

    public var hasVideo: Bool { !videoCodec.isEmpty && width > 0 && height > 0 }
    public var hasAudio: Bool { audioTrackCount > 0 }
    public var pixelCount: Int { width * height }

    /// 表示上の大きさ（90/270 度回転なら縦横を入れ替える）。
    public var displaySize: (width: Int, height: Int) {
        rotation % 180 == 0 ? (width, height) : (height, width)
    }

    /// 1 フレームの長さ（不明なら 1/30 秒）。
    public var frameDuration: MediaTime { (frameRate ?? FrameRate(30)).frameDuration }
}

/// 元ファイル 1 本。
public struct MediaAsset: Identifiable, Hashable, Sendable, Codable {
    public var id: UUID
    public var url: URL
    public var fingerprint: SourceFingerprint?
    public var info: MediaInfo

    public init(id: UUID = UUID(), url: URL, fingerprint: SourceFingerprint? = nil, info: MediaInfo) {
        self.id = id
        self.url = url
        self.fingerprint = fingerprint
        self.info = info
    }

    public var name: String { url.lastPathComponent }
    public var stem: String { url.deletingPathExtension().lastPathComponent }
}

/// 元ファイル上の範囲。書き出し・解析はすべてこの単位で行う。
public struct SourceRange: Hashable, Sendable, Codable {
    public var assetID: UUID
    /// 元ファイル内の時刻
    public var range: TimeRange
    /// 連結タイムライン上での開始位置
    public var timelineStart: MediaTime

    public init(assetID: UUID, range: TimeRange, timelineStart: MediaTime) {
        self.assetID = assetID
        self.range = range
        self.timelineStart = timelineStart
    }
}

/// 複数の元ファイルを順に繋いだ 1 本の時間軸（単一ファイルなら 1 パート）。
public struct Timeline: Hashable, Sendable, Codable {
    public struct Part: Hashable, Sendable, Codable {
        public var assetID: UUID
        public var start: MediaTime
        public var duration: MediaTime
        public var end: MediaTime { start + duration }
        public var range: TimeRange { TimeRange(start: start, end: end) }
    }

    public private(set) var parts: [Part]

    public init(assets: [MediaAsset]) {
        var cursor = MediaTime.zero
        parts = []
        for asset in assets where asset.info.duration > .zero {
            parts.append(Part(assetID: asset.id, start: cursor, duration: asset.info.duration))
            cursor += asset.info.duration
        }
    }

    public var duration: MediaTime { parts.last?.end ?? .zero }
    public var isMulti: Bool { parts.count > 1 }

    /// ファイルの切れ目（先頭と末尾は含まない）。
    public var boundaries: [MediaTime] { parts.dropFirst().map(\.start) }

    /// t が属するパートの番号（範囲外は端のパート）。
    public func partIndex(at time: MediaTime) -> Int? {
        guard !parts.isEmpty else { return nil }
        var low = 0, high = parts.count - 1
        while low < high {
            let mid = (low + high) / 2
            if time < parts[mid].end { high = mid } else { low = mid + 1 }
        }
        return low
    }

    /// (パート, パート内の時刻)。
    public func locate(_ time: MediaTime) -> (index: Int, part: Part, local: MediaTime)? {
        guard let index = partIndex(at: time) else { return nil }
        let part = parts[index]
        return (index, part, (time - part.start).clamped(.zero, part.duration))
    }

    /// タイムライン上の範囲を元ファイル単位の区間へ割り戻す。
    /// 1 ファイルに収まれば 1 件、またいでいればファイルごとの複数件。
    public func sourceRanges(for range: TimeRange) -> [SourceRange] {
        guard !range.isEmpty else { return [] }
        var result: [SourceRange] = []
        let epsilon = MediaTime.microseconds(100)
        for part in parts {
            let low = max(range.start, part.start)
            let high = min(range.end, part.end)
            if high - low <= epsilon { continue }
            result.append(SourceRange(assetID: part.assetID,
                                      range: TimeRange(start: low - part.start, end: high - part.start),
                                      timelineStart: low))
        }
        if result.isEmpty, let located = locate(range.start) {
            // 丸め誤差などで 1 件も拾えなかったときはそのパートへ寄せる
            let part = located.part
            result.append(SourceRange(assetID: part.assetID,
                                      range: TimeRange(start: max(.zero, range.start - part.start),
                                                       end: max(.zero, range.end - part.start)),
                                      timelineStart: range.start))
        }
        return result
    }

    /// 元ファイルの時刻を連結タイムラインの時刻へ。
    public func timelineTime(assetID: UUID, local: MediaTime) -> MediaTime? {
        parts.first { $0.assetID == assetID }.map { $0.start + local }
    }
}
