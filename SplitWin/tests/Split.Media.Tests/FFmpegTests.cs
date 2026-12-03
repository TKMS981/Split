using System.Diagnostics;
using Split.Core.Time;
using Split.Media.FFmpeg;
using Split.Media.Probe;

namespace Split.Media.Tests;

public sealed class FFmpegLocatorTests
{
    private static FFmpegSearchContext Context(Dictionary<string, string?> environment, HashSet<string> files,
        Dictionary<string, string[]>? directories = null) => new(
        name => environment.GetValueOrDefault(name),
        files.Contains,
        CurrentDirectory: @"C:\work",
        AppDirectory: @"C:\Apps\Split\",
        LocalAppData: @"C:\Users\u\AppData\Local",
        ProgramFiles: @"C:\Program Files",
        path => directories?.GetValueOrDefault(path) ?? []);

    [Fact]
    public void Environment_override_wins_but_only_as_an_absolute_path()
    {
        var files = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { @"C:\tools\ffmpeg.exe", @"C:\work\ffmpeg.exe", @"C:\bin\ffmpeg.exe" };
        var environment = new Dictionary<string, string?> { ["SPLIT_FFMPEG"] = @"C:\tools\ffmpeg.exe", ["PATH"] = @"C:\bin" };
        Assert.Equal(@"C:\tools\ffmpeg.exe", FFmpegLocator.Find(FFmpegTool.FFmpeg, Context(environment, files)));
        // 相対パスの指定は使わない（カレントディレクトリの偽物を拾う）
        environment["SPLIT_FFMPEG"] = "ffmpeg.exe";
        Assert.Equal(@"C:\bin\ffmpeg.exe", FFmpegLocator.Find(FFmpegTool.FFmpeg, Context(environment, files)));
        // 名前が違う実行ファイルは使わない
        environment["SPLIT_FFMPEG"] = @"C:\tools\calc.exe";
        files.Add(@"C:\tools\calc.exe");
        Assert.Equal(@"C:\bin\ffmpeg.exe", FFmpegLocator.Find(FFmpegTool.FFmpeg, Context(environment, files)));
    }

    [Fact]
    public void Path_entries_that_are_relative_or_the_current_or_app_directory_are_skipped()
    {
        var files = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        {
            @"C:\work\ffmpeg.exe", @"C:\Apps\Split\ffmpeg.exe", @"tools\ffmpeg.exe", @"C:\real\ffmpeg.exe",
        };
        var environment = new Dictionary<string, string?> { ["PATH"] = @".;tools;C:\work;C:\Apps\Split;""C:\real""" };
        Assert.Equal(@"C:\real\ffmpeg.exe", FFmpegLocator.Find(FFmpegTool.FFmpeg, Context(environment, files)));
        environment["PATH"] = @".;C:\work";
        Assert.Null(FFmpegLocator.Find(FFmpegTool.FFmpeg, Context(environment, files)));
    }

    [Fact]
    public void Winget_links_then_newest_winget_package_build()
    {
        string packages = @"C:\Users\u\AppData\Local\Microsoft\WinGet\Packages";
        string gyan = packages + @"\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe";
        var directories = new Dictionary<string, string[]>
        {
            [packages] = [gyan, packages + @"\Other.Tool_x"],
            [gyan] = [gyan + @"\ffmpeg-8.0-full_build", gyan + @"\ffmpeg-9.0.2-full_build"],
        };
        var files = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        {
            gyan + @"\ffmpeg-8.0-full_build\bin\ffmpeg.exe", gyan + @"\ffmpeg-9.0.2-full_build\bin\ffmpeg.exe",
            gyan + @"\ffmpeg-9.0.2-full_build\bin\ffprobe.exe",
        };
        var environment = new Dictionary<string, string?>();
        Assert.Equal(gyan + @"\ffmpeg-9.0.2-full_build\bin\ffmpeg.exe", FFmpegLocator.Find(FFmpegTool.FFmpeg, Context(environment, files, directories)));
        files.Add(@"C:\Users\u\AppData\Local\Microsoft\WinGet\Links\ffmpeg.exe");
        Assert.Equal(@"C:\Users\u\AppData\Local\Microsoft\WinGet\Links\ffmpeg.exe",
            FFmpegLocator.Find(FFmpegTool.FFmpeg, Context(environment, files, directories)));
    }

    [Fact]
    public void Both_tools_are_required()
    {
        var files = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { @"C:\bin\ffmpeg.exe" };
        var environment = new Dictionary<string, string?> { ["PATH"] = @"C:\bin" };
        Assert.Null(FFmpegLocator.Locate(Context(environment, files)));
        files.Add(@"C:\bin\ffprobe.exe");
        Assert.Equal(new FFmpegTools(@"C:\bin\ffmpeg.exe", @"C:\bin\ffprobe.exe"), FFmpegLocator.Locate(Context(environment, files)));
    }

    [Fact]
    public void Not_found_message_names_the_winget_command()
    {
        Assert.Contains("%@", FFmpegLocator.NotFoundSourceText, StringComparison.Ordinal);
        Assert.StartsWith("winget install", FFmpegLocator.WingetCommand, StringComparison.Ordinal);
    }
}

public sealed class FFmpegArgumentTests
{
    [Fact]
    public void File_arguments_use_the_file_protocol_and_full_paths()
    {
        Assert.Equal(@"file:C:\v\-i.mp4", FFmpegArguments.File(@"C:\v\-i.mp4"));
        Assert.Equal(@"file:C:\v\http:x", FFmpegArguments.File(@"C:\v\http:x"));
        Assert.StartsWith("file:", FFmpegArguments.File("relative.mp4"), StringComparison.Ordinal);
        Assert.True(Path.IsPathFullyQualified(FFmpegArguments.File("relative.mp4")["file:".Length..]));
        Assert.Throws<ArgumentException>(() => FFmpegArguments.File("a\0b.mp4"));
        Assert.Equal(["-protocol_whitelist", "file", "-i", @"file:C:\a.mp4"], FFmpegArguments.Input(@"C:\a.mp4"));
    }

    [Fact]
    public void Concat_list_paths_are_quoted_and_line_breaks_rejected()
    {
        Assert.Equal(@"C:\t\it'\''s.mp4", FFmpegArguments.ConcatQuoted(@"C:\t\it's.mp4"));
        foreach (string bad in new[] { "a\nb", "a\rb", "a\u2028b", "a\u0085b" })
        {
            Assert.Throws<ArgumentException>(() => FFmpegArguments.ConcatQuoted(bad));
        }
    }

    [Fact]
    public void Seconds_do_not_depend_on_the_locale()
    {
        System.Globalization.CultureInfo previous = System.Globalization.CultureInfo.CurrentCulture;
        try
        {
            System.Globalization.CultureInfo.CurrentCulture = new System.Globalization.CultureInfo("de-DE");
            Assert.Equal("1.500000", FFmpegArguments.Seconds(MediaTime.FromSeconds(1.5)));
        }
        finally
        {
            System.Globalization.CultureInfo.CurrentCulture = previous;
        }
    }

    [Theory]
    [InlineData(59_000, 59_000, 60_000, false)]
    [InlineData(60_000, 10_000, 60_000, false)]   // 出力は無いが CPU は使っている（GIF のパレット生成など）
    [InlineData(10_000, 60_000, 60_000, false)]
    [InlineData(60_000, 60_000, 60_000, true)]
    public void Stall_needs_both_no_output_and_no_cpu(long idle, long cpuIdle, long timeout, bool expected) =>
        Assert.Equal(expected, StallRule.IsStalled(idle, cpuIdle, timeout));
}

public sealed class MediaProbeParseTests
{
    [Fact]
    public void Values_from_the_file_are_bounded()
    {
        const string json = """
        {"format": {"duration": "4.0", "format_name": "mov,mp4"},
         "streams": [{"codec_type": "video", "codec_name": "h264", "width": 99999999, "height": -720, "avg_frame_rate": "1/1000000",
                      "r_frame_rate": "30/1", "pix_fmt": "yuv420p10le", "side_data_list": [{"rotation": -90}]},
                     {"codec_type": "audio", "codec_name": "aac", "sample_rate": "nan", "channels": 2}]}
        """;
        MediaInfo info = MediaProbe.Parse(json, ".MP4");
        Assert.Equal(MediaProbe.MaxPixelDimension, info.Width);
        Assert.Equal(720, info.Height);
        Assert.Equal(new FrameRate(30, 1), info.FrameRate);   // 公称（r_frame_rate）を使う
        Assert.Equal(90, info.Rotation);
        Assert.Equal(10, info.BitDepth);
        Assert.Equal(0, info.AudioSampleRate);
        Assert.Equal(".mp4", info.ContainerExtension);
        Assert.Equal((720, MediaProbe.MaxPixelDimension), info.DisplaySize);
    }

    [Fact]
    public void Cover_art_is_not_video_and_empty_files_are_rejected()
    {
        const string coverOnly = """
        {"format": {"duration": "2.0"}, "streams": [
          {"codec_type": "video", "codec_name": "mjpeg", "width": 500, "height": 500, "disposition": {"attached_pic": 1}},
          {"codec_type": "audio", "codec_name": "mp3", "sample_rate": "44100", "channels": 2}]}
        """;
        MediaInfo info = MediaProbe.Parse(coverOnly, ".mp3");
        Assert.False(info.HasVideo);
        Assert.True(info.HasAudio);
        Assert.Throws<MediaProbeException>(() => MediaProbe.Parse("""{"format": {"duration": "0"}, "streams": []}""", ".mp4"));
        Assert.Throws<MediaProbeException>(() => MediaProbe.Parse("not json", ".mp4"));
    }

    [Theory]
    [InlineData(29.85, 30000, 1001)]   // 29.97 と 30 は率だけでは区別できない（いちばん近い方）。間隔から決めるのが主（下）
    [InlineData(30.2, 30, 1)]
    [InlineData(59.7, 60000, 1001)]
    [InlineData(24.2, 24, 1)]
    [InlineData(12.5, 12500, 1000)]
    [InlineData(27, 27, 1)]
    public void Rates_near_a_common_rate_snap_to_the_nearest_one(double fps, long numerator, long denominator) =>
        Assert.Equal(new FrameRate(numerator, denominator), MediaProbe.SnapToCommonRate(FrameRate.Approximately(fps)));

    [Fact]
    public void The_most_common_frame_interval_decides_the_rate()
    {
        // iPhone（時間の単位 1/600、間隔 20 = 30fps）に、ときどき抜けたフレーム（間隔 40）が混じる
        string csv = string.Join("\n", Enumerable.Repeat("0.033333", 50).Concat(Enumerable.Repeat("0.066667", 4))) + "\n";
        Assert.Equal(new FrameRate(30), MediaProbe.RateFromIntervals(csv));
        Assert.Equal(new FrameRate(30000, 1001), MediaProbe.RateFromIntervals("0.033367\n0.033367\n0.033367,\n"));
        Assert.Null(MediaProbe.RateFromIntervals("N/A\n"));
    }

    [Fact]
    public void Keyframes_are_sorted_deduplicated_and_start_at_zero()
    {
        const string csv = "1.900000,K__\n1.400000,K__\n1.433333,___\nN/A,K__\n1.900000,K_\n2.400000,K__\r\n";
        IReadOnlyList<MediaTime> times = MediaProbe.ParseKeyframes(csv, MediaTime.FromSeconds(1.4));
        Assert.Equal([MediaTime.Zero, MediaTime.FromSeconds(0.5), MediaTime.FromSeconds(1.0)], times);
    }
}

/// <summary>実際の ffmpeg / ffprobe で確かめる（無ければ飛ばす）。</summary>
public sealed class FFmpegIntegrationTests
{
    private static readonly int[] QuarterTurns = [90, 270];

    [Fact]
    public async Task Probe_reads_the_synthetic_h264_file()
    {
        string path = await SyntheticMedia.H264Async();
        MediaInfo info = await new MediaProbe(SyntheticMedia.Runner).ProbeAsync(path, TestContext.Current.CancellationToken);
        Assert.InRange(info.Duration.Seconds, 3.95, 4.1);
        Assert.Equal((640, 360), (info.Width, info.Height));
        Assert.Equal(new FrameRate(30, 1), info.FrameRate);
        Assert.Equal("h264", info.VideoCodec);
        Assert.Equal(("aac", 1, 2 * 22050), (info.AudioCodec, info.AudioTrackCount, info.AudioSampleRate));
        Assert.Equal(0, info.Rotation);
    }

    [Fact]
    public async Task Keyframes_are_every_half_second()
    {
        string path = await SyntheticMedia.H264Async();
        var probe = new MediaProbe(SyntheticMedia.Runner);
        MediaInfo info = await probe.ProbeAsync(path, TestContext.Current.CancellationToken);
        IReadOnlyList<MediaTime> keyframes = await probe.KeyframesAsync(path, info.StartTime, TestContext.Current.CancellationToken);
        Assert.Equal(Enumerable.Range(0, 8).Select(i => MediaTime.FromSeconds(i * 0.5)), keyframes);
    }

    [Fact]
    public async Task Awkward_file_names_are_passed_as_files_not_options()
    {
        // 先頭の "-i"・単引用符・& ・%TEMP%・日本語・空白。シェルを通すと壊れる名前
        string path = await SyntheticMedia.AwkwardNameAsync();
        MediaInfo info = await new MediaProbe(SyntheticMedia.Runner).ProbeAsync(path, TestContext.Current.CancellationToken);
        Assert.Equal(640, info.Width);
    }

    [Fact]
    public async Task Rotation_metadata_is_read()
    {
        string path = await SyntheticMedia.RotatedAsync();
        MediaInfo info = await new MediaProbe(SyntheticMedia.Runner).ProbeAsync(path, TestContext.Current.CancellationToken);
        Assert.Contains(info.Rotation, QuarterTurns);
        Assert.Equal((360, 640), info.DisplaySize);
    }

    [Fact]
    public async Task Variable_frame_rate_files_use_the_recording_interval()
    {
        // 30fps で撮って 15 枚に 1 枚を落とした（可変フレームレート。平均は 28fps）
        string path = Path.Combine(SyntheticMedia.Directory, "vfr.mp4");
        if (!File.Exists(path))
        {
            Directory.CreateDirectory(SyntheticMedia.Directory);
            await SyntheticMedia.Runner.RunAsync(FFmpegTool.FFmpeg,
                ["-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=4", "-vf", "select='not(eq(mod(n\\,15)\\,7))'",
                 "-fps_mode", "passthrough", "-c:v", "libx264", "-preset", "ultrafast", FFmpegArguments.File(path)],
                cancellationToken: TestContext.Current.CancellationToken);
        }

        MediaInfo info = await new MediaProbe(SyntheticMedia.Runner).ProbeAsync(path, TestContext.Current.CancellationToken);
        Assert.Equal(new FrameRate(30), info.FrameRate);
    }

    [Fact]
    public async Task Audio_only_files_have_no_video()
    {
        string path = await SyntheticMedia.AudioOnlyAsync();
        MediaInfo info = await new MediaProbe(SyntheticMedia.Runner).ProbeAsync(path, TestContext.Current.CancellationToken);
        Assert.False(info.HasVideo);
        Assert.True(info.HasAudio);
    }

    [Fact]
    public async Task Broken_files_fail_with_the_ffprobe_message()
    {
        Directory.CreateDirectory(SyntheticMedia.Directory);
        string path = Path.Combine(SyntheticMedia.Directory, "broken.mp4");
        await File.WriteAllTextAsync(path, "this is not a video", TestContext.Current.CancellationToken);
        FFmpegException failure = await Assert.ThrowsAsync<FFmpegException>(
            () => new MediaProbe(SyntheticMedia.Runner).ProbeAsync(path, TestContext.Current.CancellationToken));
        Assert.NotEqual(0, failure.ExitCode);
        Assert.False(string.IsNullOrWhiteSpace(failure.ErrorTail));
    }

    [Fact]
    public async Task Running_ffmpeg_is_in_the_job_and_cancellation_kills_it()
    {
        FFmpegRunner runner = SyntheticMedia.Runner;
        int? processId = null;
        bool inJob = false;
        runner.Started = process =>
        {
            processId = process.Id;
            inJob = JobObject.Contains(process.Handle);
        };
        using var cancellation = new CancellationTokenSource(TimeSpan.FromMilliseconds(800));
        var clock = Stopwatch.StartNew();
        // -re で実時間に合わせて 60 秒かかる処理を、0.8 秒で取り消す
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => runner.RunAsync(FFmpegTool.FFmpeg,
            ["-re", "-f", "lavfi", "-i", "testsrc2=duration=60", "-f", "null", "-"], cancellationToken: cancellation.Token));
        Assert.True(clock.Elapsed < TimeSpan.FromSeconds(5), $"取り消しに {clock.Elapsed} かかった");
        Assert.NotNull(processId);
        Assert.True(inJob, "ffmpeg が Job Object に入っていない");
        // 取り消した ffmpeg はもう居ない（同じ番号が別のプロセスに使い回されていれば、それは ffmpeg ではない）
        Assert.True(IsGone(processId.Value), "取り消した ffmpeg が残っている");
    }

    [Fact]
    public async Task Progress_is_reported_from_out_time()
    {
        string path = await SyntheticMedia.H264Async();
        var values = new List<double>();
        var progress = new SynchronousProgress(values.Add);
        await SyntheticMedia.Runner.RunAsync(FFmpegTool.FFmpeg, [.. FFmpegArguments.Input(path), "-f", "null", "-"],
            new FFmpegRunOptions { Duration = MediaTime.FromSeconds(4), Progress = progress }, TestContext.Current.CancellationToken);
        Assert.NotEmpty(values);
        Assert.All(values, v => Assert.InRange(v, 0, 1));
        Assert.True(values[^1] > 0.9, $"最後の進捗 {values[^1]}");
    }

    private static bool IsGone(int processId)
    {
        try
        {
            using var process = Process.GetProcessById(processId);
            return process.HasExited || !process.ProcessName.Equals("ffmpeg", StringComparison.OrdinalIgnoreCase);
        }
        catch (ArgumentException)
        {
            return true;
        }
    }

    private sealed class SynchronousProgress(Action<double> report) : IProgress<double>
    {
        public void Report(double value)
        {
            lock (this)
            {
                report(value);
            }
        }
    }
}
