import Foundation
import os
import SplitCore

/// FFmpeg の限定的な利用。
///
/// AVFoundation で扱えないものだけに使う:
/// - 入力: MKV / WebM / AVI など AVFoundation が開けない形式（プレビュー用プロキシ・解析・書き出し）
/// - 出力: MP3 / WebM(VP9) / MKV
/// `Process` で直接起動する（シェル・Python は介さない）。見つからなければ該当機能だけが使えない。
public enum FFmpegTool {
    public enum Failure: Error, LocalizedError {
        case notFound
        case failed(Int32, String)
        case stalled

        public var errorDescription: String? {
            switch self {
            case .notFound: L10n.tr("ffmpeg が見つかりません（この形式の処理には ffmpeg が必要です）")
            case .failed(let code, let message): L10n.tr("ffmpeg が失敗しました (code %@): %@", String(code), message)
            case .stalled: L10n.tr("ffmpeg が応答しなくなったため中止しました")
            }
        }
    }

    private static let logger = Logger(subsystem: "app.split", category: "ffmpeg")

    /// 実行ファイルを探す（SPLIT_FFMPEG → アプリ同梱 → Homebrew → /usr/local → PATH）。
    /// 絶対パスの通常ファイルだけを候補にする（PATH の `.` や相対パスでカレントディレクトリの偽物を拾わない）。
    public static func locate(_ name: String = "ffmpeg") -> URL? {
        guard name == "ffmpeg" || name == "ffprobe" else { return nil }
        let environment = ProcessInfo.processInfo.environment
        let override = name == "ffmpeg" ? environment["SPLIT_FFMPEG"] : environment["SPLIT_FFPROBE"]
        var candidates: [String] = []
        if let override, !override.isEmpty { candidates.append(override) }
        if let bundled = Bundle.main.resourceURL?.appendingPathComponent("bin/\(name)").path { candidates.append(bundled) }
        candidates += ["/opt/homebrew/bin/\(name)", "/usr/local/bin/\(name)"]
        for directory in (environment["PATH"] ?? "").split(separator: ":") { candidates.append("\(directory)/\(name)") }
        return candidates.lazy
            .filter { $0.hasPrefix("/") }
            .map { URL(fileURLWithPath: $0).standardizedFileURL }
            .first { url in
                var isDirectory: ObjCBool = false
                return FileManager.default.fileExists(atPath: url.path, isDirectory: &isDirectory) && !isDirectory.boolValue
                    && FileManager.default.isExecutableFile(atPath: url.path)
            }
    }

    /// ffmpeg / ffprobe へ渡すファイルの引数。`file:` を付けて、名前が `-` で始まる・`http:` などの
    /// プロトコル名に見える・`|` を含むといった場合にもオプションや別のプロトコルとして解釈させない。
    public static func fileArgument(_ url: URL) -> String {
        "file:" + url.standardizedFileURL.path
    }

    /// 入力の引数。読めるのはローカルファイルだけに限る（細工した素材の中の HLS / concat 等の参照から
    /// ネットワークや別プロトコルを開かせない）。
    public static func inputArguments(_ url: URL) -> [String] {
        ["-protocol_whitelist", "file", "-i", fileArgument(url)]
    }

    public static var isAvailable: Bool { locate() != nil }

    /// ffmpeg を実行する。進捗は `-progress pipe:1` の out_time から計算する。
    /// stallTimeout 秒のあいだ進捗が無く、CPU も使っていなければ止める（ネットワークドライブの停止など）。
    @discardableResult
    public static func run(_ arguments: [String], duration: MediaTime = .zero, executable: String = "ffmpeg",
                           stallTimeout: TimeInterval = 60,
                           progress: (@Sendable (Double) -> Void)? = nil) async throws -> String {
        guard let tool = locate(executable) else { throw Failure.notFound }
        let process = Process()
        process.executableURL = tool
        let progressArguments = executable == "ffmpeg" && progress != nil ? ["-progress", "pipe:1", "-nostats"] : []
        let common = executable == "ffmpeg" ? ["-hide_banner", "-nostdin"] : ["-hide_banner"]
        process.arguments = common + progressArguments + arguments
        let stdout = Pipe(), stderr = Pipe()
        process.standardOutput = stdout
        process.standardError = stderr
        process.qualityOfService = .utility

        let state = OSAllocatedUnfairLock(initialState: (output: Data(), errors: Data(), beat: Date()))
        stdout.fileHandleForReading.readabilityHandler = { handle in
            let data = handle.availableData
            guard !data.isEmpty else { return }
            state.withLock { $0.output.append(data); $0.beat = Date() }
            guard let progress, duration > .zero, let text = String(data: data, encoding: .utf8) else { return }
            for line in text.split(separator: "\n") where line.hasPrefix("out_time_us=") {
                if let micros = Double(line.dropFirst("out_time_us=".count)) {
                    progress(min(1, max(0, micros / 1e6 / duration.seconds)))
                }
            }
        }
        stderr.fileHandleForReading.readabilityHandler = { handle in
            let data = handle.availableData
            guard !data.isEmpty else { return }
            state.withLock { $0.errors.append(data); $0.beat = Date() }
        }

        let status: Int32 = try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Int32, Error>) in
                process.terminationHandler = { finished in continuation.resume(returning: finished.terminationStatus) }
                do { try process.run() } catch {
                    process.terminationHandler = nil
                    continuation.resume(throwing: error)
                    return
                }
                // 無応答の監視（タイマーのポーリングではなく、期限ごとに 1 回だけ確かめる）
                watchStall(process, state: state, timeout: stallTimeout)
            }
        } onCancel: {
            if process.isRunning { process.terminate() }
        }
        stdout.fileHandleForReading.readabilityHandler = nil
        stderr.fileHandleForReading.readabilityHandler = nil
        try Task.checkCancellation()
        let (output, errors) = state.withLock { ($0.output, $0.errors) }
        guard status == 0 else {
            let message = String(decoding: errors.suffix(2000), as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
            logger.error("ffmpeg failed (\(status)): \(message, privacy: .public)")
            throw Failure.failed(status, message)
        }
        return String(decoding: output, as: UTF8.self)
    }

    private static func watchStall(_ process: Process, state: OSAllocatedUnfairLock<(output: Data, errors: Data, beat: Date)>,
                                   timeout: TimeInterval) {
        let box = UncheckedBox(process)
        DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + timeout) {
            let process = box.value
            guard process.isRunning else { return }
            let idle = Date().timeIntervalSince(state.withLock { $0.beat })
            if idle >= timeout && !isUsingCPU(process.processIdentifier) {
                logger.error("ffmpeg stalled; terminating")
                process.terminate()
            } else {
                watchStall(process, state: state, timeout: timeout)
            }
        }
    }

    /// GIF のパレット生成のように何も出力せず計算し続ける場合があるので、CPU 使用で生存を判断する。
    private static func isUsingCPU(_ pid: Int32) -> Bool {
        var first = rusage_info_current()
        let ok = withUnsafeMutablePointer(to: &first) {
            $0.withMemoryRebound(to: rusage_info_t?.self, capacity: 1) { proc_pid_rusage(pid, RUSAGE_INFO_CURRENT, $0) }
        }
        guard ok == 0 else { return false }
        usleep(500_000)
        var second = rusage_info_current()
        _ = withUnsafeMutablePointer(to: &second) {
            $0.withMemoryRebound(to: rusage_info_t?.self, capacity: 1) { proc_pid_rusage(pid, RUSAGE_INFO_CURRENT, $0) }
        }
        return second.ri_user_time + second.ri_system_time > first.ri_user_time + first.ri_system_time + 10_000_000
    }

    // MARK: - 用途別

    /// AVFoundation で開けない素材の情報。
    public static func probe(_ url: URL) async throws -> MediaInfo {
        let json = try await run(["-v", "error", "-print_format", "json", "-show_format", "-show_streams"] + inputArguments(url),
                                 executable: "ffprobe")
        guard let root = try JSONSerialization.jsonObject(with: Data(json.utf8)) as? [String: Any] else {
            throw MediaProbeError.unreadable(url.lastPathComponent)
        }
        let streams = root["streams"] as? [[String: Any]] ?? []
        let format = root["format"] as? [String: Any] ?? [:]
        var info = MediaInfo(duration: .seconds(Double(format["duration"] as? String ?? "") ?? 0),
                             containerExtension: "." + url.pathExtension.lowercased(), requiresTranscodeForPreview: true)
        if let video = streams.first(where: { $0["codec_type"] as? String == "video" }) {
            // ffprobe の出力は素材の中身をそのまま映すので、負の値や巨大な値も来うる
            info.width = MediaProbe.pixelDimension(Double(video["width"] as? Int ?? 0))
            info.height = MediaProbe.pixelDimension(Double(video["height"] as? Int ?? 0))
            info.videoCodec = video["codec_name"] as? String ?? "video"
            if let rate = video["avg_frame_rate"] as? String {
                let parts = rate.split(separator: "/").compactMap { Double($0) }
                if parts.count == 2, parts[1] > 0 { info.frameRate = FrameRate(approximately: parts[0] / parts[1]) }
            }
            if let bits = video["bits_per_raw_sample"] as? String, let value = Int(bits) { info.bitDepth = value }
        }
        let audio = streams.filter { $0["codec_type"] as? String == "audio" }
        info.audioTrackCount = audio.count
        if let first = audio.first {
            info.audioCodec = first["codec_name"] as? String ?? "audio"
            info.audioSampleRate = Double(first["sample_rate"] as? String ?? "") ?? 0
            info.audioChannels = first["channels"] as? Int ?? 0
        }
        guard info.duration > .zero, info.hasVideo || info.hasAudio else { throw MediaProbeError.unreadable(url.lastPathComponent) }
        return info
    }

    /// キーフレームの時刻（パケットのフラグから。デコードしない）。
    public static func keyframes(_ url: URL) async throws -> [MediaTime] {
        let output = try await run(["-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time,flags",
                                    "-of", "csv=print_section=0"] + inputArguments(url), executable: "ffprobe", stallTimeout: 30)
        var times: [MediaTime] = []
        for line in output.split(separator: "\n") {
            let fields = line.split(separator: ",")
            guard fields.count >= 2, fields[1].contains("K"), let value = Double(fields[0]) else { continue }
            times.append(.seconds(value))
        }
        return times.sorted()
    }

    /// AVFoundation で開けない素材のプレビュー用プロキシ（全面 H.264、GOP 0.25 秒）。
    static func makeProxy(source: URL, info: MediaInfo, output: URL, progress: (@Sendable (Double) -> Void)?) async throws {
        let width = info.width > 0 ? info.width : ProxyService.maxWidth
        let height = info.height > 0 ? info.height : ProxyService.maxHeight
        let size = ProxyService.proxySize(width: width, height: height)
        let gop = max(1, Int(((info.frameRate?.fps ?? 30) * ProxyService.gopSeconds).rounded(.down)))
        try await run(["-y"] + inputArguments(source) + ["-map", "0:v:0", "-an", "-sn", "-dn",
                       "-vf", "scale=\(size.width):\(size.height):flags=bilinear,format=yuv420p",
                       "-c:v", "h264_videotoolbox", "-g", "\(gop)", "-bf", "0", "-b:v", "6M",
                       "-movflags", "+faststart", "-f", "mp4", fileArgument(output)],
                      duration: info.duration, progress: progress)
    }
}
