import Foundation
import Testing
@testable import SplitApp
@testable import SplitCore
@testable import SplitMedia

/// 保存先のプロジェクト（⌘S の上書き先）が、開いている内容と食い違わないこと。
@Suite("プロジェクトの保存先", .serialized)
@MainActor
struct ProjectURLTests {
    static let work = FileManager.default.temporaryDirectory.appendingPathComponent("split-project-tests-\(ProcessInfo.processInfo.processIdentifier)")
    static let media = work.appendingPathComponent("a.mp4")

    func makeMedia() async throws {
        try FileManager.default.createDirectory(at: Self.work, withIntermediateDirectories: true)
        guard !FileManager.default.fileExists(atPath: Self.media.path) else { return }
        var spec = SyntheticMediaSpec()
        spec.duration = .seconds(2)
        try await SyntheticMedia.write(spec, to: Self.media)
    }

    func waitUntilLoaded(_ model: EditorModel) async throws {
        let deadline = ContinuousClock.now + .seconds(10)
        while (model.isLoading || !model.hasMedia) && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        try #require(model.hasMedia)
    }

    @Test func openingAVideoForgetsThePreviousProject() async throws {
        try await makeMedia()
        let model = EditorModel()
        model.useProxy = false
        model.detectScenes = false
        defer { model.closeDocument() }

        // プロジェクトを保存して開き直す → 保存先はそのプロジェクト
        model.load([Self.media], restoring: nil)
        try await waitUntilLoaded(model)
        let project = Self.work.appendingPathComponent("p-\(UUID().uuidString).splitproj")
        model.projectURL = project
        model.saveProject()
        #expect(FileManager.default.fileExists(atPath: project.path))
        model.openProject(project)
        try await waitUntilLoaded(model)
        #expect(model.projectURL == project)

        // 続けて動画を開く → 前のプロジェクトとの結び付きは外れる（⌘S で前のプロジェクトを上書きしない）
        let saved = try Data(contentsOf: project)
        model.load([Self.media], restoring: nil)
        #expect(model.projectURL == nil)
        try await waitUntilLoaded(model)
        #expect(try Data(contentsOf: project) == saved)
    }
}
