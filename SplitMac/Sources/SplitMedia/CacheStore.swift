import CryptoKit
import Foundation
import os
import SplitCore

/// プロキシ・波形・サンプル索引・シーン・サムネイルのディスクキャッシュを一元管理する。
///
/// - キーは「形式版 + 種別ごとのパラメータ + 元ファイルの識別情報（パス・サイズ・更新日時・inode・
///   先頭と末尾 64KB のハッシュ）」の SHA-256。元ファイルが変われば別のキーになり、古い項目は
///   使われないまま LRU で消える。
/// - 書き込みは一時ファイル → 置き換えの原子的操作。作りかけは残らない。
/// - データ項目はヘッダ（マジック・形式版・長さ・SHA-256）付きで保存し、読むときに検証する。
///   壊れていれば削除して nil を返す（呼び出し側が作り直す）。
/// - LRU は更新日時で管理する（使うたびに更新）。目録ファイルを持たないので目録の破損も起きない。
/// - 開いている文書が使っているキーは `retain` しておけば削除されない。
public final class CacheStore: @unchecked Sendable {
    public enum Kind: String, CaseIterable, Sendable {
        case proxy, waveform, index, scenes, thumbnails

        public var defaultLimit: Int64 {
            switch self {
            case .proxy: 20 << 30
            case .waveform: 512 << 20
            case .index: 512 << 20
            case .scenes: 64 << 20
            case .thumbnails: 2 << 30
            }
        }

        var fileExtension: String {
            switch self {
            case .proxy: "mp4"
            case .waveform: "wave"
            case .index: "sidx"
            case .scenes: "scenes"
            case .thumbnails: "thumbs"
            }
        }

        /// 作り方を変えたら上げる（古い形式のキャッシュは別キーになって使われない）
        var formatVersion: Int {
            switch self {
            case .proxy: 4      // 3: 先頭の空の編集に黒フレームを入れない / 4: HDR の素材は HDR（HEVC Main10）のまま
            case .waveform: 1
            case .index: 1
            case .scenes: 1
            case .thumbnails: 1
            }
        }
    }

    public static let shared: CacheStore = {
        // 上書きは絶対パスだけ（相対パスだとカレントディレクトリ次第で別の場所を消しうる）
        if let override = ProcessInfo.processInfo.environment["SPLIT_CACHE_DIR"], override.hasPrefix("/") {
            return CacheStore(root: URL(fileURLWithPath: override, isDirectory: true).standardizedFileURL)
        }
        let base = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first
            ?? FileManager.default.temporaryDirectory
        return CacheStore(root: base.appendingPathComponent("app.split.Split", isDirectory: true))
    }()

    public let root: URL
    private let lock = OSAllocatedUnfairLock()
    private var limits: [Kind: Int64]
    private var retained: [String: Int] = [:]
    /// 書き込み中の作りかけ（終了時に消す）
    private var activePartials: Set<URL> = []
    private let logger = Logger(subsystem: "app.split", category: "cache")

    public init(root: URL, limits: [Kind: Int64] = [:]) {
        self.root = root
        var resolved: [Kind: Int64] = [:]
        for kind in Kind.allCases { resolved[kind] = limits[kind] ?? kind.defaultLimit }
        self.limits = resolved
        // 他のユーザーから読めない・置けないようにする（SPLIT_CACHE_DIR を共有の場所へ向けた場合も、
        // 映像の中身が見えたり、偽のキャッシュやシンボリックリンクを置かれたりしない）
        let owner: [FileAttributeKey: Any] = [.posixPermissions: 0o700]
        try? FileManager.default.createDirectory(at: root, withIntermediateDirectories: true, attributes: owner)
        try? FileManager.default.setAttributes(owner, ofItemAtPath: root.path)
        for kind in Kind.allCases {
            try? FileManager.default.createDirectory(at: directory(kind), withIntermediateDirectories: true, attributes: owner)
        }
    }

    public func directory(_ kind: Kind) -> URL { root.appendingPathComponent(kind.rawValue, isDirectory: true) }

    public func limit(_ kind: Kind) -> Int64 { lock.withLock { limits[kind] ?? kind.defaultLimit } }

    public func setLimit(_ bytes: Int64, for kind: Kind) {
        lock.withLock { limits[kind] = max(0, bytes) }
        prune(kind)
    }

    // MARK: - キー

    /// 元ファイル群とパラメータからキーを作る。元ファイルが読めなければ nil。
    public func key(_ kind: Kind, sources: [URL], parameters: String = "") -> String? {
        var hasher = SHA256()
        hasher.update(data: Data("\(kind.rawValue)|v\(kind.formatVersion)|\(parameters)".utf8))
        for url in sources {
            guard let fingerprint = SourceFingerprint.read(url) else { return nil }
            hasher.update(data: Data(fingerprint.token.utf8))
            hasher.update(data: Self.contentSample(url))
        }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }

    /// 先頭と末尾 64KB（サイズと更新日時が同じまま中身だけ差し替わった場合に備える）。
    static func contentSample(_ url: URL) -> Data {
        guard let handle = try? FileHandle(forReadingFrom: url) else { return Data() }
        defer { try? handle.close() }
        var data = (try? handle.read(upToCount: 65_536)) ?? Data()
        if let end = try? handle.seekToEnd(), end > 131_072 {
            try? handle.seek(toOffset: end - 65_536)
            data.append((try? handle.read(upToCount: 65_536)) ?? Data())
        }
        return Data(SHA256.hash(data: data))
    }

    public func fileURL(_ kind: Kind, key: String) -> URL {
        directory(kind).appendingPathComponent("\(Self.safeKey(key)).\(kind.fileExtension)")
    }

    /// キーはファイル名の一部になる。`key(_:sources:)` が作る 64 桁の 16 進以外（`../` や `/` を含むもの等）は
    /// そのまま使わず SHA-256 にして、キャッシュのフォルダの外を指せないようにする。
    static func safeKey(_ key: String) -> String {
        if isValidKey(key) { return key }
        return SHA256.hash(data: Data(key.utf8)).map { String(format: "%02x", $0) }.joined()
    }

    static func isValidKey(_ key: String) -> Bool {
        key.utf8.count == 64 && key.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }

    // MARK: - 使用中の印

    public func retain(_ key: String) {
        let key = Self.safeKey(key)
        lock.withLock { retained[key, default: 0] += 1 }
    }

    public func release(_ key: String) {
        let key = Self.safeKey(key)
        lock.withLock {
            guard let count = retained[key] else { return }
            if count <= 1 { retained.removeValue(forKey: key) } else { retained[key] = count - 1 }
        }
    }

    private func isRetained(_ url: URL) -> Bool {
        let key = url.deletingPathExtension().lastPathComponent
        return lock.withLock { retained[key] != nil }
    }

    // MARK: - データ項目（ヘッダ + 検証付き）

    private static let magic = Data("SPLC".utf8)

    public func readData(_ kind: Kind, key: String) -> Data? {
        let url = fileURL(kind, key: key)
        guard let raw = try? Data(contentsOf: url, options: .mappedIfSafe) else { return nil }
        guard let payload = Self.unwrap(raw, version: kind.formatVersion) else {
            logger.warning("壊れたキャッシュを削除します: \(url.lastPathComponent, privacy: .public)")
            try? FileManager.default.removeItem(at: url)
            return nil
        }
        touch(url)
        return payload
    }

    public func writeData(_ data: Data, _ kind: Kind, key: String) throws {
        let url = fileURL(kind, key: key)
        try Self.wrap(data, version: kind.formatVersion).write(to: url, options: .atomic)
        prune(kind)
    }

    static func wrap(_ payload: Data, version: Int) -> Data {
        var data = magic
        var header = [UInt32(version), UInt32(truncatingIfNeeded: payload.count >> 32), UInt32(truncatingIfNeeded: payload.count)]
        header.withUnsafeMutableBytes { data.append(contentsOf: $0) }
        data.append(Data(SHA256.hash(data: payload)))
        data.append(payload)
        return data
    }

    static func unwrap(_ data: Data, version: Int) -> Data? {
        let headerSize = 4 + 12 + 32
        guard data.count >= headerSize, data.prefix(4) == magic else { return nil }
        let words: [UInt32] = data.withUnsafeBytes { raw in
            (0..<3).map { raw.loadUnaligned(fromByteOffset: 4 + $0 * 4, as: UInt32.self) }
        }
        guard Int(words[0]) == version else { return nil }
        let length = Int(words[1]) << 32 | Int(words[2])
        guard data.count == headerSize + length else { return nil }
        let digest = data.subdata(in: (data.startIndex + 16)..<(data.startIndex + 48))
        let payload = data.subdata(in: (data.startIndex + headerSize)..<data.endIndex)
        guard Data(SHA256.hash(data: payload)) == digest else { return nil }
        return payload
    }

    // MARK: - ファイル項目（プロキシなど大きなもの）

    /// 完成済みのファイル（無ければ nil）。使ったら LRU の順位を上げる。
    public func existingFile(_ kind: Kind, key: String) -> URL? {
        let url = fileURL(kind, key: key)
        guard FileManager.default.fileExists(atPath: url.path) else { return nil }
        touch(url)
        return url
    }

    /// 作りかけを書く一時ファイルの場所（完成したら `commit`）。
    public func partialFile(_ kind: Kind, key: String) -> URL {
        let url = directory(kind).appendingPathComponent("\(Self.safeKey(key)).partial-\(UUID().uuidString.prefix(8)).\(kind.fileExtension)")
        lock.withLock { _ = activePartials.insert(url) }
        return url
    }

    /// 作りかけを使い終えた（完成・中止）。
    public func finishPartial(_ url: URL) {
        lock.withLock { _ = activePartials.remove(url) }
        removePartialFiles(url)
    }

    /// アプリの終了時に、書き込み中の作りかけをすべて消す（AVFoundation の一時ファイル .sb-* も含む）。
    public func discardActivePartials() {
        let urls = lock.withLock { () -> Set<URL> in
            defer { activePartials.removeAll() }
            return activePartials
        }
        urls.forEach(removePartialFiles)
    }

    private func removePartialFiles(_ url: URL) {
        try? FileManager.default.removeItem(at: url)
        let directory = url.deletingLastPathComponent()
        let prefix = url.lastPathComponent
        for name in (try? FileManager.default.contentsOfDirectory(atPath: directory.path)) ?? [] where name.hasPrefix(prefix) {
            try? FileManager.default.removeItem(at: directory.appendingPathComponent(name))
        }
    }

    /// 一時ファイルを完成品として置き換える。
    @discardableResult
    public func commit(_ partial: URL, _ kind: Kind, key: String) throws -> URL {
        let url = fileURL(kind, key: key)
        if FileManager.default.fileExists(atPath: url.path) {
            _ = try FileManager.default.replaceItemAt(url, withItemAt: partial)
        } else {
            try FileManager.default.moveItem(at: partial, to: url)
        }
        touch(url)
        lock.withLock { _ = activePartials.remove(partial) }
        prune(kind)
        return url
    }

    // MARK: - 削除

    public func remove(_ kind: Kind, key: String) {
        try? FileManager.default.removeItem(at: fileURL(kind, key: key))
    }

    /// 種別ごと（nil なら全部）消す。使用中の項目は残す。
    public func removeAll(_ kind: Kind? = nil) {
        for item in kind.map({ [$0] }) ?? Kind.allCases {
            for entry in entries(item) where !isRetained(entry.url) {
                try? FileManager.default.removeItem(at: entry.url)
            }
        }
    }

    /// 強制終了などで残った作りかけを消す（起動時に呼ぶ）。age より新しいものは書き込み中かもしれないので残す。
    @discardableResult
    public func removeStalePartials(olderThan age: TimeInterval = 600) -> Int {
        var removed = 0
        let limit = Date().addingTimeInterval(-age)
        for kind in Kind.allCases {
            for entry in entries(kind) where entry.url.lastPathComponent.contains(".partial-") && entry.modified < limit {
                if (try? FileManager.default.removeItem(at: entry.url)) != nil { removed += 1 }
            }
        }
        return removed
    }

    public func usage(_ kind: Kind) -> Int64 { entries(kind).reduce(0) { $0 + $1.size } }

    /// 上限を超えていたら、使われていない順に消す。作りかけ（1 日以上前のもの）も掃除する。
    public func prune(_ kind: Kind) {
        let budget = limit(kind)
        var all = entries(kind)
        let stale = Date().addingTimeInterval(-86_400)
        for entry in all where entry.url.lastPathComponent.contains(".partial-") && entry.modified < stale {
            try? FileManager.default.removeItem(at: entry.url)
        }
        all.removeAll { $0.url.lastPathComponent.contains(".partial-") }
        var total = all.reduce(0) { $0 + $1.size }
        guard total > budget else { return }
        for entry in all.sorted(by: { $0.modified < $1.modified }) {
            if total <= budget { break }
            if isRetained(entry.url) { continue }
            if (try? FileManager.default.removeItem(at: entry.url)) != nil { total -= entry.size }
        }
    }

    private struct Entry { let url: URL; let size: Int64; let modified: Date }

    private func entries(_ kind: Kind) -> [Entry] {
        let keys: [URLResourceKey] = [.fileSizeKey, .contentModificationDateKey, .isRegularFileKey]
        guard let urls = try? FileManager.default.contentsOfDirectory(at: directory(kind), includingPropertiesForKeys: keys) else {
            return []
        }
        return urls.compactMap { url in
            guard let values = try? url.resourceValues(forKeys: Set(keys)), values.isRegularFile == true else { return nil }
            return Entry(url: url, size: Int64(values.fileSize ?? 0), modified: values.contentModificationDate ?? .distantPast)
        }
    }

    private func touch(_ url: URL) {
        try? FileManager.default.setAttributes([.modificationDate: Date()], ofItemAtPath: url.path)
    }
}
