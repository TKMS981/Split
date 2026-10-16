import Foundation

// `Split --selftest [動画]` は GUI を出さずに環境と各機能を点検して終了する。
if CommandLine.arguments.contains("--selftest") {
    let media = CommandLine.arguments.drop { $0 != "--selftest" }.dropFirst().first.map { URL(fileURLWithPath: $0) }
    let code = await SelfTest.run(media: media)
    exit(code)
}

SplitApp.main()
