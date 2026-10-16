@preconcurrency import AVFoundation
import Foundation
import os

/// 中止の合図（どのスレッドからでも読み書きできる）。
///
/// AssetPump は dispatch キューの上で動くので `Task.isCancelled` は常に false になる（Task の外のため）。
/// Task のキャンセルはこの合図に移して渡す。
final class CancellationFlag: @unchecked Sendable {
    private let lock = OSAllocatedUnfairLock(initialState: false)
    var isSet: Bool { lock.withLock { $0 } }
    func set() { lock.withLock { $0 = true } }
}

/// AVAssetReaderOutput から AVAssetWriterInput へサンプルを流し込む（プロキシ・書き出し共通）。
///
/// 中止は合図（CancellationFlag）で受け取り、ポンプ自身のキューで止まる。AVAssetReader.cancelReading() は
/// ポンプが止まってから呼ぶこと（copyNextSampleBuffer と並行して呼ぶと MediaToolbox の中で落ちる。
/// ストレステストの AddressSanitizer で検出: FigVisualContextGetEarliestSequentialImageTime の NULL 参照）。
///
/// 書き込み側の準備ができるたびに読み、キャンセルされたら止まる。
/// transform でサンプルを加工できる（GIF・クロップなどは別の経路）。
final class AssetPump: @unchecked Sendable {
    let output: AVAssetReaderOutput
    let input: AVAssetWriterInput
    private let queue: DispatchQueue
    private let onSample: (@Sendable (CMSampleBuffer) -> Void)?
    private let isCancelled: @Sendable () -> Bool
    private let lock = OSAllocatedUnfairLock()
    private var finished = false

    init(output: AVAssetReaderOutput, input: AVAssetWriterInput, label: String,
         isCancelled: @escaping @Sendable () -> Bool, onSample: (@Sendable (CMSampleBuffer) -> Void)? = nil) {
        self.output = output
        self.input = input
        self.isCancelled = isCancelled
        self.onSample = onSample
        queue = DispatchQueue(label: "split.pump.\(label)", qos: .utility)
    }

    /// 流し終わる（または中止される）まで待つ。append に失敗したら false。
    func run() async -> Bool {
        await withCheckedContinuation { (continuation: CheckedContinuation<Bool, Never>) in
            input.requestMediaDataWhenReady(on: queue) { [self] in
                while input.isReadyForMoreMediaData {
                    if lock.withLock({ finished }) { return }
                    if isCancelled() {
                        finish(continuation, ok: false)
                        return
                    }
                    guard let sample = output.copyNextSampleBuffer() else {
                        finish(continuation, ok: true)
                        return
                    }
                    onSample?(sample)
                    if !input.append(sample) {
                        finish(continuation, ok: false)
                        return
                    }
                }
            }
        }
    }

    private func finish(_ continuation: CheckedContinuation<Bool, Never>, ok: Bool) {
        let first = lock.withLock { () -> Bool in
            if finished { return false }
            finished = true
            return true
        }
        guard first else { return }
        input.markAsFinished()
        continuation.resume(returning: ok)
    }
}
