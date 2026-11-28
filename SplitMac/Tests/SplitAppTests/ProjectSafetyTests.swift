import Foundation
import Testing
@testable import SplitApp
@testable import SplitCore
@testable import SplitMedia

/// 他人から受け取ったプロジェクトを開いたときの扱い（保存先の確認・動画の外を指すクリップ）と、開けなかったときの表示。
@Suite("受け取ったプロジェクト", .serialized)
@MainActor
struct ProjectSafetyTests {
    static let work = FileManager.default.temporaryDirectory.appendingPathComponent("split-safety-tests-\(ProcessInfo.processInfo.processIdentifier)")
    static let media = work.appendingPathComponent("a.mp4")

    func makeMedia() async throws {
        try FileManager.default.createDirectory(at: Self.work, withIntermediateDirectories: true)
        guard !FileManager.default.fileExists(atPath: Self.media.path) else { return }
        var spec = SyntheticMediaSpec()
        spec.duration = .seconds(2)
        spec.keyframeInterval = 15
        try await SyntheticMedia.write(spec, to: Self.media)
    }

    func waitUntilReady(_ model: EditorModel) async throws {
        let deadline = ContinuousClock.now + .seconds(10)
        while (model.isLoading || !model.hasMedia || !model.keyframesReady) && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        try #require(model.hasMedia && model.keyframesReady)
    }

    @Test func outputDirectoryConfirmationRule() throws {
        try FileManager.default.createDirectory(at: Self.work, withIntermediateDirectories: true)
        let other = Self.work.appendingPathComponent("other-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: other, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: other) }
        let link = Self.work.appendingPathComponent("link-\(UUID().uuidString)")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: Self.work)
        defer { try? FileManager.default.removeItem(at: link) }

        // 保存先の指定が無い（元の動画と同じフォルダ）・元の動画のフォルダと同じなら確かめない
        #expect(!EditorModel.requiresOutputDirectoryConfirmation(nil, sources: [Self.media]))
        #expect(!EditorModel.requiresOutputDirectoryConfirmation(Self.work, sources: [Self.media]))
        #expect(!EditorModel.requiresOutputDirectoryConfirmation(link, sources: [Self.media]))   // リンクは指す先で比べる
        // それ以外の場所は確かめる
        #expect(EditorModel.requiresOutputDirectoryConfirmation(other, sources: [Self.media]))
    }

    @Test func receivedProjectAsksBeforeExportingAndFitsClipsToTheVideo() async throws {
        try await makeMedia()
        let other = Self.work.appendingPathComponent("elsewhere-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: other, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: other) }

        var file = ProjectFile()
        file.sources = [Self.media]
        var state = EditState()
        state.add(range: TimeRange(seconds: 0, 1))
        state.add(range: TimeRange(seconds: 10, 20))       // 2 秒の動画の外
        file.edit = state
        file.mode = .batch
        file.outputDirectory = other
        let url = Self.work.appendingPathComponent("received-\(UUID().uuidString).splitproj")
        try file.write(to: url, appVersion: "test")
        defer { try? FileManager.default.removeItem(at: url) }

        let model = EditorModel()
        model.useProxy = false
        model.detectScenes = false
        defer { model.closeDocument() }
        model.openProject(url)
        try await waitUntilReady(model)

        // 動画の外を指すクリップは除き、そのことを知らせ、保存し直すまで編集済みにする
        #expect(model.clips.map(\.range) == [TimeRange(seconds: 0, 1)])
        #expect(model.status.isError)
        #expect(model.isDirty)

        // 保存先は読み込むが、書き出しの前に確かめる（確かめるまで書き出しは始まらない）
        #expect(model.outputDirectory?.standardizedFileURL.path == other.standardizedFileURL.path)
        #expect(model.outputDirectoryNeedsConfirmation)
        model.startExport()
        #expect(model.confirmOutputDirectory)
        #expect(model.exportProgress == nil)
        #expect(model.outputDirectoryForConfirmation.hasSuffix(other.lastPathComponent))

        // 動画だけを開き直せば、確認は要らない
        model.load([Self.media], restoring: nil)
        try await waitUntilReady(model)
        #expect(!model.outputDirectoryNeedsConfirmation)
        #expect(model.outputDirectory == nil)
    }

    @Test func openFailuresAreShownUntilTheNextOpen() async throws {
        try FileManager.default.createDirectory(at: Self.work, withIntermediateDirectories: true)
        let model = EditorModel()
        model.useProxy = false
        model.detectScenes = false
        defer { model.closeDocument() }

        model.openProject(Self.work.appendingPathComponent("missing-\(UUID().uuidString).splitproj"))
        #expect(model.openError != nil)
        #expect(!model.hasMedia)

        let empty = Self.work.appendingPathComponent("empty-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: empty, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: empty) }
        model.openFolder(empty)
        #expect(model.openError?.contains(empty.lastPathComponent) == true)

        // 次に開き始めると消える
        try await makeMedia()
        model.load([Self.media], restoring: nil)
        #expect(model.openError == nil)
        try await waitUntilReady(model)
        #expect(model.openError == nil)
    }
}
