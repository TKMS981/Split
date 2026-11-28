import AppKit
import Foundation
import Observation
import os
import SplitCore
import SplitMedia

/// ステータスバーの表示。
struct StatusMessage: Equatable {
    var text: String
    var isError = false
}

/// 書き出しの進捗（UI 表示用）。
struct ExportProgress: Equatable {
    var index = 0
    var total = 1
    var filename = ""
    var methodLabel = ""
    var fraction = 0.0
    var overall = 0.0
    var notes: [String] = []
}

/// 確認再生の種類。
enum ReviewKind {
    /// In の 2 秒前から再生し、In の 1 秒後で止める
    case aroundIn
    /// Out の 1 秒前から再生し、Out の 2 秒後で止める
    case aroundOut
}

/// アプリの中心となる状態と操作（1 ウィンドウ = 1 文書）。
///
/// 編集状態は `EditSession`（値型 + Undo/Redo）に一元化し、すべての変更は `edit(_:_:)` を通す。
/// メディアの読み込み・解析・再生・書き出しはここから非同期に起動し、UI スレッドでは待たない。
@MainActor
@Observable
final class EditorModel {
    // MARK: 文書
    @ObservationIgnored private(set) var document: MediaDocument?
    private(set) var documentRevision = 0
    private(set) var title = "Split"
    private(set) var isLoading = false
    var projectURL: URL?
    private(set) var isDirty = false

    // MARK: 編集
    private(set) var session = EditSession()
    var mode = EditMode.single
    var selectedClipID: Clip.ID?
    var cutterMode = false
    var snapToKeyframes = true

    // MARK: 再生・表示
    /// 停止中の位置（観測される）。再生中は毎フレーム変わるので保存しない
    private var pausedPosition = MediaTime.zero
    private(set) var isPlaying = false

    /// 再生位置。再生中は時計から直接読む（観測の対象にしないので、SwiftUI の更新を毎フレーム起こさない）。
    var position: MediaTime {
        if isPlaying, let engine { return engine.currentTime.clamped(.zero, duration) }
        return pausedPosition
    }
    var loop = false
    var volume: Float = 1 { didSet { engine?.volume = volume } }
    var isMuted = false { didSet { engine?.isMuted = isMuted } }
    var viewport = TimelineViewport()
    var showWaveform = true
    var useProxy = true { didSet { if useProxy != oldValue { proxySettingChanged() } } }
    var detectScenes = true { didSet { if detectScenes != oldValue { restartSceneDetection() } } }
    var cropEditing = false
    var inspectorShown = true
    /// 右側のパネルで開いているタブ（次回の起動でも同じタブを開く）
    var inspectorTab = InspectorTab.saved { didSet { inspectorTab.save() } }

    // MARK: 解析結果
    private(set) var keyframes: [MediaTime] = []
    /// キーフレームの解析（サンプル索引、または FFmpeg）が終わったか。終わる前の空の一覧は「まだ分からない」で、
    /// 終わった後の空の一覧は「この素材にはキーフレーム情報が無い」。書き出し方式の見通しはこれで区別する
    var keyframesReady = false
    private(set) var scenes: [MediaTime] = []
    @ObservationIgnored private(set) var waveform: WaveformPyramid?
    private(set) var waveformRevision = 0
    private(set) var thumbnailRevision = 0
    @ObservationIgnored let thumbnails = ThumbnailStore()
    private(set) var proxyProgress: Double?
    private(set) var sceneProgress: Double?
    private(set) var waveformProgress: Double?
    private(set) var proxyActive = false

    // MARK: 書き出し
    var exportSettings = ExportSettings()
    var exportScope = ExportScope.enabled
    var outputDirectory: URL?
    /// 保存先がプロジェクトファイルに書かれていた場所で、まだ利用者が確かめていない。
    /// 他人から受け取ったプロジェクトが勝手な場所（起動項目のフォルダなど）へ書かせないよう、最初の書き出しの前に確かめる
    private(set) var outputDirectoryNeedsConfirmation = false
    /// 保存先の確認を出している
    var confirmOutputDirectory = false
    private(set) var exportProgress: ExportProgress?
    var exportResult: ExportSummary?
    var confirmLongGIF = false

    // MARK: その他
    private(set) var status = StatusMessage(text: L10n.tr("動画をドロップするか、⌘O で開いてください。"))
    /// 動画・フォルダ・プロジェクトを開けなかった理由。動画が無いあいだプレビューの空の表示に出す
    /// （次に開き始めるか、閉じると消える）
    private(set) var openError: String?
    var folderRequest: FolderRequest?

    struct FolderRequest: Identifiable {
        let id = UUID()
        let folder: URL
        var files: [URL]
    }

    // MARK: 内部
    @ObservationIgnored let preview = PreviewController()
    @ObservationIgnored weak var timelineView: TimelineCanvas?
    @ObservationIgnored private var engine: PlaybackEngine?
    @ObservationIgnored private var engineNeedsRebuild = true
    @ObservationIgnored private var analysisTask: Task<Void, Never>?
    @ObservationIgnored private var sceneTask: Task<Void, Never>?
    @ObservationIgnored private var exportTask: Task<Void, Never>?
    @ObservationIgnored private var refineTask: Task<Void, Never>?
    @ObservationIgnored private var reviewStop: MediaTime?
    @ObservationIgnored private let logger = Logger(subsystem: "app.split", category: "editor")
    /// SPLIT_PLAYBACK_STATS=1 のときだけ、再生中の表示の統計を 1 秒ごとに出す（性能の検証用）
    @ObservationIgnored private let playbackStats = ProcessInfo.processInfo.environment["SPLIT_PLAYBACK_STATS"] == "1" ? PlaybackStats() : nil

    init() {
        preview.onDisplayTick = { [weak self] lead in self?.displayTick(lead: lead) }
    }

    // MARK: - 参照

    var state: EditState { session.state }
    var clips: [Clip] { session.state.clips }
    var duration: MediaTime { document?.duration ?? .zero }
    var hasMedia: Bool { document != nil }
    /// 開いている動画（フォルダの連続タイムラインなら全パート）
    var sourceURLs: [URL] { document?.urls ?? [] }
    var mediaInfo: MediaInfo? { document?.firstInfo }
    var boundaries: [MediaTime] { document?.timeline.boundaries ?? [] }
    var frameDuration: MediaTime { mediaInfo?.frameDuration ?? MediaTime.milliseconds(33) }
    var canUndo: Bool { session.history.canUndo }
    var canRedo: Bool { session.history.canRedo }
    var undoLabel: String? { session.history.undoLabel }
    var redoLabel: String? { session.history.redoLabel }
    var selectedIndex: Int? { selectedClipID.flatMap { state.index(of: $0) } }

    /// 開けなかったことを知らせる。動画を開いていなければプレビューにも出す。
    func reportOpenError(_ text: String) {
        setStatus(text, error: true)
        if !hasMedia { openError = text }
    }

    func setStatus(_ text: String, error: Bool = false) {
        status = StatusMessage(text: text, isError: error)
        if error { logger.notice("\(text, privacy: .public)") }
    }

    // MARK: - 開く

    func open(_ urls: [URL]) {
        let files = urls.flatMap { url -> [URL] in
            var isDirectory: ObjCBool = false
            FileManager.default.fileExists(atPath: url.path, isDirectory: &isDirectory)
            return isDirectory.boolValue ? [] : [url]
        }
        if let folder = urls.first(where: { (try? $0.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true }) {
            openFolder(folder)
            return
        }
        if let project = files.first(where: { $0.pathExtension.lowercased() == ProjectFile.fileExtension }) {
            openProject(project)
            return
        }
        guard !files.isEmpty else { return }
        load(files, restoring: nil)
    }

    func openFolder(_ folder: URL) {
        let files = FolderScanner.sorted(FolderScanner.videos(in: folder), by: .name)
        guard !files.isEmpty else {
            reportOpenError(L10n.tr("フォルダに動画がありません: %@", folder.lastPathComponent))
            return
        }
        folderRequest = FolderRequest(folder: folder, files: files)
    }

    func presentOpenPanel() {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        panel.allowedContentTypes = AppFileTypes.openable
        panel.message = L10n.tr("切り出す動画を選んでください")
        if panel.runModal() == .OK, let url = panel.url { open([url]) }
    }

    func presentOpenFolderPanel() {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.message = L10n.tr("連続タイムラインとして読み込むフォルダを選んでください")
        if panel.runModal() == .OK, let url = panel.url { openFolder(url) }
    }

    /// 読み込み。restoring があればプロジェクトの内容を復元する。
    func load(_ urls: [URL], restoring project: ProjectFile?) {
        closeDocument()
        // プロジェクト以外（動画・フォルダ）を開いたら、前に開いていたプロジェクトとの結び付きを外す
        // （残っていると ⌘S が別の動画の内容で前のプロジェクトを上書きしてしまう）
        if project == nil { projectURL = nil }
        openError = nil
        isLoading = true
        setStatus(L10n.tr("読み込み中: %@", urls.first?.lastPathComponent ?? ""))
        analysisTask = Task { [weak self] in
            do {
                let (document, skipped) = try await MediaDocument.load(urls)
                guard let self, !Task.isCancelled else { return }
                self.install(document, project: project)
                if !skipped.isEmpty { self.setStatus(L10n.tr("読み込めなかったファイル: %@", skipped.joined(separator: ", ")), error: true) }
                await self.analyze(document)
            } catch {
                guard let self, !Task.isCancelled else { return }
                self.isLoading = false
                self.reportOpenError(error.localizedDescription)
            }
        }
    }

    private func install(_ document: MediaDocument, project: ProjectFile?) {
        self.document = document
        documentRevision += 1
        title = document.displayName
        viewport.setDuration(document.duration)
        // プロジェクトのクリップが動画の外を指していたら（別の動画・細工したファイル）、動画の長さに収める
        var adjusted: (removed: Int, trimmed: Int) = (0, 0)
        if let project {
            var edit = project.edit
            adjusted = edit.clamp(to: document.duration)
            session.reset(to: edit)
            pausedPosition = project.position.clamped(.zero, document.duration)
            mode = project.mode
            exportSettings = project.export
            snapToKeyframes = project.snapToKeyframes
            showWaveform = project.showWaveform
            loop = project.loop
            outputDirectory = project.outputDirectory
            outputDirectoryNeedsConfirmation = Self.requiresOutputDirectoryConfirmation(project.outputDirectory, sources: document.urls)
        } else {
            session.reset(to: EditState())
            pausedPosition = .zero
            mode = .single
            outputDirectory = nil
            outputDirectoryNeedsConfirmation = false
        }
        isDirty = false
        selectedClipID = nil
        engineNeedsRebuild = true
        preview.showPosition(pausedPosition, duration: document.duration)
        timelineView?.setPlayhead(pausedPosition)
        let info = document.firstInfo
        var description = "\(document.displayName)  \(Timecode.format(document.duration))"
        if let info, info.hasVideo {
            description += "  \(info.width)x\(info.height)"
            if let fps = info.frameRate?.fps { description += String(format: "  %.3gfps", fps) }
            description += "  \(info.videoCodec) \(info.bitDepth)bit"
            if info.dynamicRange != .sdr { description += " HDR(\(info.dynamicRange.rawValue.uppercased()))" }
            if info.isVariableFrameRate { description += " VFR" }
        }
        setStatus(description)
        if adjusted.removed > 0 || adjusted.trimmed > 0 {
            // 読み込んだ内容から変わったので、保存し直すまで「編集済み」にする
            isDirty = true
            setStatus(L10n.tr("動画の長さに合わないクリップを調整しました（除外 %1$lld 件・短縮 %2$lld 件）。取り消すには保存せずに閉じてください。",
                              adjusted.removed, adjusted.trimmed), error: true)
        }
        NSDocumentController.shared.noteNewRecentDocumentURL(project.map { _ in projectURL ?? document.urls[0] } ?? document.urls[0])
    }

    private func analyze(_ document: MediaDocument) async {
        await document.prepareOriginals()
        guard self.document === document, !Task.isCancelled else { return }
        keyframes = document.keyframes
        keyframesReady = true
        isLoading = false
        engineNeedsRebuild = true
        requestFrame(position, refine: true)
        startThumbnails(document)

        // 波形（元ファイルの音声）
        let waveformTask = Task { [weak self] in
            let parts = document.parts.map { WaveformBuilder.Part(url: $0.asset.url, duration: $0.asset.info.duration) }
            self?.waveformProgress = 0
            let model = self
            let pyramid = try? await WaveformBuilder.load(parts: parts) { pyramid in
                Task { @MainActor in
                    guard let self = model, self.document === document else { return }
                    self.waveform = pyramid
                    self.waveformProgress = pyramid.readyRatio
                    self.waveformRevision += 1
                }
            }
            guard let self, self.document === document else { return }
            self.waveform = pyramid
            self.waveformProgress = nil
            self.waveformRevision += 1
        }

        // プロキシ（4K など）。できたパートから順にプレビューを切り替える
        if useProxy && ProxyService.isEnabled { await buildProxies(document) }
        guard self.document === document, !Task.isCancelled else { return }
        restartSceneDetection()
        _ = await waveformTask.value
    }

    private func buildProxies(_ document: MediaDocument) async {
        for (offset, part) in document.parts.enumerated() where ProxyService.wanted(part.probed.info) {
            if Task.isCancelled || self.document !== document { return }
            proxyProgress = 0
            do {
                let model = self
                let url = try await ProxyService.make(probed: part.probed) { ratio in
                    Task { @MainActor in
                        guard model.document === document else { return }
                        let base = Double(offset) / Double(document.parts.count)
                        model.proxyProgress = base + ratio / Double(document.parts.count)
                    }
                }
                guard self.document === document else { return }
                await document.attachProxy(offset, url: url)
                proxyActive = true
                // 元ファイルを読めない形式は、プロキシができてからフィルムストリップを作る
                if document.parts[offset].index == nil { startThumbnails(document) }
                engineNeedsRebuild = true
                if !isPlaying { requestFrame(position, refine: true) }
            } catch is CancellationError {
                return
            } catch {
                setStatus(L10n.tr("プロキシを作れませんでした（元ファイルで表示します）: %@", error.localizedDescription), error: true)
            }
        }
        proxyProgress = nil
    }

    private func proxySettingChanged() {
        guard let document else { return }
        engineNeedsRebuild = true
        if useProxy {
            analysisTask = Task { [weak self] in
                await self?.buildProxies(document)
            }
        } else {
            document.detachProxies()
            proxyActive = false
            requestFrame(position, refine: true)
        }
    }

    func restartSceneDetection() {
        sceneTask?.cancel()
        sceneTask = nil
        sceneProgress = nil
        guard let document else { return }
        guard detectScenes else {
            scenes = []
            return
        }
        let parts = document.parts.enumerated().compactMap { offset, part -> SceneDetector.Part? in
            // プロキシがあればそちらで解析する（速い。時間軸は元と同じ）
            let analysisURL = part.proxyURL ?? (part.probed.isAVFoundationReadable ? part.asset.url : nil)
            guard let analysisURL else { return nil }
            return SceneDetector.Part(probed: part.probed, analysisURL: analysisURL, timelineStart: document.timeline.parts[offset].start)
        }
        sceneProgress = 0
        let model = self
        sceneTask = Task.detached(priority: .utility) {
            let found = try? await SceneDetector.detect(parts: parts, progress: { ratio in
                Task { @MainActor in if model.document === document { model.sceneProgress = ratio } }
            }, partial: { partial in
                Task { @MainActor in if model.document === document { model.scenes = partial } }
            })
            await MainActor.run {
                guard model.document === document else { return }
                if let found { model.scenes = found }
                model.sceneProgress = nil
            }
        }
    }

    func redetectScenes() {
        guard let document else { return }
        let cache = CacheStore.shared
        for part in document.parts {
            for parameters in [String(format: "threshold=%.3f;w=%d", EditConstants.sceneThreshold, SceneDetector.analysisWidth)] {
                if let key = cache.key(.scenes, sources: [part.asset.url], parameters: parameters) { cache.remove(.scenes, key: key) }
            }
        }
        restartSceneDetection()
    }

    private func startThumbnails(_ document: MediaDocument) {
        thumbnails.start(document: document) { [weak self] in
            guard let self, self.document === document else { return }
            self.thumbnailRevision += 1
        }
    }

    func closeDocument() {
        analysisTask?.cancel()
        sceneTask?.cancel()
        refineTask?.cancel()
        if isPlaying { pause() }
        engine?.shutdown()
        engine = nil
        thumbnails.stop()
        document?.close()
        document = nil
        documentRevision += 1
        keyframes = []
        keyframesReady = false
        scenes = []
        waveform = nil
        waveformRevision += 1
        proxyProgress = nil
        sceneProgress = nil
        waveformProgress = nil
        proxyActive = false
        preview.view.display(nil)
        preview.showPosition(.zero, duration: .zero)
        title = "Split"
        openError = nil
    }

    // MARK: - プロジェクト

    func openProject(_ url: URL) {
        do {
            let project = try ProjectFile.read(from: url)
            let missing = project.missingSources
            var sources = project.sources
            if !missing.isEmpty {
                sources.removeAll { missing.contains($0) }
                let alert = NSAlert()
                alert.messageText = L10n.tr("見つからないファイルがあります")
                alert.informativeText = missing.map(\.lastPathComponent).joined(separator: "\n") + "\n\n" + L10n.tr("残りのファイルだけで開きますか？")
                alert.addButton(withTitle: L10n.tr("開く"))
                alert.addButton(withTitle: L10n.tr("キャンセル"))
                guard !sources.isEmpty, alert.runModal() == .alertFirstButtonReturn else { return }
            }
            projectURL = url
            load(sources, restoring: project)
        } catch {
            reportOpenError(L10n.tr("プロジェクトを開けません: %@", error.localizedDescription))
        }
    }

    func saveProject(as saveAs: Bool = false) {
        guard let document else {
            setStatus(L10n.tr("保存する内容がありません。先に動画を読み込んでください。"), error: true)
            return
        }
        var url = projectURL
        if saveAs || url == nil {
            let panel = NSSavePanel()
            panel.allowedContentTypes = [AppFileTypes.project]
            panel.nameFieldStringValue = ProjectFile.defaultFilename(for: document.urls)
            guard panel.runModal() == .OK, let chosen = panel.url else { return }
            url = chosen
        }
        guard let url else { return }
        var file = ProjectFile()
        file.sources = document.urls
        file.edit = state
        file.position = position
        file.outputDirectory = outputDirectory
        file.export = exportSettings
        file.snapToKeyframes = snapToKeyframes
        file.mode = mode
        file.showWaveform = showWaveform
        file.loop = loop
        do {
            try file.write(to: url, appVersion: AppInfo.version)
            projectURL = url
            isDirty = false
            setStatus(L10n.tr("プロジェクトを保存しました: %@", url.lastPathComponent))
        } catch {
            setStatus(L10n.tr("保存できませんでした: %@", error.localizedDescription), error: true)
        }
    }

    // MARK: - 編集（すべて履歴に積む）

    @discardableResult
    private func edit<Result>(_ label: String, _ body: (inout EditState) -> Result) -> Result {
        let before = session.state
        let result = session.perform(L10n.tr(label), body)
        if session.state != before {
            isDirty = true
            timelineView?.needsDisplay = true
        }
        return result
    }

    func undo() {
        guard let label = session.undo() else {
            setStatus(L10n.tr("取り消せる操作はありません。"))
            return
        }
        if let selected = selectedClipID, state.index(of: selected) == nil { selectedClipID = nil }
        isDirty = true
        timelineView?.needsDisplay = true
        setStatus(L10n.tr("取り消しました: %@", label))
    }

    func redo() {
        guard let label = session.redo() else { return }
        isDirty = true
        timelineView?.needsDisplay = true
        setStatus(L10n.tr("やり直しました: %@", label))
    }

    private func snapped(_ time: MediaTime) -> MediaTime {
        Snapping.snapToKeyframe(time, keyframes: keyframes, enabled: snapToKeyframes)
    }

    private func snapNote(_ original: MediaTime, _ snapped: MediaTime) -> String {
        guard (snapped - original).magnitude >= MediaTime.milliseconds(1) / 2 else { return "" }
        return L10n.tr("（キーフレームへ %+.3f 秒 吸着）", (snapped - original).seconds)
    }

    func setInPoint(_ time: MediaTime? = nil) {
        guard hasMedia else { return }
        // 入力欄に打った値が動画の外でも、動画の範囲に収める
        let raw = (time ?? position).clamped(.zero, duration)
        let value = snapped(raw)
        edit("In 点の設定") { $0.inPoint = value }
        setStatus(L10n.tr("In 点: %@", Timecode.format(value)) + snapNote(raw, value))
    }

    func setOutPoint(_ time: MediaTime? = nil) {
        guard hasMedia else { return }
        // 入力欄に打った値が動画の外でも、動画の範囲に収める
        let raw = (time ?? position).clamped(.zero, duration)
        let value = snapped(raw)
        edit("Out 点の設定") { $0.outPoint = value }
        setStatus(L10n.tr("Out 点: %@", Timecode.format(value)) + snapNote(raw, value))
    }

    func clearInOut() {
        edit("In/Out の解除") {
            $0.inPoint = nil
            $0.outPoint = nil
        }
    }

    func addClip() {
        guard hasMedia else { return }
        guard let range = state.inOutRange else {
            setStatus(L10n.tr("In 点と Out 点を指定してから追加してください。"), error: true)
            return
        }
        let clip = Clip(range: range)
        if let error = clip.validate(mediaDuration: duration) {
            setStatus(error, error: true)
            return
        }
        let index = edit("クリップの追加") { $0.add(clip) }
        if mode != .batch { mode = .batch }
        selectedClipID = state.clips[index].id
        setStatus(L10n.tr("クリップを追加しました（計 %lld 件）。", state.count))
    }

    func addClip(range: TimeRange, name: String = "") {
        let index = edit("クリップの追加") { $0.add(range: range, name: name) }
        if mode != .batch { mode = .batch }
        selectedClipID = state.clips[index].id
    }

    func removeSelectedClip() {
        guard let id = selectedClipID else { return }
        edit("クリップの削除") { $0.remove([id]) }
        selectedClipID = nil
        setStatus(L10n.tr("クリップを削除しました（残り %lld 件）。", state.count))
    }

    func removeAllClips() {
        edit("全クリップの消去") { $0.removeAll() }
        selectedClipID = nil
    }

    func setEnabled(_ id: Clip.ID, _ enabled: Bool) { edit(enabled ? "チェックを入れる" : "チェックを外す") { $0.setEnabled(id, enabled) } }
    func setAllEnabled(_ enabled: Bool) { edit(enabled ? "すべてチェック" : "すべてチェックを外す") { $0.setAllEnabled(enabled) } }
    func rename(_ id: Clip.ID, to name: String) { edit("名前の変更") { $0.rename(id, to: name) } }
    func setNote(_ id: Clip.ID, _ note: String) { edit("メモの変更") { $0.setNote(id, note) } }
    func sortClips(_ mode: ClipSortMode) { edit(L10n.tr("並べ替え（%@）", mode.displayName)) { $0.sort(by: mode) } }
    func moveClips(from source: IndexSet, to destination: Int) { edit("並べ替え") { $0.move(fromOffsets: source, toOffset: destination) } }

    func renameAll(template: String) {
        let stem = document?.parts.first?.asset.stem ?? "clip"
        let trimmed = template.trimmingCharacters(in: .whitespaces)
        edit("一括リネーム") { state in
            state.renameAll { index, clip in
                trimmed.isEmpty ? "" : NameTemplate.render(trimmed, stem: stem, index: index, clip: clip)
            }
        }
    }

    func selectClip(_ id: Clip.ID?, seek: Bool = false) {
        selectedClipID = id
        if seek, let id, let clip = state.clip(id) { self.seek(to: clip.start) }
    }

    // MARK: カット

    /// t で切るときの計画（タイムラインの切断プレビュー線と実際のカットで共通）。
    func cutPlan(at time: MediaTime, exact: Bool = false) -> CutPlan? {
        guard hasMedia else { return nil }
        let t = time.clamped(.zero, duration)
        var region = TimeRange(start: .zero, end: duration)
        if let inOut = state.inOutRange, inOut.containsStrictly(t) { region = inOut }
        let snapper = exact ? nil : Snapping.cutSnapper(keyframes: keyframes, enabled: snapToKeyframes)
        return CutPlanner.plan(clips: state.clips, at: t, region: region, snap: snapper)
    }

    @discardableResult
    func cut(at time: MediaTime, exact: Bool = false) -> Bool {
        guard hasMedia else { return false }
        guard let plan = cutPlan(at: time, exact: exact) else {
            setStatus(L10n.tr("%@ では切れません（区間の端に近すぎるか、分けられる区間がありません）。", Timecode.format(time)), error: true)
            return false
        }
        let made = edit("カット") { $0.applyCut(plan) }
        guard !made.isEmpty else {
            setStatus(L10n.tr("%@ では切れません。", Timecode.format(plan.at)), error: true)
            return false
        }
        if mode != .batch { mode = .batch }
        selectedClipID = state.clips[made.last!].id
        let note = plan.snapped ? snapNote(plan.raw, plan.at) : ""
        if plan.base != nil {
            setStatus(L10n.tr("%1$@ – %2$@ を %3$@ で分けて 2 件追加しました（計 %4$lld 件）。", Timecode.format(plan.low), Timecode.format(plan.high), Timecode.format(plan.at), state.count) + note)
        } else {
            setStatus(L10n.tr("%1$@ で %2$lld 件のクリップを分割しました（計 %3$lld 件）。", Timecode.format(plan.at), made.count / 2, state.count) + note)
        }
        return true
    }

    func cutAtPlayhead() { cut(at: position) }

    func toggleCutterMode() {
        cutterMode.toggle()
        setStatus(L10n.tr(cutterMode ? "カッター: ON（タイムラインをクリックした位置で分割します。Esc で終了）" : "カッター: OFF"))
    }

    // MARK: シーン

    func jumpScene(_ direction: Int) {
        guard let target = SceneNavigation.adjacent(scenes, from: position, direction: direction) else {
            setStatus(L10n.tr(direction > 0 ? "これより後にシーンの切り替わりはありません。" : "これより前にシーンの切り替わりはありません。"))
            return
        }
        seek(to: target)
    }

    func sceneRange(at time: MediaTime? = nil) -> TimeRange? {
        guard hasMedia else { return nil }
        return SceneNavigation.bounds(scenes, at: time ?? position, duration: duration)
    }

    func sceneToInOut(at time: MediaTime? = nil) {
        guard let range = sceneRange(at: time) else { return }
        edit("シーンを In/Out に") {
            $0.inPoint = range.start
            $0.outPoint = range.end
        }
    }

    func sceneToClip(at time: MediaTime? = nil) {
        guard let range = sceneRange(at: time), range.duration >= EditConstants.minClipDuration else { return }
        addClip(range: range)
        setStatus(L10n.tr("シーン %@ をクリップに追加しました。", "\(range)"))
    }

    func allScenesToClips() {
        guard hasMedia else { return }
        let ranges = SceneNavigation.ranges(scenes, duration: duration)
        guard !ranges.isEmpty else { return }
        edit("全シーンをクリップに追加") { state in ranges.forEach { state.add(range: $0) } }
        mode = .batch
        setStatus(L10n.tr("%lld 件のシーンをクリップに追加しました。", ranges.count))
    }

    // MARK: - 位置と再生

    func seek(to time: MediaTime, scrubbing: Bool = false) {
        guard hasMedia else { return }
        let t = time.clamped(.zero, duration)
        publishPosition(t, force: true)
        if isPlaying {
            if !scrubbing {
                Task { await self.startPlayback(from: t) }
            }
            return
        }
        requestFrame(t, refine: !scrubbing)
    }

    func step(_ frames: Int) {
        guard let document, hasMedia else { return }
        if isPlaying { pause() }
        var target = position + frameDuration * Int64(frames)
        if let located = document.timeline.locate(position), let server = document.parts[located.index].previewServer,
           let neighbor = server.neighborTime(of: located.local, by: frames) {
            target = located.part.start + neighbor
        }
        seek(to: target)
    }

    func skip(seconds: Double) { seek(to: position + MediaTime(seconds: seconds)) }

    func togglePlay() { isPlaying ? pause() : play() }

    func play() {
        guard hasMedia else { return }
        reviewStop = nil
        var start = position
        if start >= duration - frameDuration { start = .zero }
        if loop, let range = state.inOutRange, !(range.start <= start && start < range.end) { start = range.start }
        Task { await startPlayback(from: start) }
    }

    func review(_ kind: ReviewKind) {
        guard hasMedia, let range = state.inOutRange else {
            setStatus(L10n.tr("In/Out を指定してください。"), error: true)
            return
        }
        switch kind {
        case .aroundIn:
            reviewStop = range.start + EditConstants.reviewTailSeconds
            Task { await startPlayback(from: max(.zero, range.start - EditConstants.prerollSeconds), stopAt: reviewStop) }
        case .aroundOut:
            reviewStop = range.end + EditConstants.postrollSeconds
            Task { await startPlayback(from: max(.zero, range.end - EditConstants.reviewTailSeconds), stopAt: reviewStop) }
        }
    }

    private func startPlayback(from time: MediaTime, stopAt: MediaTime? = nil) async {
        guard let document else { return }
        refineTask?.cancel()
        if engineNeedsRebuild || engine == nil {
            if engine?.isPlaying == true { engine?.pause() }
            engine?.shutdown()
            let parts = await document.playbackParts(useProxy: useProxy)
            let info = document.firstInfo
            let engine = PlaybackEngine(parts: parts, audioSampleRate: info?.audioSampleRate ?? 48_000, audioChannels: max(1, min(2, info?.audioChannels ?? 2)))
            engine.volume = volume
            engine.isMuted = isMuted
            engine.onBoundary = { [weak self] time in self?.reachedBoundary(time) }
            self.engine = engine
            engineNeedsRebuild = false
        }
        guard let engine else { return }
        var boundary = stopAt ?? duration
        if stopAt == nil, loop, let range = state.inOutRange { boundary = range.end }
        await engine.play(from: time, stopAt: boundary)
        isPlaying = true
        preview.startDisplayLink()
    }

    func pause() {
        guard let engine, isPlaying else { return }
        let time = engine.pause()
        isPlaying = false
        preview.stopDisplayLink()
        publishPosition(time, force: true)
        requestFrame(time, refine: true)
    }

    private func reachedBoundary(_ time: MediaTime) {
        if reviewStop != nil {
            reviewStop = nil
            pause()
            return
        }
        if loop, let range = state.inOutRange, (time - range.end).magnitude < MediaTime.milliseconds(5) {
            Task { await startPlayback(from: range.start) }
            return
        }
        pause()
        if time >= duration - frameDuration { publishPosition(duration, force: true) }
    }

    /// ディスプレイリンクから毎フレーム呼ばれる（再生中だけ）。
    private func displayTick(lead: MediaTime) {
        guard let engine, isPlaying else { return }
        let tickStart = playbackStats == nil ? nil : ContinuousClock.now
        let clock = engine.currentTime
        var shown: MediaTime?
        if let frame = engine.frameForDisplay(hostLead: lead), let document {
            let rotation = document.timeline.locate(frame.time).map { document.parts[$0.index].rotation } ?? 0
            preview.view.display(frame.pixelBuffer, rotation: rotation)
            shown = frame.time
        }
        publishPosition(clock, force: false)
        if let tickStart { playbackStats?.record(tick: ContinuousClock.now - tickStart, clock: clock + lead, shown: shown,
                                                 frameDuration: frameDuration) }
    }

    /// 再生位置を表示へ反映する（再生ヘッドと時刻表示は直接書き換える）。force は停止中の位置として保存する。
    private func publishPosition(_ time: MediaTime, force: Bool) {
        timelineView?.setPlayhead(time)
        preview.showPosition(time, duration: duration, force: force)
        // @Observable のプロパティに対して mutating メソッドを呼ぶと、値が変わらなくても
        // 変更として通知される（毎フレームのレイアウトになる）。写しで判定して変わったときだけ書き戻す
        var follow = viewport
        if follow.follow(playhead: time) {
            viewport = follow
            timelineView?.needsDisplay = true
        }
        if force { pausedPosition = time }
    }

    /// 停止中の表示。プロキシで即座に出し、少し止まっていれば元ファイルの画質で描き直す。
    func requestFrame(_ time: MediaTime, refine: Bool) {
        refineTask?.cancel()
        guard let document, let located = document.timeline.locate(time) else {
            preview.view.display(nil)
            return
        }
        let part = document.parts[located.index]
        let rotation = part.rotation
        guard let server = useProxy ? part.previewServer : part.originalServer else {
            preview.view.display(nil)
            return
        }
        // 映像が 0 秒より後ろから始まる素材では、最初のフレームより前は最初のフレームを見せる
        var local = located.local
        if let first = part.index?.firstFrameTime, local < first { local = first }
        Task { [weak self] in
            let frame: DecodedFrame
            do {
                frame = try await server.frame(at: local)
            } catch {
                self?.logger.debug("frame request failed: \(String(describing: error), privacy: .public)")
                return
            }
            guard let self, !self.isPlaying, self.document === document else { return }
            self.preview.view.display(frame.pixelBuffer, rotation: rotation)
        }
        guard refine, part.proxyServer != nil, server !== part.originalServer, let original = part.originalServer else { return }
        refineTask = Task { [weak self] in
            try? await Task.sleep(for: .milliseconds(150))
            guard !Task.isCancelled, let frame = try? await original.frame(at: local) else { return }
            guard let self, !self.isPlaying, !Task.isCancelled, self.document === document else { return }
            self.preview.view.display(frame.pixelBuffer, rotation: rotation)
        }
    }

    // MARK: - タイムラインの表示範囲

    func zoom(by factor: Double, anchor: MediaTime? = nil) {
        updateViewport { $0.zoom(by: factor, anchor: anchor, playhead: position) }
    }

    func zoomToFit() { updateViewport { $0.zoomToFit() } }

    func pan(by fraction: Double) { updateViewport { $0.pan(by: fraction) } }

    func setTimelineWidth(_ width: Double) {
        guard abs(viewport.width - width) > 0.25 else { return }
        viewport.width = width
    }

    /// 写しを変更し、実際に変わったときだけ書き戻す（不要な再描画・レイアウトを起こさない）。
    private func updateViewport(_ change: (inout TimelineViewport) -> Bool) {
        var copy = viewport
        guard change(&copy) else { return }
        viewport = copy
        timelineView?.needsDisplay = true
    }

    // MARK: - 書き出し

    var exportTargetCount: Int { currentSelection().count }

    /// 書き出しを始められるか（ツールバー・書き出しタブ・メニューのボタンの有効 / 無効）。
    /// キーフレームの解析が終わる前は方式を正しく決められないので押せない（startExport も同じ条件で止める）。
    var canStartExport: Bool {
        _ = documentRevision
        return hasMedia && exportProgress == nil && keyframesReady
    }

    func currentSelection() -> ExportSelection {
        guard hasMedia else { return ExportSelection(error: L10n.tr("先に動画を読み込んでください。")) }
        if mode == .single {
            return ExportSelection.select(clips: [], scope: .range, inOut: state.inOutRange, mediaDuration: duration)
        }
        return ExportSelection.select(clips: state.clips, scope: exportScope, selectedIndex: selectedIndex,
                                      inOut: state.inOutRange, mediaDuration: duration)
    }

    /// 書き出す前の方式の見通し（インスペクタに表示する）。
    func plannedMethods() -> [String] {
        guard let document else { return [] }
        let selection = currentSelection()
        guard selection.error == nil else { return [] }
        let engine = ExportEngine(sources: document.exportSources, settings: exportSettings)
        return engine.decide(plannedOutputs(selection, document: document)).map { "\($0.output.filename): \($0.method.label)" }
    }

    /// インスペクタに出す書き出し方式の見通し。
    enum ExportPreview {
        /// 書き出せない（理由）
        case unavailable(String)
        /// キーフレームの解析中（方式をまだ決められない）
        case analyzing
        /// 出力ファイル名と方式
        case planned([(filename: String, method: ExportMethod)])
    }

    /// 書き出す前の方式の見通し。
    ///
    /// 文書（観測の対象外）の代わりに版数とキーフレームの解析状態を読むので、これを使うビューは
    /// 読み込み・キーフレームの解析完了・編集・設定の変更のたびに描き直される（時間で描き直す必要はない）。
    func exportPreview() -> ExportPreview {
        _ = documentRevision
        guard let document else { return .unavailable(L10n.tr("先に動画を読み込んでください。")) }
        let selection = currentSelection()
        if let error = selection.error { return .unavailable(error) }
        guard keyframesReady else { return .analyzing }
        let engine = ExportEngine(sources: document.exportSources, settings: exportSettings)
        return .planned(engine.decide(plannedOutputs(selection, document: document)).map { ($0.output.filename, $0.method) })
    }

    private func plannedOutputs(_ selection: ExportSelection, document: MediaDocument) -> [PlannedOutput] {
        let first = document.parts[0].asset
        let directory = outputDirectory ?? first.url.deletingLastPathComponent()
        if exportSettings.mergeClips && mode == .batch && selection.count > 1 {
            return [ExportPlanner.planMerged(selection: selection, timeline: document.timeline, stem: first.stem,
                                             sourceExtension: first.info.containerExtension, outputDirectory: directory,
                                             settings: exportSettings)].compactMap { $0 }
        }
        return ExportPlanner.plan(selection: selection, timeline: document.timeline, stem: first.stem,
                                  sourceExtension: first.info.containerExtension, outputDirectory: directory, settings: exportSettings)
    }

    func startExport(confirmed: Bool = false) {
        guard let document else {
            setStatus(L10n.tr("先に動画を読み込んでください。"), error: true)
            return
        }
        guard exportProgress == nil else { return }
        // キーフレームの解析が終わる前は方式を正しく決められない（無劣化にできる区間を再エンコードと判定してしまう）
        guard keyframesReady else {
            setStatus(L10n.tr("キーフレームを解析しています。終わってから書き出してください。"), error: true)
            return
        }
        if let template = NameTemplate.validationError(exportSettings.nameTemplate) {
            setStatus(L10n.tr("ファイル名テンプレート: %@（既定の書式で書き出します）", template), error: true)
        }
        let selection = currentSelection()
        if let error = selection.error {
            setStatus(error, error: true)
            return
        }
        // プロジェクトに書かれていた保存先は、最初の書き出しの前に場所を見せて確かめる（C6）
        if outputDirectoryNeedsConfirmation {
            confirmOutputDirectory = true
            return
        }
        if exportSettings.isGIF && !confirmed,
           selection.targets.contains(where: { $0.clip.duration.seconds > ExportEngine.gifMaxSeconds }) {
            confirmLongGIF = true
            return
        }
        if isPlaying { pause() }
        let outputs = plannedOutputs(selection, document: document)
        let engine = ExportEngine(sources: document.exportSources, settings: exportSettings)
        let decisions = engine.decide(outputs)
        exportProgress = ExportProgress(total: decisions.count)
        DockProgress.shared.update(0)
        setStatus(L10n.tr("書き出し中…"))
        exportTask = Task { [weak self] in
            for await event in engine.run(decisions) {
                guard let self else { return }
                self.handle(event)
            }
            // 中止すると、受け手（このタスク）が止まった時点で流れが終わり、完了の知らせは届かない
            // （エンジンは中止を受けて作りかけのファイルを消してから終わる）。ここで中止として片付ける
            guard let self, self.exportProgress != nil else { return }
            self.exportProgress = nil
            self.exportTask = nil
            DockProgress.shared.reset()
            self.setStatus(L10n.tr("書き出しを中止しました。"))
        }
    }

    func cancelExport() {
        guard exportProgress != nil else { return }
        exportTask?.cancel()
        setStatus(L10n.tr("書き出しを中止しています…"))
    }

    private func handle(_ event: ExportEvent) {
        switch event {
        case .started(let index, let total, let filename, let method):
            exportProgress?.index = index
            exportProgress?.total = total
            exportProgress?.filename = filename
            exportProgress?.methodLabel = method.label
            exportProgress?.fraction = 0
            setStatus(L10n.tr("書き出し中 (%1$lld/%2$lld): %3$@ — %4$@", index + 1, total, filename, method.label))
        case .progress(_, let fraction, let overall):
            exportProgress?.fraction = fraction
            exportProgress?.overall = overall
            DockProgress.shared.update(overall)
        case .encoderFallback(_, let reason):
            exportProgress?.notes.append(L10n.tr("ハードウェアエンコードに失敗したためソフトウェアに切り替えました: %@", reason))
        case .passthroughFallback(_, let reason):
            exportProgress?.notes.append(L10n.tr("無劣化コピーに失敗したため再エンコードしました: %@", reason))
            exportProgress?.methodLabel = ExportMethod.reencode(reason: L10n.tr("無劣化コピーに失敗したため")).label
        case .finished:
            break
        case .completed(let summary):
            exportProgress = nil
            exportTask = nil
            DockProgress.shared.finish(failed: !summary.ok && !summary.cancelled)
            if summary.cancelled {
                setStatus(L10n.tr("書き出しを中止しました。"))
            } else {
                setStatus(summary.ok ? L10n.tr("書き出しが完了しました（%lld 件、%.1f 秒）。", summary.succeeded.count, summary.elapsed)
                                     : L10n.tr("%lld 件の書き出しに失敗しました。", summary.failed.count), error: !summary.ok)
                Notifier.exportFinished(summary)
                exportResult = summary
            }
        }
    }

    /// 保存先を選ぶ。thenExport なら、選んだあと続けて書き出す（保存先の確認から来たとき）。
    func chooseOutputDirectory(thenExport: Bool = false) {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.canCreateDirectories = true
        panel.prompt = L10n.tr("このフォルダに保存")
        // 確かめていない保存先からは始めない（元の動画のフォルダから選ぶ）
        let sourceFolder = document?.urls.first?.deletingLastPathComponent()
        panel.directoryURL = outputDirectoryNeedsConfirmation ? sourceFolder : (outputDirectory ?? sourceFolder)
        guard panel.runModal() == .OK, let url = panel.url else { return }
        outputDirectory = url
        outputDirectoryNeedsConfirmation = false
        if thenExport { startExport() }
    }

    /// 確認で「この場所に書き出す」を選んだ。
    func confirmOutputDirectoryAndExport() {
        outputDirectoryNeedsConfirmation = false
        startExport()
    }

    /// 確認で見せる保存先（シンボリックリンクは指す先で見せる）。
    var outputDirectoryForConfirmation: String {
        outputDirectory?.resolvingSymlinksInPath().path ?? ""
    }

    /// プロジェクトから読んだ保存先を、書き出す前に確かめる必要があるか。
    /// 保存先が無い（元の動画と同じフォルダ）か、元の動画のフォルダと同じなら確かめない。
    static func requiresOutputDirectoryConfirmation(_ directory: URL?, sources: [URL]) -> Bool {
        guard let directory else { return false }
        let target = directory.resolvingSymlinksInPath().standardizedFileURL.path
        return !sources.contains { $0.deletingLastPathComponent().resolvingSymlinksInPath().standardizedFileURL.path == target }
    }

    // MARK: - クロップ

    func setCrop(_ crop: ExportSettings.CropRatio?) {
        exportSettings.crop = crop
        isDirty = true
    }
}

/// 再生中の表示の統計（検証用）。1 秒ごとに標準エラーと os_log へ出す。
@MainActor
final class PlaybackStats {
    private var window = ContinuousClock.now
    private var ticks = 0, frames = 0, skipped = 0
    private var maxTick: Duration = .zero
    private var maxLag = 0.0
    private var lastShown: MediaTime?
    private let logger = Logger(subsystem: "app.split", category: "playback-stats")

    func record(tick: Duration, clock: MediaTime, shown: MediaTime?, frameDuration: MediaTime) {
        ticks += 1
        maxTick = max(maxTick, tick)
        if let shown {
            frames += 1
            if let last = lastShown { skipped += max(0, Int(((shown - last).seconds / frameDuration.seconds).rounded()) - 1) }
            lastShown = shown
            maxLag = max(maxLag, (clock - shown).seconds * 1000)
        }
        let now = ContinuousClock.now
        guard now - window >= .seconds(1) else { return }
        let tickMS = Double(maxTick.components.attoseconds) / 1e15 + Double(maxTick.components.seconds) * 1000
        let line = String(format: "playback-stats ticks=%d frames=%d skipped=%d maxTick=%.2fms maxLag=%.1fms", ticks, frames, skipped, tickMS, maxLag)
        FileHandle.standardError.write(Data((line + "\n").utf8))
        logger.info("\(line, privacy: .public)")
        window = now
        ticks = 0; frames = 0; skipped = 0; maxTick = .zero; maxLag = 0
    }
}

enum AppInfo {
    static let version = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "2.1.0-dev"
}

/// 右側のパネルのタブ。
enum InspectorTab: String, CaseIterable, Identifiable {
    case clips, export, crop, project

    var id: String { rawValue }

    var title: String {
        switch self {
        case .clips: L10n.tr("クリップ")
        case .export: L10n.tr("書き出し")
        case .crop: L10n.tr("クロップ")
        case .project: L10n.tr("プロジェクト")
        }
    }

    var systemImage: String {
        switch self {
        case .clips: "list.bullet.rectangle"
        case .export: "square.and.arrow.down"
        case .crop: "crop"
        case .project: "doc.text"
        }
    }

    static let defaultsKey = "inspectorTab"

    /// 前回開いていたタブ（無ければクリップ）。
    static func saved(in defaults: UserDefaults = .standard) -> InspectorTab {
        defaults.string(forKey: defaultsKey).flatMap(InspectorTab.init(rawValue:)) ?? .clips
    }

    static var saved: InspectorTab { saved() }

    func save(in defaults: UserDefaults = .standard) {
        defaults.set(rawValue, forKey: Self.defaultsKey)
    }
}
