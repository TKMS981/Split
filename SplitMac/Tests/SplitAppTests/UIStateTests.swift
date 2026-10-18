import Foundation
import Testing
@testable import SplitApp
@testable import SplitCore
@testable import SplitMedia

/// UI 2.0 の状態（右パネルのタブ・言語設定・書き出しボタン・プロジェクトタブ・パネルの幅）。
@Suite("UI の状態", .serialized)
@MainActor
struct UIStateTests {
    static let media = FileManager.default.temporaryDirectory.appendingPathComponent("split-ui-tests-\(ProcessInfo.processInfo.processIdentifier).mp4")

    func loadedModel() async throws -> EditorModel {
        if !FileManager.default.fileExists(atPath: Self.media.path) {
            var spec = SyntheticMediaSpec()
            spec.duration = .seconds(2)
            spec.keyframeInterval = 15
            try await SyntheticMedia.write(spec, to: Self.media)
        }
        let model = EditorModel()
        model.useProxy = false
        model.detectScenes = false
        model.load([Self.media], restoring: nil)
        let deadline = ContinuousClock.now + .seconds(10)
        while !model.keyframesReady && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        try #require(model.hasMedia && model.keyframesReady)
        return model
    }

    func scratchDefaults() -> (UserDefaults, String) {
        let name = "split-ui-tests-\(UUID().uuidString)"
        return (UserDefaults(suiteName: name)!, name)
    }

    // MARK: 右パネルのタブ

    @Test func inspectorTabDefaultsToClipsAndIsRemembered() {
        let (defaults, name) = scratchDefaults()
        defer { defaults.removePersistentDomain(forName: name) }
        #expect(InspectorTab.saved(in: defaults) == .clips)
        InspectorTab.project.save(in: defaults)
        #expect(InspectorTab.saved(in: defaults) == .project)
        defaults.set("unknown", forKey: InspectorTab.defaultsKey)
        #expect(InspectorTab.saved(in: defaults) == .clips, "知らない値は既定のタブに戻す")
    }

    @Test func switchingTabsOnTheModelIsSaved() {
        let original = UserDefaults.standard.string(forKey: InspectorTab.defaultsKey)
        defer { UserDefaults.standard.set(original, forKey: InspectorTab.defaultsKey) }
        let model = EditorModel()
        for tab in InspectorTab.allCases {
            model.inspectorTab = tab
            #expect(InspectorTab.saved() == tab)
        }
        #expect(EditorModel().inspectorTab == InspectorTab.allCases.last, "次に作るモデル（次回の起動）は前回のタブで開く")
    }

    @Test func tabsHaveDistinctTitlesAndIcons() {
        let tabs = InspectorTab.allCases
        #expect(tabs == [.clips, .export, .crop, .project], "クリップ・書き出し・クロップ・プロジェクトの順")
        #expect(Set(tabs.map(\.title)).count == tabs.count)
        #expect(Set(tabs.map(\.systemImage)).count == tabs.count)
        #expect(tabs.allSatisfy { !$0.title.isEmpty })
    }

    // MARK: 言語設定

    @Test func languageSelectionIsStoredPerApp() {
        let (defaults, name) = scratchDefaults()
        defer { defaults.removePersistentDomain(forName: name) }
        #expect(AppLanguage.selected(in: defaults, domain: name) == .system)
        AppLanguage.select(.japanese, in: defaults)
        #expect(defaults.stringArray(forKey: "AppleLanguages") == ["ja"])
        #expect(AppLanguage.selected(in: defaults, domain: name) == .japanese)
        AppLanguage.select(.english, in: defaults)
        #expect(AppLanguage.selected(in: defaults, domain: name) == .english)
        AppLanguage.select(.system, in: defaults)
        #expect(defaults.persistentDomain(forName: name)?["AppleLanguages"] == nil, "システムに合わせるときはアプリ単位の設定を消す（システム全体の設定は読み出しの後ろに見える）")
        #expect(AppLanguage.selected(in: defaults, domain: name) == .system)
    }

    @Test func languageNamesAreWrittenInTheirOwnLanguage() {
        #expect(AppLanguage.allCases == [.system, .japanese, .english])
        #expect(AppLanguage.japanese.displayName == "日本語")
        #expect(AppLanguage.english.displayName == "English")
    }

    // MARK: 書き出しボタン

    @Test func exportButtonFollowsTheEditorState() async throws {
        #expect(!EditorModel().canStartExport, "動画が無いときは押せない")
        let model = try await loadedModel()
        #expect(model.canStartExport)
        model.keyframesReady = false
        #expect(!model.canStartExport, "キーフレームの解析中は押せない")
        model.keyframesReady = true
        model.closeDocument()
        #expect(!model.canStartExport)
    }

    // MARK: プロジェクトタブ

    @Test func projectTabStateFollowsSaving() async throws {
        let model = try await loadedModel()
        defer { model.closeDocument() }
        #expect(model.projectURL == nil && !model.isDirty, "読み込んだ直後は未保存・変更なし")
        model.addClip(range: TimeRange(seconds: 0.5, 1.5))
        #expect(model.isDirty)
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("split-ui-\(UUID().uuidString).splitproj")
        defer { try? FileManager.default.removeItem(at: url) }
        model.projectURL = url
        model.saveProject()
        #expect(model.projectURL == url && !model.isDirty, "保存すると保存済み")
        #expect(model.sourceURLs == [Self.media])
    }

    // MARK: レイアウト

    @Test func inspectorPanelKeepsThePreviewWide() {
        #expect(ContentView.panelWidth(forWindowWidth: 960) == 300, "狭いウィンドウでも 300pt より細くしない")
        #expect(ContentView.panelWidth(forWindowWidth: 1400) == 378)
        #expect(ContentView.panelWidth(forWindowWidth: 3000) == 400, "広いウィンドウでも 400pt まで（残りはプレビューへ）")
        // 最小のウィンドウ（960pt）でもプレビューに 420pt 以上残る
        #expect(960 - ContentView.panelWidth(forWindowWidth: 960) >= 420)
    }
}
