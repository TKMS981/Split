import CoreVideo
import Foundation
import Metal
import Testing
@testable import SplitCore
@testable import SplitMedia
@testable import SplitRender

private func makeBuffer(_ format: OSType, width: Int, height: Int, matrix: CFString? = kCVImageBufferYCbCrMatrix_ITU_R_709_2) -> CVPixelBuffer {
    var buffer: CVPixelBuffer?
    CVPixelBufferCreate(nil, width, height, format, [kCVPixelBufferIOSurfacePropertiesKey: [:] as CFDictionary,
                                                     kCVPixelBufferMetalCompatibilityKey: true] as CFDictionary, &buffer)
    if let matrix { CVBufferSetAttachment(buffer!, kCVImageBufferYCbCrMatrixKey, matrix, .shouldPropagate) }
    return buffer!
}

/// 8bit NV12 を一色で塗る。
private func fillNV12(_ buffer: CVPixelBuffer, y: UInt8, cb: UInt8, cr: UInt8) {
    CVPixelBufferLockBaseAddress(buffer, [])
    defer { CVPixelBufferUnlockBaseAddress(buffer, []) }
    let height = CVPixelBufferGetHeight(buffer)
    let lumaStride = CVPixelBufferGetBytesPerRowOfPlane(buffer, 0)
    memset(CVPixelBufferGetBaseAddressOfPlane(buffer, 0)!, Int32(y), lumaStride * height)
    let chroma = CVPixelBufferGetBaseAddressOfPlane(buffer, 1)!.assumingMemoryBound(to: UInt8.self)
    let chromaStride = CVPixelBufferGetBytesPerRowOfPlane(buffer, 1)
    for row in 0..<(height / 2) {
        for x in stride(from: 0, to: chromaStride - 1, by: 2) {
            chroma[row * chromaStride + x] = cb
            chroma[row * chromaStride + x + 1] = cr
        }
    }
}

private func readPixels(_ texture: MTLTexture) -> [UInt8] {
    var pixels = [UInt8](repeating: 0, count: texture.width * texture.height * 4)
    texture.getBytes(&pixels, bytesPerRow: texture.width * 4, from: MTLRegionMake2D(0, 0, texture.width, texture.height), mipmapLevel: 0)
    return pixels
}

/// (B, G, R) を返す（bgra8Unorm）。
private func pixel(_ pixels: [UInt8], _ texture: MTLTexture, x: Int, y: Int) -> (r: Int, g: Int, b: Int) {
    let offset = (y * texture.width + x) * 4
    return (Int(pixels[offset + 2]), Int(pixels[offset + 1]), Int(pixels[offset]))
}

@Suite("Metal 描画")
struct RendererTests {
    let renderer = try! VideoRenderer()

    func target(width: Int = 64, height: Int = 64) -> MTLTexture {
        let descriptor = MTLTextureDescriptor.texture2DDescriptor(pixelFormat: .bgra8Unorm, width: width, height: height, mipmapped: false)
        descriptor.usage = [.renderTarget, .shaderRead]
        descriptor.storageMode = .shared
        return renderer.device.makeTexture(descriptor: descriptor)!
    }

    func renderAndWait(_ buffer: CVPixelBuffer, to texture: MTLTexture, rotation: Int = 0) async {
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            let ok = renderer.render(buffer, to: texture, rotation: rotation) { continuation.resume() }
            if !ok { continuation.resume() }
        }
    }

    @Test(arguments: [
        // (Y, Cb, Cr) BT.709 video range → 期待する RGB
        (UInt8(235), UInt8(128), UInt8(128), 255, 255, 255),
        (16, 128, 128, 0, 0, 0),
        (63, 102, 240, 255, 0, 0),      // 赤
        (173, 42, 26, 0, 255, 0),       // 緑
        (32, 240, 118, 0, 0, 255),      // 青
    ])
    func bt709VideoRangeConversion(y: UInt8, cb: UInt8, cr: UInt8, r: Int, g: Int, b: Int) async {
        let buffer = makeBuffer(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange, width: 64, height: 64)
        fillNV12(buffer, y: y, cb: cb, cr: cr)
        let texture = target()
        await renderAndWait(buffer, to: texture)
        let color = pixel(readPixels(texture), texture, x: 32, y: 32)
        #expect(abs(color.r - r) <= 4 && abs(color.g - g) <= 4 && abs(color.b - b) <= 4, "\(color)")
    }

    @Test func fullRangeAnd601Differ() async {
        let full = makeBuffer(kCVPixelFormatType_420YpCbCr8BiPlanarFullRange, width: 64, height: 64, matrix: kCVImageBufferYCbCrMatrix_ITU_R_601_4)
        fillNV12(full, y: 255, cb: 128, cr: 128)
        let texture = target()
        await renderAndWait(full, to: texture)
        let white = pixel(readPixels(texture), texture, x: 10, y: 10)
        #expect(white.r >= 252 && white.g >= 252 && white.b >= 252)
    }

    @Test func letterboxKeepsAspectRatio() async {
        let buffer = makeBuffer(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange, width: 128, height: 32)
        fillNV12(buffer, y: 235, cb: 128, cr: 128)
        let texture = target(width: 64, height: 64)
        await renderAndWait(buffer, to: texture)
        let pixels = readPixels(texture)
        #expect(pixel(pixels, texture, x: 32, y: 32).r > 250)     // 中央は映像
        #expect(pixel(pixels, texture, x: 32, y: 2).r < 5)        // 上下は黒帯
        #expect(pixel(pixels, texture, x: 32, y: 61).r < 5)
    }

    @Test func rotationMovesCorners() async {
        // 左上だけ白い BGRA 画像を 90 度回すと、右上が白くなる
        let buffer = makeBuffer(kCVPixelFormatType_32BGRA, width: 64, height: 64, matrix: nil)
        CVPixelBufferLockBaseAddress(buffer, [])
        let base = CVPixelBufferGetBaseAddress(buffer)!.assumingMemoryBound(to: UInt8.self)
        let stride = CVPixelBufferGetBytesPerRow(buffer)
        for y in 0..<64 { for x in 0..<64 {
            let on: UInt8 = (x < 32 && y < 32) ? 255 : 0
            base[y * stride + x * 4] = on; base[y * stride + x * 4 + 1] = on; base[y * stride + x * 4 + 2] = on; base[y * stride + x * 4 + 3] = 255
        } }
        CVPixelBufferUnlockBaseAddress(buffer, [])
        let texture = target()
        await renderAndWait(buffer, to: texture, rotation: 0)
        #expect(pixel(readPixels(texture), texture, x: 8, y: 8).r > 250)
        await renderAndWait(buffer, to: texture, rotation: 90)
        let rotated = readPixels(texture)
        #expect(pixel(rotated, texture, x: 56, y: 8).r > 250)
        #expect(pixel(rotated, texture, x: 8, y: 8).r < 5)
    }

    @Test func decodedTenBitFrameRendersSceneColor() async throws {
        var spec = SyntheticMediaSpec()
        spec.codec = .hevc; spec.tenBit = true; spec.width = 640; spec.height = 360; spec.duration = .seconds(1)
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("render-\(UUID()).mp4")
        defer { try? FileManager.default.removeItem(at: url) }
        try await SyntheticMedia.write(spec, to: url)
        let probed = try await MediaProbe.probe(url)
        let index = try #require(try await SampleIndex.build(asset: probed.asset!, video: probed.video!))
        let server = try #require(try FrameServer.make(probed: probed, index: index))
        defer { server.close() }
        let frame = try await server.frame(at: .seconds(0.5))
        let texture = target(width: 320, height: 180)
        await renderAndWait(frame.pixelBuffer, to: texture)
        let color = pixel(readPixels(texture), texture, x: 300, y: 150)   // 帯とバーを避けた位置
        // 合成素材の最初のシーンの色 (200, 40, 40)
        #expect(abs(color.r - 200) <= 10 && abs(color.g - 40) <= 10 && abs(color.b - 40) <= 10, "\(color)")
    }

    @Test func sdrVideoUsesCoreMediaColorSpace() {
        let buffer = makeBuffer(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange, width: 16, height: 16)
        CVBufferSetAttachment(buffer, kCVImageBufferColorPrimariesKey, kCVImageBufferColorPrimaries_ITU_R_709_2, .shouldPropagate)
        CVBufferSetAttachment(buffer, kCVImageBufferTransferFunctionKey, kCVImageBufferTransferFunction_ITU_R_709_2, .shouldPropagate)
        let space = VideoRenderer.displayColorSpace(for: buffer)
        // 動画用の解釈（CoreMedia709）であって、一般の ITU-R 709 ではない
        #expect(space?.name as String? == "kCGColorSpaceCoreMedia709")
    }

    @Test func hdrFramesSelectEDROutput() {
        let buffer = makeBuffer(kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange, width: 16, height: 16)
        #expect(VideoRenderer.outputMode(for: buffer) == .sdr)
        CVBufferSetAttachment(buffer, kCVImageBufferTransferFunctionKey, kCVImageBufferTransferFunction_SMPTE_ST_2084_PQ, .shouldPropagate)
        #expect(VideoRenderer.outputMode(for: buffer) == .hdrPQ)
        #expect(VideoRenderer.OutputMode.hdrPQ.pixelFormat == .rgba16Float)
    }
}
