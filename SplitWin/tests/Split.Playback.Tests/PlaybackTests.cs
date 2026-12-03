using Split.Core.Time;
using Split.Media.FFmpeg;
using Split.Media.Probe;
using Split.Media.Proxy;

namespace Split.Playback.Tests;

public sealed class PlaybackClockTests
{
    [Theory]
    [InlineData(30000, 1001, 2)]
    [InlineData(60, 1, 2)]
    [InlineData(24, 1, 0)]
    public void Player_positions_and_frames_round_trip_with_the_origin(long numerator, long denominator, int originFrames)
    {
        var rate = new FrameRate(numerator, denominator);
        var clock = new PlaybackClock(rate.TimeOfFrame(originFrames), rate);
        for (long frame = 0; frame < 2000; frame += 7)
        {
            Assert.Equal(frame, clock.FrameAtPlayerPosition(clock.PlayerPosition(frame)));
            // Media Foundation のサンプル時刻（100ns に丸めた、そのフレームの開始）も同じフレーム
            long sampleTicks = (rate.TimeOfFrame(frame + originFrames)).ToValue(10_000_000);
            Assert.Equal(frame, clock.FrameAtSampleTime(sampleTicks));
            // ミリ秒に丸めた（MKV）開始時刻も同じフレーム
            Assert.Equal(frame, clock.FrameAtSampleTime((long)Math.Round(sampleTicks / 10_000.0) * 10_000));
        }
    }

    [Fact]
    public void Times_before_the_origin_are_frame_zero()
    {
        var clock = new PlaybackClock(MediaTime.FromMilliseconds(66), new FrameRate(30));
        Assert.Equal(0, clock.FrameAtSampleTime(0));
        Assert.Equal(0, clock.FrameAtPlayerPosition(TimeSpan.Zero));
    }
}

public sealed class FrameCacheTests
{
    private static DecodedFrame Frame(long index, int bytes) => new(index, MediaTime.Zero, 1, 1, new byte[bytes]);

    [Fact]
    public void Least_recently_used_frames_are_evicted_by_size()
    {
        var cache = new FrameCache(capacityBytes: 300);
        cache.Add(Frame(1, 100));
        cache.Add(Frame(2, 100));
        cache.Add(Frame(3, 100));
        Assert.True(cache.TryGet(1, out _));   // 1 を最近使ったことにする
        cache.Add(Frame(4, 100));
        Assert.False(cache.TryGet(2, out _));
        Assert.True(cache.TryGet(1, out _));
        Assert.Equal(300, cache.Bytes);
        cache.Add(Frame(4, 50));   // 同じ番号は置き換え
        Assert.Equal(250, cache.Bytes);
    }
}

public sealed unsafe class Nv12ConverterTests
{
    [Fact]
    public void Gray_and_colors_convert_from_limited_range()
    {
        const int width = 4, height = 2, pitch = 8;
        byte[] nv12 = new byte[pitch * height * 3 / 2];
        for (int x = 0; x < width; x++)
        {
            nv12[x] = 16;              // 黒
            nv12[pitch + x] = 235;     // 白
        }

        nv12[pitch * height] = 128;       // U（グレー）
        nv12[(pitch * height) + 1] = 128; // V
        nv12[(pitch * height) + 2] = 90;  // 右半分は U が小さく V が大きい → 赤みがかる
        nv12[(pitch * height) + 3] = 240;
        byte[] bgra;
        fixed (byte* source = nv12)
        {
            bgra = Nv12Converter.ToBgra(source, pitch, width, height, height, width, height);
        }

        Assert.Equal([0, 0, 0, 255], bgra[..4]);
        Assert.Equal([255, 255, 255, 255], bgra[(width * 4)..((width * 4) + 4)]);
        byte blue = bgra[8], red = bgra[10];
        Assert.True(red > 150 && blue < 20, $"red {red} blue {blue}");
    }
}

/// <summary>フレーム番号を明るさで書いた合成素材（ffmpeg で作る。無ければ飛ばす）。</summary>
internal static class CodedMedia
{
    private static readonly Lazy<FFmpegTools?> LazyTools = new(FFmpegLocator.Locate);
    private static readonly SemaphoreSlim Gate = new(1, 1);
    public static readonly string Directory = Path.Combine(Path.GetTempPath(), "split-playback-tests-" + Environment.ProcessId);

    public static FFmpegTools Tools => LazyTools.Value ?? throw Xunit.Sdk.SkipException.ForSkip("ffmpeg が見つかりません");

    public const int Frames = 240;

    public static async Task<string> MakeAsync(string name, params string[] codec)
    {
        FFmpegTools tools = Tools;
        await Gate.WaitAsync();
        try
        {
            System.IO.Directory.CreateDirectory(Directory);
            string path = Path.Combine(Directory, name);
            if (!File.Exists(path))
            {
                string filter = "color=c=black:size=64x36:rate=30:duration=8,format=gray,"
                    + "geq=lum='16+13*if(lt(X,W/2),mod(N,16),floor(N/16))',scale=320:180:flags=neighbor,noise=alls=6:allf=t+u,format=yuv420p";
                await new FFmpegRunner(tools).RunAsync(FFmpegTool.FFmpeg,
                    ["-y", "-f", "lavfi", "-i", filter, "-f", "lavfi", "-i", "sine=duration=8", "-shortest", .. codec, FFmpegArguments.File(path)]);
            }

            return path;
        }
        finally
        {
            Gate.Release();
        }
    }

    /// <summary>出力（BGRA）から帯の番号を読む。</summary>
    public static int Read(DecodedFrame frame)
    {
        double Gray(int cx, int cy)
        {
            double sum = 0;
            int count = 0;
            for (int y = cy - 4; y < cy + 4; y++)
            {
                for (int x = cx - 4; x < cx + 4; x++)
                {
                    sum += frame.Pixels[(((y * frame.Width) + x) * 4) + 1];
                    count++;
                }
            }

            return sum / count;
        }

        static int Digit(double value) => (int)Math.Clamp(Math.Round((value - 16) / 13), 0, 15);
        return Digit(Gray(frame.Width / 4, frame.Height / 2)) + (16 * Digit(Gray(frame.Width * 3 / 4, frame.Height / 2)));
    }
}

public sealed class FrameServerTests
{
    private static readonly int[] BurstTargets = [10, 200, 50, 150, 233];

    private static Task<string> H264WithBFrames() =>
        CodedMedia.MakeAsync("h264_bframes.mp4", "-c:v", "libx264", "-preset", "veryfast", "-g", "30", "-pix_fmt", "yuv420p", "-c:a", "aac");

    [Fact]
    public async Task Seeks_are_exact_and_the_b_frame_delay_is_the_origin()
    {
        string path = await H264WithBFrames();
        using SourceReaderFrameServer server = await SourceReaderFrameServer.OpenAsync(path, new FrameServerOptions { FrameRate = new FrameRate(30) });
        Assert.True(server.Clock.Origin > MediaTime.Zero, "B フレームの遅れが原点にならなかった");
        var random = new Random(4);
        for (int i = 0; i < 25; i++)
        {
            int target = random.Next(0, CodedMedia.Frames);
            DecodedFrame frame = await server.GetFrameAsync(target);
            Assert.Equal(target, frame.Index);
            Assert.Equal(target, CodedMedia.Read(frame));
        }
    }

    [Fact]
    public async Task Stepping_forward_decodes_on_and_stepping_back_uses_the_cache()
    {
        string path = await H264WithBFrames();
        using SourceReaderFrameServer server = await SourceReaderFrameServer.OpenAsync(path, new FrameServerOptions { FrameRate = new FrameRate(30) });
        await server.GetFrameAsync(100);
        int seeks = server.Stats.Seeks;
        for (int frame = 101; frame <= 120; frame++)
        {
            Assert.Equal(frame, CodedMedia.Read(await server.GetFrameAsync(frame)));
        }

        Assert.Equal(seeks, server.Stats.Seeks);   // 進むときはシークしない

        int hits = server.Stats.CacheHits;
        for (int frame = 119; frame >= 95; frame--)
        {
            Assert.Equal(frame, CodedMedia.Read(await server.GetFrameAsync(frame)));
        }

        // 95〜119 のうち、90 から（キーフレームから）デコードした範囲はキャッシュから返る
        Assert.True(server.Stats.CacheHits - hits >= 20, $"cache hits {server.Stats.CacheHits - hits}");
    }

    [Fact]
    public async Task Only_the_latest_request_is_served_while_busy()
    {
        string path = await H264WithBFrames();
        using SourceReaderFrameServer server = await SourceReaderFrameServer.OpenAsync(path, new FrameServerOptions { FrameRate = new FrameRate(30) });
        Task<DecodedFrame>[] requests = [.. BurstTargets.Select(i => server.GetFrameAsync(i))];
        DecodedFrame last = await requests[^1];
        Assert.Equal(233, CodedMedia.Read(last));
        int canceled = 0;
        foreach (Task<DecodedFrame> request in requests[..^1])
        {
            try
            {
                await request;
            }
            catch (OperationCanceledException)
            {
                canceled++;
            }
        }

        Assert.True(canceled >= 1, "古い要求が 1 つも取り消されなかった");
    }

    [Fact]
    public async Task Requests_past_the_end_return_the_last_frame()
    {
        string path = await H264WithBFrames();
        using SourceReaderFrameServer server = await SourceReaderFrameServer.OpenAsync(path, new FrameServerOptions { FrameRate = new FrameRate(30) });
        DecodedFrame frame = await server.GetFrameAsync(CodedMedia.Frames + 50);
        Assert.Equal(CodedMedia.Frames - 1, CodedMedia.Read(frame));
    }
}

/// <summary>コンテナ・コーデックごとに、そのまま開くか、プロキシで開くかを確かめる（どちらでもフレームは正確）。</summary>
public sealed class ContainerFallbackTests
{
    private static readonly int[] Targets = [0, 37, 120, 205, 239];

    public static TheoryData<string, string[]> Formats => new()
    {
        { "h264.mkv", ["-c:v", "libx264", "-preset", "veryfast", "-g", "30", "-pix_fmt", "yuv420p", "-c:a", "aac"] },
        { "vp9.webm", ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "1M", "-g", "30", "-c:a", "libopus"] },
        { "mpeg4.avi", ["-c:v", "mpeg4", "-q:v", "3", "-g", "30", "-c:a", "mp3"] },
        { "prores.mov", ["-c:v", "prores_ks", "-profile:v", "1", "-pix_fmt", "yuv422p10le", "-c:a", "pcm_s16le"] },
    };

    [Theory]
    [MemberData(nameof(Formats))]
    public async Task Opens_directly_or_through_a_proxy_with_exact_frames(string name, string[] codec)
    {
        string path = await CodedMedia.MakeAsync(name, codec);
        var runner = new FFmpegRunner(CodedMedia.Tools);
        MediaInfo info = await new MediaProbe(runner).ProbeAsync(path, TestContext.Current.CancellationToken);
        var proxies = new ProxyService(runner, Path.Combine(CodedMedia.Directory, "cache"));
        using PreviewSource preview = await PreviewOpener.OpenAsync(path, info, proxies, cancellationToken: TestContext.Current.CancellationToken);
        TestContext.Current.SendDiagnosticMessage($"{name}: {(preview.UsesProxy ? "proxy" : "direct")}, hardware={preview.Frames.UsesHardware}, rgb={preview.Frames.UsesRgbOutput}");
        // 正解は ffmpeg の時間軸: そのフレームの時刻に表示されるのは、開始がその時刻以前の最後のフレーム（AVI の空きでは前のフレーム）。
        // コンテナの時刻はミリ秒などに丸められているので、1/4 フレームの誤差は同じ時刻とみなす（フレームサーバーと同じ規則）
        double[] starts = await FrameStartsAsync(runner, path);
        foreach (int target in Targets)
        {
            int expected = starts.Count(start => start <= (target / 30.0) + (0.25 / 30)) - 1;
            Assert.Equal(expected, CodedMedia.Read(await preview.Frames.GetFrameAsync(target)));
        }
    }

    /// <summary>ffprobe が出すフレームの開始時刻（秒、表示順）。</summary>
    private static async Task<double[]> FrameStartsAsync(FFmpegRunner runner, string path)
    {
        string csv = await runner.RunAsync(FFmpegTool.FFprobe,
            ["-v", "error", "-select_streams", "v:0", "-show_entries", "frame=best_effort_timestamp_time", "-of", "csv=p=0", .. FFmpegArguments.Input(path)]);
        return [.. csv.Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
            .Select(line => double.Parse(line.TrimEnd(','), System.Globalization.CultureInfo.InvariantCulture)).Order()];
    }

    [Fact]
    public async Task ProRes_is_not_opened_directly_and_says_so()
    {
        string path = await CodedMedia.MakeAsync("prores.mov", "-c:v", "prores_ks", "-profile:v", "1", "-pix_fmt", "yuv422p10le", "-c:a", "pcm_s16le");
        await Assert.ThrowsAsync<MediaNotSupportedException>(() => PreviewOpener.OpenAsync(path, info: null, proxies: null,
            cancellationToken: TestContext.Current.CancellationToken));
    }
}
