import Foundation
import SplitCore

/// FFmpeg を使う書き出し（AVFoundation で扱えない入力・出力のときだけ）。
enum FFmpegExport {
    /// AVFoundation が作った中間ファイル（MOV / WAV）を目的の形式へ変換する。
    static func convert(_ source: URL, to destination: URL, settings: ExportSettings, passthrough: Bool, duration: MediaTime,
                        progress: @escaping @Sendable (Double) -> Void) async throws {
        var arguments = ["-y"] + FFmpegTool.inputArguments(source)
        switch destination.pathExtension.lowercased() {
        case "mp3":
            arguments += ["-vn", "-c:a", "libmp3lame", "-q:a", "2"]
        case "webm":
            arguments += ["-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-row-mt", "1"]
            arguments += settings.audioMode == .videoOnly ? ["-an"] : ["-c:a", "libopus", "-b:a", "128k"]
        default:
            // MKV: 中間ファイルの中身（無劣化なら元のまま、再エンコードならその結果）を入れ替えるだけ
            arguments += ["-map", "0", "-c", "copy"]
        }
        arguments.append(FFmpegTool.fileArgument(destination))
        try await FFmpegTool.run(arguments, duration: duration, progress: progress)
    }

    /// AVFoundation で開けない入力（MKV / WebM / AVI 等）からの書き出し。
    /// 区間ごとに切り出し、複数なら concat demuxer で繋ぐ（無劣化コピーの区間はキーフレーム開始が前提）。
    static func run(_ decision: OutputDecision, sources: [UUID: ExportEngine.Source], settings: ExportSettings,
                    progress: @escaping @Sendable (Double) -> Void) async throws -> String {
        let destination = decision.output.destination
        let passthrough = decision.method.isPassthrough
        let segments = decision.segments
        let total = segments.reduce(MediaTime.zero) { $0 + $1.actualRange.duration }
        func cutArguments(_ segment: SegmentDecision, output: URL) -> [String] {
            guard let source = sources[segment.source.assetID] else { return [] }
            var arguments = ["-y", "-ss", String(format: "%.6f", segment.actualRange.start.seconds)]
                + FFmpegTool.inputArguments(source.probed.url)
                + ["-t", String(format: "%.6f", segment.actualRange.duration.seconds), "-map", "0:v:0?"]
            if settings.audioMode == .videoOnly { arguments += ["-an"] } else { arguments += ["-map", "0:a?"] }
            arguments += ["-sn", "-dn"]
            if settings.audioMode.isAudioOnly {
                arguments = ["-y", "-ss", String(format: "%.6f", segment.actualRange.start.seconds)]
                    + FFmpegTool.inputArguments(source.probed.url)
                    + ["-t", String(format: "%.6f", segment.actualRange.duration.seconds), "-vn", "-map", "0:a:0?"]
                switch settings.audioMode {
                case .audioMP3: arguments += ["-c:a", "libmp3lame", "-q:a", "2"]
                case .audioWAV: arguments += ["-c:a", "pcm_s16le"]
                default: arguments += ["-c:a", "aac", "-b:a", "192k"]
                }
            } else if passthrough {
                arguments += ["-c", "copy", "-avoid_negative_ts", "make_zero"]
            } else {
                var filters: [String] = []
                if settings.hasCrop, let rect = settings.crop?.pixelRect(frameWidth: source.probed.info.width, frameHeight: source.probed.info.height) {
                    filters.append("crop=\(rect.width):\(rect.height):\(rect.x):\(rect.y)")
                }
                if settings.isGIF {
                    filters.append("fps=\(ExportEngine.gifFrameRate),scale=w=min(480\\,iw):h=-2:flags=lanczos,split[s0][s1];[s0]palettegen=stats_mode=diff[p];[s1][p]paletteuse=dither=bayer:bayer_scale=5")
                } else if let height = settings.videoPreset.targetHeight {
                    filters.append("scale=w=-2:h=min(\(height)\\,ih)")
                }
                if !filters.isEmpty { arguments += ["-vf", filters.joined(separator: ",")] }
                if settings.isGIF {
                    arguments += ["-an", "-loop", "0"]
                } else if output.pathExtension.lowercased() == "webm" {
                    arguments += ["-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-c:a", "libopus", "-b:a", "128k"]
                } else {
                    let encoder = settings.codec == .hevc ? "hevc_videotoolbox" : "h264_videotoolbox"
                    arguments += ["-c:v", settings.encoder == .hardware ? encoder : (settings.codec == .hevc ? "libx265" : "libx264"),
                                  "-b:v", "10M", "-c:a", "aac", "-b:a", "192k"]
                }
            }
            if ["mp4", "mov", "m4v"].contains(output.pathExtension.lowercased()) { arguments += ["-movflags", "+faststart"] }
            arguments.append(FFmpegTool.fileArgument(output))
            return arguments
        }

        if segments.count == 1 {
            try await FFmpegTool.run(cutArguments(segments[0], output: destination), duration: total, progress: progress)
            return passthrough ? "" : "FFmpeg"
        }
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent("split-join-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        var pieces: [URL] = []
        var done = MediaTime.zero
        for (offset, segment) in segments.enumerated() {
            let piece = directory.appendingPathComponent(String(format: "seg_%04d.%@", offset, destination.pathExtension))
            let base = done
            try await FFmpegTool.run(cutArguments(segment, output: piece), duration: segment.actualRange.duration) { fraction in
                progress(min(0.95, (base.seconds + fraction * segment.actualRange.duration.seconds) / max(0.001, total.seconds)))
            }
            pieces.append(piece)
            done += segment.actualRange.duration
        }
        let list = directory.appendingPathComponent("segments.txt")
        // 一覧の各行は自分で作った一時ファイル（seg_0000.拡張子）だけ。引用符と改行を含めない
        let text = try pieces.map { "file '\(try Self.concatQuoted($0.path))'" }.joined(separator: "\n")
        try text.write(to: list, atomically: true, encoding: .utf8)
        try await FFmpegTool.run(["-y", "-f", "concat", "-safe", "0"] + FFmpegTool.inputArguments(list)
                                 + ["-c", "copy", FFmpegTool.fileArgument(destination)], duration: total)
        return passthrough ? "" : "FFmpeg"
    }

    /// concat demuxer の一覧に書くパス（単引用符の中身）。`'` は閉じて \' で入れる。
    /// 改行は 1 行 1 指示の一覧では書けない（別の指示を差し込めてしまう）ので拒む。
    static func concatQuoted(_ path: String) throws -> String {
        guard !path.contains(where: { $0.isNewline }) else {
            throw FFmpegTool.Failure.failed(-1, L10n.tr("一時ファイルのパスに改行が含まれています"))
        }
        return path.replacingOccurrences(of: "'", with: "'\\''")
    }
}
