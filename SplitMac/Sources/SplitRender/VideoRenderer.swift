import CoreGraphics
import CoreVideo
import Foundation
import Metal
import os
import QuartzCore
import simd

/// CVPixelBuffer（NV12 / P010 / BGRA）を Metal で描く。
///
/// - `CVMetalTextureCache` で IOSurface をそのままテクスチャとして参照する（CPU コピー無し）
/// - YCbCr → RGB は行列とレンジ（video / full）を CVBuffer の属性から決めてシェーダーで行う
/// - PQ / HLG の HDR 素材は、EDR 対応のレイヤー（rgba16Float + BT.2100 色空間）へそのまま出す
/// - シェーダーは実行時にソースからコンパイルする（Xcode の metal コンパイラが無い環境でも動く）
public final class VideoRenderer: @unchecked Sendable {
    public enum Failure: Error { case noDevice, shader(String), textureCache }

    /// 描画先の種類（レイヤーの設定に使う）。
    public enum OutputMode: Equatable, Sendable {
        case sdr
        case hdrPQ
        case hdrHLG

        public var pixelFormat: MTLPixelFormat { self == .sdr ? .bgra8Unorm : .rgba16Float }

        public var colorSpace: CGColorSpace? {
            switch self {
            case .sdr: CGColorSpace(name: CGColorSpace.itur_709)
            case .hdrPQ: CGColorSpace(name: CGColorSpace.itur_2100_PQ)
            case .hdrHLG: CGColorSpace(name: CGColorSpace.itur_2100_HLG)
            }
        }
    }

    public let device: MTLDevice
    private let queue: MTLCommandQueue
    private var textureCache: CVMetalTextureCache?
    private var pipelines: [MTLPixelFormat: (yuv: MTLRenderPipelineState, rgb: MTLRenderPipelineState)] = [:]
    private let library: MTLLibrary
    private let lock = NSLock()

    public static let shared: VideoRenderer? = try? VideoRenderer()

    public init(device: MTLDevice? = MTLCreateSystemDefaultDevice()) throws {
        guard let device, let queue = device.makeCommandQueue() else { throw Failure.noDevice }
        self.device = device
        self.queue = queue
        do {
            library = try device.makeLibrary(source: Self.shaderSource, options: nil)
        } catch {
            throw Failure.shader(error.localizedDescription)
        }
        var cache: CVMetalTextureCache?
        guard CVMetalTextureCacheCreate(nil, nil, device, nil, &cache) == kCVReturnSuccess else { throw Failure.textureCache }
        textureCache = cache
    }

    /// SDR のフレームを表示するときの色空間。AVFoundation / CoreVideo が動画に使う解釈と同じもの
    /// （BT.709 なら kCGColorSpaceCoreMedia709）を属性から作る。作れなければ ITU-R 709。
    public static func displayColorSpace(for buffer: CVPixelBuffer) -> CGColorSpace? {
        guard let attachments = CVBufferCopyAttachments(buffer, .shouldPropagate),
              let space = CVImageBufferCreateColorSpaceFromAttachments(attachments)?.takeRetainedValue() else {
            return CGColorSpace(name: CGColorSpace.itur_709)
        }
        return space
    }

    /// フレームの色属性からレイヤーの設定を決める。
    public static func outputMode(for buffer: CVPixelBuffer) -> OutputMode {
        let transfer = CVBufferCopyAttachment(buffer, kCVImageBufferTransferFunctionKey, nil) as? String
        if transfer == (kCVImageBufferTransferFunction_SMPTE_ST_2084_PQ as String) { return .hdrPQ }
        if transfer == (kCVImageBufferTransferFunction_ITU_R_2100_HLG as String) { return .hdrHLG }
        return .sdr
    }

    // MARK: - 描画

    /// フレームを目的のテクスチャへ描く。表示領域に収まるよう縦横比を保ち、回転も掛ける。
    /// rotation は度（0/90/180/270、時計回り）。completion は GPU の処理完了時に呼ばれる。
    @discardableResult
    public func render(_ buffer: CVPixelBuffer, to target: MTLTexture, rotation: Int = 0,
                       background: SIMD4<Float> = SIMD4(0, 0, 0, 1),
                       present drawable: CAMetalDrawable? = nil,
                       completion: (@Sendable () -> Void)? = nil) -> Bool {
        guard let textureCache, let commandBuffer = queue.makeCommandBuffer() else { return false }
        let format = CVPixelBufferGetPixelFormatType(buffer)
        let width = CVPixelBufferGetWidth(buffer), height = CVPixelBufferGetHeight(buffer)

        var textures: [CVMetalTexture] = []
        func texture(plane: Int, format: MTLPixelFormat, width: Int, height: Int) -> MTLTexture? {
            var cvTexture: CVMetalTexture?
            let status = CVMetalTextureCacheCreateTextureFromImage(nil, textureCache, buffer, nil, format, width, height, plane, &cvTexture)
            guard status == kCVReturnSuccess, let cvTexture else { return nil }
            textures.append(cvTexture)
            return CVMetalTextureGetTexture(cvTexture)
        }

        let pass = MTLRenderPassDescriptor()
        pass.colorAttachments[0].texture = target
        pass.colorAttachments[0].loadAction = .clear
        pass.colorAttachments[0].storeAction = .store
        pass.colorAttachments[0].clearColor = MTLClearColor(red: Double(background.x), green: Double(background.y),
                                                            blue: Double(background.z), alpha: Double(background.w))
        guard let encoder = commandBuffer.makeRenderCommandEncoder(descriptor: pass),
              let pipeline = pipeline(for: target.pixelFormat) else { return false }

        var vertices = Self.quad(sourceWidth: width, sourceHeight: height, targetWidth: target.width,
                                 targetHeight: target.height, rotation: rotation)
        encoder.setVertexBytes(&vertices, length: MemoryLayout<SIMD4<Float>>.stride * vertices.count, index: 0)

        switch format {
        case kCVPixelFormatType_32BGRA:
            guard let rgb = texture(plane: 0, format: .bgra8Unorm, width: width, height: height) else {
                encoder.endEncoding()
                return false
            }
            encoder.setRenderPipelineState(pipeline.rgb)
            encoder.setFragmentTexture(rgb, index: 0)
        default:
            guard let layout = Self.planeLayout(format),
                  let luma = texture(plane: 0, format: layout.luma, width: width, height: height),
                  let chroma = texture(plane: 1, format: layout.chroma, width: CVPixelBufferGetWidthOfPlane(buffer, 1),
                                       height: CVPixelBufferGetHeightOfPlane(buffer, 1)) else {
                encoder.endEncoding()
                return false
            }
            var matrix = Self.colorMatrix(for: buffer, fullRange: layout.fullRange)
            encoder.setRenderPipelineState(pipeline.yuv)
            encoder.setFragmentTexture(luma, index: 0)
            encoder.setFragmentTexture(chroma, index: 1)
            encoder.setFragmentBytes(&matrix, length: MemoryLayout<simd_float4x4>.stride, index: 0)
        }
        encoder.drawPrimitives(type: .triangleStrip, vertexStart: 0, vertexCount: 4)
        encoder.endEncoding()
        if let drawable { commandBuffer.present(drawable) }
        let lease = TextureLease(textures: textures, cache: textureCache)
        commandBuffer.addCompletedHandler { _ in
            withExtendedLifetime(lease) {}   // GPU が使い終わるまで CVMetalTexture（とキャッシュ）を保持する
            completion?()
        }
        commandBuffer.commit()
        return true
    }

    /// 背景だけを描く（フレームが無いとき）。
    public func clear(_ target: MTLTexture, present drawable: CAMetalDrawable?, color: SIMD4<Float> = SIMD4(0, 0, 0, 1)) {
        guard let commandBuffer = queue.makeCommandBuffer() else { return }
        let pass = MTLRenderPassDescriptor()
        pass.colorAttachments[0].texture = target
        pass.colorAttachments[0].loadAction = .clear
        pass.colorAttachments[0].storeAction = .store
        pass.colorAttachments[0].clearColor = MTLClearColor(red: Double(color.x), green: Double(color.y), blue: Double(color.z), alpha: Double(color.w))
        commandBuffer.makeRenderCommandEncoder(descriptor: pass)?.endEncoding()
        if let drawable { commandBuffer.present(drawable) }
        commandBuffer.commit()
    }

    /// 使い終わったテクスチャの参照を捨てる（メモリプレッシャー時など）。
    public func flush() {
        if let textureCache { CVMetalTextureCacheFlush(textureCache, 0) }
    }

    private func pipeline(for format: MTLPixelFormat) -> (yuv: MTLRenderPipelineState, rgb: MTLRenderPipelineState)? {
        lock.lock()
        defer { lock.unlock() }
        if let cached = pipelines[format] { return cached }
        func make(_ fragment: String) -> MTLRenderPipelineState? {
            let descriptor = MTLRenderPipelineDescriptor()
            descriptor.vertexFunction = library.makeFunction(name: "splitVertex")
            descriptor.fragmentFunction = library.makeFunction(name: fragment)
            descriptor.colorAttachments[0].pixelFormat = format
            return try? device.makeRenderPipelineState(descriptor: descriptor)
        }
        guard let yuv = make("splitFragmentYCbCr"), let rgb = make("splitFragmentRGB") else { return nil }
        pipelines[format] = (yuv, rgb)
        return (yuv, rgb)
    }

    // MARK: - 計算（テストから使う）

    struct PlaneLayout { let luma: MTLPixelFormat; let chroma: MTLPixelFormat; let fullRange: Bool }

    static func planeLayout(_ format: OSType) -> PlaneLayout? {
        switch format {
        case kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange: PlaneLayout(luma: .r8Unorm, chroma: .rg8Unorm, fullRange: false)
        case kCVPixelFormatType_420YpCbCr8BiPlanarFullRange: PlaneLayout(luma: .r8Unorm, chroma: .rg8Unorm, fullRange: true)
        case kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange: PlaneLayout(luma: .r16Unorm, chroma: .rg16Unorm, fullRange: false)
        case kCVPixelFormatType_420YpCbCr10BiPlanarFullRange: PlaneLayout(luma: .r16Unorm, chroma: .rg16Unorm, fullRange: true)
        default: nil
        }
    }

    /// (Y, Cb, Cr, 1) → (R, G, B, 1) の行列（レンジの補正込み）。
    static func colorMatrix(for buffer: CVPixelBuffer, fullRange: Bool) -> simd_float4x4 {
        let attachment = CVBufferCopyAttachment(buffer, kCVImageBufferYCbCrMatrixKey, nil) as? String
        let height = CVPixelBufferGetHeight(buffer)
        let coefficients: (kr: Float, kb: Float)
        switch attachment {
        case String(kCVImageBufferYCbCrMatrix_ITU_R_601_4): coefficients = (0.299, 0.114)
        case String(kCVImageBufferYCbCrMatrix_ITU_R_2020): coefficients = (0.2627, 0.0593)
        case String(kCVImageBufferYCbCrMatrix_ITU_R_709_2): coefficients = (0.2126, 0.0722)
        default: coefficients = height < 720 ? (0.299, 0.114) : (0.2126, 0.0722)
        }
        return colorMatrix(kr: coefficients.kr, kb: coefficients.kb, fullRange: fullRange)
    }

    static func colorMatrix(kr: Float, kb: Float, fullRange: Bool) -> simd_float4x4 {
        let kg = 1 - kr - kb
        // R = Y + a·Cr, G = Y − b·Cb − c·Cr, B = Y + d·Cb
        let a = 2 * (1 - kr), d = 2 * (1 - kb)
        let b = d * kb / kg, c = a * kr / kg
        let yScale: Float = fullRange ? 1 : 255.0 / 219.0
        let cScale: Float = fullRange ? 1 : 255.0 / 224.0
        let yOffset: Float = fullRange ? 0 : 16.0 / 255.0
        // 列ごとに書く（simd は列優先）: 入力 (Y, Cb, Cr, 1)
        let columnY = SIMD4<Float>(yScale, yScale, yScale, 0)
        let columnCb = SIMD4<Float>(0, -b * cScale, d * cScale, 0)
        let columnCr = SIMD4<Float>(a * cScale, -c * cScale, 0, 0)
        let half: Float = 0.5
        let constant = SIMD4<Float>(
            -yOffset * yScale - half * a * cScale,
            -yOffset * yScale + half * (b + c) * cScale,
            -yOffset * yScale - half * d * cScale,
            1)
        return simd_float4x4(columns: (columnY, columnCb, columnCr, constant))
    }

    /// 縦横比を保って収めた四角形（三角形ストリップの 4 頂点: 位置 xy + テクスチャ座標 zw）。
    static func quad(sourceWidth: Int, sourceHeight: Int, targetWidth: Int, targetHeight: Int, rotation: Int) -> [SIMD4<Float>] {
        let quarter = ((rotation % 360) + 360) % 360 / 90
        let rotatedWidth = quarter % 2 == 0 ? Float(sourceWidth) : Float(sourceHeight)
        let rotatedHeight = quarter % 2 == 0 ? Float(sourceHeight) : Float(sourceWidth)
        let scale = min(Float(targetWidth) / max(1, rotatedWidth), Float(targetHeight) / max(1, rotatedHeight))
        let halfWidth = rotatedWidth * scale / Float(max(1, targetWidth))
        let halfHeight = rotatedHeight * scale / Float(max(1, targetHeight))
        // 画面の四隅（左下・右下・左上・右上）に対応するテクスチャ座標を回転に応じて並べ替える
        let corners: [SIMD2<Float>] = [SIMD2(-halfWidth, -halfHeight), SIMD2(halfWidth, -halfHeight),
                                       SIMD2(-halfWidth, halfHeight), SIMD2(halfWidth, halfHeight)]
        var uvs: [SIMD2<Float>] = [SIMD2(0, 1), SIMD2(1, 1), SIMD2(0, 0), SIMD2(1, 0)]
        for _ in 0..<quarter {
            // 時計回りに 90 度: 画面の各隅は、反時計回りに隣の隅のテクスチャを表示する
            uvs = [uvs[1], uvs[3], uvs[0], uvs[2]]
        }
        return zip(corners, uvs).map { SIMD4($0.x, $0.y, $1.x, $1.y) }
    }

    static let shaderSource = """
    #include <metal_stdlib>
    using namespace metal;

    struct VertexOut {
        float4 position [[position]];
        float2 uv;
    };

    vertex VertexOut splitVertex(uint id [[vertex_id]], constant float4 *vertices [[buffer(0)]]) {
        VertexOut out;
        out.position = float4(vertices[id].xy, 0.0, 1.0);
        out.uv = vertices[id].zw;
        return out;
    }

    fragment float4 splitFragmentYCbCr(VertexOut in [[stage_in]],
                                       texture2d<float> luma [[texture(0)]],
                                       texture2d<float> chroma [[texture(1)]],
                                       constant float4x4 &matrix [[buffer(0)]]) {
        constexpr sampler s(address::clamp_to_edge, filter::linear);
        float y = luma.sample(s, in.uv).r;
        float2 cbcr = chroma.sample(s, in.uv).rg;
        float4 rgb = matrix * float4(y, cbcr.x, cbcr.y, 1.0);
        return float4(rgb.rgb, 1.0);
    }

    fragment float4 splitFragmentRGB(VertexOut in [[stage_in]], texture2d<float> image [[texture(0)]]) {
        constexpr sampler s(address::clamp_to_edge, filter::linear);
        return float4(image.sample(s, in.uv).rgb, 1.0);
    }
    """
}

/// GPU の処理完了まで CVMetalTexture を保持する。
///
/// CVMetalTexture は解放時に元の CVMetalTextureCache を参照するので、キャッシュも一緒に保持する。
/// 作成はメインスレッド（commit の前）、解放は Metal の完了スレッド。中身は変更しない（let のみ）ので
/// 競合は起きない。格納プロパティは宣言順に解放されるため、テクスチャがキャッシュより先に手放される。
private final class TextureLease: @unchecked Sendable {
    let textures: [CVMetalTexture]
    let cache: CVMetalTextureCache

    init(textures: [CVMetalTexture], cache: CVMetalTextureCache) {
        self.textures = textures
        self.cache = cache
    }
}
