import Foundation
import Observation
import Testing
@testable import SplitApp
@testable import SplitCore
@testable import SplitMedia

/// インスペクタの「書き出し方式の見通し」。キーフレームの解析が終わる前と後で正しく変わり、
/// 「まだ解析中」と「本当にキーフレーム情報が無い」を取り違えないこと。
@Suite("書き出し方式の見通し", .serialized)
@MainActor
struct ExportPreviewTests {
    static let media = FileManager.default.temporaryDirectory.appendingPathComponent("split-preview-tests-\(ProcessInfo.processInfo.processIdentifier).mp4")

    /// 30fps・15 フレームごとのキーフレーム（0.5 秒間隔）の素材を読み込み、0.5–1.5 秒と 2.2–3.0 秒のクリップを作る。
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
        while !model.keyframesReady && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        try #require(model.hasMedia && model.keyframesReady && !model.keyframes.isEmpty)
        model.addClip(range: TimeRange(seconds: 0.5, 1.5))     // 開始がキーフレーム上
        model.addClip(range: TimeRange(seconds: 2.2, 3.0))     // 開始がキーフレーム（2.0 秒）の 0.2 秒後
        return model
    }

    func methods(_ preview: EditorModel.ExportPreview) -> [ExportMethod]? {
        if case .planned(let decisions) = preview { return decisions.map(\.method) }
        return nil
    }

    func isRounded(_ method: ExportMethod?, by seconds: Double) -> Bool {
        guard case .passthroughRounded(let shift) = method else { return false }
        return (shift - MediaTime(seconds: seconds)).magnitude < .milliseconds(1)
    }

    final class Flag: @unchecked Sendable { var value = false }

    @Test func previewWaitsForKeyframesAndUpdatesWhenTheyArrive() async throws {
        let model = try await loadedModel()
        defer { model.closeDocument() }
        // 読み込んだ直後（解析前）の状態にする
        model.keyframesReady = false
        guard case .analyzing = model.exportPreview() else {
            Issue.record("解析前に方式を決めてしまった: \(model.exportPreview())")
            return
        }
        // 見通しを読んでいるもの（インスペクタ）へ、解析の完了が変化として届く
        let changed = Flag()
        withObservationTracking { _ = model.exportPreview() } onChange: { changed.value = true }
        model.keyframesReady = true
        #expect(changed.value, "キーフレームの解析完了が見通しの変化として通知されない")

        let planned = try #require(methods(model.exportPreview()))
        #expect(planned.count == 2)
        #expect(planned.first == .passthroughExact)
        #expect(isRounded(planned.last, by: 0.2))
    }

    @Test func previewFollowsTheSettings() async throws {
        let model = try await loadedModel()
        defer { model.closeDocument() }
        model.exportSettings.cutAccuracy = .exact
        var planned = try #require(methods(model.exportPreview()))
        #expect(planned.first == .passthroughExact)
        #expect(planned.last == .reencode(reason: L10n.tr("開始がキーフレーム外")))

        model.exportSettings.videoPreset = .p720
        planned = try #require(methods(model.exportPreview()))
        #expect(planned.allSatisfy { !$0.isPassthrough }, "解像度を変えるときは全部が再エンコード")
    }

    @Test func missingKeyframeInformationIsNotConfusedWithAnalyzing() async throws {
        let model = try await loadedModel()
        defer { model.closeDocument() }
        // 解析は終わったが、この素材にはキーフレーム情報が無い（FFmpeg でも取れなかった場合など）
        model.document?.update(0) { $0.keyframes = [] }
        let planned = try #require(methods(model.exportPreview()), "解析済みなのに「解析中」になっている")
        #expect(planned.allSatisfy { $0 == .reencode(reason: L10n.tr("キーフレーム情報なし")) })
    }

    @Test func noPreviewWithoutAValidSelection() async throws {
        let model = try await loadedModel()
        defer { model.closeDocument() }
        model.setAllEnabled(false)
        guard case .unavailable(let reason) = model.exportPreview() else {
            Issue.record("選択が不正なのに方式を出している")
            return
        }
        #expect(reason.contains("すべてのチェックが外れています"))
    }

    @Test func exportWaitsForKeyframeAnalysis() async throws {
        let model = try await loadedModel()
        defer { model.closeDocument() }
        model.keyframesReady = false
        model.startExport()
        #expect(model.exportProgress == nil, "解析前に書き出しを始めた")
        #expect(model.status.isError)
        model.keyframesReady = true
    }
}
