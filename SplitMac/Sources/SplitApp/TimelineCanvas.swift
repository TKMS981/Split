import AppKit
import QuartzCore
import SplitCore
import SplitMedia

/// タイムライン（AppKit）。
///
/// 表示範囲に入る要素だけを Core Graphics で描く（要素数は画面幅に比例し、動画の長さによらない）。
/// 再生ヘッドとカッターの線は独立した CALayer で、動かしても本体は描き直さない。
@MainActor
final class TimelineCanvas: NSView {
    weak var model: EditorModel?

    // 配置（上から）
    static let padding: CGFloat = 12
    static let rulerHeight: CGFloat = 18
    static let trackTop: CGFloat = 20
    static let trackHeight: CGFloat = 46
    static let clipsTop: CGFloat = 70
    static let clipsHeight: CGFloat = 16
    static let keysTop: CGFloat = 89
    static let keysHeight: CGFloat = 5
    static let waveTop: CGFloat = 97
    static let waveHeight: CGFloat = 40
    static let preferredHeight: CGFloat = 142

    private let playheadLayer = CALayer()
    private let playheadKnob = CAShapeLayer()
    private let cutterLayer = CALayer()
    private let cutterGhost = CAShapeLayer()
    private let cutterLabel = CATextLayer()
    private var trackingArea: NSTrackingArea?
    private var scrubbing = false
    private var hoverX: CGFloat?

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        layerContentsRedrawPolicy = .onSetNeedsDisplay
        setAccessibilityElement(true)
        setAccessibilityRole(.slider)
        setAccessibilityLabel(L10n.tr("タイムライン"))
        configureLayers()
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError() }

    override var isFlipped: Bool { true }
    override var acceptsFirstResponder: Bool { true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    private func configureLayers() {
        guard let layer else { return }
        playheadLayer.backgroundColor = Palette.playhead.cgColor
        playheadLayer.anchorPoint = CGPoint(x: 0.5, y: 0)
        playheadKnob.fillColor = Palette.playhead.cgColor
        playheadKnob.path = CGPath(ellipseIn: CGRect(x: -5, y: -4, width: 10, height: 10), transform: nil)
        cutterLayer.backgroundColor = Palette.cutter.cgColor
        cutterLayer.isHidden = true
        cutterGhost.strokeColor = Palette.cutter.withAlphaComponent(0.6).cgColor
        cutterGhost.lineDashPattern = [3, 3]
        cutterGhost.isHidden = true
        cutterLabel.fontSize = AppKitTypography.cutter.pointSize
        cutterLabel.font = AppKitTypography.cutter
        cutterLabel.foregroundColor = Palette.cutter.cgColor
        cutterLabel.alignmentMode = .center
        cutterLabel.cornerRadius = 3
        cutterLabel.isHidden = true
        for sublayer in [cutterGhost, cutterLayer, cutterLabel, playheadLayer, playheadKnob] as [CALayer] {
            sublayer.actions = ["position": NSNull(), "bounds": NSNull(), "hidden": NSNull(), "contents": NSNull(), "path": NSNull()]
            layer.addSublayer(sublayer)
        }
    }

    override func viewDidChangeBackingProperties() {
        super.viewDidChangeBackingProperties()
        cutterLabel.contentsScale = window?.backingScaleFactor ?? 2
    }

    override func layout() {
        super.layout()
        scheduleWidthUpdate(max(1, Double(bounds.width - Self.padding * 2)))
        playheadLayer.bounds = CGRect(x: 0, y: 0, width: 2, height: bounds.height - Self.trackTop + 4)
        cutterLayer.bounds = CGRect(x: 0, y: 0, width: 1.5, height: bounds.height - Self.trackTop)
        setPlayhead(model?.position ?? .zero)
    }

    /// 表示幅をモデルへ伝える。レイアウトの途中で @Observable の値を書き換えると、SwiftUI が同じレイアウトの中で
    /// 制約の更新を求めて AppKit が例外で止まる（ウィンドウの幅が変わったとき）。レイアウトが終わってから 1 回だけ書く。
    private var pendingWidth: Double?

    private func scheduleWidthUpdate(_ width: Double) {
        let alreadyScheduled = pendingWidth != nil
        pendingWidth = width
        guard !alreadyScheduled else { return }
        // 次の実行ループの周回で書く（入れ子の実行ループの中でも動くよう、メインキューではなく RunLoop に積む）
        RunLoop.main.perform(inModes: [.common]) { [weak self] in
            MainActor.assumeIsolated {
                guard let self, let width = self.pendingWidth else { return }
                self.pendingWidth = nil
                self.model?.setTimelineWidth(width)
            }
        }
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let trackingArea { removeTrackingArea(trackingArea) }
        let area = NSTrackingArea(rect: bounds, options: [.mouseMoved, .mouseEnteredAndExited, .activeInKeyWindow, .cursorUpdate],
                                  owner: self, userInfo: nil)
        addTrackingArea(area)
        trackingArea = area
    }

    // MARK: - 座標

    private var viewport: TimelineViewport { model?.viewport ?? TimelineViewport() }
    private func x(_ time: MediaTime) -> CGFloat { Self.padding + CGFloat(viewport.x(for: time)) }
    private func time(_ x: CGFloat) -> MediaTime { viewport.time(forX: Double(x - Self.padding)) }

    /// 再生ヘッドを動かす（毎フレーム呼ばれる）。レイヤーの actions を無効にしてあるので明示的な
    /// CATransaction は使わない（コールバック内での commit はレイヤー全体の確定を同期で起こす）。
    func setPlayhead(_ time: MediaTime) {
        let visible = viewport.isVisible(time) && (model?.hasMedia ?? false)
        playheadLayer.isHidden = !visible
        playheadKnob.isHidden = !visible
        let position = CGPoint(x: x(time), y: Self.trackTop - 4)
        playheadLayer.position = position
        playheadKnob.position = position
    }

    // MARK: - 描画

    override func draw(_ dirtyRect: NSRect) {
        guard let context = NSGraphicsContext.current?.cgContext else { return }
        NSColor.controlBackgroundColor.setFill()
        bounds.fill()
        guard let model, model.hasMedia, model.duration > .zero else {
            // 動画が無いときは空のトラックの枠だけを薄く描く（案内はプレビュー側に 1 か所だけ出す）
            let empty = CGRect(x: Self.padding, y: Self.trackTop, width: bounds.width - Self.padding * 2, height: Self.trackHeight)
            NSColor.quaternarySystemFill.setFill()
            NSBezierPath(roundedRect: empty, xRadius: 4, yRadius: 4).fill()
            return
        }
        let left = Self.padding, right = bounds.width - Self.padding
        let track = CGRect(x: left, y: Self.trackTop, width: right - left, height: Self.trackHeight)

        // フィルムストリップ
        NSColor.quaternaryLabelColor.setFill()
        NSBezierPath(roundedRect: track, xRadius: 4, yRadius: 4).fill()
        context.saveGState()
        context.clip(to: track)
        let tileWidth = Self.trackHeight * 16 / 9
        var tileX = left
        while tileX < right {
            if let image = model.thumbnails.image(at: time(tileX + tileWidth / 2)) {
                context.saveGState()
                context.translateBy(x: tileX, y: Self.trackTop + Self.trackHeight)
                context.scaleBy(x: 1, y: -1)
                context.draw(image, in: CGRect(x: 0, y: 0, width: tileWidth, height: Self.trackHeight))
                context.restoreGState()
            }
            tileX += tileWidth
        }
        context.restoreGState()

        // ファイルの継ぎ目（破線）
        context.saveGState()
        context.setStrokeColor(NSColor.labelColor.withAlphaComponent(0.6).cgColor)
        context.setLineDash(phase: 0, lengths: [3, 3])
        for boundary in model.boundaries where viewport.isVisible(boundary) {
            context.move(to: CGPoint(x: x(boundary), y: Self.trackTop))
            context.addLine(to: CGPoint(x: x(boundary), y: Self.trackTop + Self.trackHeight))
        }
        context.strokePath()
        context.restoreGState()

        // シーンの切り替わり
        // 線は細く少し透かす（In/Out の目印より目立たせない。主な目印は上端の三角）
        context.setStrokeColor(Palette.scene.withAlphaComponent(0.75).cgColor)
        context.setLineWidth(1)
        let scenePositions = viewport.thinnedPositions(model.scenes, minGap: 2)
        for value in scenePositions {
            context.move(to: CGPoint(x: left + value, y: Self.trackTop))
            context.addLine(to: CGPoint(x: left + value, y: Self.trackTop + Self.trackHeight))
        }
        context.strokePath()
        // 線はサムネイルの色によっては見えにくいので、目盛りの下端に小さな三角の目印も付ける
        context.setFillColor(Palette.scene.cgColor)
        for value in scenePositions {
            let x = left + value
            context.move(to: CGPoint(x: x - 3.5, y: Self.trackTop - 6))
            context.addLine(to: CGPoint(x: x + 3.5, y: Self.trackTop - 6))
            context.addLine(to: CGPoint(x: x, y: Self.trackTop))
            context.closePath()
        }
        context.fillPath()

        // In/Out の範囲: 範囲の外側を暗くする（サムネイルの色に左右されず、どこが書き出されるかが一目で分かる）。
        // 目印はシーン線・継ぎ目より後に描き、いちばん上に重ねる
        let state = model.state
        if let range = state.inOutRange {
            let x0 = min(right, max(left, x(range.start))), x1 = max(left, min(right, x(range.end)))
            context.saveGState()
            context.clip(to: track)
            context.setFillColor(NSColor.black.withAlphaComponent(0.45).cgColor)
            if x0 > left { context.fill(CGRect(x: left, y: Self.trackTop, width: x0 - left, height: Self.trackHeight)) }
            if x1 < right { context.fill(CGRect(x: x1, y: Self.trackTop, width: right - x1, height: Self.trackHeight)) }
            context.restoreGState()
        }
        for (time, color, direction) in [(state.inPoint, Palette.inPoint, CGFloat(1)), (state.outPoint, Palette.outPoint, CGFloat(-1))] {
            guard let time, viewport.isVisible(time) else { continue }
            color.setFill()
            let px = x(time)
            CGRect(x: px - 1.5, y: Self.trackTop - 2, width: 3, height: Self.trackHeight + 4).fill()
            // 括弧の上下の腕（範囲の内側へ向ける）
            let arm: CGFloat = 6
            CGRect(x: direction > 0 ? px - 1.5 : px + 1.5 - arm, y: Self.trackTop - 2, width: arm, height: 2.5).fill()
            CGRect(x: direction > 0 ? px - 1.5 : px + 1.5 - arm, y: Self.trackTop + Self.trackHeight - 0.5, width: arm, height: 2.5).fill()
        }

        // クリップ
        for clip in state.clips {
            let x0 = max(left, x(clip.start)), x1 = min(right, x(clip.end))
            guard x1 > x0 + 0.5 else { continue }
            let rect = CGRect(x: x0, y: Self.clipsTop, width: max(2, x1 - x0), height: Self.clipsHeight)
            let color = clip.enabled ? Palette.clip : Palette.clipDisabled
            color.withAlphaComponent(clip.enabled ? 0.85 : 0.25).setFill()
            let path = NSBezierPath(roundedRect: rect.insetBy(dx: 0.5, dy: 0.5), xRadius: 4, yRadius: 4)
            path.fill()
            if !clip.enabled {
                // 書き出しの対象外は色だけでなく形でも分かるように、点線の枠にする
                let outline = path.copy() as! NSBezierPath
                outline.lineWidth = 1
                outline.setLineDash([3, 2], count: 2, phase: 0)
                NSColor.secondaryLabelColor.setStroke()
                outline.stroke()
            }
            if clip.id == model.selectedClipID {
                Palette.selection.setStroke()
                path.lineWidth = 2
                path.stroke()
            }
            if rect.width > 40, let number = state.index(of: clip.id) {
                let label = clip.name.isEmpty ? "#\(number + 1)" : clip.name
                NSAttributedString(string: label, attributes: [.font: AppKitTypography.label,
                                                               .foregroundColor: clip.enabled ? NSColor.black.withAlphaComponent(0.75) : NSColor.secondaryLabelColor])
                    .draw(in: rect.insetBy(dx: 5, dy: 1))
            }
        }

        // キーフレーム（3pt 未満の密集は間引く）
        NSColor.tertiaryLabelColor.setFill()
        for value in viewport.thinnedPositions(model.keyframes, minGap: 3) {
            CGRect(x: left + value - 0.5, y: Self.keysTop, width: 1, height: Self.keysHeight).fill()
        }

        // 音声波形（In/Out の内側はアクセント色）
        if model.showWaveform, let waveform = model.waveform {
            drawWaveform(waveform, model: model, context: context, left: left, right: right)
        }

        drawRuler(model: model, context: context)
        setPlayhead(model.position)
    }

    private func drawWaveform(_ waveform: WaveformPyramid, model: EditorModel, context: CGContext, left: CGFloat, right: CGFloat) {
        let range = viewport.visibleRange
        let columns = max(1, Int((right - left).rounded()))
        let (values, ready) = waveform.columns(start: range.start.seconds, end: range.end.seconds, count: columns)
        guard ready > 0 else { return }
        let scale = Float(waveform.displayScale)
        let mid = Self.waveTop + Self.waveHeight / 2
        let inOut = model.state.inOutRange
        let inner = CGMutablePath(), outer = CGMutablePath()
        for column in 0..<ready {
            let amplitude = CGFloat(min(1, values[column] * scale)) * Self.waveHeight / 2
            guard amplitude > 0.25 else { continue }
            let px = left + CGFloat(column)
            let rect = CGRect(x: px, y: mid - amplitude, width: 1, height: amplitude * 2)
            let t = range.start + MediaTime(seconds: range.duration.seconds * (Double(column) + 0.5) / Double(columns))
            if let inOut, inOut.contains(t) { inner.addRect(rect) } else { outer.addRect(rect) }
        }
        context.addPath(outer)
        context.setFillColor(NSColor.secondaryLabelColor.withAlphaComponent(0.55).cgColor)
        context.fillPath()
        context.addPath(inner)
        context.setFillColor(NSColor.controlAccentColor.cgColor)
        context.fillPath()
    }

    private func drawRuler(model: EditorModel, context: CGContext) {
        let attributes: [NSAttributedString.Key: Any] = [.font: AppKitTypography.ruler,
                                                         .foregroundColor: NSColor.secondaryLabelColor]
        NSColor.tertiaryLabelColor.setFill()
        let right = bounds.width - Self.padding
        for tick in viewport.ticks() {
            let px = Self.padding + CGFloat(tick.x)
            CGRect(x: px, y: Self.rulerHeight - 4, width: 1, height: 4).fill()
            let text = NSAttributedString(string: tick.label, attributes: attributes)
            let width = text.size().width
            let originX = min(max(Self.padding, px - width / 2), right - width)
            text.draw(at: NSPoint(x: originX, y: 2))
        }
        if viewport.isZoomed {
            let label = NSAttributedString(string: String(format: "×%.1f", viewport.zoomFactor), attributes: attributes)
            label.draw(at: NSPoint(x: right - label.size().width, y: Self.clipsTop + Self.clipsHeight + 1))
        }
    }

    // MARK: - マウス

    /// クリック位置の時刻。シーン線の近く（6pt 以内）ならその切り替わりへぴったり合わせる。
    private func target(at point: NSPoint) -> (time: MediaTime, exact: Bool) {
        guard let model else { return (.zero, false) }
        if point.y <= Self.trackTop + Self.trackHeight,
           let scene = viewport.nearest(model.scenes, toX: Double(point.x - Self.padding)) {
            return (scene, true)
        }
        return (time(point.x), false)
    }

    private func clip(at point: NSPoint) -> Clip? {
        guard let model, point.y >= Self.clipsTop, point.y <= Self.clipsTop + Self.clipsHeight else { return nil }
        let t = time(point.x)
        return model.state.clips.last { $0.range.contains(t) }
    }

    override func mouseDown(with event: NSEvent) {
        window?.makeFirstResponder(self)
        guard let model, model.hasMedia else { return }
        let point = convert(event.locationInWindow, from: nil)
        if event.modifierFlags.contains(.control) {
            rightMouseDown(with: event)
            return
        }
        if model.cutterMode {
            let target = target(at: point)
            model.cut(at: target.time, exact: target.exact)
            updateCutter(at: point)
            return
        }
        if let clip = clip(at: point) {
            model.selectClip(clip.id)
            needsDisplay = true
        }
        scrubbing = true
        let target = target(at: point)
        model.seek(to: target.time, scrubbing: !target.exact)
    }

    override func mouseDragged(with event: NSEvent) {
        guard let model, scrubbing else { return }
        let point = convert(event.locationInWindow, from: nil)
        model.seek(to: time(point.x), scrubbing: true)
        // 端までドラッグしたら表示範囲を送る
        if viewport.isZoomed {
            if point.x < Self.padding { model.pan(by: -0.05) } else if point.x > bounds.width - Self.padding { model.pan(by: 0.05) }
        }
    }

    override func mouseUp(with event: NSEvent) {
        guard let model, scrubbing else { return }
        scrubbing = false
        let point = convert(event.locationInWindow, from: nil)
        let target = target(at: point)
        // 離したときは元画質で描き直す
        model.seek(to: target.time, scrubbing: false)
    }

    override func rightMouseDown(with event: NSEvent) {
        guard let model, model.hasMedia else { return }
        let point = convert(event.locationInWindow, from: nil)
        let target = target(at: point)
        let menu = NSMenu()
        func item(_ title: String, _ action: @escaping @MainActor () -> Void) {
            menu.addItem(ClosureMenuItem(title: title, action: action))
        }
        item(L10n.tr("ここへ移動")) { model.seek(to: target.time) }
        item(L10n.tr("ここでカット")) { model.cut(at: target.time, exact: target.exact) }
        menu.addItem(.separator())
        item(L10n.tr("In 点をここに")) { model.setInPoint(target.time) }
        item(L10n.tr("Out 点をここに")) { model.setOutPoint(target.time) }
        if !model.scenes.isEmpty {
            menu.addItem(.separator())
            item(L10n.tr("このシーンを In/Out に設定")) { model.sceneToInOut(at: target.time) }
            item(L10n.tr("このシーンをクリップに追加")) { model.sceneToClip(at: target.time) }
        }
        if let clip = clip(at: point) {
            menu.addItem(.separator())
            item(L10n.tr(clip.enabled ? "書き出しの対象から外す" : "書き出しの対象にする")) { model.setEnabled(clip.id, !clip.enabled) }
            item(L10n.tr("クリップを削除")) {
                model.selectClip(clip.id)
                model.removeSelectedClip()
            }
        }
        NSMenu.popUpContextMenu(menu, with: event, for: self)
    }

    override func scrollWheel(with event: NSEvent) {
        guard let model, model.hasMedia else { return }
        let point = convert(event.locationInWindow, from: nil)
        if event.modifierFlags.contains(.command) || event.modifierFlags.contains(.control) {
            // ⌘ + ホイール: マウス位置を中心に拡大・縮小
            let delta = event.hasPreciseScrollingDeltas ? event.scrollingDeltaY / 20 : event.scrollingDeltaY
            model.zoom(by: pow(TimelineViewport.zoomStep, Double(delta)), anchor: time(point.x))
        } else {
            let delta = abs(event.scrollingDeltaX) > abs(event.scrollingDeltaY) ? event.scrollingDeltaX : event.scrollingDeltaY
            let width = max(1, bounds.width - Self.padding * 2)
            model.pan(by: -Double(delta) / Double(width) * (event.hasPreciseScrollingDeltas ? 1 : 10))
        }
    }

    override func magnify(with event: NSEvent) {
        guard let model else { return }
        let point = convert(event.locationInWindow, from: nil)
        model.zoom(by: 1 + Double(event.magnification), anchor: time(point.x))
    }

    override func mouseMoved(with event: NSEvent) {
        let point = convert(event.locationInWindow, from: nil)
        hoverX = point.x
        updateCutter(at: point)
        window?.invalidateCursorRects(for: self)
    }

    override func mouseExited(with event: NSEvent) {
        hoverX = nil
        updateCutter(at: nil)
    }

    override func cursorUpdate(with event: NSEvent) {
        guard let model else { return }
        let point = convert(event.locationInWindow, from: nil)
        if model.cutterMode {
            NSCursor.crosshair.set()
        } else if point.y <= Self.trackTop + Self.trackHeight, viewport.nearest(model.scenes, toX: Double(point.x - Self.padding)) != nil {
            NSCursor.pointingHand.set()
        } else {
            NSCursor.arrow.set()
        }
    }

    /// カッターモードの切断プレビュー（吸着するときは吸着先へ線を移し、元の位置は点線で残す）。
    func updateCutter(at point: NSPoint?) {
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        defer { CATransaction.commit() }
        guard let model, model.cutterMode, model.hasMedia, let point else {
            cutterLayer.isHidden = true
            cutterGhost.isHidden = true
            cutterLabel.isHidden = true
            return
        }
        let target = target(at: point)
        let plan = model.cutPlan(at: target.time, exact: target.exact)
        let at = plan?.at ?? target.time
        let lineX = x(at)
        cutterLayer.isHidden = false
        cutterLayer.position = CGPoint(x: lineX, y: (bounds.height + Self.trackTop) / 2)
        cutterLayer.opacity = plan == nil ? 0.35 : 1
        if let plan, plan.snapped || target.exact {
            let ghost = CGMutablePath()
            ghost.move(to: CGPoint(x: point.x, y: Self.trackTop))
            ghost.addLine(to: CGPoint(x: point.x, y: bounds.height))
            cutterGhost.path = ghost
            cutterGhost.isHidden = false
        } else {
            cutterGhost.isHidden = true
        }
        let text = plan == nil ? L10n.tr("ここでは切れません") : Timecode.format(at)
        cutterLabel.string = text
        // 目盛りの文字の上に重なるので、不透明な下地を敷いて読めるようにする（外観の切り替えにも追従）
        effectiveAppearance.performAsCurrentDrawingAppearance {
            cutterLabel.backgroundColor = NSColor.controlBackgroundColor.cgColor
            cutterLabel.borderColor = Palette.cutter.withAlphaComponent(0.6).cgColor
        }
        cutterLabel.borderWidth = 1
        // 言語で長さが変わるので、文字の幅から決める
        let width = ceil((text as NSString).size(withAttributes: [.font: AppKitTypography.cutter]).width) + 10
        cutterLabel.frame = CGRect(x: min(lineX + 4, bounds.width - width), y: 1, width: width, height: 15)
        cutterLabel.isHidden = false
    }
}

/// クロージャで動くメニュー項目。
@MainActor
final class ClosureMenuItem: NSMenuItem {
    private let handler: @MainActor () -> Void

    init(title: String, action: @escaping @MainActor () -> Void) {
        handler = action
        super.init(title: title, action: #selector(run), keyEquivalent: "")
        target = self
    }

    @available(*, unavailable)
    required init(coder: NSCoder) { fatalError() }

    @objc private func run() { handler() }
}
