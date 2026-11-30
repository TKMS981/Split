using System.Diagnostics;
using System.Text;
using System.Text.Json;
using Split.Media.FFmpeg;

namespace Split.PreviewBench;

/// <summary>
/// プレビュー方式の実験（SplitWin README の手順 4）。
///
///     dotnet run --project tools/Split.PreviewBench -c Release -- [結果の JSON]
///
/// フレーム番号を埋め込んだ素材を ffmpeg で作り（%TEMP%\split-preview-bench、2 回目からは作り直さない）、
/// 各方式で「開く・ランダムシーク 30 回・1 フレーム進む 30 回・1 フレーム戻る 10 回」を行って、時間と
/// 「求めたフレームが正確に出たか」を数える。
/// </summary>
internal static class Program
{
    private const int SeekCount = 30;
    private const int ForwardSteps = 30;
    private const int BackwardSteps = 10;
    private static readonly JsonSerializerOptions JsonOptions = new() { WriteIndented = true };

    private static async Task<int> Main(string[] args)
    {
        Console.OutputEncoding = Encoding.UTF8;
        FFmpegTools? tools = FFmpegLocator.Locate();
        if (tools is null)
        {
            Console.Error.WriteLine("ffmpeg が見つかりません: " + FFmpegLocator.WingetCommand);
            return 2;
        }

        string directory = Path.Combine(Path.GetTempPath(), "split-preview-bench");
        Directory.CreateDirectory(directory);
        var runner = new FFmpegRunner(tools);
        BenchMedia[] media =
        [
            await MakeAsync(runner, directory, "1080p30 H.264 (GOP 2s, B)", "h264_1080p30.mp4", 1920, 1080, 30, 8,
                ["-c:v", "libx264", "-preset", "veryfast", "-g", "60", "-pix_fmt", "yuv420p"]),
            await MakeAsync(runner, directory, "4K60 H.264 (GOP 1s, B)", "h264_2160p60.mp4", 3840, 2160, 60, 4,
                ["-c:v", "libx264", "-preset", "veryfast", "-g", "60", "-pix_fmt", "yuv420p"]),
            await MakeAsync(runner, directory, "4K60 HEVC (GOP 2s, B)", "hevc_2160p60.mp4", 3840, 2160, 60, 4,
                ["-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "keyint=120:min-keyint=120:log-level=error", "-tag:v", "hvc1",
                 "-pix_fmt", "yuv420p"]),
        ];

        Func<IPreviewEngine>[] engines =
        [
            () => new MediaPlayerEngine { Compensate = false },
            () => new MediaPlayerEngine(),
            () => new SourceReaderEngine(hardware: true) { Compensate = false },
            () => new SourceReaderEngine(hardware: false),
            () => new SourceReaderEngine(hardware: true),
            () => new FFmpegPerSeekEngine(tools.FFmpegPath),
        ];

        var results = new List<Result>();
        foreach (BenchMedia item in media)
        {
            foreach (Func<IPreviewEngine> make in engines)
            {
                using IPreviewEngine engine = make();
                Result result = await MeasureAsync(engine, item);
                results.Add(result);
                Console.WriteLine(result.Row());
            }
        }

        string output = args.Length > 0 ? args[0] : Path.Combine(directory, "results.json");
        await File.WriteAllTextAsync(output, JsonSerializer.Serialize(results, JsonOptions));
        Console.WriteLine();
        Console.WriteLine("| 素材 | 方式 | 開く (ms) | シーク 中央値 / p95 (ms) | シーク正確 | 進む 中央値 (ms) | 進む正確 | 戻る 中央値 (ms) | 戻る正確 | 失敗 |");
        Console.WriteLine("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |");
        foreach (Result result in results)
        {
            Console.WriteLine(result.Row());
        }

        Console.WriteLine();
        Console.WriteLine("JSON: " + output);
        return 0;
    }

    private static async Task<BenchMedia> MakeAsync(FFmpegRunner runner, string directory, string name, string file, int width, int height,
        int fps, int seconds, string[] codec)
    {
        string path = Path.Combine(directory, file);
        if (!File.Exists(path))
        {
            Console.WriteLine($"素材を作っています: {name}");
            // 小さな画像の左右にフレーム番号の 2 桁（16 進）を明るさで書き、拡大してから時間方向の雑音を足す
            string filter = $"color=c=black:size=64x36:rate={fps}:duration={seconds},format=gray,"
                + "geq=lum='16+13*if(lt(X,W/2),mod(N,16),floor(N/16))',"
                + $"scale={width}:{height}:flags=neighbor,noise=alls=10:allf=t+u,format=yuv420p";
            await runner.RunAsync(FFmpegTool.FFmpeg, ["-y", "-f", "lavfi", "-i", filter, .. codec, FFmpegArguments.File(path)],
                new FFmpegRunOptions { StallTimeout = TimeSpan.FromMinutes(5) });
        }

        return new BenchMedia(name, path, width, height, fps, fps * seconds);
    }

    private static async Task<Result> MeasureAsync(IPreviewEngine engine, BenchMedia media)
    {
        var result = new Result { Media = media.Name, Engine = engine.Name };
        var clock = Stopwatch.StartNew();
        try
        {
            await engine.OpenAsync(media);
            result.OpenMs = clock.Elapsed.TotalMilliseconds;

            // 決まった順のランダムな位置（同じ条件で比べる）
            var random = new Random(20261130);
            int[] targets = [.. Enumerable.Range(0, SeekCount).Select(_ => random.Next(1, media.FrameCount - 1))];
            foreach (int target in targets)
            {
                await TimeAsync(result.Seek, () => engine.SeekAsync(target), target, result);
            }

            int start = media.FrameCount / 4;
            int current = await engine.SeekAsync(start);
            for (int i = 0; i < ForwardSteps; i++)
            {
                int expected = current + 1;
                current = await TimeAsync(result.Forward, engine.StepForwardAsync, expected, result);
            }

            for (int i = 0; i < BackwardSteps; i++)
            {
                int expected = current - 1;
                current = await TimeAsync(result.Backward, engine.StepBackwardAsync, expected, result);
            }
        }
        catch (Exception exception)
        {
            result.Failures.Add(exception.GetType().Name + ": " + exception.Message);
        }

        return result;
    }

    private static async Task<int> TimeAsync(Measure measure, Func<Task<int>> action, int expected, Result result)
    {
        var clock = Stopwatch.StartNew();
        try
        {
            int got = await action();
            measure.Add(clock.Elapsed.TotalMilliseconds, got == expected);
            if (got != expected && result.Mismatches.Count < 6)
            {
                result.Mismatches.Add($"{expected}->{got}");
            }
            return got;
        }
        catch (TimeoutException)
        {
            result.Failures.Add($"timeout (expected frame {expected})");
            measure.Add(clock.Elapsed.TotalMilliseconds, false);
            return expected;
        }
    }
}

internal sealed class Measure
{
    public List<double> Milliseconds { get; } = [];

    public int Exact { get; set; }

    public void Add(double ms, bool exact)
    {
        Milliseconds.Add(ms);
        if (exact)
        {
            Exact++;
        }
    }

    public double Median => Percentile(0.5);

    public double P95 => Percentile(0.95);

    private double Percentile(double p)
    {
        if (Milliseconds.Count == 0)
        {
            return double.NaN;
        }

        double[] sorted = [.. Milliseconds.Order()];
        return sorted[(int)Math.Min(sorted.Length - 1, Math.Ceiling(p * sorted.Length) - 1)];
    }

    public string Ratio => $"{Exact}/{Milliseconds.Count}";
}

internal sealed class Result
{
    public string Media { get; init; } = "";

    public string Engine { get; init; } = "";

    public double OpenMs { get; set; }

    public Measure Seek { get; } = new();

    public Measure Forward { get; } = new();

    public Measure Backward { get; } = new();

    public List<string> Failures { get; } = [];

    /// <summary>求めたフレーム → 出たフレーム（最初の数件）</summary>
    public List<string> Mismatches { get; } = [];

    public string Row() =>
        $"| {Media} | {Engine} | {OpenMs:F0} | {Seek.Median:F1} / {Seek.P95:F1} | {Seek.Ratio} | {Forward.Median:F1} | {Forward.Ratio} | "
        + $"{Backward.Median:F1} | {Backward.Ratio} | {string.Join("; ", Failures.Distinct().Take(2))} {string.Join(" ", Mismatches)} |";
}
