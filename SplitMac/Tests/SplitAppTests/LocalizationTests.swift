import Foundation
import Testing
@testable import SplitApp
@testable import SplitCore
@testable import SplitMedia

/// 翻訳表（Resources/*.lproj/Localizable.strings）の点検。
///
/// キーは日本語の原文なので、ソースコードに書いた日本語の文字列がそのまま表のキーになっている必要がある。
/// ここではソースを読んで、訳し漏れ・使われていない訳・書式（%@ %lld など）の食い違いを見つける。
@Suite("翻訳")
struct LocalizationTests {
    static let packageRoot = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
    static let sourceFolders = ["Sources/SplitApp", "Sources/SplitCore", "Sources/SplitMedia"]

    static func table(_ language: String) throws -> [String: String] {
        let url = packageRoot.appendingPathComponent("Resources/\(language).lproj/Localizable.strings")
        let data = try Data(contentsOf: url)
        let plist = try PropertyListSerialization.propertyList(from: data, format: nil)
        return try #require(plist as? [String: String])
    }

    /// 日本語（ひらがな・カタカナ・漢字・全角記号）を含むか。
    static func containsJapanese(_ text: String) -> Bool {
        text.unicodeScalars.contains { scalar in
            switch scalar.value {
            case 0x3000...0x303F, 0x3040...0x30FF, 0x4E00...0x9FFF, 0xFF01...0xFF60: true
            default: false
            }
        }
    }

    /// ソースの日本語の文字列リテラル（コメント・ログ・`l10n-ignore` の行は除く）。値は (ファイル名:行, 文字列)。
    static func sourceLiterals() throws -> [(location: String, text: String)] {
        let literal = try NSRegularExpression(pattern: #""((?:[^"\\]|\\.)*)""#)
        var result: [(String, String)] = []
        for folder in sourceFolders {
            let directory = packageRoot.appendingPathComponent(folder)
            for name in try FileManager.default.contentsOfDirectory(atPath: directory.path) where name.hasSuffix(".swift") {
                let text = try String(contentsOf: directory.appendingPathComponent(name), encoding: .utf8)
                for (number, rawLine) in text.components(separatedBy: "\n").enumerated() {
                    var line = rawLine
                    let trimmed = line.trimmingCharacters(in: .whitespaces)
                    if trimmed.hasPrefix("//") || line.contains("logger.") || line.contains("Logger(") || line.contains("l10n-ignore") { continue }
                    if let comment = line.range(of: " // ") { line = String(line[..<comment.lowerBound]) }
                    let range = NSRange(line.startIndex..., in: line)
                    for match in literal.matches(in: line, range: range) {
                        guard let swiftRange = Range(match.range(at: 1), in: line) else { continue }
                        let value = String(line[swiftRange])
                        if containsJapanese(value) { result.append(("\(folder)/\(name):\(number + 1)", value)) }
                    }
                }
            }
        }
        return result
    }

    /// 書式指定の並び（位置指定を展開し、型だけを比べる）。例: "%1$@ と %2$lld" → ["1:@", "2:d"]。
    static func specifiers(_ format: String) throws -> [String] {
        let pattern = try NSRegularExpression(pattern: #"%(?:(\d+)\$)?[-+ 0#]*\d*(?:\.\d+)?(lld|ld|d|@|f|lf)"#)
        var next = 1
        var result: [String] = []
        for match in pattern.matches(in: format, range: NSRange(format.startIndex..., in: format)) {
            var position = next
            if let range = Range(match.range(at: 1), in: format), let explicit = Int(format[range]) { position = explicit } else { next += 1 }
            let type = Range(match.range(at: 2), in: format).map { String(format[$0]) } ?? ""
            let kind = switch type { case "@": "@"; case "f", "lf": "f"; default: "d" }
            result.append("\(position):\(kind)")
        }
        return result.sorted()
    }

    @Test func everyJapaneseStringInSourcesHasAnEnglishTranslation() throws {
        let english = try Self.table("en")
        let literals = try Self.sourceLiterals()
        #expect(literals.count > 300)
        for (location, text) in literals {
            // 文字列補間の入った日本語はキーにならない（書式 %@ と L10n.tr を使う）
            #expect(!text.contains("\\("), "補間ではなく書式を使う: \(location) \(text)")
            #expect(english[text] != nil, "英訳がありません: \(location) \(text)")
        }
    }

    @Test func everyTranslationIsUsed() throws {
        let used = Set(try Self.sourceLiterals().map(\.text))
        for key in try Self.table("en").keys {
            #expect(used.contains(key), "ソースで使われていない訳: \(key)")
        }
    }

    @Test func formatSpecifiersMatch() throws {
        for (key, value) in try Self.table("en") {
            #expect(try Self.specifiers(key) == Self.specifiers(value), "書式が違います: \(key) → \(value)")
        }
    }

    @Test func englishTableHasNoJapanese() throws {
        for (key, value) in try Self.table("en") {
            #expect(!Self.containsJapanese(value), "英訳に日本語が残っています: \(key) → \(value)")
            #expect(!value.isEmpty, "英訳が空です: \(key)")
        }
    }

    @Test func japaneseTablesParse() throws {
        _ = try Self.table("ja")
        for language in ["en", "ja"] {
            let url = Self.packageRoot.appendingPathComponent("Resources/\(language).lproj/InfoPlist.strings")
            let plist = try PropertyListSerialization.propertyList(from: Data(contentsOf: url), format: nil)
            #expect((plist as? [String: String])?.isEmpty == false)
        }
    }

    /// 保存する列挙値（rawValue は日本語）は、表示のときに訳せる必要がある。
    @Test func savedEnumValuesAreTranslatable() throws {
        let english = try Self.table("en")
        var raws: [String] = []
        raws += EditMode.allCases.map(\.rawValue) + ExportScope.allCases.map(\.rawValue) + ClipSortMode.allCases.map(\.rawValue)
        raws += ExportSettings.AudioMode.allCases.map(\.rawValue) + ExportSettings.VideoPreset.allCases.map(\.rawValue)
        raws += ExportSettings.Container.allCases.map(\.rawValue) + ExportSettings.CutAccuracy.allCases.map(\.rawValue)
        raws += ExportSettings.VideoCodec.allCases.map(\.rawValue) + ExportSettings.EncoderPreference.allCases.map(\.rawValue)
        raws += FolderScanner.Order.allCases.map(\.rawValue)
        for raw in raws where Self.containsJapanese(raw) {
            #expect(english[raw] != nil, "保存値の英訳がありません: \(raw)")
        }
    }

    /// 表の無い環境（テスト）では原文がそのまま返り、書式は String(format:) と同じに埋まる。
    @Test func lookupFallsBackToTheSourceText() {
        #expect(L10n.tr("書き出し") == "書き出し")
        #expect(L10n.tr("%lld 件", 3) == "3 件")
        #expect(L10n.tr("無劣化（開始をキーフレームへ −%.3f 秒丸め）", 0.5) == "無劣化（開始をキーフレームへ −0.500 秒丸め）")
        #expect(L10n.tr("100% のとき") == "100% のとき")    // 引数が無ければ書式として扱わない
    }
}
