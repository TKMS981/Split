import Foundation
import Testing
@testable import SplitApp
@testable import SplitCore
@testable import SplitMedia

/// アプリの操作（キー操作・メニューから呼ばれる関数）を、実際の素材を読み込んだ状態で確かめる。
@Suite("エディタの操作", .serialized)
@MainActor
struct EditorModelTests {
    static let media: URL = {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("split-app-tests-\(ProcessInfo.processInfo.processIdentifier).mp4")
        return url
    }()

    func loadedModel() async throws -> EditorModel {
        if !FileManager.default.fileExists(atPath: Self.media.path) {
            var spec = SyntheticMediaSpec()
            spec.duration = .seconds(4)
            spec.keyframeInterval = 15
            try await SyntheticMedia.write(spec, to: Self.media)
        }
        let model = EditorModel()
        model.useProxy = false
        model.detectScenes = false
        model.load([Self.media], restoring: nil)
        let deadline = ContinuousClock.now + .seconds(10)
        while (model.isLoading || model.keyframes.isEmpty) && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        try #require(model.hasMedia && !model.keyframes.isEmpty)
        return model
    }

    @Test func inOutSnapToKeyframesAndAddClip() async throws {
        let model = try await loadedModel()
        defer { model.closeDocument() }
        model.seek(to: .seconds(0.55))
        model.setInPoint()
        #expect(model.state.inPoint == .seconds(0.5))       // 15 フレーム = 0.5 秒のキーフレームへ吸着
        model.snapToKeyframes = false
        model.setOutPoint(.seconds(2.3))
        #expect(model.state.outPoint == .seconds(2.3))
        model.addClip()
        #expect(model.clips.count == 1)
        #expect(model.mode == .batch)                       // 追加すると複数一括モードへ
        #expect(model.selectedClipID == model.clips.first?.id)
    }

    @Test func cutterSplitsAndUndoRedoRestoresEverything() async throws {
        let model = try await loadedModel()
        defer { model.closeDocument() }
        #expect(model.cut(at: .seconds(1.1)))               // 吸着して 1.0 秒で全体を 2 つに
        #expect(model.clips.map(\.range) == [TimeRange(seconds: 0, 1), TimeRange(seconds: 1, 4)])
        #expect(model.cut(at: .seconds(2.6)))
        #expect(model.clips.count == 3)
        model.rename(model.clips[0].id, to: "opening")
        model.undo()
        #expect(model.clips[0].name.isEmpty)
        model.undo()
        model.undo()
        #expect(model.clips.isEmpty)
        model.redo()
        #expect(model.clips.count == 2)
        model.snapToKeyframes = false
        #expect(!model.cut(at: .seconds(1.02)))             // 端に近すぎる（吸着が ON なら内側のキーフレームへ寄せて切れる）
    }

    @Test func exactSceneCutIgnoresKeyframeSnap() async throws {
        let model = try await loadedModel()
        defer { model.closeDocument() }
        #expect(model.cut(at: .seconds(1.1), exact: true))
        #expect(model.clips.first?.end == .seconds(1.1))
    }

    @Test func singleModeExportsCurrentRangeOnly() async throws {
        let model = try await loadedModel()
        defer { model.closeDocument() }
        #expect(model.currentSelection().error?.contains("In/Out") == true)
        model.setInPoint(.zero)
        model.setOutPoint(.seconds(1))
        #expect(model.exportTargetCount == 1)
        #expect(model.plannedMethods().first?.contains("無劣化（フレーム一致）") == true)
        model.exportSettings.videoPreset = .p480
        #expect(model.plannedMethods().first?.contains("再エンコード（解像度の変更）") == true)
    }

    @Test func projectRoundTripRestoresEdits() async throws {
        let model = try await loadedModel()
        model.cut(at: .seconds(2))
        model.setNote(model.clips[0].id, "景色良い")
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("roundtrip-\(UUID()).splitproj")
        defer { try? FileManager.default.removeItem(at: url) }
        model.projectURL = url
        model.saveProject()
        model.closeDocument()
        let restored = EditorModel()
        restored.useProxy = false
        restored.detectScenes = false
        restored.openProject(url)
        let deadline = ContinuousClock.now + .seconds(10)
        while !restored.hasMedia && ContinuousClock.now < deadline { try await Task.sleep(for: .milliseconds(20)) }
        defer { restored.closeDocument() }
        #expect(restored.clips.count == 2)
        #expect(restored.clips[0].note == "景色良い")
        #expect(restored.mode == .batch)
        #expect(!restored.canUndo)                           // 開き直したら履歴は空
    }
}
