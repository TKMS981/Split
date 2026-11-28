import AppKit
import SplitCore
import SplitMedia
import SplitRender
import SwiftUI
import UniformTypeIdentifiers

/// メインウィンドウ。
///
/// ```
/// ┌ ツールバー ─────────────────────────────┐
/// │ プレビュー（主役）          │ 右パネル  │
/// │                            │（タブ）    │
/// ├ 再生コントロール ─────────────────────────┤
/// │ タイムライン                              │
/// └ ステータス ──────────────────────────────┘
/// ```
/// プレビューの左には何も置かない。操作の対象（クリップ・書き出し・クロップ・プロジェクト）は右パネルのタブに集める。
struct ContentView: View {
    @Bindable var model: EditorModel
    @ViewState private var dropTargeted = false

    /// 右パネルの幅（ウィンドウの幅に合わせて 300〜400pt。プレビューを狭くしすぎない）
    static func panelWidth(forWindowWidth width: CGFloat) -> CGFloat {
        min(400, max(300, width * 0.27))
    }

    var body: some View {
        GeometryReader { geometry in
            VStack(spacing: 0) {
                HStack(spacing: 0) {
                    PreviewArea(model: model)
                        .frame(minWidth: 420, maxWidth: .infinity, minHeight: 240, maxHeight: .infinity)
                    if model.inspectorShown {
                        Divider()
                        InspectorPanel(model: model)
                            .frame(width: Self.panelWidth(forWindowWidth: geometry.size.width))
                    }
                }
                Divider()
                // 再生コントロールとタイムラインは 1 つの編集面（同じ背景、間に線を引かない）
                VStack(spacing: 0) {
                    TransportBar(model: model)
                    TimelineRepresentable(model: model)
                        .frame(height: TimelineCanvas.preferredHeight)
                }
                .background(Color(nsColor: .controlBackgroundColor))
                Divider()
                StatusBar(model: model)
            }
        }
        .overlay {
            if dropTargeted {
                RoundedRectangle(cornerRadius: Radius.large).strokeBorder(Color.accentColor, lineWidth: 3).padding(Spacing.s)
                    .accessibilityHidden(true)
            }
        }
        .dropDestination(for: URL.self) { urls, _ in
            model.open(urls)
            return !urls.isEmpty
        } isTargeted: { dropTargeted = $0 }
        .toolbar { toolbar }
        .navigationTitle(model.title)
        .navigationSubtitle(model.isDirty ? L10n.tr("編集済み") : "")
        .sheet(item: $model.folderRequest) { request in
            FolderImportSheet(model: model, request: request)
        }
        .sheet(isPresented: Binding(get: { model.exportResult != nil }, set: { if !$0 { model.exportResult = nil; DockProgress.shared.reset() } })) {
            if let summary = model.exportResult { ExportResultSheet(model: model, summary: summary) }
        }
        // 他人から受け取ったプロジェクトの保存先へ、確かめずに書き出さない
        .alert("プロジェクトに保存されていた場所に書き出しますか？", isPresented: $model.confirmOutputDirectory) {
            Button("この場所に書き出す") { model.confirmOutputDirectoryAndExport() }
            Button("別の場所を選ぶ…") { model.chooseOutputDirectory(thenExport: true) }
            Button("キャンセル", role: .cancel) {}
        } message: {
            Text(L10n.tr("書き出し先: %@", model.outputDirectoryForConfirmation))
        }
        .alert("GIF が長くなります", isPresented: $model.confirmLongGIF) {
            Button("書き出す") { model.startExport(confirmed: true) }
            Button("キャンセル", role: .cancel) {}
        } message: {
            Text("30 秒を超えるクリップを GIF にすると、ファイルが非常に大きくなります。")
        }
    }

    @ToolbarContentBuilder
    private var toolbar: some ToolbarContent {
        ToolbarItemGroup(placement: .navigation) {
            Button { model.presentOpenPanel() } label: { Label("開く", systemImage: "folder") }
                .help("動画を開く (⌘O)")
            Button { model.undo() } label: { Label("取り消す", systemImage: "arrow.uturn.backward") }
                .disabled(!model.canUndo)
                .help(model.undoLabel.map { L10n.tr("取り消す: %@", $0) } ?? L10n.tr("取り消す (⌘Z)"))
            Button { model.redo() } label: { Label("やり直す", systemImage: "arrow.uturn.forward") }
                .disabled(!model.canRedo)
                .help(model.redoLabel.map { L10n.tr("やり直す: %@", $0) } ?? L10n.tr("やり直す (⇧⌘Z)"))
        }
        ToolbarItemGroup(placement: .principal) {
            Picker("モード", selection: $model.mode) {
                ForEach(EditMode.allCases, id: \.self) { Text($0.displayName).tag($0) }
            }
            .pickerStyle(.segmented)
            .fixedSize()
            .help("単一: In〜Out の 1 箇所 / 複数一括: クリップ一覧をまとめて書き出す")
        }
        ToolbarItemGroup(placement: .primaryAction) {
            Toggle(isOn: Binding(get: { model.cutterMode }, set: { if $0 != model.cutterMode { model.toggleCutterMode() } })) {
                Label("カッター", systemImage: "scissors")
            }
            .help("カッターモード (C)。タイムラインをクリックした位置で分割します")
            Toggle(isOn: $model.snapToKeyframes) { Label("キーフレームに吸着", systemImage: "diamond") }
                .help("In/Out とカット位置をキーフレームへ吸着（無劣化カットのズレを防ぐ）")
        }
        ToolbarItem(placement: .primaryAction) {
            Button { model.startExport() } label: {
                Label("書き出し", systemImage: "square.and.arrow.down").labelStyle(.titleAndIcon)
            }
            .prominentButton()
            .disabled(!model.canStartExport)
            .help("書き出し (⌘E)")
        }
        ToolbarItem(placement: .primaryAction) {
            Button { model.inspectorShown.toggle() } label: { Label("インスペクタ", systemImage: "sidebar.trailing") }
                .help("インスペクタを表示 / 非表示 (⌥⌘I)")
        }
    }
}

// MARK: - プレビュー

struct PreviewArea: View {
    @Bindable var model: EditorModel

    var body: some View {
        ZStack {
            MetalViewRepresentable(view: model.preview.view)
                .accessibilityLabel("プレビュー")
                .onTapGesture { if !model.cropEditing { model.togglePlay() } }
            if model.cropEditing, let info = model.mediaInfo, info.hasVideo {
                CropOverlay(model: model, aspect: CGFloat(info.displaySize.width) / CGFloat(max(1, info.displaySize.height)))
            }
            if !model.hasMedia {
                Group {
                    if model.isLoading {
                        VStack(spacing: Spacing.m) {
                            ProgressView().controlSize(.regular)
                            Text("読み込み中…").font(Typography.body).foregroundStyle(.secondary)
                        }
                    } else if let error = model.openError {
                        // 開けなかったとき: 何が起きたかをここで示し、同じ場所からやり直せるようにする
                        // （ステータスバーには繰り返さない）
                        EmptyStateView(systemImage: "exclamationmark.triangle", title: "開けませんでした",
                                       verbatimMessage: error) {
                            openButtons
                        }
                    } else {
                        // ボタンが「開く」を言うので、見出しは状態（何をすればよいか）を言う
                        EmptyStateView(systemImage: "film", title: "動画をここへドロップ",
                                       message: "フォルダをドロップすると、中の動画を 1 本のタイムラインにつなげます。") {
                            openButtons
                        }
                    }
                }
                // プレビューの背景は常に黒なので、ライトモードでも暗い配色で読めるようにする
                .environment(\.colorScheme, .dark)
            }
        }
        .background(Color.previewBackground)
    }

    private var openButtons: some View {
        HStack(spacing: Spacing.s) {
            Button("動画を開く…") { model.presentOpenPanel() }
                .prominentButton()
                .help("動画を開く (⌘O)")
            Button("フォルダを開く…") { model.presentOpenFolderPanel() }
                .glassButton()
                .help("フォルダを連続タイムラインとして開く (⇧⌘O)")
        }
        .controlSize(.large)
        .padding(.top, Spacing.xs)
    }
}

struct PositionLabelRepresentable: NSViewRepresentable {
    let label: PositionLabelView
    func makeNSView(context: Context) -> PositionLabelView { label }
    func updateNSView(_ nsView: PositionLabelView, context: Context) {}
}

struct MetalViewRepresentable: NSViewRepresentable {
    let view: MetalVideoView
    func makeNSView(context: Context) -> MetalVideoView { view }
    func updateNSView(_ nsView: MetalVideoView, context: Context) {}
}

/// クロップ範囲の指定（プレビュー上をドラッグ）。範囲は解像度に依存しない割合で持つ。
struct CropOverlay: View {
    @Bindable var model: EditorModel
    let aspect: CGFloat
    @ViewState private var dragStart: CGPoint?

    var body: some View {
        GeometryReader { geometry in
            let video = videoRect(in: geometry.size)
            let crop = model.exportSettings.crop.map {
                CGRect(x: video.minX + $0.x * video.width, y: video.minY + $0.y * video.height,
                       width: $0.width * video.width, height: $0.height * video.height)
            } ?? video
            ZStack(alignment: .topLeading) {
                Path { path in
                    path.addRect(video)
                    path.addRect(crop)
                }
                .fill(Color.black.opacity(0.55), style: FillStyle(eoFill: true))
                Rectangle().path(in: crop).stroke(Color.yellow, lineWidth: 1.5)
                if let size = pixelSize(crop: crop, video: video) {
                    Text(size).font(Typography.numeric).padding(.horizontal, Spacing.s).padding(.vertical, Spacing.xxs)
                        .background(.black.opacity(0.6), in: RoundedRectangle(cornerRadius: Radius.small))
                        .foregroundStyle(.yellow)
                        .position(x: crop.midX, y: max(12, crop.minY - 12))
                }
                if model.exportSettings.crop == nil {
                    Text("ドラッグして切り抜く範囲を指定します（Esc で終了）")
                        .font(Typography.secondary).foregroundStyle(.primary)
                        .padding(.horizontal, Spacing.m).padding(.vertical, Spacing.xs)
                        .controlGlass(in: Capsule())
                        .environment(\.colorScheme, .dark)
                        .position(x: video.midX, y: video.minY + 24)
                        .allowsHitTesting(false)
                }
            }
            .contentShape(Rectangle())
            .gesture(DragGesture(minimumDistance: 2).onChanged { value in
                let start = dragStart ?? value.startLocation
                dragStart = start
                let rect = CGRect(x: min(start.x, value.location.x), y: min(start.y, value.location.y),
                                  width: abs(value.location.x - start.x), height: abs(value.location.y - start.y)).intersection(video)
                guard !rect.isNull, rect.width > 4, rect.height > 4 else { return }
                model.setCrop(ExportSettings.CropRatio(x: (rect.minX - video.minX) / video.width, y: (rect.minY - video.minY) / video.height,
                                                       width: rect.width / video.width, height: rect.height / video.height))
            }.onEnded { _ in dragStart = nil })
        }
    }

    private func videoRect(in size: CGSize) -> CGRect {
        let scale = min(size.width / aspect, size.height)
        let width = scale * aspect, height = scale
        return CGRect(x: (size.width - width) / 2, y: (size.height - height) / 2, width: width, height: height)
    }

    private func pixelSize(crop: CGRect, video: CGRect) -> String? {
        guard let info = model.mediaInfo, let ratio = model.exportSettings.crop,
              let rect = ratio.pixelRect(frameWidth: info.width, frameHeight: info.height) else { return nil }
        return "\(rect.width) × \(rect.height)"
    }
}

// MARK: - 再生コントロール

struct TransportBar: View {
    @Bindable var model: EditorModel

    var body: some View {
        HStack(spacing: Spacing.m) {
            HStack(spacing: Spacing.xxs) {
                Button { model.skip(seconds: -5) } label: { Image(systemName: "gobackward.5") }.help("5 秒戻る (⇧←)")
                    .accessibilityLabel("5 秒戻る")
                Button { model.step(-1) } label: { Image(systemName: "backward.frame") }.help("1 フレーム戻る (←)")
                    .accessibilityLabel("1 フレーム戻る")
                Button { model.togglePlay() } label: {
                    Image(systemName: model.isPlaying ? "pause.fill" : "play.fill").font(.title3).frame(width: 22)
                }
                .help("再生 / 一時停止 (Space)")
                .accessibilityLabel(L10n.tr(model.isPlaying ? "一時停止" : "再生開始"))
                Button { model.step(1) } label: { Image(systemName: "forward.frame") }.help("1 フレーム進む (→)")
                    .accessibilityLabel("1 フレーム進む")
                Button { model.skip(seconds: 5) } label: { Image(systemName: "goforward.5") }.help("5 秒進む (⇧→)")
                    .accessibilityLabel("5 秒進む")
            }
            .buttonStyle(.borderless)
            .controlSize(.large)
            .disabled(!model.hasMedia)

            // 再生中は毎フレーム変わるので SwiftUI を通さず AppKit のラベルを直接書き換える
            PositionLabelRepresentable(label: model.preview.positionLabel)
                .fixedSize()

            Divider().frame(height: 18)

            // 幅が足りないときは、入力欄 → 音量スライダーと確認再生の順に省く（列の外へはみ出さない）。
            // 時刻表示（AppKit のビュー 1 つ）は候補の外に置く（候補は寸法を測るために全部作られるため）
            ViewThatFits(in: .horizontal) {
                trailingControls(fields: true, extras: true)
                trailingControls(fields: false, extras: true)
                trailingControls(fields: false, extras: false)
            }
        }
        .padding(.horizontal, Spacing.m)
        .padding(.vertical, Spacing.s)
        .fixedSize(horizontal: false, vertical: true)
    }

    private func trailingControls(fields: Bool, extras: Bool) -> some View {
        HStack(spacing: Spacing.m) {
            inOutControls(withFields: fields)
                .disabled(!model.hasMedia)
            Spacer(minLength: Spacing.xs)
            Toggle(isOn: $model.loop) { Image(systemName: "repeat") }.toggleStyle(.button).help("In-Out のループ再生 (L)")
                .accessibilityLabel("ループ再生")
            if extras {
                Menu {
                    Button("In の 2 秒前から確認") { model.review(.aroundIn) }
                    Button("Out の前後を確認") { model.review(.aroundOut) }
                } label: { Image(systemName: "eye") }
                .menuStyle(.borderlessButton).fixedSize().help("カット位置の前後を確認再生")
                .accessibilityLabel("確認再生")
            }
            Button { model.isMuted.toggle() } label: { Image(systemName: model.isMuted ? "speaker.slash" : "speaker.wave.2") }
                .buttonStyle(.borderless).help("ミュート (M)")
                .accessibilityLabel("ミュート")
            if extras {
                Slider(value: $model.volume, in: 0...1).frame(minWidth: 50, maxWidth: 80).accessibilityLabel("音量")
            }
        }
    }

    /// In / Out と追加の操作（Liquid Glass のボタン。近くに並ぶので 1 つの入れ物にまとめる）。
    private func inOutControls(withFields: Bool) -> some View {
        GlassGroup(spacing: Spacing.s) {
            HStack(spacing: Spacing.s) {
                HStack(spacing: Spacing.xs) {
                    Button { model.setInPoint() } label: { markerLabel("In", color: .inPoint) }
                        .glassButton().fixedSize().help("In 点をセット (I)")
                    if withFields { TimecodeField(value: model.state.inPoint, placeholder: "In") { model.setInPoint($0) } }
                }
                HStack(spacing: Spacing.xs) {
                    Button { model.setOutPoint() } label: { markerLabel("Out", color: .outPoint) }
                        .glassButton().fixedSize().help("Out 点をセット (O)")
                    if withFields { TimecodeField(value: model.state.outPoint, placeholder: "Out") { model.setOutPoint($0) } }
                }
                if let range = model.state.inOutRange {
                    Text(Timecode.formatDuration(range.duration)).font(Typography.numeric).foregroundStyle(.secondary).fixedSize()
                        .help("In〜Out の長さ")
                }
                Button { model.addClip() } label: { Image(systemName: "plus") }
                    .glassButton().help("In〜Out をクリップに追加 (A)")
                    .accessibilityLabel("クリップに追加")
            }
        }
    }

    /// In / Out のボタンの中身（タイムラインの目印と同じ色の点を付ける）。
    private func markerLabel(_ title: String, color: Color) -> some View {
        HStack(spacing: Spacing.xs) {
            Circle().fill(color).frame(width: 7, height: 7)
            Text(verbatim: title).font(Typography.button)
        }
    }
}

/// タイムコードの直接入力欄。
///
/// 読めない値で確定したときは、打った文字を残したまま枠を赤くし、理由をツールチップと VoiceOver で伝える
/// （黙って元に戻すと、何が悪かったのか分からない）。打ち直し始めると表示を消し、確定せずに離れたら元の値に戻す。
/// 空にして確定したときは何も変えない。
struct TimecodeField: View {
    let value: MediaTime?
    let placeholder: String
    let commit: (MediaTime) -> Void
    @ViewState private var text = ""
    @ViewState private var error: String?
    @FocusState private var focused: Bool

    var body: some View {
        TextField(text: $text, prompt: Text(verbatim: placeholder)) { Text(verbatim: placeholder) }
            .font(Typography.numeric)
            .frame(width: 100)
            .textFieldStyle(.roundedBorder)
            .focused($focused)
            .overlay {
                if error != nil {
                    RoundedRectangle(cornerRadius: Radius.small).strokeBorder(Color.failure, lineWidth: 1.5)
                        .allowsHitTesting(false)
                }
            }
            .help(error ?? L10n.tr("時刻を入力して Return で確定（例: 01:23.500）"))
            .accessibilityHint(error ?? "")
            .onSubmit(submit)
            .onAppear { text = formatted(value) }
            .onChange(of: value) { _, newValue in if !focused { text = formatted(newValue) } }
            .onChange(of: text) { _, _ in error = nil }
            .onChange(of: focused) { _, isFocused in
                guard !isFocused else { return }
                error = nil
                text = formatted(value)
            }
    }

    private func submit() {
        if let parsed = Timecode.parse(text) {
            error = nil
            commit(parsed)
            text = formatted(parsed)
        } else if let message = Timecode.parseError(text) {
            error = message
            NSSound.beep()
            AccessibilityNotification.Announcement(message).post()
        } else {
            text = formatted(value)
        }
    }

    private func formatted(_ time: MediaTime?) -> String { time.map { Timecode.format($0) } ?? "" }
}

struct StatusBar: View {
    @Bindable var model: EditorModel

    var body: some View {
        _ = model.documentRevision   // hasMedia（文書）は観測されないので版数で知る
        return HStack(spacing: Spacing.s) {
            // 動画を開く前の案内と、開けなかったときのエラーはプレビューに出しているので、ここでは繰り返さない
            // （それ以外のエラーと読み込み中は出す）
            let visible = (model.hasMedia || model.isLoading || model.status.isError) && !(model.openError != nil && !model.hasMedia)
            if visible && model.status.isError {
                Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(Color.failure)
                    .accessibilityHidden(true)
            }
            if visible {
                Text(model.status.text)
                    .foregroundStyle(model.status.isError ? Color.failure : Color.secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .help(model.status.text)
            }
            Spacer(minLength: Spacing.s)
            if let progress = model.exportProgress {
                ProgressView(value: progress.overall).frame(width: 120).controlSize(.small)
                Text(verbatim: "\(progress.index + 1)/\(progress.total)").font(Typography.numeric).foregroundStyle(.secondary)
                Button("中止") { model.cancelExport() }.controlSize(.small)
            }
            if let value = model.proxyProgress { StatusBadge(text: badgeText("プロキシ", value), systemImage: "bolt") }
            if let value = model.sceneProgress { StatusBadge(text: badgeText("シーン", value), systemImage: "film.stack") }
            if let value = model.waveformProgress, value < 1 { StatusBadge(text: badgeText("波形", value), systemImage: "waveform") }
            if model.proxyActive {
                StatusBadge(text: L10n.tr("プロキシ表示"), systemImage: "bolt.fill")
                    .help("プレビューは軽量なプロキシで表示しています。解析・In/Out・書き出しは元の動画を使います。")
            }
        }
        .font(Typography.secondary)
        .padding(.horizontal, Spacing.m)
        .padding(.vertical, Spacing.xs + 1)
        .frame(minHeight: 26)
        .background(.bar)
    }

    private func badgeText(_ title: String, _ value: Double) -> String {
        "\(L10n.tr(title)) \(Int(value * 100))%"
    }
}

// MARK: - タイムライン

struct TimelineRepresentable: NSViewRepresentable {
    @Bindable var model: EditorModel

    func makeNSView(context: Context) -> TimelineCanvas {
        let view = TimelineCanvas(frame: .zero)
        view.model = model
        model.timelineView = view
        return view
    }

    func updateNSView(_ view: TimelineCanvas, context: Context) {
        // 依存する値を読んで、変わったら描き直す（再生位置は CALayer を直接動かすので含めない）
        _ = model.documentRevision
        _ = model.session.state
        _ = model.keyframes
        _ = model.scenes
        _ = model.waveformRevision
        _ = model.thumbnailRevision
        _ = model.showWaveform
        _ = model.selectedClipID
        _ = model.cutterMode
        _ = model.viewport
        view.needsDisplay = true
        view.updateCutter(at: nil)
    }
}

// MARK: - フォルダ読み込み

struct FolderImportSheet: View {
    @Bindable var model: EditorModel
    @ViewState var request: EditorModel.FolderRequest
    @ViewState private var order = FolderScanner.Order.name
    @ViewState private var excluded: Set<URL> = []
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        SheetLayout(title: "フォルダを連続タイムラインとして読み込む", width: 540) {
            VStack(alignment: .leading, spacing: Spacing.m) {
                Label {
                    Text(request.folder.path).font(Typography.technical).lineLimit(1).truncationMode(.middle)
                } icon: {
                    Image(systemName: "folder")
                }
                .foregroundStyle(.secondary)
                Picker("並び順", selection: $order) {
                    ForEach(FolderScanner.Order.allCases) { Text($0.displayName).tag($0) }
                }
                .pickerStyle(.segmented)
                .fixedSize()
                .onChange(of: order) { _, value in request.files = FolderScanner.sorted(request.files, by: value) }
                List {
                    ForEach(request.files, id: \.self) { url in
                        Toggle(isOn: Binding(get: { !excluded.contains(url) }, set: { if $0 { excluded.remove(url) } else { excluded.insert(url) } })) {
                            Text(url.lastPathComponent).font(Typography.body)
                        }
                    }
                    .onMove { request.files.move(fromOffsets: $0, toOffset: $1) }
                }
                .frame(minHeight: 240)
                .clipShape(RoundedRectangle(cornerRadius: Radius.medium))
                Text("ドラッグで並べ替え、チェックを外すと除外します。解像度やコーデックが異なるファイルも連続再生できます（無劣化の結合は形式が揃っている必要があります）。")
                    .font(Typography.secondary).foregroundStyle(.secondary)
                    .lineSpacing(Typography.lineSpacing)
                    .fixedSize(horizontal: false, vertical: true)
            }
        } buttons: {
            Button("キャンセル", role: .cancel) { dismiss() }
            Button("連続タイムラインとして読み込む") {
                let files = request.files.filter { !excluded.contains($0) }
                dismiss()
                if !files.isEmpty { model.load(files, restoring: nil) }
            }
            .keyboardShortcut(.defaultAction)
        }
    }
}
