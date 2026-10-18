import AppKit
import SplitCore
import SplitMedia
import SwiftUI
import UniformTypeIdentifiers

/// アプリ本体（`main.swift` から起動する。`--selftest` のときは GUI を出さない）。
struct SplitApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    /// 1 ウィンドウ = 1 文書なので、モデルはアプリと同じ寿命で 1 つだけ持つ
    @MainActor static let sharedModel = EditorModel()
    private var model: EditorModel { Self.sharedModel }

    var body: some Scene {
        // 1 ウィンドウ = 1 文書（二重起動は LaunchServices が防ぎ、ファイルは既存のウィンドウへ渡る）
        Window("Split", id: "main") {
            ContentView(model: model)
                .frame(minWidth: 960, minHeight: 640)   // プレビュー（最小 420pt）+ 右パネル（300pt〜）+ 再生コントロールが収まる幅
                .onAppear {
                    delegate.model = model
                    KeyboardRouter.shared.install(model: model)
                    delegate.flushPendingFiles()
                }
        }
        .defaultSize(width: 1400, height: 900)
        .commands { SplitCommands(model: model) }

        Settings {
            SettingsView(model: model)
        }
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    weak var model: EditorModel?
    private var pending: [URL] = []

    func application(_ application: NSApplication, open urls: [URL]) {
        pending += urls
        flushPendingFiles()
    }

    func flushPendingFiles() {
        guard let model, !pending.isEmpty else { return }
        let urls = pending
        pending.removeAll()
        model.open(urls)
        NSApp.activate()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        // 前回の強制終了で残った作りかけのキャッシュを片付ける（二重起動はしないので他に書き手はいない）
        Task.detached(priority: .utility) { CacheStore.shared.removeStalePartials() }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ notification: Notification) {
        // 作成途中のプロキシなどを残さない（完成していないキャッシュは使われないが、場所を取る）
        model?.closeDocument()
        CacheStore.shared.discardActivePartials()
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let model, model.exportProgress != nil else { return .terminateNow }
        let alert = NSAlert()
        alert.messageText = L10n.tr("書き出し中です")
        alert.informativeText = L10n.tr("終了すると書き出しを中止します。")
        alert.addButton(withTitle: L10n.tr("中止して終了"))
        alert.addButton(withTitle: L10n.tr("キャンセル"))
        guard alert.runModal() == .alertFirstButtonReturn else { return .terminateCancel }
        model.cancelExport()
        return .terminateNow
    }
}

/// 開ける形式。
enum AppFileTypes {
    static let project = UTType(exportedAs: "app.split.project", conformingTo: .json)
    static var openable: [UTType] {
        [.movie, .mpeg4Movie, .quickTimeMovie, .avi, project] + ["mkv", "webm", "m2ts", "mts"].compactMap { UTType(filenameExtension: $0) }
    }
}

// MARK: - メニュー

struct SplitCommands: Commands {
    let model: EditorModel

    var body: some Commands {
        CommandGroup(replacing: .newItem) {
            Button("動画を開く…") { model.presentOpenPanel() }.keyboardShortcut("o")
            Button("フォルダを開く（連続タイムライン）…") { model.presentOpenFolderPanel() }.keyboardShortcut("o", modifiers: [.command, .shift])
        }
        CommandGroup(replacing: .saveItem) {
            Button("プロジェクトを保存") { model.saveProject() }.keyboardShortcut("s").disabled(!model.hasMedia)
            Button("プロジェクトを別名で保存…") { model.saveProject(as: true) }.keyboardShortcut("s", modifiers: [.command, .shift]).disabled(!model.hasMedia)
            Divider()
            Button("書き出し") { model.startExport() }.keyboardShortcut("e").disabled(!model.canStartExport)
            Button("書き出しを中止") { model.cancelExport() }.disabled(model.exportProgress == nil)
        }
        CommandGroup(replacing: .undoRedo) {
            Button(model.undoLabel.map { L10n.tr("取り消す: %@", $0) } ?? L10n.tr("取り消す")) { model.undo() }.keyboardShortcut("z").disabled(!model.canUndo)
            Button(model.redoLabel.map { L10n.tr("やり直す: %@", $0) } ?? L10n.tr("やり直す")) { model.redo() }.keyboardShortcut("z", modifiers: [.command, .shift]).disabled(!model.canRedo)
        }
        CommandMenu("再生") {
            Button(L10n.tr(model.isPlaying ? "一時停止  (Space)" : "再生  (Space)")) { model.togglePlay() }.disabled(!model.hasMedia)
            Divider()
            Button("1 フレーム戻る  (←)") { model.step(-1) }.disabled(!model.hasMedia)
            Button("1 フレーム進む  (→)") { model.step(1) }.disabled(!model.hasMedia)
            Button("5 秒戻る  (⇧←)") { model.skip(seconds: -5) }.disabled(!model.hasMedia)
            Button("5 秒進む  (⇧→)") { model.skip(seconds: 5) }.disabled(!model.hasMedia)
            Divider()
            Button("In 点をセット  (I)") { model.setInPoint() }.disabled(!model.hasMedia)
            Button("Out 点をセット  (O)") { model.setOutPoint() }.disabled(!model.hasMedia)
            Button("In/Out を解除") { model.clearInOut() }.disabled(model.state.inOutRange == nil)
            Button("クリップに追加  (A)") { model.addClip() }.disabled(model.state.inOutRange == nil)
            Divider()
            Toggle("ループ再生  (L)", isOn: Binding(get: { model.loop }, set: { model.loop = $0 }))
            Button("In の 2 秒前から確認") { model.review(.aroundIn) }.disabled(model.state.inOutRange == nil)
            Button("Out の前後を確認") { model.review(.aroundOut) }.disabled(model.state.inOutRange == nil)
            Toggle("ミュート  (M)", isOn: Binding(get: { model.isMuted }, set: { model.isMuted = $0 }))
        }
        CommandMenu("タイムライン") {
            Toggle("カッターモード  (C)", isOn: Binding(get: { model.cutterMode }, set: { if $0 != model.cutterMode { model.toggleCutterMode() } }))
            Button("再生ヘッドの位置でカット") { model.cutAtPlayhead() }.keyboardShortcut("b").disabled(!model.hasMedia)
            Toggle("キーフレームに吸着", isOn: Binding(get: { model.snapToKeyframes }, set: { model.snapToKeyframes = $0 }))
            Divider()
            Button("拡大") { model.zoom(by: 2) }.keyboardShortcut("=").disabled(!model.hasMedia)
            Button("縮小") { model.zoom(by: 0.5) }.keyboardShortcut("-").disabled(!model.hasMedia)
            Button("全体を表示") { model.zoomToFit() }.keyboardShortcut("0").disabled(!model.hasMedia)
            Divider()
            Button("前のシーンへ  ([)") { model.jumpScene(-1) }.disabled(model.scenes.isEmpty)
            Button("次のシーンへ  (])") { model.jumpScene(1) }.disabled(model.scenes.isEmpty)
            Button("今のシーンをクリップに追加  (⇧S)") { model.sceneToClip() }.disabled(!model.hasMedia)
            Button("全シーンをクリップに追加") { model.allScenesToClips() }.disabled(model.scenes.isEmpty)
            Toggle("シーンの切り替わりを自動検出", isOn: Binding(get: { model.detectScenes }, set: { model.detectScenes = $0 }))
            Button("シーン検出をやり直す") { model.redetectScenes() }.disabled(!model.hasMedia)
        }
        CommandGroup(after: .sidebar) {
            Toggle("音声波形を表示", isOn: Binding(get: { model.showWaveform }, set: { model.showWaveform = $0 }))
            Toggle("4K などでプロキシを使う", isOn: Binding(get: { model.useProxy }, set: { model.useProxy = $0 }))
            Toggle("インスペクタを表示", isOn: Binding(get: { model.inspectorShown }, set: { model.inspectorShown = $0 }))
                .keyboardShortcut("i", modifiers: [.command, .option])
        }
    }
}

// MARK: - 修飾キーなしのショートカット

/// I / O / A / C / L / M / Space / ← → / [ ] などの 1 キー操作。
///
/// メニューの keyEquivalent にすると文字入力欄でも反応してしまうため、文字入力中でないときだけ
/// ウィンドウのキー入力を受け取って処理する。
@MainActor
final class KeyboardRouter {
    static let shared = KeyboardRouter()
    private var monitor: Any?
    private weak var model: EditorModel?

    func install(model: EditorModel) {
        self.model = model
        guard monitor == nil else { return }
        monitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            let box = UncheckedEvent(event)
            let handled = MainActor.assumeIsolated { self?.handle(box.event) ?? false }
            return handled ? nil : event
        }
    }

    private func handle(_ event: NSEvent) -> Bool {
        guard let model, event.window?.isKeyWindow == true else { return false }
        // 文字入力中（テキスト欄・名前の編集）は横取りしない
        if let responder = event.window?.firstResponder, responder is NSText || responder is NSTextView { return false }
        let modifiers = event.modifierFlags.intersection([.command, .control, .option, .shift])
        guard !modifiers.contains(.command), !modifiers.contains(.control), !modifiers.contains(.option) else { return false }
        let shift = modifiers.contains(.shift)
        switch event.keyCode {
        case 49: model.togglePlay(); return true                                   // Space
        case 123: shift ? model.skip(seconds: -5) : model.step(-1); return true    // ←
        case 124: shift ? model.skip(seconds: 5) : model.step(1); return true      // →
        case 115: model.seek(to: .zero); return true                               // Home
        case 119: model.seek(to: max(.zero, model.duration - model.frameDuration)); return true  // End
        case 51, 117: model.removeSelectedClip(); return true                      // Delete
        case 53:                                                                   // Esc
            if model.cutterMode { model.toggleCutterMode() } else if model.cropEditing { model.cropEditing = false } else { model.cancelExport() }
            return true
        default: break
        }
        switch event.charactersIgnoringModifiers?.lowercased() {
        case "i": model.setInPoint(); return true
        case "o": model.setOutPoint(); return true
        case "a": model.addClip(); return true
        case "c": model.toggleCutterMode(); return true
        case "l": model.loop.toggle(); model.setStatus(L10n.tr(model.loop ? "ループ再生: ON" : "ループ再生: OFF")); return true
        case "m": model.isMuted.toggle(); return true
        case "[": model.jumpScene(-1); return true
        case "]": model.jumpScene(1); return true
        case "s" where shift: model.sceneToClip(); return true
        default: return false
        }
    }
}

/// NSEvent を MainActor の中へ渡すための入れ物（ローカルモニターはメインスレッドで呼ばれる）。
private struct UncheckedEvent: @unchecked Sendable {
    let event: NSEvent
    init(_ event: NSEvent) { self.event = event }
}

// MARK: - 設定

struct SettingsView: View {
    @Bindable var model: EditorModel
    @ViewState private var notify = Notifier.enabled
    @ViewState private var cacheUsage: [(name: String, size: String)] = []
    @ViewState private var language = AppLanguage.selected
    /// この起動のあとで言語を変えたか（再起動の案内を出す）
    @MainActor private static var languageChanged = false
    @ViewState private var showRestartHint = SettingsView.languageChanged

    var body: some View {
        Form {
            Section {
                Picker("言語", selection: $language) {
                    ForEach(AppLanguage.allCases) { Text($0.displayName).tag($0) }
                }
                .onChange(of: language) { _, value in
                    AppLanguage.select(value)
                    Self.languageChanged = true
                    showRestartHint = true
                }
                if showRestartHint {
                    HStack(alignment: .firstTextBaseline, spacing: Spacing.s) {
                        Label("言語の変更は Split を再起動すると反映されます。", systemImage: "arrow.clockwise")
                            .font(Typography.secondary)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        Spacer(minLength: Spacing.s)
                        if AppLanguage.canRelaunch {
                            Button("今すぐ再起動") { AppLanguage.relaunch(model: model) }
                        }
                    }
                }
                Toggle("完了・失敗を通知で知らせる", isOn: $notify).onChange(of: notify) { _, value in Notifier.enabled = value }
            } header: {
                SectionHeader("一般")
            }

            Section {
                Toggle("4K などでプロキシを使う", isOn: $model.useProxy)
                Text("プレビューだけを軽い 720p で表示します。解析・In/Out・書き出しは常に元の動画を使います。")
                    .font(Typography.secondary).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                Toggle("シーンの切り替わりを自動検出", isOn: $model.detectScenes)
            } header: {
                SectionHeader("プレビューと解析")
            }

            Section {
                LabeledContent("キャッシュ") {
                    HStack(spacing: Spacing.m) {
                        Grid(alignment: .trailing, horizontalSpacing: Spacing.s, verticalSpacing: Spacing.xxs) {
                            ForEach(cacheUsage, id: \.name) { item in
                                GridRow {
                                    Text(item.name).foregroundStyle(.secondary)
                                    Text(item.size).font(Typography.numeric).foregroundStyle(.secondary)
                                }
                            }
                        }
                        .font(Typography.secondary)
                        Button("すべて削除") {
                            CacheStore.shared.removeAll()
                            refresh()
                        }
                    }
                }
            } header: {
                SectionHeader("ストレージ")
            }

            Section {
                LabeledContent("FFmpeg") {
                    if let path = FFmpegTool.locate()?.path {
                        Text(path).font(Typography.technical).foregroundStyle(.secondary).textSelection(.enabled)
                    } else {
                        Text("見つかりません（MKV/WebM/AVI の読み込みと MP3/WebM/MKV の書き出しに必要）")
                            .font(Typography.secondary).foregroundStyle(.secondary)
                            .multilineTextAlignment(.trailing)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            } header: {
                SectionHeader("外部ツール")
            }
        }
        .formStyle(.grouped)
        .frame(width: 560)
        .fixedSize(horizontal: false, vertical: true)
        .onAppear { refresh() }
    }

    private func refresh() {
        let formatter = ByteCountFormatter()
        cacheUsage = CacheStore.Kind.allCases.map { ($0.displayName, formatter.string(fromByteCount: CacheStore.shared.usage($0))) }
    }
}
