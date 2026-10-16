import Foundation

/// 利用者に見せる文字列の翻訳（Foundation 標準の `Localizable.strings` を引く）。
///
/// キーは日本語の原文そのもの（Apple の「原文をキーにする」方式）。アプリのバンドルの
/// `en.lproj/Localizable.strings` に英訳があり、日本語では表が無いのでキーがそのまま返る。
/// テストの実行ファイルには表が無いので、出力は常に原文（日本語）になる。
///
/// - 引数のある文は `%@`（文字列）・`%lld`（整数）・`%.1f` などの書式で書き、ここで埋める
///   （書式の付け方は `String(format:)` と同じで、ロケールに依存しない）。
/// - プロジェクトに保存する列挙値（rawValue）は値を変えず、表示するときに `tr(rawValue)` で訳す。
public enum L10n {
    public static func tr(_ key: String, _ arguments: any CVarArg...) -> String {
        let format = Bundle.main.localizedString(forKey: key, value: nil, table: nil)
        return arguments.isEmpty ? format : String(format: format, arguments: arguments)
    }
}
