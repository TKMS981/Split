import CoreVideo
import Dispatch
import Foundation
import os
import SplitCore

/// デコード済みフレームの LRU キャッシュ（バイト数で上限）。
///
/// メモリプレッシャーの警告で半分、危険域で全部を手放す。スレッド安全。
public final class FrameCache: @unchecked Sendable {
    private struct Entry {
        var frame: DecodedFrame
        var bytes: Int
        var tick: UInt64
    }

    private let lock = OSAllocatedUnfairLock()
    private var entries: [Int64: Entry] = [:]
    private var totalBytes = 0
    private var tick: UInt64 = 0
    public private(set) var limitBytes: Int

    public init(limitBytes: Int) {
        self.limitBytes = max(0, limitBytes)
        MemoryPressure.shared.register(self)
    }

    /// 物理メモリに応じた既定の上限（RAM の 1/16、64MB〜1GB）。
    public static var defaultLimit: Int {
        let physical = Int(min(ProcessInfo.processInfo.physicalMemory, UInt64(Int.max)))
        return min(1 << 30, max(64 << 20, physical / 16))
    }

    public var byteCount: Int { lock.withLock { totalBytes } }
    public var count: Int { lock.withLock { entries.count } }

    public func frame(for key: Int64) -> DecodedFrame? {
        lock.withLock {
            guard var entry = entries[key] else { return nil }
            tick += 1
            entry.tick = tick
            entries[key] = entry
            return entry.frame
        }
    }

    public func insert(_ frame: DecodedFrame, for key: Int64) {
        let bytes = max(1, frame.byteCount)
        guard bytes <= limitBytes else { return }
        lock.withLock {
            tick += 1
            if let old = entries[key] { totalBytes -= old.bytes }
            entries[key] = Entry(frame: frame, bytes: bytes, tick: tick)
            totalBytes += bytes
            evict(to: limitBytes)
        }
    }

    public func setLimit(_ bytes: Int) {
        lock.withLock {
            limitBytes = max(0, bytes)
            evict(to: limitBytes)
        }
    }

    public func removeAll() {
        lock.withLock {
            entries.removeAll()
            totalBytes = 0
        }
    }

    /// 上限の fraction 倍まで減らす（メモリプレッシャー用）。
    func trim(to fraction: Double) {
        lock.withLock { evict(to: Int(Double(limitBytes) * fraction)) }
    }

    private func evict(to budget: Int) {
        guard totalBytes > budget else { return }
        for (key, entry) in entries.sorted(by: { $0.value.tick < $1.value.tick }) {
            if totalBytes <= budget { break }
            entries.removeValue(forKey: key)
            totalBytes -= entry.bytes
        }
    }
}

/// システムのメモリプレッシャーを監視して、登録されたキャッシュを縮める。
public final class MemoryPressure: @unchecked Sendable {
    public static let shared = MemoryPressure()

    private let lock = OSAllocatedUnfairLock()
    private var caches: [WeakCache] = []
    private let source: DispatchSourceMemoryPressure

    private struct WeakCache { weak var cache: FrameCache? }

    private init() {
        source = DispatchSource.makeMemoryPressureSource(eventMask: [.warning, .critical], queue: .global(qos: .utility))
        source.setEventHandler { [weak self] in
            guard let self else { return }
            self.handle(self.source.data)
        }
        source.activate()
    }

    func register(_ cache: FrameCache) {
        lock.withLock {
            caches.removeAll { $0.cache == nil }
            caches.append(WeakCache(cache: cache))
        }
    }

    /// テストからも呼べるように公開する。
    public func handle(_ event: DispatchSource.MemoryPressureEvent) {
        let alive = lock.withLock { caches.compactMap(\.cache) }
        let fraction = event.contains(.critical) ? 0.0 : 0.5
        alive.forEach { $0.trim(to: fraction) }
    }
}
