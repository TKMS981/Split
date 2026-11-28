import AppKit
import SplitCore
import SplitMedia
import SwiftUI

// MARK: - クリップ一覧（サイドバー）

struct ClipListView: View {
    @Bindable var model: EditorModel
    @ViewState private var renameTemplate = ""
    @ViewState private var showRenameAll = false
    @ViewState private var editingNote: Clip?

    var body: some View {
        _ = model.documentRevision   // hasMedia（文書）は観測されないので版数で知る
        return VStack(spacing: 0) {
            // タブの名前（クリップ）が見出しを兼ねるので、ここは件数と操作だけ
            HStack(spacing: Spacing.s) {
                if !summary.isEmpty {
                    Text(summary).font(Typography.numeric).foregroundStyle(.secondary).lineLimit(1)
                }
                Spacer(minLength: Spacing.xs)
                Menu {
                    Button("すべてチェック") { model.setAllEnabled(true) }
                    Button("すべてチェックを外す") { model.setAllEnabled(false) }
                    Divider()
                    Menu("並べ替えの基準") {
                        ForEach(ClipSortMode.allCases, id: \.self) { mode in Button(mode.displayName) { model.sortClips(mode) } }
                    }
                    Divider()
                    Button("一括リネーム…") { showRenameAll = true }
                    Button("全シーンをクリップに追加") { model.allScenesToClips() }.disabled(model.scenes.isEmpty)
                    Divider()
                    Button("すべて消去", role: .destructive) { model.removeAllClips() }.disabled(model.clips.isEmpty)
                } label: { Image(systemName: "ellipsis.circle") }
                .menuStyle(.borderlessButton)
                .menuIndicator(.hidden)
                .fixedSize()
                .help("クリップの操作")
                .accessibilityLabel("クリップの操作")
            }
            .padding(.horizontal, Spacing.l)
            .padding(.vertical, Spacing.s)

            List(selection: Binding(get: { model.selectedClipID }, set: { model.selectClip($0, seek: true) })) {
                ForEach(Array(model.clips.enumerated()), id: \.element.id) { offset, clip in
                    ClipRow(model: model, clip: clip, number: offset + 1)
                        .tag(clip.id)
                        .contextMenu {
                            Button(L10n.tr(clip.enabled ? "書き出しの対象から外す" : "書き出しの対象にする")) { model.setEnabled(clip.id, !clip.enabled) }
                            Button("メモを編集…") { editingNote = clip }
                            Button("この範囲を In/Out に") {
                                model.setInPoint(clip.start)
                                model.setOutPoint(clip.end)
                            }
                            Divider()
                            Button("削除", role: .destructive) {
                                model.selectClip(clip.id)
                                model.removeSelectedClip()
                            }
                        }
                }
                .onMove { model.moveClips(from: $0, to: $1) }
                .onDelete { offsets in
                    for offset in offsets.sorted(by: >) where model.clips.indices.contains(offset) {
                        model.selectClip(model.clips[offset].id)
                        model.removeSelectedClip()
                    }
                }
            }
            .listStyle(.inset)
            .overlay {
                // 動画が無いのか、動画はあるがクリップが無いのかで、次にすることが違う
                if model.clips.isEmpty {
                    if model.hasMedia {
                        EmptyStateView(systemImage: "scissors", title: "クリップはまだありません",
                                       message: "In と Out を決めて A キーで追加するか、カッター（C）でタイムラインをクリックして分割します。")
                    } else {
                        EmptyStateView(systemImage: "film", title: "動画が開かれていません",
                                       message: "動画を開くと、切り出したクリップがここに並びます。")
                    }
                }
            }
        }
        .sheet(isPresented: $showRenameAll) {
            RenameAllSheet(template: $renameTemplate) { model.renameAll(template: renameTemplate) }
        }
        .sheet(item: $editingNote) { clip in
            NoteSheet(note: clip.note) { model.setNote(clip.id, $0) }
        }
    }

    private var summary: String {
        let state = model.state
        guard state.count > 0 else { return "" }
        return L10n.tr("%1$lld / %2$lld 件 · %3$@", state.enabledCount, state.count, Timecode.formatDuration(state.enabledDuration))
    }
}

struct ClipRow: View {
    @Bindable var model: EditorModel
    let clip: Clip
    let number: Int
    @ViewState private var name = ""

    var body: some View {
        HStack(alignment: .top, spacing: Spacing.s) {
            Toggle("", isOn: Binding(get: { clip.enabled }, set: { model.setEnabled(clip.id, $0) }))
                .labelsHidden()
                .help("書き出しの対象に含める")
                .accessibilityLabel(L10n.tr("%lld 番を書き出す", number))
            VStack(alignment: .leading, spacing: Spacing.xxs) {
                HStack(spacing: Spacing.s) {
                    Text(verbatim: "\(number)")
                        .font(Typography.numeric.weight(.semibold))
                        .foregroundStyle(.secondary)
                        .frame(minWidth: 18, alignment: .leading)
                    TextField(text: $name, prompt: Text("自動命名").foregroundStyle(.tertiary)) { Text("自動命名") }
                        .textFieldStyle(.plain)
                        .font(Typography.emphasized)
                        .onSubmit { model.rename(clip.id, to: name) }
                        .onAppear { name = clip.name }
                        .onChange(of: clip.name) { _, value in name = value }
                    Text(verbatim: Timecode.formatDuration(clip.duration))
                        .font(Typography.numeric)
                        .foregroundStyle(.secondary)
                        .fixedSize()
                }
                Text(verbatim: "\(Timecode.format(clip.start)) – \(Timecode.format(clip.end))")
                    .font(Typography.numeric)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.85)
                if !clip.note.isEmpty {
                    Label(clip.note, systemImage: "tag")
                        .font(Typography.secondary)
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                }
            }
        }
        .opacity(clip.enabled ? 1 : 0.5)
        .padding(.vertical, Spacing.xs)
    }
}

struct RenameAllSheet: View {
    @Binding var template: String
    let apply: () -> Void
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        SheetLayout(title: "一括リネーム", width: 440) {
            VStack(alignment: .leading, spacing: Spacing.s) {
                TextField(text: $template, prompt: Text(verbatim: "{stem}_{index:02d}")) { Text("ファイル名") }
                    .textFieldStyle(.roundedBorder)
                    .font(Typography.technical)
                if let error = NameTemplate.validationError(template) {
                    Label(error, systemImage: "exclamationmark.triangle.fill").font(Typography.secondary).foregroundStyle(Color.failure)
                }
                Text(L10n.tr("空欄にすると自動命名に戻ります。使える変数: %@", NameTemplate.variables.map(\.0).joined(separator: " ")))
                    .font(Typography.secondary).foregroundStyle(.secondary)
                    .lineSpacing(Typography.lineSpacing)
                    .fixedSize(horizontal: false, vertical: true)
            }
        } buttons: {
            Button("キャンセル", role: .cancel) { dismiss() }
            // 不正なテンプレートでは適用できない（理由は入力欄の下に出ている）
            Button("名前を付け直す") { apply(); dismiss() }
                .keyboardShortcut(.defaultAction)
                .disabled(NameTemplate.validationError(template) != nil)
        }
    }
}

struct NoteSheet: View {
    @ViewState var note: String
    let save: (String) -> Void
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        SheetLayout(title: "メモ / ラベル", width: 380) {
            TextField(text: $note, prompt: Text("例: ここ危ない / 景色良い")) { Text("メモ / ラベル") }
                .textFieldStyle(.roundedBorder)
        } buttons: {
            Button("キャンセル", role: .cancel) { dismiss() }
            Button("保存") { save(note); dismiss() }.keyboardShortcut(.defaultAction)
        }
    }
}

// MARK: - 書き出し設定（インスペクタ）

struct ExportInspector: View {
    @Bindable var model: EditorModel
    @ViewState private var showVariables = false
    @ViewState private var showEncoder = false

    var body: some View {
        // 文書（hasMedia・mediaInfo の元）は観測の対象外なので、読み込み・閉じたことを版数で知る
        _ = model.documentRevision
        return Group {
            if model.hasMedia {
                form(model.exportPreview())
            } else {
                // 動画が無いあいだは、触っても意味の無い設定を並べない（クロップ・プロジェクトのタブと同じ扱い）
                EmptyStateView(systemImage: "square.and.arrow.down", title: "書き出す動画がありません",
                               message: "動画を開くと、ここで書き出し方法を設定できます。")
            }
        }
    }

    private func form(_ preview: EditorModel.ExportPreview) -> some View {
        Form {
            Section {
                if model.mode == .batch {
                    Picker("書き出す範囲", selection: $model.exportScope) {
                        ForEach(ExportScope.allCases, id: \.self) { Text($0.displayName).tag($0) }
                    }
                    Toggle("1 本に結合", isOn: $model.exportSettings.mergeClips)
                } else {
                    Text("In〜Out の範囲を 1 本のファイルに書き出します。")
                        .font(Typography.secondary).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            } header: {
                SectionHeader("対象")
            }

            Section {
                Picker("音声", selection: $model.exportSettings.audioMode) {
                    ForEach(ExportSettings.AudioMode.allCases, id: \.self) { Text($0.displayName).tag($0) }
                }
                Picker("画質", selection: $model.exportSettings.videoPreset) {
                    ForEach(ExportSettings.VideoPreset.allCases, id: \.self) { Text($0.displayName).tag($0) }
                }
                .disabled(model.exportSettings.audioMode.isAudioOnly)
                Picker("コンテナ", selection: $model.exportSettings.container) {
                    ForEach(ExportSettings.Container.allCases, id: \.self) { Text($0.displayName).tag($0) }
                }
                .disabled(model.exportSettings.audioMode.isAudioOnly || model.exportSettings.isGIF)
            } header: {
                SectionHeader("形式")
            }

            Section {
                Toggle(isOn: $model.exportSettings.streamCopy) {
                    Text("高速無劣化カット")
                    Text("再エンコードせずに切り出します（ストリームコピー）")
                }
                .disabled(model.exportSettings.requiresReencode)
                Picker(selection: $model.exportSettings.cutAccuracy) {
                    ForEach(ExportSettings.CutAccuracy.allCases, id: \.self) { Text($0.displayName).tag($0) }
                } label: {
                    Text("開始がキーフレーム外のとき")
                }
                .pickerStyle(.radioGroup)
                .disabled(!model.exportSettings.effectiveStreamCopy)
                if let reason = model.exportSettings.reencodeReason {
                    Label(L10n.tr("%@のため再エンコードになります", reason), systemImage: "info.circle")
                        .font(Typography.secondary).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                DisclosureGroup(isExpanded: $showEncoder) {
                    Picker("コーデック", selection: $model.exportSettings.codec) {
                        ForEach(ExportSettings.VideoCodec.allCases, id: \.self) { Text($0.displayName).tag($0) }
                    }
                    Picker("エンコーダー", selection: $model.exportSettings.encoder) {
                        ForEach(ExportSettings.EncoderPreference.allCases, id: \.self) { Text($0.displayName).tag($0) }
                    }
                } label: {
                    LabeledContent("再エンコード") {
                        Text(verbatim: "\(model.exportSettings.codec.displayName) · \(model.exportSettings.encoder.displayName)")
                            .font(Typography.secondary).foregroundStyle(.secondary).lineLimit(1)
                    }
                }
            } header: {
                SectionHeader("無劣化カット")
            }

            Section {
                LabeledContent("フォルダ") {
                    HStack(spacing: Spacing.s) {
                        Text(model.outputDirectory.map { $0.lastPathComponent } ?? L10n.tr("元の動画と同じフォルダ"))
                            .lineLimit(1).truncationMode(.middle)
                            .foregroundStyle(.secondary)
                            .help(model.outputDirectory?.path ?? L10n.tr("元の動画と同じフォルダ"))
                        Button("変更…") { model.chooseOutputDirectory() }
                    }
                }
                if model.outputDirectoryNeedsConfirmation {
                    Label("プロジェクトに保存されていた場所です。最初の書き出しの前に確認します。", systemImage: "exclamationmark.shield")
                        .font(Typography.secondary).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                LabeledContent("ファイル名") {
                    HStack(spacing: Spacing.s) {
                        TextField(text: $model.exportSettings.nameTemplate, prompt: Text(verbatim: NameTemplate.defaultTemplate)) {
                            Text("ファイル名")
                        }
                        .labelsHidden()
                        .font(Typography.technical)
                        Button("変数…") { showVariables.toggle() }
                            .popover(isPresented: $showVariables) { TemplateVariablesView(template: model.exportSettings.nameTemplate) }
                    }
                }
                if let error = NameTemplate.validationError(model.exportSettings.nameTemplate) {
                    // 何が悪いかに加えて、このまま書き出すとどうなるか（既定の名前になる）を言う
                    Label(L10n.tr("%@ 直すまでは既定の名前（{stem}_{index:02d}）で書き出します。", error),
                          systemImage: "exclamationmark.triangle.fill")
                        .font(Typography.secondary).foregroundStyle(Color.failure)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Toggle("同名のファイルを上書きする", isOn: $model.exportSettings.overwrite)
            } header: {
                SectionHeader("保存先")
            }

            // 書き出せない理由は下端の書き出しボタンの上に出すので、ここでは見通しだけを出す
            switch preview {
            case .unavailable:
                EmptyView()
            case .analyzing:
                Section {
                    HStack(spacing: Spacing.s) {
                        ProgressView().controlSize(.small)
                        Text("キーフレームを解析中…").font(Typography.secondary).foregroundStyle(.secondary)
                    }
                } header: {
                    SectionHeader("書き出し方式の見通し")
                }
            case .planned(let decisions):
                Section {
                    ForEach(Array(decisions.prefix(6).enumerated()), id: \.offset) { _, decision in
                        MethodRow(filename: decision.filename, method: decision.method)
                    }
                    if decisions.count > 6 {
                        Text(L10n.tr("ほか %lld 件", decisions.count - 6)).font(Typography.secondary).foregroundStyle(.secondary)
                    }
                } header: {
                    SectionHeader("書き出し方式の見通し")
                }
            }
        }
        .formStyle(.grouped)
        // 主な操作（書き出し）はスクロールしなくても常に見えるように下端へ固定する
        .safeAreaInset(edge: .bottom, spacing: 0) {
            VStack(alignment: .leading, spacing: Spacing.s) {
                if let progress = model.exportProgress {
                    VStack(alignment: .leading, spacing: Spacing.xs) {
                        Text(verbatim: "\(progress.filename) — \(progress.methodLabel)")
                            .font(Typography.secondary).lineLimit(2)
                        ProgressView(value: progress.fraction)
                        ForEach(progress.notes, id: \.self) {
                            Label($0, systemImage: "exclamationmark.triangle").font(Typography.caption).foregroundStyle(Color.warning)
                        }
                    }
                } else if let reason = Self.unavailableReason(preview) {
                    // 押しても書き出せない理由を、押す前にボタンのすぐ上で示す
                    Label(reason, systemImage: "info.circle")
                        .font(Typography.secondary).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Button {
                    model.startExport()
                } label: {
                    Text(model.exportTargetCount > 0 ? L10n.tr("書き出し（%lld 件）", model.exportTargetCount) : L10n.tr("書き出し"))
                        .font(Typography.button)
                        .frame(maxWidth: .infinity)
                }
                .controlSize(.large)
                .prominentButton()
                .disabled(!model.canStartExport || Self.unavailableReason(preview) != nil)
            }
            .padding(Spacing.l)
            .background(.bar)
            .overlay(alignment: .top) { Divider() }
        }
    }

    /// 書き出せない理由（書き出せる・解析中なら nil）。
    static func unavailableReason(_ preview: EditorModel.ExportPreview) -> String? {
        if case .unavailable(let reason) = preview { return reason }
        return nil
    }
}

/// 書き出し方式の見通しの 1 行（方式ごとにアイコンと色を変える）。
struct MethodRow: View {
    let filename: String
    let method: ExportMethod

    var body: some View {
        HStack(alignment: .top, spacing: Spacing.s) {
            Image(systemName: icon).foregroundStyle(tint).frame(width: 16)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: Spacing.xxs) {
                Text(filename).font(Typography.technical).lineLimit(1).truncationMode(.middle)
                Text(method.label).font(Typography.secondary).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private var icon: String {
        switch method {
        case .passthroughExact: "checkmark.seal.fill"
        case .passthroughRounded: "arrow.left.to.line"
        case .reencode: "gearshape.2"
        }
    }

    private var tint: Color {
        switch method {
        case .passthroughExact: .success
        case .passthroughRounded: .warning
        case .reencode: .accentColor
        }
    }
}

/// ファイル名テンプレートで使える変数と出力例（旧版の「変数…」）。
struct TemplateVariablesView: View {
    let template: String

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.m) {
            Text("ファイル名に使える変数").font(Typography.title)
            Grid(alignment: .leading, horizontalSpacing: Spacing.m, verticalSpacing: Spacing.xs) {
                ForEach(NameTemplate.variables, id: \.0) { variable, meaning, example in
                    GridRow {
                        Text(verbatim: variable).font(Typography.technical)
                        Text(meaning).font(Typography.secondary).foregroundStyle(.secondary)
                            .multilineTextAlignment(.leading)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, alignment: .leading)
                        Text(verbatim: example).font(Typography.technical).foregroundStyle(.secondary)
                    }
                }
            }
            Divider()
            let sample = Clip(range: TimeRange(seconds: 12.5, 18.25), note: L10n.tr("景色良い"))
            Text(L10n.tr("出力例: %@", NameTemplate.render(template, stem: "holiday", index: 3, clip: sample) + ".mp4"))
                .font(Typography.technical)
                .textSelection(.enabled)
            Text("{index:02d} のように桁数を指定できます。個別に名前を付けたクリップはその名前が優先されます。")
                .font(Typography.secondary).foregroundStyle(.secondary)
                .lineSpacing(Typography.lineSpacing)
                .multilineTextAlignment(.leading)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(Spacing.l)
        .frame(width: 480)
    }
}

// MARK: - 書き出し結果

/// 書き出しの結果。成功したファイルは、その場で共有（AirDrop など、macOS 標準の共有）や Finder 表示ができる。
/// 中止したときは表示しない（EditorModel が結果を渡さない）。共有シートを自動では開かない。
struct ExportResultSheet: View {
    @Bindable var model: EditorModel
    let summary: ExportSummary
    @Environment(\.dismiss) private var dismiss

    /// 共有・Finder 表示の対象（成功し、実際にファイルがあるもの）
    private var producedFiles: [URL] {
        summary.succeeded.map(\.destination).filter { FileManager.default.fileExists(atPath: $0.path) }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: Spacing.l) {
            header
            if summary.items.count == 1, let item = summary.items.first {
                ResultItemRow(item: item, prominent: true)
                    .padding(Spacing.m)
                    .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: Radius.medium))
            } else {
                List(summary.items, id: \.destination) { item in
                    ResultItemRow(item: item, prominent: false)
                        .contextMenu {
                            if item.ok, FileManager.default.fileExists(atPath: item.destination.path) {
                                Button("Finder で表示") { NSWorkspace.shared.activateFileViewerSelecting([item.destination]) }
                                ShareLink(item: item.destination) { Label("共有…", systemImage: "square.and.arrow.up") }
                            }
                        }
                }
                .frame(minHeight: 160, maxHeight: 300)
                .clipShape(RoundedRectangle(cornerRadius: Radius.medium))
            }
            HStack(spacing: Spacing.s) {
                Button("ログを保存…") { saveLog() }
                Spacer(minLength: Spacing.s)
                let files = producedFiles
                if !files.isEmpty {
                    Button {
                        NSWorkspace.shared.activateFileViewerSelecting(files)
                    } label: {
                        Label("Finder で表示", systemImage: "folder")
                    }
                    ShareLink(items: files) {
                        Label("共有…", systemImage: "square.and.arrow.up")
                    }
                    .help("AirDrop・メール・メッセージなど、macOS の共有で送ります")
                }
                Button("完了") { dismiss() }.keyboardShortcut(.defaultAction)
            }
        }
        .padding(Spacing.xl)
        .frame(width: 560)
    }

    private var header: some View {
        HStack(alignment: .top, spacing: Spacing.m) {
            Image(systemName: headerIcon)
                .font(.system(size: 34, weight: .regular))
                .foregroundStyle(headerTint)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: Spacing.xs) {
                Text(headerTitle).font(Typography.title)
                Text(headerDetail).font(Typography.secondary).foregroundStyle(.secondary)
            }
        }
    }

    private var headerIcon: String {
        if summary.ok { return "checkmark.circle.fill" }
        return summary.succeeded.isEmpty ? "xmark.octagon.fill" : "exclamationmark.triangle.fill"
    }

    private var headerTint: Color {
        if summary.ok { return .success }
        return summary.succeeded.isEmpty ? .failure : .warning
    }

    private var headerTitle: String {
        if summary.ok { return L10n.tr("書き出しが完了しました") }
        return L10n.tr(summary.succeeded.isEmpty ? "書き出しに失敗しました" : "書き出しに失敗した項目があります")
    }

    private var headerDetail: String {
        L10n.tr("%1$lld 件成功 · %2$lld 件失敗 · %3$.1f 秒", summary.succeeded.count, summary.failed.count, summary.elapsed)
    }

    private func saveLog() {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = "split_export_log.txt"
        guard panel.runModal() == .OK, let url = panel.url else { return }
        let sources = summary.items.isEmpty ? [] : [summary.items[0].destination]
        try? summary.logText(settings: model.exportSettings, sources: sources).write(to: url, atomically: true, encoding: .utf8)
    }
}

/// 書き出し結果の 1 項目。
struct ResultItemRow: View {
    let item: ExportItemResult
    let prominent: Bool

    var body: some View {
        HStack(alignment: .top, spacing: Spacing.m) {
            if prominent, item.ok {
                Image(nsImage: NSWorkspace.shared.icon(forFile: item.destination.path))
                    .resizable().frame(width: 40, height: 40)
                    .accessibilityHidden(true)
            } else {
                Image(systemName: item.ok ? "checkmark.circle.fill" : "xmark.circle.fill")
                    .foregroundStyle(item.ok ? Color.success : Color.failure)
                    .accessibilityHidden(true)
            }
            VStack(alignment: .leading, spacing: Spacing.xxs) {
                Text(item.filename)
                    .font(prominent ? Typography.emphasized : Typography.body)
                    .lineLimit(2).truncationMode(.middle)
                    .textSelection(.enabled)
                Text(verbatim: item.method.label + (item.encoder.isEmpty ? "" : " · \(item.encoder)"))
                    .font(Typography.secondary).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                if let error = item.error {
                    Text(error).font(Typography.secondary).foregroundStyle(Color.failure).textSelection(.enabled)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: 0)
        }
        .accessibilityElement(children: .combine)
    }
}
