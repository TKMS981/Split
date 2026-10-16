import Foundation

/// タイムコード（hh:mm:ss.mmm）の整形と解析、ファイル名の整形。
public enum Timecode {
    /// hh:mm:ss.mmm（withMilliseconds が false なら hh:mm:ss）。負値は 0 とする。
    public static func format(_ time: MediaTime, withMilliseconds: Bool = true) -> String {
        format(seconds: time.seconds, withMilliseconds: withMilliseconds)
    }

    public static func format(seconds: Double, withMilliseconds: Bool = true) -> String {
        let totalMS = milliseconds(seconds)
        let ms = totalMS % 1000
        let totalS = totalMS / 1000
        let h = totalS / 3600, m = (totalS % 3600) / 60, s = totalS % 60
        if withMilliseconds {
            return String(format: "%02lld:%02lld:%02lld.%03lld", h, m, s, ms)
        }
        return String(format: "%02lld:%02lld:%02lld", h, m, s)
    }

    /// 長さ表示用（1 時間未満は mm:ss.mmm）。
    public static func formatDuration(_ time: MediaTime) -> String {
        let seconds = time.seconds
        if seconds >= 3600 { return format(seconds: seconds) }
        let totalMS = milliseconds(seconds)
        let ms = totalMS % 1000
        let totalS = totalMS / 1000
        return String(format: "%02lld:%02lld.%03lld", totalS / 60, totalS % 60, ms)
    }

    /// ファイル名に埋め込める形（hhmmss_mmm）。
    public static func forFilename(_ time: MediaTime) -> String {
        format(time).replacingOccurrences(of: ":", with: "").replacingOccurrences(of: ".", with: "_")
    }

    /// 'hh:mm:ss.mmm' / 'mm:ss.mmm' / 'ss.mmm'（小数点は , も可）を解析する。失敗時は nil。
    /// 00:90:00 のような繰り上がり表記もそのまま加算して受け入れる。
    public static func parse(_ text: String) -> MediaTime? {
        let trimmed = text.trimmingCharacters(in: .whitespaces)
        guard !trimmed.isEmpty else { return nil }
        let fields = trimmed.split(separator: ":", omittingEmptySubsequences: false).map(String.init)
        guard (1...3).contains(fields.count) else { return nil }
        let secondsText = fields.last!.replacingOccurrences(of: ",", with: ".")
        guard isSecondsField(secondsText), let seconds = Double(secondsText) else { return nil }
        var total = MediaTime(seconds: seconds)
        let units: [Int64] = [60, 3600]
        for (offset, field) in fields.dropLast().reversed().enumerated() {
            guard !field.isEmpty, field.allSatisfy(\.isASCIIDigit) else { return nil }
            // 分と秒は 2 桁まで（旧版の正規表現と同じ）。時は桁数を問わない
            if offset == 0 && fields.count == 3 && field.count > 2 { return nil }
            if offset == 0 && fields.count == 2 && field.count > 2 { return nil }
            guard let number = Int64(field) else { return nil }
            total += MediaTime(flicks: number * units[offset] * MediaTime.ticksPerSecond)
        }
        return total
    }

    private static func isSecondsField(_ text: String) -> Bool {
        let parts = text.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count <= 2, let whole = parts.first, (1...2).contains(whole.count),
              whole.allSatisfy(\.isASCIIDigit) else { return false }
        if parts.count == 2 {
            return !parts[1].isEmpty && parts[1].allSatisfy(\.isASCIIDigit)
        }
        return true
    }

    private static func milliseconds(_ seconds: Double) -> Int64 {
        guard seconds.isFinite, seconds > 0 else { return 0 }
        return Int64((seconds * 1000).rounded())
    }
}

private extension Character {
    var isASCIIDigit: Bool { isASCII && isNumber }
}

/// ファイル名の整形。
public enum FileNameSanitizer {
    /// OS を問わず使えるファイル名（拡張子なし）に整える。空になれば fallback。
    public static func sanitize(_ name: String, fallback: String = "clip") -> String {
        var scalars = String.UnicodeScalarView()
        for scalar in name.trimmingCharacters(in: .whitespaces).unicodeScalars {
            if "<>:\"/\\|?*".unicodeScalars.contains(scalar) || scalar.value < 0x20 {
                scalars.append("_")
            } else {
                scalars.append(scalar)
            }
        }
        let cleaned = String(scalars).trimmingCharacters(in: CharacterSet(charactersIn: " ."))
        guard !cleaned.isEmpty else { return fallback }
        return String(cleaned.prefix(120))
    }
}
