import Foundation

/// 出力ファイル名のテンプレート（例: `{stem}_{index:02d}`）。
///
/// 旧版の Python `str.format` と同じ書き方を受け付ける（変数名・`{{` `}}`・
/// `[[fill]align][0][width][.precision][type]` の書式指定）。
public enum NameTemplate {
    public static let defaultTemplate = "{stem}_{index:02d}"
    /// 書式の幅・精度の上限
    static let maxFieldWidth = 255
    public static let mergeSuffix = "_merged"

    /// (変数, 説明, 例)
    public static let variables: [(String, String, String)] = [
        ("{stem}", L10n.tr("元動画のファイル名 (拡張子なし)"), "holiday"),
        ("{index}", L10n.tr("1 から始まる連番 ({index:02d} で 0 埋め)"), "3"),
        ("{start_tc}", L10n.tr("In 点のタイムコード"), "000012_500"),
        ("{end_tc}", L10n.tr("Out 点のタイムコード"), "000018_250"),
        ("{duration}", L10n.tr("クリップの長さ"), "000005_750"),
        ("{name}", L10n.tr("リストで付けた出力名 (未設定なら空)"), "opening"),
        ("{note}", L10n.tr("クリップのメモ/ラベル (未設定なら空)"), L10n.tr("景色良い")),
        ("{date}", L10n.tr("書き出した日付"), "20260916"),
        ("{time}", L10n.tr("書き出した時刻"), "1430"),
    ]

    public enum Value: Sendable, Hashable {
        case string(String)
        case integer(Int)
    }

    public enum Failure: Error, Equatable, Sendable {
        case unknownVariable(String)
        case invalidFormat
    }

    /// テンプレートへ渡す変数の一覧。タイムコードはファイル名に使える hhmmss_mmm の形にする。
    public static func context(stem: String, index: Int, clip: Clip, date: Date = Date(),
                               calendar: Calendar = .current) -> [String: Value] {
        let parts = calendar.dateComponents([.year, .month, .day, .hour, .minute], from: date)
        let dateText = String(format: "%04d%02d%02d", parts.year ?? 0, parts.month ?? 0, parts.day ?? 0)
        let timeText = String(format: "%02d%02d", parts.hour ?? 0, parts.minute ?? 0)
        let trimmedName = clip.name.trimmingCharacters(in: .whitespaces)
        let trimmedNote = clip.note.trimmingCharacters(in: .whitespaces)
        return [
            "stem": .string(FileNameSanitizer.sanitize(stem, fallback: "clip")),
            "index": .integer(index),
            "start_tc": .string(Timecode.forFilename(clip.start)),
            "end_tc": .string(Timecode.forFilename(clip.end)),
            "duration": .string(Timecode.forFilename(clip.duration)),
            "name": .string(trimmedName.isEmpty ? "" : FileNameSanitizer.sanitize(clip.name, fallback: "")),
            "note": .string(trimmedNote.isEmpty ? "" : FileNameSanitizer.sanitize(clip.note, fallback: "")),
            "date": .string(dateText),
            "time": .string(timeText),
        ]
    }

    /// テンプレートを展開する（ファイル名としての整形はしない）。
    public static func expand(_ template: String, _ context: [String: Value]) throws(Failure) -> String {
        var output = ""
        var chars = Array(template)
        var index = 0
        chars.append("\0")
        while index < chars.count - 1 {
            let char = chars[index]
            if char == "{" {
                if chars[index + 1] == "{" { output.append("{"); index += 2; continue }
                guard let close = chars[(index + 1)...].firstIndex(of: "}"), close < chars.count - 1 else {
                    throw .invalidFormat
                }
                let field = String(chars[(index + 1)..<close])
                if field.contains("{") { throw .invalidFormat }
                output += try render(field: field, context)
                index = close + 1
            } else if char == "}" {
                guard chars[index + 1] == "}" else { throw .invalidFormat }
                output.append("}")
                index += 2
            } else {
                output.append(char)
                index += 1
            }
        }
        return output
    }

    private static func render(field: String, _ context: [String: Value]) throws(Failure) -> String {
        let pieces = field.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false)
        let name = String(pieces[0])
        // 位置引数（{} / {0}）や属性参照は旧版でも使えない
        guard !name.isEmpty, name.allSatisfy({ $0.isLetter || $0.isNumber || $0 == "_" }),
              !(name.first!.isNumber) else {
            throw name.isEmpty || name.first!.isNumber ? .invalidFormat : .unknownVariable(name)
        }
        guard let value = context[name] else { throw .unknownVariable(name) }
        let spec = pieces.count > 1 ? String(pieces[1]) : ""
        return try apply(spec: spec, to: value)
    }

    private static func apply(spec: String, to value: Value) throws(Failure) -> String {
        var chars = Array(spec)
        var fill: Character = " "
        var align: Character?
        if chars.count >= 2, "<>^=".contains(chars[1]) {
            fill = chars[0]; align = chars[1]; chars.removeFirst(2)
        } else if let first = chars.first, "<>^=".contains(first) {
            align = first; chars.removeFirst()
        }
        var sign: Character?
        if let first = chars.first, "+- ".contains(first) { sign = first; chars.removeFirst() }
        var zeroPad = false
        if chars.first == "0" { zeroPad = true; chars.removeFirst() }
        var widthText = ""
        while let first = chars.first, first.isASCII, first.isNumber { widthText.append(first); chars.removeFirst() }
        var precision: Int?
        if chars.first == "." {
            chars.removeFirst()
            var text = ""
            while let first = chars.first, first.isASCII, first.isNumber { text.append(first); chars.removeFirst() }
            guard text.count <= 3, let parsed = Int(text) else { throw .invalidFormat }
            precision = parsed
        }
        let type: Character? = chars.first
        if chars.count > 1 { throw .invalidFormat }
        // 幅と精度はファイル名の上限（255）までに限る（{stem:99999999} のような指定で巨大な文字列を作らない）
        guard widthText.count <= 3, let width = widthText.isEmpty ? 0 : Int(widthText), width <= maxFieldWidth,
              (precision ?? 0) <= maxFieldWidth else { throw .invalidFormat }

        var body: String
        var defaultAlign: Character
        switch value {
        case .integer(let number):
            guard type == nil || type == "d" || type == "n", precision == nil else { throw .invalidFormat }
            body = String(number.magnitude)
            let signText: String
            if number < 0 { signText = "-" } else if sign == "+" { signText = "+" } else if sign == " " { signText = " " } else { signText = "" }
            if zeroPad && align == nil {
                let padding = max(0, width - signText.count - body.count)
                return signText + String(repeating: "0", count: padding) + body
            }
            body = signText + body
            defaultAlign = ">"
        case .string(let text):
            guard type == nil || type == "s", sign == nil, align != "=" else { throw .invalidFormat }
            body = precision.map { String(text.prefix($0)) } ?? text
            defaultAlign = "<"
            if zeroPad && align == nil { fill = "0" }
        }
        if zeroPad && align == nil && fill == " " { fill = "0" }
        let padding = max(0, width - body.count)
        guard padding > 0 else { return body }
        switch align ?? defaultAlign {
        case "<": return body + String(repeating: fill, count: padding)
        case "^":
            let left = padding / 2
            return String(repeating: fill, count: left) + body + String(repeating: fill, count: padding - left)
        default: return String(repeating: fill, count: padding) + body
        }
    }

    /// テンプレートを展開して拡張子なしのファイル名を作る。
    /// 展開できないときは既定のテンプレートへ黙って落とす（入力時に UI 側が警告する）。
    public static func render(_ template: String, stem: String, index: Int, clip: Clip,
                              date: Date = Date()) -> String {
        let context = context(stem: stem, index: index, clip: clip, date: date)
        for candidate in [template, defaultTemplate] where !candidate.trimmingCharacters(in: .whitespaces).isEmpty {
            guard let expanded = try? expand(candidate, context) else { continue }
            let name = FileNameSanitizer.sanitize(expanded, fallback: "")
            if !name.isEmpty { return name }
        }
        return String(format: "%@_%02d", FileNameSanitizer.sanitize(stem, fallback: "clip"), index)
    }

    /// テンプレートの不備を説明する文字列（問題なければ nil）。
    public static func validationError(_ template: String) -> String? {
        let trimmed = template.trimmingCharacters(in: .whitespaces)
        guard !trimmed.isEmpty else { return nil }
        let sample = Clip(range: TimeRange(seconds: 0, 1))
        do {
            let rendered = try expand(trimmed, context(stem: "sample", index: 1, clip: sample))
            if FileNameSanitizer.sanitize(rendered, fallback: "").isEmpty { return L10n.tr("ファイル名が空になります。") }
            return nil
        } catch .unknownVariable(let name) {
            return L10n.tr("使用できない変数 {%@} が含まれています。", name)
        } catch {
            return L10n.tr("書式の指定が不正です (例: {index:02d})。")
        }
    }

    /// クリップの出力ファイル名（拡張子込み）。個別の名前があれば最優先する。
    public static func outputFilename(for clip: Clip, stem: String, index: Int, ext: String,
                                      template: String, date: Date = Date()) -> String {
        let base = clip.name.trimmingCharacters(in: .whitespaces).isEmpty
            ? render(template, stem: stem, index: index, clip: clip, date: date)
            : FileNameSanitizer.sanitize(clip.name)
        return base + (ext.hasPrefix(".") ? ext : "." + ext)
    }
}
