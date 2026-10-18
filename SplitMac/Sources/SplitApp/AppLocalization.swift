import AppKit
import SplitCore
import SplitMedia

// MARK: - 列挙値の表示名

/// プロジェクトや設定に保存する列挙値（rawValue は日本語の原文）の表示名。
/// 保存する値は変えず、表示するときだけ翻訳する。
protocol LocalizedRawValue: RawRepresentable where RawValue == String {}

extension LocalizedRawValue {
    var displayName: String { L10n.tr(rawValue) }
}

extension EditMode: LocalizedRawValue {}
extension ExportScope: LocalizedRawValue {}
extension ClipSortMode: LocalizedRawValue {}
extension ExportSettings.AudioMode: LocalizedRawValue {}
extension ExportSettings.VideoPreset: LocalizedRawValue {}
extension ExportSettings.Container: LocalizedRawValue {}
extension ExportSettings.CutAccuracy: LocalizedRawValue {}
extension ExportSettings.VideoCodec: LocalizedRawValue {}
extension ExportSettings.EncoderPreference: LocalizedRawValue {}
extension FolderScanner.Order: LocalizedRawValue {}

extension CacheStore.Kind {
    var displayName: String {
        switch self {
        case .proxy: L10n.tr("プロキシ")
        case .waveform: L10n.tr("波形")
        case .index: L10n.tr("索引")
        case .scenes: L10n.tr("シーン")
        case .thumbnails: L10n.tr("サムネイル")
        }
    }
}

// MARK: - 表示言語

/// アプリの表示言語（設定 › 言語）。
///
/// macOS 標準の仕組み（アプリ単位の `AppleLanguages`。システム設定 › 言語と地域 › アプリケーション と同じもの）
/// を使う。メニューや標準のパネルを含めて切り替わるよう、反映は再起動のとき。
enum AppLanguage: String, CaseIterable, Identifiable {
    case system
    case japanese = "ja"
    case english = "en"

    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .system: L10n.tr("システムに合わせる")
        // 言語名はその言語で書く（どちらの表示でも自分の言語を見つけられるように）
        case .japanese: "日本語"  // l10n-ignore: 言語の名前
        case .english: "English"
        }
    }

    private static let key = "AppleLanguages"

    /// 利用者が選んだ言語（アプリ単位の設定が無ければ system）。
    static var selected: AppLanguage {
        guard let domain = Bundle.main.bundleIdentifier else { return .system }
        return selected(in: .standard, domain: domain)
    }

    /// アプリ単位の言語設定（`domain` の永続ドメインにある `AppleLanguages`）から、選んだ言語を読む。
    static func selected(in defaults: UserDefaults, domain: String) -> AppLanguage {
        guard let languages = defaults.persistentDomain(forName: domain)?[key] as? [String],
              let first = languages.first else { return .system }
        if first.hasPrefix("ja") { return .japanese }
        if first.hasPrefix("en") { return .english }
        return .system
    }

    /// 選んだ言語を保存する（次回の起動から反映）。
    static func select(_ language: AppLanguage, in defaults: UserDefaults = .standard) {
        if language == .system {
            defaults.removeObject(forKey: key)
        } else {
            defaults.set([language.rawValue], forKey: key)
        }
    }

    /// 再起動で言語を反映できるか（.app から起動しているときだけ）。
    static var canRelaunch: Bool { Bundle.main.bundleIdentifier != nil && Bundle.main.bundleURL.pathExtension == "app" }

    /// 開いている動画またはプロジェクトを開き直す形で、新しい Split を起動してから終了する。
    @MainActor
    static func relaunch(model: EditorModel) {
        guard canRelaunch else { return }
        if model.isDirty && model.hasMedia {
            let alert = NSAlert()
            alert.messageText = L10n.tr("保存していない変更があります")
            alert.informativeText = L10n.tr("再起動の前にプロジェクトを保存しますか？保存しない変更は失われます。")
            alert.addButton(withTitle: L10n.tr("保存して再起動"))
            alert.addButton(withTitle: L10n.tr("保存せずに再起動"))
            alert.addButton(withTitle: L10n.tr("キャンセル"))
            switch alert.runModal() {
            case .alertFirstButtonReturn:
                model.saveProject()
                guard !model.isDirty else { return }   // 保存をやめた・失敗した
            case .alertSecondButtonReturn:
                break
            default:
                return
            }
        }
        // 開き直すもの: プロジェクト（変更を破棄した場合は保存した時点の状態）、無ければ動画
        var reopen = model.sourceURLs
        if let project = model.projectURL, let file = try? ProjectFile.read(from: project), file.sources == reopen {
            reopen = [project]
        }
        let configuration = NSWorkspace.OpenConfiguration()
        configuration.createsNewApplicationInstance = true
        let completion: @Sendable (NSRunningApplication?, (any Error)?) -> Void = { _, error in
            let message = error?.localizedDescription
            Task { @MainActor in
                if let message {
                    model.setStatus(L10n.tr("再起動できませんでした: %@", message), error: true)
                } else {
                    NSApp.terminate(nil)
                }
            }
        }
        if reopen.isEmpty {
            NSWorkspace.shared.openApplication(at: Bundle.main.bundleURL, configuration: configuration, completionHandler: completion)
        } else {
            NSWorkspace.shared.open(reopen, withApplicationAt: Bundle.main.bundleURL, configuration: configuration, completionHandler: completion)
        }
    }
}
