// swift-tools-version:6.0
// Split — Apple Silicon 向けネイティブ動画カット・編集アプリ
import PackageDescription

let package = Package(
    name: "Split",
    platforms: [.macOS(.v15)],
    products: [
        .library(name: "SplitCore", targets: ["SplitCore"]),
        .library(name: "SplitMedia", targets: ["SplitMedia"]),
        .library(name: "SplitRender", targets: ["SplitRender"]),
        .executable(name: "Split", targets: ["SplitApp"]),
    ],
    targets: [
        // 編集モデル。Foundation のみに依存し、副作用を持たない
        .target(name: "SplitCore"),
        .testTarget(name: "SplitCoreTests", dependencies: ["SplitCore"]),
        // メディアエンジン（AVFoundation / VideoToolbox / Accelerate）。UI を知らない
        .target(name: "SplitMedia", dependencies: ["SplitCore"]),
        .testTarget(name: "SplitMediaTests", dependencies: ["SplitMedia", "SplitCore"]),
        // Metal による描画（CVPixelBuffer → テクスチャをゼロコピーで扱う）
        .target(name: "SplitRender", dependencies: ["SplitCore"]),
        .testTarget(name: "SplitRenderTests", dependencies: ["SplitRender", "SplitMedia", "SplitCore"]),
        // アプリ本体（SwiftUI + AppKit）。実行ファイル名は Split
        .executableTarget(name: "SplitApp", dependencies: ["SplitCore", "SplitMedia", "SplitRender"]),
        .testTarget(name: "SplitAppTests", dependencies: ["SplitApp", "SplitCore", "SplitMedia"]),
        // 同一条件の性能計測（合成素材または指定した動画）
        .executableTarget(name: "split-bench", dependencies: ["SplitMedia", "SplitCore"]),
        // 実素材での検証（正しさ・方式判定・出力の再解析）。配布物には含めない
        .executableTarget(name: "split-qa", dependencies: ["SplitMedia", "SplitCore", "SplitRender"]),
    ]
)
