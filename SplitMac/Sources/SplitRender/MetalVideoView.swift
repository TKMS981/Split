import AppKit
import CoreVideo
import os
import Metal
import QuartzCore

/// 動画を表示する NSView（CAMetalLayer）。
///
/// - 新しいフレームが来たとき・大きさが変わったとき・色の設定が変わったときだけ描く（静止中の GPU 負荷は 0）
/// - drawableSize は bounds × backingScaleFactor（Retina の実画素で描く）
/// - ウィンドウが隠れている（最小化・他のウィンドウの裏）間は描かない。戻ったら最新のフレームを描き直す
/// - HDR（PQ / HLG）のフレームが来たら、レイヤーを EDR 対応の設定へ切り替える
@MainActor
public final class MetalVideoView: NSView {
    private let renderer: VideoRenderer?
    private var metalLayer: CAMetalLayer { layer as! CAMetalLayer }
    private var currentFrame: CVPixelBuffer?
    private var currentRotation = 0
    /// 実際に画面へ出したフレーム（同じフレームの描き直しを省く判定に使う）
    private var drawnFrame: CVPixelBuffer?
    private var drawnRotation = 0
    private var outputMode: VideoRenderer.OutputMode = .sdr
    /// SDR のときにレイヤーへ付ける色空間（フレームの属性から CoreVideo が作るもの。名前で比べる）
    private var sdrColorSpace: CGColorSpace?
    private var needsRedrawWhenVisible = false
    private var occlusionObserver: NSObjectProtocol?
    private var windowObservers: [NSObjectProtocol] = []
    private let logger = Logger(subsystem: "app.split", category: "preview")

    /// 実際に描いた回数（省電力の検証用）。
    public private(set) var renderCount = 0

    public var backgroundColor = SIMD4<Float>(0, 0, 0, 1) {
        didSet { redraw() }
    }

    public override init(frame: NSRect) {
        renderer = VideoRenderer.shared
        super.init(frame: frame)
        wantsLayer = true
        layerContentsRedrawPolicy = .never
        configureLayer()
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError("init(coder:) is not supported") }

    public override func makeBackingLayer() -> CALayer {
        let layer = CAMetalLayer()
        layer.device = VideoRenderer.shared?.device
        layer.framebufferOnly = true
        layer.maximumDrawableCount = 3
        layer.allowsNextDrawableTimeout = true
        layer.isOpaque = true
        return layer
    }

    private func configureLayer() {
        logger.info("output mode: \(String(describing: self.outputMode), privacy: .public)")
        metalLayer.pixelFormat = outputMode.pixelFormat
        metalLayer.colorspace = outputMode == .sdr ? (sdrColorSpace ?? outputMode.colorSpace) : outputMode.colorSpace
        metalLayer.wantsExtendedDynamicRangeContent = outputMode != .sdr
        updateDrawableSize()
    }

    public override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        if let observer = occlusionObserver { NotificationCenter.default.removeObserver(observer) }
        occlusionObserver = nil
        windowObservers.forEach { NotificationCenter.default.removeObserver($0) }
        windowObservers.removeAll()
        guard let window else { return }
        occlusionObserver = NotificationCenter.default.addObserver(
            forName: NSWindow.didChangeOcclusionStateNotification, object: window, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.occlusionChanged() }
        }
        // シートを閉じた直後に描いた内容が画面に反映されないことがある（フォルダ読み込みのシートで確認）。
        // シートの終了・キーウインドウ化のときは今のフレームを描き直す（イベント時だけで、定期処理ではない）
        for name in [NSWindow.didEndSheetNotification, NSWindow.didBecomeKeyNotification] {
            windowObservers.append(NotificationCenter.default.addObserver(forName: name, object: window, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.forceRedraw() }
            })
        }
        updateDrawableSize()
        redraw()
    }

    public override func viewDidChangeBackingProperties() {
        super.viewDidChangeBackingProperties()
        updateDrawableSize()
        redraw()
    }

    public override func setFrameSize(_ newSize: NSSize) {
        super.setFrameSize(newSize)
        updateDrawableSize()
        redraw()
    }

    private func updateDrawableSize() {
        let scale = window?.backingScaleFactor ?? NSScreen.main?.backingScaleFactor ?? 2
        metalLayer.contentsScale = scale
        let size = CGSize(width: max(1, bounds.width * scale), height: max(1, bounds.height * scale))
        if metalLayer.drawableSize != size { metalLayer.drawableSize = size }
    }

    /// ウィンドウが画面に見えているか。
    public var isVisibleOnScreen: Bool {
        guard let window else { return false }
        return window.occlusionState.contains(.visible) && !window.isMiniaturized
    }

    private func occlusionChanged() {
        if isVisibleOnScreen && needsRedrawWhenVisible { redraw() }
    }

    public override func viewDidUnhide() {
        super.viewDidUnhide()
        if needsRedrawWhenVisible { redraw() }
    }

    /// フレームを表示する（同じフレームなら何もしない）。
    public func display(_ frame: CVPixelBuffer?, rotation: Int = 0) {
        // 「受け取った」ではなく「描いた」フレームと比べる。見えない間に受け取ったフレームを後から同じものが
        // 届いたときに省くと、一度も描かれないまま黒い画面が残る（フォルダ読み込み直後に起きていた）
        if let frame, let drawn = drawnFrame, frame === drawn, rotation == drawnRotation, frame === currentFrame { return }
        currentFrame = frame
        currentRotation = rotation
        if let frame {
            let mode = VideoRenderer.outputMode(for: frame)
            // SDR の映像は「動画としての」BT.709 の解釈（kCGColorSpaceCoreMedia709 など）で表示する。
            // 一般の ITU-R 709 として扱うと、QuickTime / AVPlayer より暗く表示される（Core Image との比較で確認）
            let space = mode == .sdr ? VideoRenderer.displayColorSpace(for: frame) : nil
            let spaceChanged = mode == .sdr && space?.name != sdrColorSpace?.name
            if mode != outputMode || spaceChanged {
                outputMode = mode
                if mode == .sdr { sdrColorSpace = space }
                configureLayer()
            }
        }
        redraw()
    }

    public var displayedFrame: CVPixelBuffer? { currentFrame }

    /// 今のフレームを必ず描き直す。
    public func forceRedraw() {
        drawnFrame = nil
        redraw()
    }

    private func redraw() {
        guard let renderer else { return }
        guard isVisibleOnScreen else {
            needsRedrawWhenVisible = true
            return
        }
        needsRedrawWhenVisible = false
        guard let drawable = metalLayer.nextDrawable() else {
            needsRedrawWhenVisible = true
            return
        }
        renderCount += 1
        if let frame = currentFrame {
            let ok = renderer.render(frame, to: drawable.texture, rotation: currentRotation, background: backgroundColor, present: drawable)
            if !ok { logger.error("render failed: format \(CVPixelBufferGetPixelFormatType(frame))") }
            if ok {
                drawnFrame = frame
                drawnRotation = currentRotation
            }
        } else {
            renderer.clear(drawable.texture, present: drawable, color: backgroundColor)
            drawnFrame = nil
        }
    }

    // MARK: - 座標（クロップ指定のオーバーレイなどで使う）

    /// 表示中の映像が占める矩形（ビュー座標）。
    public var videoRect: NSRect {
        guard let frame = currentFrame else { return bounds }
        var width = CGFloat(CVPixelBufferGetWidth(frame)), height = CGFloat(CVPixelBufferGetHeight(frame))
        if currentRotation % 180 != 0 { swap(&width, &height) }
        let scale = min(bounds.width / max(1, width), bounds.height / max(1, height))
        let size = NSSize(width: width * scale, height: height * scale)
        return NSRect(x: bounds.midX - size.width / 2, y: bounds.midY - size.height / 2, width: size.width, height: size.height)
    }
}
