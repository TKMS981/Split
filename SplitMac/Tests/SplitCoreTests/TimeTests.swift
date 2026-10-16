import Foundation
import Testing
@testable import SplitCore

@Suite("時間の表現")
struct TimeTests {
    @Test func secondsRoundTrip() {
        #expect(MediaTime(seconds: 1.5).flicks == 1_058_400_000)
        #expect(MediaTime(seconds: 1.5).seconds == 1.5)
        #expect(MediaTime(seconds: .nan) == .zero)
        #expect(MediaTime(seconds: .infinity) == .zero)
    }

    @Test(arguments: [(Int64(1001), Int32(30000)), (1, 60), (1, 24), (1, 25), (1, 48000), (1, 44100), (1, 8000), (1001, 60000)])
    func commonUnitsAreExact(value: Int64, timescale: Int32) {
        let time = MediaTime(value: value, timescale: timescale)
        // 往復しても誤差が出ない（整数で割り切れる）
        #expect(time.value(timescale: timescale) == value)
        #expect(time.flicks * Int64(timescale) == value * MediaTime.ticksPerSecond)
    }

    @Test func cmTimeConversionRounds() {
        // 1/90000 は割り切れない（7840 flicks）が、最も近い値へ丸まる
        let time = MediaTime(value: 1, timescale: 90000)
        #expect(time.flicks == 7840)
        #expect(MediaTime(value: -3, timescale: 2).seconds == -1.5)
        #expect(MediaTime(seconds: 2).value(timescale: 600) == 1200)
    }

    @Test func frameRateFromFloatRecoversNTSC() {
        #expect(FrameRate(approximately: 29.97002997) == FrameRate(30000, 1001))
        #expect(FrameRate(approximately: 59.94) == FrameRate(60000, 1001))
        #expect(FrameRate(approximately: 60) == FrameRate(60))
        #expect(FrameRate(approximately: 0) == nil)
    }

    @Test func frameIndexIsExactOnBoundaries() {
        let ntsc = FrameRate(30000, 1001)
        for index: Int64 in [0, 1, 29, 30, 1799, 107_892] {
            let start = ntsc.time(ofFrame: index)
            #expect(ntsc.frameIndex(at: start) == index)
            #expect(ntsc.frameIndex(at: start - MediaTime(flicks: 1)) == index - 1)
        }
        #expect(FrameRate(60).frameDuration == MediaTime(flicks: 11_760_000))
    }

    @Test func rangeNormalizesAndIntersects() {
        let range = TimeRange(seconds: 10, 2)
        #expect(range.start == .seconds(2) && range.end == .seconds(10))
        #expect(range.containsStrictly(.seconds(2)) == false)
        #expect(range.contains(.seconds(2)))
        #expect(range.intersection(TimeRange(seconds: 8, 20)) == TimeRange(seconds: 8, 10))
        #expect(range.intersection(TimeRange(seconds: 10, 20)) == nil)
    }
}

@Suite("タイムコード")
struct TimecodeTests {
    @Test func format() {
        #expect(Timecode.format(.seconds(3723.456)) == "01:02:03.456")
        #expect(Timecode.format(.seconds(59.9996)) == "00:01:00.000")
        #expect(Timecode.format(.seconds(-1)) == "00:00:00.000")
        #expect(Timecode.format(.seconds(61), withMilliseconds: false) == "00:01:01")
        #expect(Timecode.formatDuration(.seconds(65.5)) == "01:05.500")
        #expect(Timecode.formatDuration(.seconds(3600)) == "01:00:00.000")
        #expect(Timecode.forFilename(.seconds(12.5)) == "000012_500")
    }

    @Test func parse() {
        #expect(Timecode.parse("01:02:03.456") == .seconds(3723.456))
        #expect(Timecode.parse("2:03,5") == .seconds(123.5))
        #expect(Timecode.parse("7") == .seconds(7))
        #expect(Timecode.parse(" 00:90:00 ") == .seconds(5400))   // 繰り上がり表記も受け付ける
        #expect(Timecode.parse("123:00:00") == .seconds(442_800))
        #expect(Timecode.parse("abc") == nil)
        #expect(Timecode.parse("1:2:3:4") == nil)
        #expect(Timecode.parse("") == nil)
        #expect(Timecode.parse("1.") == nil)
    }

    @Test func sanitize() {
        #expect(FileNameSanitizer.sanitize("a/b:c*?") == "a_b_c__")
        #expect(FileNameSanitizer.sanitize("  ..  ") == "clip")
        #expect(FileNameSanitizer.sanitize(String(repeating: "x", count: 200)).count == 120)
        #expect(FileNameSanitizer.sanitize("", fallback: "") == "")
    }
}
