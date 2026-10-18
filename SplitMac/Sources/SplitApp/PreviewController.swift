import AppKit
import CoreImage
import QuartzCore
import SplitCore
import SplitMedia
import SplitRender
@preconcurrency import UserNotifications

/// プレビュー（Metal 表示）とディスプレイリンク。
///
/// ディスプレイリンクは再生中だけ動かす。停止中は「新しいフレームが届いたら描く」だけで、
/// 定期的な処理は一切しない。
@MainActor
final class PreviewController: NSObject {
    let view = MetalVideoView(frame: NSRect(x: 0, y: 0, width: 640, height: 360))
    /// 再生位置の表示（SwiftUI の更新もレイアウトも毎フレーム起こさないよう、レイヤーの文字だけを書き換える）
    let positionLabel = PositionLabelView()

    func showPosition(_ position: MediaTime, duration: MediaTime, force: Bool = true) {
        positionLabel.setText("\(Timecode.format(position)) / \(Timecode.format(duration))", force: force)
    }

    var onDisplayTick: ((MediaTime) -> Void)?
    private var displayLink: CADisplayLink?

    func startDisplayLink() {
        if displayLink == nil {
            let link = view.displayLink(target: self, selector: #selector(tick(_:)))
            link.add(to: .main, forMode: .common)
            displayLink = link
        }
        displayLink?.isPaused = false
    }

    func stopDisplayLink() {
        displayLink?.isPaused = true
    }

    @objc private func tick(_ link: CADisplayLink) {
        // これから画面に出るまでの時間ぶん先のフレームを選ぶ（表示の遅れを打ち消す）
        let lead = max(0, link.targetTimestamp - CACurrentMediaTime())
        onDisplayTick?(MediaTime(seconds: lead))
    }
}

/// 大きさの変わらない文字表示。文字を変えても intrinsicContentSize が変わらないのでレイアウトが走らない。
@MainActor
final class PositionLabelView: NSView {
    private let textLayer = CATextLayer()
    private var current = ""
    private let font = AppKitTypography.timecode

    init() {
        super.init(frame: .zero)
        wantsLayer = true
        textLayer.font = font
        textLayer.fontSize = font.pointSize
        textLayer.alignmentMode = .left
        textLayer.actions = ["contents": NSNull(), "string": NSNull()]
        layer?.addSublayer(textLayer)
        setAccessibilityElement(true)
        setAccessibilityRole(.staticText)
        // 最初の表示は間引かない（間引きの基準時刻が作った瞬間なので、force なしだと捨てられ、動画を開くまで何も出なかった）
        setText("00:00:00.000 / 00:00:00.000", force: true)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError() }

    override var intrinsicContentSize: NSSize {
        let size = ("00:00:00.000 / 00:00:00.000" as NSString).size(withAttributes: [.font: font])
        return NSSize(width: ceil(size.width) + 2, height: ceil(size.height))
    }

    override func layout() {
        super.layout()
        textLayer.frame = bounds
    }

    override func viewDidChangeBackingProperties() {
        super.viewDidChangeBackingProperties()
        textLayer.contentsScale = window?.backingScaleFactor ?? 2
    }

    override func viewDidChangeEffectiveAppearance() {
        super.viewDidChangeEffectiveAppearance()
        effectiveAppearance.performAsCurrentDrawingAppearance { textLayer.foregroundColor = NSColor.labelColor.cgColor }
    }

    private var lastUpdate = ContinuousClock.now

    /// 文字を変える。再生中は 30Hz に間引く（文字の描き直しは毎フレームでなくてよい）。
    /// 明示的な CATransaction は使わない: 表示更新のコールバック内で commit すると、その場でレイヤー全体の
    /// 確定が走り、メインスレッドを数 ms 止めていた。アニメーションは actions で無効にしてある。
    func setText(_ text: String, force: Bool = false) {
        guard text != current else { return }
        let now = ContinuousClock.now
        guard force || now - lastUpdate >= .milliseconds(33) else { return }
        lastUpdate = now
        current = text
        textLayer.string = text
        setAccessibilityValue(text)
    }
}

/// フィルムストリップのサムネイル（全体を等間隔に N 枚）。
@MainActor
final class ThumbnailStore {
    static let count = 32
    static let size = CGSize(width: 192, height: 108)

    private(set) var images: [Int: CGImage] = [:]
    private var task: Task<Void, Never>?
    private(set) var duration: MediaTime = .zero

    func start(document: MediaDocument, onUpdate: @escaping @MainActor () -> Void) {
        stop()
        duration = document.duration
        // 解析用の小さな出力で、元ファイル（無ければプロキシ）から取る。再生側のデコーダーとは別にする
        var servers: [Int: FrameServer] = [:]
        for (offset, part) in document.parts.enumerated() {
            // 元ファイルを読めない形式（MKV 等）はプロキシから取る（時間軸は同じ）
            let source = part.index.map { ($0, part.probed.video) } ?? part.proxyIndex.map { ($0, part.proxyProbed?.video) }
            if let (index, video) = source, let video {
                servers[offset] = try? FrameServer(index: index, formatDescription: video.formatDescription,
                                                   outputSize: Self.size, cache: FrameCache(limitBytes: 0), qos: .utility,
                                                   label: "thumbs-\(offset)")
            }
        }
        let timeline = document.timeline
        let total = document.duration
        task = Task { [weak self] in
            let context = CIContext(options: [.cacheIntermediates: false])
            for slot in 0..<Self.count {
                if Task.isCancelled { break }
                let time = MediaTime(seconds: total.seconds * (Double(slot) + 0.5) / Double(Self.count))
                guard let located = timeline.locate(time), let server = servers[located.index],
                      let frame = try? await server.frame(at: located.local) else { continue }
                let image = CIImage(cvPixelBuffer: frame.pixelBuffer)
                guard let cgImage = context.createCGImage(image, from: image.extent) else { continue }
                guard let self, !Task.isCancelled else { break }
                self.images[slot] = cgImage
                onUpdate()
            }
            servers.values.forEach { $0.close() }
        }
    }

    func stop() {
        task?.cancel()
        task = nil
        images.removeAll()
    }

    /// 時刻に最も近いサムネイル。
    func image(at time: MediaTime) -> CGImage? {
        guard duration > .zero else { return nil }
        let slot = min(Self.count - 1, max(0, Int(time.seconds / duration.seconds * Double(Self.count))))
        return images[slot]
    }
}

/// Dock アイコンの進捗バー（失敗は赤）。結果を閉じると元に戻す。
@MainActor
final class DockProgress {
    static let shared = DockProgress()
    private let indicator = NSProgressIndicator()
    private var installed = false

    func update(_ fraction: Double) {
        let tile = NSApp.dockTile
        if !installed {
            let imageView = NSImageView(image: NSApp.applicationIconImage)
            indicator.style = .bar
            indicator.isIndeterminate = false
            indicator.minValue = 0
            indicator.maxValue = 1
            indicator.frame = NSRect(x: 10, y: 6, width: tile.size.width - 20, height: 14)
            imageView.addSubview(indicator)
            tile.contentView = imageView
            installed = true
        }
        indicator.doubleValue = fraction
        tile.display()
    }

    func finish(failed: Bool) {
        // 失敗は通知と結果シートで知らせる。Dock は元のアイコンに戻す
        _ = failed
        reset()
    }

    func reset() {
        NSApp.dockTile.contentView = nil
        NSApp.dockTile.display()
        installed = false
    }
}

/// 完了・失敗の通知（中止したときは出さない）。
enum Notifier {
    static var enabled: Bool {
        get { UserDefaults.standard.object(forKey: "notifyOnFinish") as? Bool ?? true }
        set { UserDefaults.standard.set(newValue, forKey: "notifyOnFinish") }
    }

    @MainActor
    static func exportFinished(_ summary: ExportSummary) {
        guard enabled, Bundle.main.bundleIdentifier != nil, !NSApp.isActive else { return }
        let center = UNUserNotificationCenter.current()
        center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
            guard granted else { return }
            let content = UNMutableNotificationContent()
            content.title = L10n.tr(summary.ok ? "書き出しが完了しました" : "書き出しに失敗した項目があります")
            content.body = summary.ok ? L10n.tr("%lld 件", summary.succeeded.count) : summary.failed.map(\.filename).joined(separator: ", ")
            center.add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
        }
    }
}
