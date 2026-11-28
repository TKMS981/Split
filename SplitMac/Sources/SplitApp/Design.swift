import AppKit
import SplitCore
import SwiftUI

// アプリ全体の見た目の定義（文字・余白・角丸・意味のある色・共通の部品）。
// 個々のビューは数値や色を直接書かず、ここの名前を使う。
// 色はシステムの意味色（ラベル色・アクセント色など）を基本にし、ライト / ダークの両方で読めるようにする。

// MARK: - 文字

/// 文字の階層。本文は SF Pro（システムフォント。日本語はシステムが自動でヒラギノ系に切り替える）、
/// 時刻・数値・技術情報は SF Mono。macOS の標準の文字サイズ（本文 13pt）に合わせる。
enum Typography {
    /// 空の画面・完了画面の大見出し（22pt）
    static let largeTitle = Font.title.weight(.semibold)
    /// シート・ダイアログの見出し（15pt）
    static let title = Font.title3.weight(.semibold)
    /// 区分の見出し（サイドバー・インスペクタ。11pt）
    static let sectionHeader = Font.subheadline.weight(.semibold)
    /// 本文（13pt）
    static let body = Font.body
    /// 強調した本文（13pt）
    static let emphasized = Font.body.weight(.medium)
    /// 補足・説明（11pt）
    static let secondary = Font.subheadline
    /// 小さな注記（10pt）
    static let caption = Font.caption
    /// ボタンの文字（13pt）
    static let button = Font.body.weight(.medium)
    /// 時刻・タイムコード（等幅、13pt）
    static let timecode = Font.system(size: 13, weight: .medium, design: .monospaced)
    /// 小さな時刻・数値（等幅、11pt）
    static let numeric = Font.system(size: 11, design: .monospaced)
    /// ファイル名・パス・テンプレートなどの技術情報（等幅、11pt）
    static let technical = Font.system(size: 11, design: .monospaced)
    /// 複数行の説明文の行間
    static let lineSpacing: CGFloat = 2
}

/// AppKit で描く部分（タイムライン・時刻表示）の文字。`Typography` と同じ階層。
@MainActor
enum AppKitTypography {
    /// 再生位置の表示（等幅、13pt）
    static let timecode = NSFont.monospacedSystemFont(ofSize: 13, weight: .medium)
    /// 目盛りの時刻（等幅数字、9pt）
    static let ruler = NSFont.monospacedDigitSystemFont(ofSize: 9, weight: .regular)
    /// タイムライン上の小さなラベル（クリップ名など、10pt）
    static let label = NSFont.systemFont(ofSize: 10, weight: .medium)
    /// カッターの時刻（等幅数字、10pt）
    static let cutter = NSFont.monospacedDigitSystemFont(ofSize: 10, weight: .semibold)
    /// 案内文（11pt）
    static let placeholder = NSFont.systemFont(ofSize: 11)
}

// MARK: - 余白・角丸

enum Spacing {
    static let xxs: CGFloat = 2
    static let xs: CGFloat = 4
    static let s: CGFloat = 8
    static let m: CGFloat = 12
    static let l: CGFloat = 16
    static let xl: CGFloat = 20
    static let xxl: CGFloat = 28
}

enum Radius {
    static let small: CGFloat = 4
    static let medium: CGFloat = 8
    static let large: CGFloat = 12
}

// MARK: - 色

/// 意味のある色。タイムライン（AppKit）と SwiftUI の両方で同じ対応にする。
enum Palette {
    /// In 点（緑）と Out 点（橙）
    static let inPoint = NSColor.systemGreen
    static let outPoint = NSColor.systemOrange
    /// シーンの切り替わり（紫。Out 点の橙と区別する）
    static let scene = NSColor.systemPurple
    /// クリップ（黄）と、書き出しの対象から外したクリップ（灰）
    static let clip = NSColor.systemYellow
    static let clipDisabled = NSColor.systemGray
    /// 再生ヘッド（赤）とカッター（ピンク）
    static let playhead = NSColor.systemRed
    static let cutter = NSColor.systemPink
    /// 選択（アクセント色）
    static let selection = NSColor.controlAccentColor
    /// 状態
    static let success = NSColor.systemGreen
    static let warning = NSColor.systemOrange
    static let error = NSColor.systemRed
}

extension Color {
    static let inPoint = Color(nsColor: Palette.inPoint)
    static let outPoint = Color(nsColor: Palette.outPoint)
    static let scene = Color(nsColor: Palette.scene)
    static let success = Color(nsColor: Palette.success)
    static let warning = Color(nsColor: Palette.warning)
    static let failure = Color(nsColor: Palette.error)
    /// プレビューの背景（映像の外側）
    static let previewBackground = Color.black
}

// MARK: - 共通の部品

/// 区分の見出し（インスペクタ・サイドバー）。
struct SectionHeader: View {
    let title: LocalizedStringKey
    var systemImage: String?

    init(_ title: LocalizedStringKey, systemImage: String? = nil) {
        self.title = title
        self.systemImage = systemImage
    }

    var body: some View {
        HStack(spacing: Spacing.xs) {
            if let systemImage { Image(systemName: systemImage).foregroundStyle(.secondary) }
            Text(title)
        }
        .font(Typography.sectionHeader)
        .foregroundStyle(.secondary)
        .accessibilityAddTraits(.isHeader)
    }
}

/// 進捗・状態を示す小さなカプセル（ステータスバー）。
struct StatusBadge: View {
    let text: String
    var systemImage: String?
    var tint: Color = .secondary

    var body: some View {
        HStack(spacing: Spacing.xs) {
            if let systemImage { Image(systemName: systemImage) }
            Text(text).monospacedDigit()
        }
        .font(Typography.caption)
        .foregroundStyle(tint)
        .padding(.horizontal, Spacing.s)
        .padding(.vertical, Spacing.xxs)
        .background(Capsule().fill(.quaternary.opacity(0.6)))
        .fixedSize()
    }
}

/// 空の状態（まだ何も無いときの案内）。
struct EmptyStateView<Actions: View>: View {
    let systemImage: String
    let title: LocalizedStringKey
    var message: LocalizedStringKey?
    /// 訳し済み・実行時に決まる説明（エラーの内容など）。選択してコピーできる
    var verbatimMessage: String?
    @ViewBuilder var actions: () -> Actions

    var body: some View {
        VStack(spacing: Spacing.m) {
            Image(systemName: systemImage)
                .font(.system(size: 40, weight: .light))
                .foregroundStyle(.tertiary)
            Text(title)
                .font(Typography.title)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
            if let message {
                Text(message)
                    .font(Typography.secondary)
                    .foregroundStyle(.tertiary)
                    .multilineTextAlignment(.center)
                    .lineSpacing(Typography.lineSpacing)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let verbatimMessage {
                Text(verbatim: verbatimMessage)
                    .font(Typography.secondary)
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
                    .lineSpacing(Typography.lineSpacing)
                    .lineLimit(6)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
            }
            actions()
        }
        .padding(Spacing.xl)
        .frame(maxWidth: 360)
    }
}

extension EmptyStateView where Actions == EmptyView {
    init(systemImage: String, title: LocalizedStringKey, message: LocalizedStringKey? = nil) {
        self.init(systemImage: systemImage, title: title, message: message) { EmptyView() }
    }
}

/// シート（ダイアログ）の共通の枠: 見出し・本文・下端のボタン列。
struct SheetLayout<Content: View, Buttons: View>: View {
    let title: LocalizedStringKey
    var width: CGFloat = 460
    @ViewBuilder var content: () -> Content
    @ViewBuilder var buttons: () -> Buttons

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.l) {
            Text(title).font(Typography.title)
            content()
            HStack(spacing: Spacing.s) {
                Spacer(minLength: 0)
                buttons()
            }
        }
        .padding(Spacing.xl)
        .frame(width: width)
    }
}

/// 主な操作のボタン（ツールバーの「書き出し」など）。macOS 26 以降のツールバーでは Liquid Glass の強調、
/// それより前は従来の強調表示にする。
struct ProminentButtonStyle: ViewModifier {
    func body(content: Content) -> some View {
        if #available(macOS 26.0, *) {
            content.buttonStyle(.glassProminent)
        } else {
            content.buttonStyle(.borderedProminent)
        }
    }
}

extension View {
    func prominentButton() -> some View { modifier(ProminentButtonStyle()) }
}

// MARK: - Liquid Glass

// Liquid Glass は操作の層（ツールバー・パネルのタブ・主な操作ボタン・コンテンツの上に浮かぶ小さな操作）だけに使い、
// プレビューの映像とタイムラインには使わない。macOS 26 より前は標準の material とボタンで同じ階層を表す。
// 透明度を下げる設定（アクセシビリティ）ではシステムが Glass を不透明な表示に切り替える。

extension View {
    /// コンテンツの上に浮かぶ小さな操作 UI の背景。
    @ViewBuilder
    func controlGlass<S: Shape>(in shape: S) -> some View {
        if #available(macOS 26.0, *) {
            glassEffect(.regular, in: shape)
        } else {
            background(.regularMaterial, in: shape)
        }
    }

    /// Glass の操作ボタン（In / Out など）。macOS 26 より前は枠付きの標準ボタン。
    @ViewBuilder
    func glassButton() -> some View {
        if #available(macOS 26.0, *) {
            buttonStyle(.glass)
        } else {
            buttonStyle(.bordered)
        }
    }
}

/// 近くに並ぶ Glass の部品をまとめる（macOS 26 以降は `GlassEffectContainer`。それより前はそのまま）。
struct GlassGroup<Content: View>: View {
    var spacing: CGFloat = Spacing.s
    @ViewBuilder var content: () -> Content

    var body: some View {
        if #available(macOS 26.0, *) {
            GlassEffectContainer(spacing: spacing) { content() }
        } else {
            content()
        }
    }
}
