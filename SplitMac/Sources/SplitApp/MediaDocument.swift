@preconcurrency import AVFoundation
import Foundation
import os
import SplitCore
import SplitMedia

/// 読み込んだメディア（1 ファイル、またはフォルダの連続タイムライン）と、その解析結果。
///
/// - 元ファイルの情報・サンプル索引・キーフレームは **常に元ファイル** から取る
/// - プレビュー用の映像だけがプロキシに切り替わる（`previewServer`）
@MainActor
final class MediaDocument {
    struct Part {
        let asset: MediaAsset
        let probed: ProbedMedia
        var index: SampleIndex?
        /// 元ファイルのフレーム供給（停止中の正確な表示・プロキシが無いときのプレビュー）
        var originalServer: FrameServer?
        var proxyURL: URL?
        var proxyProbed: ProbedMedia?
        var proxyIndex: SampleIndex?
        var proxyServer: FrameServer?
        var keyframes: [MediaTime] = []

        var previewServer: FrameServer? { proxyServer ?? originalServer }
        var rotation: Int { probed.info.rotation }
    }

    private(set) var parts: [Part]
    let timeline: Timeline
    let urls: [URL]

    init(parts: [Part]) {
        self.parts = parts
        timeline = Timeline(assets: parts.map(\.asset))
        urls = parts.map(\.asset.url)
    }

    var duration: MediaTime { timeline.duration }
    var isMulti: Bool { parts.count > 1 }
    var firstInfo: MediaInfo? { parts.first?.probed.info }
    var displayName: String {
        guard let first = parts.first else { return "" }
        return parts.count == 1 ? first.asset.name : L10n.tr("%1$@ ほか %2$lld 本", first.asset.name, parts.count - 1)
    }

    /// 全パートのキーフレーム（タイムライン時間、昇順）。
    var keyframes: [MediaTime] {
        parts.enumerated().flatMap { offset, part in part.keyframes.map { $0 + timeline.parts[offset].start } }
    }

    func partIndex(for assetID: UUID) -> Int? { parts.firstIndex { $0.asset.id == assetID } }

    func update(_ index: Int, _ change: (inout Part) -> Void) {
        guard parts.indices.contains(index) else { return }
        change(&parts[index])
    }

    func close() {
        for part in parts {
            part.originalServer?.close()
            part.proxyServer?.close()
        }
    }

    // MARK: - 読み込み

    enum LoadError: Error, LocalizedError {
        case nothingReadable([String])
        var errorDescription: String? {
            switch self {
            case .nothingReadable(let names): L10n.tr("読み込めるファイルがありません: %@", names.joined(separator: ", "))
            }
        }
    }

    /// 情報を調べてタイムラインを作る（索引やプロキシは後から `analyze` で揃える）。
    /// 読めなかったファイル名を skipped に返す。
    static func load(_ urls: [URL]) async throws -> (MediaDocument, skipped: [String]) {
        var parts: [Part] = []
        var skipped: [String] = []
        for url in urls {
            do {
                let probed = try await MediaProbe.probe(url)
                parts.append(Part(asset: MediaAsset(url: url, fingerprint: probed.fingerprint, info: probed.info), probed: probed))
            } catch MediaProbeError.unreadable {
                // AVFoundation で開けない形式は FFmpeg で調べる（プレビューはプロキシ経由）
                if FileManager.default.isReadableFile(atPath: url.path), let info = try? await FFmpegTool.probe(url) {
                    let probed = ProbedMedia(url: url, info: info, asset: nil, video: nil, fingerprint: SourceFingerprint.read(url))
                    parts.append(Part(asset: MediaAsset(url: url, fingerprint: probed.fingerprint, info: info), probed: probed))
                } else {
                    skipped.append(reason(for: url))
                }
            } catch {
                skipped.append(reason(for: url))
            }
        }
        guard !parts.isEmpty else { throw LoadError.nothingReadable(skipped) }
        return (MediaDocument(parts: parts), skipped)
    }

    /// 読めなかった理由（利用者が対処できるように具体的に）。
    static func reason(for url: URL) -> String {
        let name = url.lastPathComponent
        if !FileManager.default.fileExists(atPath: url.path) { return L10n.tr("%@（見つかりません）", name) }
        if !FileManager.default.isReadableFile(atPath: url.path) { return L10n.tr("%@（読み取りの権限がありません）", name) }
        return L10n.tr("%@（壊れているか、対応していない形式です）", name)
    }

    /// サンプル索引（キーフレーム）と元ファイルのフレーム供給を用意する。
    func prepareOriginals() async {
        for offset in parts.indices {
            let probed = parts[offset].probed
            if probed.isAVFoundationReadable, let index = try? await SampleIndex.load(probed) {
                let server = try? FrameServer.make(probed: probed, index: index, label: "original-\(offset)")
                update(offset) {
                    $0.index = index
                    $0.keyframes = index.keyframes
                    $0.originalServer = server
                }
            } else if let keyframes = try? await FFmpegTool.keyframes(probed.url) {
                update(offset) { $0.keyframes = keyframes }
            }
        }
    }

    /// プロキシを使えるようにする（作成済みならすぐ、無ければ作る）。
    func attachProxy(_ offset: Int, url: URL) async {
        guard let probed = try? await MediaProbe.probe(url), let index = try? await SampleIndex.load(probed) else { return }
        let server = try? FrameServer.make(probed: probed, index: index, label: "proxy-\(offset)")
        update(offset) {
            $0.proxyServer?.close()
            $0.proxyURL = url
            $0.proxyProbed = probed
            $0.proxyIndex = index
            $0.proxyServer = server
        }
    }

    func detachProxies() {
        for offset in parts.indices {
            update(offset) {
                $0.proxyServer?.close()
                $0.proxyServer = nil
            }
        }
    }

    /// 再生エンジン用のパート（映像はプレビュー用、音声は元ファイル）。
    func playbackParts(useProxy: Bool) async -> [PlaybackPart] {
        var result: [PlaybackPart] = []
        for (offset, part) in parts.enumerated() {
            let proxy = useProxy && part.proxyServer != nil
            result.append(await PlaybackPart.make(timelineStart: timeline.parts[offset].start, original: part.probed,
                                                  preview: proxy ? part.proxyProbed : nil,
                                                  previewIndex: proxy ? part.proxyIndex : part.index))
        }
        return result
    }

    /// 書き出し用の入力（常に元ファイル）。
    var exportSources: [UUID: ExportEngine.Source] {
        Dictionary(uniqueKeysWithValues: parts.map { ($0.asset.id, ExportEngine.Source(probed: $0.probed, keyframes: $0.keyframes)) })
    }
}

/// フォルダの中の動画を並べる（旧版の「名前順 / 日時順」）。
enum FolderScanner {
    static let videoExtensions: Set<String> = ["mp4", "mov", "m4v", "mkv", "webm", "avi", "mts", "m2ts"]

    enum Order: String, CaseIterable, Identifiable {
        case name = "名前順"
        case date = "日時順"
        var id: String { rawValue }
    }

    static func videos(in folder: URL) -> [URL] {
        let keys: [URLResourceKey] = [.isRegularFileKey, .contentModificationDateKey]
        let urls = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: keys, options: [.skipsHiddenFiles])) ?? []
        return urls.filter { videoExtensions.contains($0.pathExtension.lowercased()) }
    }

    static func sorted(_ urls: [URL], by order: Order) -> [URL] {
        switch order {
        case .name:
            // 数字を数として比べる（clip2 < clip10）
            return urls.sorted { $0.lastPathComponent.localizedStandardCompare($1.lastPathComponent) == .orderedAscending }
        case .date:
            func date(_ url: URL) -> Date { (try? url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast }
            return urls.sorted { (date($0), $0.lastPathComponent) < (date($1), $1.lastPathComponent) }
        }
    }
}
