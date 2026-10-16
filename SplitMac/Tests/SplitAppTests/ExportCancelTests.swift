import Foundation
import Testing
@testable import SplitApp
@testable import SplitCore
@testable import SplitMedia

/// 書き出しの中止（Esc・「中止」ボタン）で、画面の状態が「書き出し中」のまま残らないこと。
@Suite("書き出しの中止", .serialized)
@MainActor
struct ExportCancelTests {
    static let work = FileManager.default.temporaryDirectory.appendingPathComponent("split-cancel-tests-\(ProcessInfo.processInfo.processIdentifier)")
    static let media = work.appendingPathComponent("long.mp4")

    func loadedModel() async throws -> EditorModel {
        try FileManager.default.createDirectory(at: Self.work, withIntermediateDirectories: true)
        if !FileManager.default.fileExists(atPath: Self.media.path) {
            var spec = SyntheticMediaSpec()
            spec.width = 1920; spec.height = 1080
            spec.duration = .seconds(30)
            try await SyntheticMedia.write(spec, to: Self.media)
        }
        let model = EditorModel()
        model.useProxy = false
        model.detectScenes = false
        model.load([Self.media], restoring: nil)
        let deadline = ContinuousClock.now + .seconds(15)
        while (model.isLoading || model.keyframes.isEmpty) && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        try #require(model.hasMedia && !model.keyframes.isEmpty)
        return model
    }

    @Test func cancellingAnExportResetsTheState() async throws {
        let model = try await loadedModel()
        defer { model.closeDocument() }
        let output = Self.work.appendingPathComponent("out-\(UUID().uuidString)")
        model.outputDirectory = output
        model.exportSettings.streamCopy = false          // 再エンコード（時間がかかるので途中で止められる）
        model.exportSettings.encoder = .software
        model.setInPoint(.zero)
        model.setOutPoint(model.duration)
        model.startExport()
        #expect(model.exportProgress != nil)

        // 1 本目が始まってから中止する
        let started = ContinuousClock.now + .seconds(10)
        while (model.exportProgress?.fraction ?? 0) <= 0 && ContinuousClock.now < started {
            try await Task.sleep(for: .milliseconds(10))
        }
        try #require(model.exportProgress != nil, "中止する前に書き出しが終わってしまった")
        model.cancelExport()

        let deadline = ContinuousClock.now + .seconds(10)
        while model.exportProgress != nil && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        #expect(model.exportProgress == nil, "中止した後も「書き出し中」のまま")
        #expect(model.exportResult == nil, "中止したときは結果（共有の画面）を出さない")
        #expect(model.status.text == L10n.tr("書き出しを中止しました。"))

        // 作りかけのファイルは残らない（エンジンの片付けを少し待つ）
        try await Task.sleep(for: .milliseconds(500))
        let left = (try? FileManager.default.contentsOfDirectory(atPath: output.path)) ?? []
        #expect(left.isEmpty, "作りかけが残っている: \(left)")
    }
}
