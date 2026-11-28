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

    /// 時の桁数の上限（999999 時間 ≒ 114 年。flicks の Int64 に余裕をもって収まる）。
    public static let maxHourDigits = 6

    /// 'hh:mm:ss.mmm' / 'mm:ss.mmm' / 'ss.mmm'（小数点は , も可）を解析する。失敗時は nil。
    /// 00:90:00 のような繰り上がり表記もそのまま加算して受け入れる。
    /// 全角の数字・コロン・ピリオド・カンマ・空白（日本語入力のまま打った値）も半角と同じに扱う。
    public static func parse(_ text: String) -> MediaTime? {
        let normalized = text.precomposedStringWithCompatibilityMapping   // NFKC: 全角 → 半角
        let trimmed = normalized.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let fields = trimmed.split(separator: ":", omittingEmptySubsequences: false).map(String.init)
        guard (1...3).contains(fields.count) else { return nil }
        let secondsText = fields.last!.replacingOccurrences(of: ",", with: ".")
        guard isSecondsField(secondsText), let seconds = Double(secondsText) else { return nil }
        var total = MediaTime(seconds: seconds)
        let units: [Int64] = [60, 3600]
        for (offset, field) in fields.dropLast().reversed().enumerated() {
            guard !field.isEmpty, field.allSatisfy(\.isASCIIDigit) else { return nil }
            // 分と秒は 2 桁まで（旧版の正規表現と同じ）。時は maxHourDigits 桁まで（掛け算で Int64 をあふれさせない）
            if offset == 0 && field.count > 2 { return nil }
            if offset == 1 && field.count > maxHourDigits { return nil }
            guard let number = Int64(field) else { return nil }
            total += MediaTime(flicks: number * units[offset] * MediaTime.ticksPerSecond)
        }
        return total
    }

    /// 入力欄に打った値を読めないときの説明（読めるとき・空のときは nil）。
    public static func parseError(_ text: String) -> String? {
        let trimmed = text.precomposedStringWithCompatibilityMapping.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, parse(trimmed) == nil else { return nil }
        let fields = trimmed.split(separator: ":", omittingEmptySubsequences: false)
        if fields.count == 3, fields[0].count > maxHourDigits, fields[0].allSatisfy(\.isASCIIDigit) {
            return L10n.tr("時間が長すぎます（999999 時間まで）。")
        }
        return L10n.tr("時刻として読めません。例: 01:23.500 / 1:02:03 / 75.5")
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

    /// 表示用のミリ秒。巨大な値は上限で止める（Int64 への変換で落ちないように）。
    private static func milliseconds(_ seconds: Double) -> Int64 {
        guard seconds.isFinite, seconds > 0 else { return 0 }
        let value = (seconds * 1000).rounded()
        return value >= 9.0e18 ? 9_000_000_000_000_000_000 : Int64(value)
    }
}

private extension Character {
    var isASCIIDigit: Bool { isASCII && isNumber }
}

/// ファイル名の整形。
public enum FileNameSanitizer {
    /// 文字数の上限（旧版と同じ）
    public static let maxCharacters = 120
    /// UTF-8 のバイト数の上限。ファイル名は 255 バイトまでなので、衝突回避の `_999` と拡張子の分を残す
    /// （日本語は 1 文字 3 バイト、絵文字は 4 バイト以上なので、文字数だけでは 255 バイトを超える）。
    public static let maxUTF8Bytes = 200

    /// Windows で使えない名前（拡張子が付いていても不可）。書き出したファイルを Windows や exFAT の
    /// USB メモリへ移しても扱えるように、ここでも避ける。
    static let reservedNames: Set<String> = {
        var names: Set<String> = ["CON", "PRN", "AUX", "NUL"]
        for number in 1...9 { names.insert("COM\(number)"); names.insert("LPT\(number)") }
        return names
    }()

    /// OS を問わず使えるファイル名（拡張子なし）に整える。空になれば fallback。
    ///
    /// - 前後の空白・改行を除き、Unicode の正規化を NFC にそろえる
    /// - パスに使えない記号と制御文字（C0・DEL・C1）は `_` に置き換える
    /// - 見えない書式文字（文字の向きを変える制御文字・ゼロ幅の文字など）は取り除く
    /// - 末尾の空白とピリオドを除き、`maxCharacters` 文字かつ `maxUTF8Bytes` バイトに収める（文字の途中では切らない）
    /// - Windows の予約名（CON・NUL・COM1 など）には `_` を付ける
    public static func sanitize(_ name: String, fallback: String = "clip") -> String {
        var scalars = String.UnicodeScalarView()
        let normalized = name.trimmingCharacters(in: .whitespacesAndNewlines).precomposedStringWithCanonicalMapping
        for scalar in normalized.unicodeScalars {
            if isInvisibleFormatting(scalar) { continue }
            if "<>:\"/\\|?*".unicodeScalars.contains(scalar) || isControl(scalar) {
                scalars.append("_")
            } else {
                scalars.append(scalar)
            }
        }
        let edges = CharacterSet(charactersIn: " .")
        var cleaned = String(scalars).trimmingCharacters(in: edges)
        guard !cleaned.isEmpty else { return fallback }
        cleaned = String(cleaned.prefix(maxCharacters))
        while cleaned.utf8.count > maxUTF8Bytes { cleaned.removeLast() }
        cleaned = cleaned.trimmingCharacters(in: edges)
        guard !cleaned.isEmpty else { return fallback }
        return avoidingReservedName(cleaned)
    }

    private static func isControl(_ scalar: Unicode.Scalar) -> Bool {
        scalar.value < 0x20 || (0x7F...0x9F).contains(scalar.value)
    }

    /// 表示されないのに名前の見え方を変える文字。ZWJ（U+200D）・ZWNJ（U+200C）は絵文字や文字の結合に要るので残す。
    private static func isInvisibleFormatting(_ scalar: Unicode.Scalar) -> Bool {
        switch scalar.value {
        case 0x061C, 0x200B, 0x200E, 0x200F, 0x202A...0x202E, 0x2060...0x2064, 0x2066...0x2069, 0xFEFF: true
        default: false
        }
    }

    private static func avoidingReservedName(_ name: String) -> String {
        let base = name.split(separator: ".", maxSplits: 1, omittingEmptySubsequences: false).first.map(String.init) ?? name
        guard reservedNames.contains(base.uppercased()) else { return name }
        return base + "_" + String(name.dropFirst(base.count))
    }
}
