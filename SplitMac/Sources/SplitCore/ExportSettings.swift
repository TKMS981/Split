import Foundation

/// 書き出しの条件。
public struct ExportSettings: Hashable, Sendable, Codable {
    public enum Container: String, CaseIterable, Sendable, Codable {
        case sameAsSource = "元と同じ"
        case mp4 = ".mp4"
        case mov = ".mov"
        case mkv = ".mkv"
        case webm = ".webm"
    }

    public enum AudioMode: String, CaseIterable, Sendable, Codable {
        case both = "映像＋音声（標準）"
        case videoOnly = "映像のみ（無音）"
        case audioMP3 = "音声のみ（MP3）"
        case audioAAC = "音声のみ（AAC）"
        case audioWAV = "音声のみ（WAV）"

        public var isAudioOnly: Bool { [.audioMP3, .audioAAC, .audioWAV].contains(self) }

        public var audioOnlyExtension: String? {
            switch self {
            case .audioMP3: ".mp3"
            case .audioAAC: ".m4a"
            case .audioWAV: ".wav"
            default: nil
            }
        }
    }

    public enum VideoPreset: String, CaseIterable, Sendable, Codable {
        case original = "元の解像度"
        case p720 = "720p (HD)"
        case p480 = "480p (SD)"
        case gif = "GIF アニメ"

        public var targetHeight: Int? {
            switch self {
            case .p720: 720
            case .p480: 480
            default: nil
            }
        }
    }

    /// 無劣化指定で、開始がキーフレームに乗っていないときの扱い。
    public enum CutAccuracy: String, CaseIterable, Sendable, Codable {
        /// 直前のキーフレームから無劣化で切る（旧版と同じ出力。開始が少し早まる）
        case roundToKeyframe = "キーフレームに丸めて無劣化"
        /// 指定位置どおりに切る（キーフレーム外なら再エンコード）
        case exact = "正確さ優先（必要なら再エンコード）"
    }

    public enum VideoCodec: String, CaseIterable, Sendable, Codable {
        case h264 = "H.264"
        case hevc = "HEVC (H.265)"
    }

    public enum EncoderPreference: String, CaseIterable, Sendable, Codable {
        case hardware = "自動（ハードウェア）"
        case software = "ソフトウェア"
    }

    /// 割合（0.0〜1.0）で持つ切り抜き範囲。解像度に依存しない。
    public struct CropRatio: Hashable, Sendable, Codable {
        public var x: Double, y: Double, width: Double, height: Double
        public init(x: Double, y: Double, width: Double, height: Double) {
            self.x = x; self.y = y; self.width = width; self.height = height
        }

        /// 実ピクセルの矩形（幅・高さ・位置を偶数へ丸めて枠内へ収める）。全面なら nil。
        public func pixelRect(frameWidth: Int, frameHeight: Int) -> PixelRect? {
            guard frameWidth > 0, frameHeight > 0 else { return nil }
            func even(_ value: Double) -> Int { Int(value.rounded()) / 2 * 2 }
            var px = even(x * Double(frameWidth))
            var py = even(y * Double(frameHeight))
            var pw = even(width * Double(frameWidth))
            var ph = even(height * Double(frameHeight))
            px = max(0, min(px, max(0, frameWidth - 2)))
            py = max(0, min(py, max(0, frameHeight - 2)))
            pw = max(2, min(pw, frameWidth - px))
            ph = max(2, min(ph, frameHeight - py))
            if pw >= frameWidth && ph >= frameHeight { return nil }
            return PixelRect(x: px, y: py, width: pw, height: ph)
        }
    }

    public struct PixelRect: Hashable, Sendable, Codable {
        public var x: Int, y: Int, width: Int, height: Int
        public var describe: String { "\(width)x\(height) (x=\(x), y=\(y))" }
    }

    public var streamCopy = true
    public var cutAccuracy = CutAccuracy.roundToKeyframe
    public var container = Container.sameAsSource
    public var audioMode = AudioMode.both
    public var videoPreset = VideoPreset.original
    public var crop: CropRatio?
    public var codec = VideoCodec.h264
    public var encoder = EncoderPreference.hardware
    public var mergeClips = false
    public var nameTemplate = NameTemplate.defaultTemplate
    public var overwrite = false

    public init() {}

    // MARK: - 判定

    public var isGIF: Bool { videoPreset == .gif }
    public var hasCrop: Bool { crop != nil && !audioMode.isAudioOnly }

    /// 再エンコードが必要になる理由（無ければ nil）。
    public var reencodeReason: String? {
        if audioMode.isAudioOnly { return L10n.tr(audioMode == .audioWAV ? "WAV への変換" : "音声の変換") }
        if isGIF { return L10n.tr("GIF への変換") }
        if videoPreset.targetHeight != nil { return L10n.tr("解像度の変更") }
        if hasCrop { return L10n.tr("クロップ") }
        return nil
    }

    public var requiresReencode: Bool { reencodeReason != nil }
    public var effectiveStreamCopy: Bool { streamCopy && !requiresReencode }

    /// 出力の拡張子。
    public func outputExtension(sourceExtension: String) -> String {
        if let ext = audioMode.audioOnlyExtension { return ext }
        if isGIF { return ".gif" }
        if container != .sameAsSource { return container.rawValue }
        let ext = sourceExtension.lowercased()
        if ext.isEmpty { return ".mp4" }
        return ext.hasPrefix(".") ? ext : "." + ext
    }

    /// 再エンコード後の映像の大きさ。
    public func outputSize(frameWidth: Int, frameHeight: Int) -> (width: Int, height: Int) {
        var width = frameWidth, height = frameHeight
        if hasCrop, let rect = crop?.pixelRect(frameWidth: frameWidth, frameHeight: frameHeight) {
            width = rect.width; height = rect.height
        }
        if isGIF, width > 480 {
            height = max(2, height * 480 / width / 2 * 2)
            width = 480
        } else if let target = videoPreset.targetHeight, target < height, height > 0 {
            width = max(2, width * target / height / 2 * 2)
            height = target
        }
        return (width, height)
    }

    /// 状態表示用の短い説明。
    public var summary: String {
        if audioMode.isAudioOnly {
            return L10n.tr("%@ で音声を抽出", String((audioMode.audioOnlyExtension ?? "").dropFirst().uppercased()))
        }
        var parts = [L10n.tr(effectiveStreamCopy ? "無劣化コピー" : "再エンコード")]
        if isGIF { parts.append("GIF") } else if let height = videoPreset.targetHeight { parts.append("\(height)p") }
        if hasCrop { parts.append(L10n.tr("クロップ")) }
        if audioMode == .videoOnly { parts.append(L10n.tr("音声なし")) }
        return parts.joined(separator: " / ")
    }
}
