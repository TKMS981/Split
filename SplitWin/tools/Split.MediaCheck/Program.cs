using System.Diagnostics;
using System.Globalization;
using System.Text;
using Split.Core.Time;
using Split.Media.FFmpeg;
using Split.Media.Probe;
using Split.Media.Proxy;
using Split.Playback;

namespace Split.MediaCheck;

/// <summary>
/// 実際の素材での確認（配布物に含めない）。
///
///     dotnet run --project tools/Split.MediaCheck -- 動画 [動画 …]
///
/// 素材ごとに、アプリと同じ経路（PreviewOpener）で開き、いくつかの位置のフレームをフレームサーバーで出して、
/// ffmpeg が同じタイムラインの時刻に出すフレームと絵を比べる（64×36 の灰色の縮小画像の平均の差）。
/// 前後のフレームとも比べ、いちばん近いのが同じフレームなら「一致」。結果を表で出す。素材の中身はどこにも送らない。
/// </summary>
internal static class Program
{
    private const int ThumbWidth = 64;
    private const int ThumbHeight = 36;

    private static async Task<int> Main(string[] args)
    {
        Console.OutputEncoding = Encoding.UTF8;
        FFmpegTools tools = FFmpegLocator.Locate() ?? throw new InvalidOperationException("ffmpeg not found: " + FFmpegLocator.WingetCommand);
        var runner = new FFmpegRunner(tools);
        var proxies = new ProxyService(runner, Path.Combine(Path.GetTempPath(), "split-mediacheck-cache"));
        Console.WriteLine("| 素材 | 形式 | 開き方 | デコード | fps / 原点 | 開く (ms) | 絵の一致 | シーク中央値 (ms) | 戻る中央値 (ms) | 備考 |");
        Console.WriteLine("| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- |");
        int failures = 0;
        foreach (string path in args)
        {
            try
            {
                failures += await CheckAsync(path, runner, proxies) ? 0 : 1;
            }
            catch (Exception exception)
            {
                failures++;
                Console.WriteLine($"| {Path.GetFileName(path)} | | | | | | | | | 失敗: {exception.GetType().Name}: {exception.Message.Split('\n')[0]} |");
            }
        }

        return failures == 0 ? 0 : 1;
    }

    private static async Task<bool> CheckAsync(string path, FFmpegRunner runner, ProxyService proxies)
    {
        var probe = new MediaProbe(runner);
        MediaInfo info = await probe.ProbeAsync(path);
        var clock = Stopwatch.StartNew();
        using PreviewSource preview = await PreviewOpener.OpenAsync(path, info, proxies);
        double openMs = clock.Elapsed.TotalMilliseconds;
        SourceReaderFrameServer frames = preview.Frames;
        FrameRate rate = frames.Clock.Rate;
        long frameCount = Math.Max(1, frames.Clock.FrameAt(info.Duration));

        // 位置: 先頭・中ほど・最後の手前と、決まった順のランダム。そのあと 1 フレームずつ戻る
        var random = new Random(7);
        long[] seeks = [0, frameCount / 2, Math.Max(0, frameCount - 3), .. Enumerable.Range(0, 7).Select(_ => (long)random.Next(1, (int)Math.Max(2, frameCount - 2)))];
        var seekTimes = new List<double>();
        var backTimes = new List<double>();
        int matched = 0, checkedCount = 0;
        var notes = new List<string>();
        foreach (long target in seeks)
        {
            clock.Restart();
            DecodedFrame frame = await frames.GetFrameAsync(target);
            seekTimes.Add(clock.Elapsed.TotalMilliseconds);
            (bool ok, string note) = await CompareAsync(runner, path, info, preview, frame, target);
            checkedCount++;
            matched += ok ? 1 : 0;
            if (!ok && notes.Count < 2)
            {
                notes.Add(note);
            }
        }

        long start = Math.Min(frameCount - 2, Math.Max(10, frameCount / 3));
        await frames.GetFrameAsync(start);
        for (long target = start - 1; target >= start - 5 && target >= 0; target--)
        {
            clock.Restart();
            DecodedFrame frame = await frames.GetFrameAsync(target);
            backTimes.Add(clock.Elapsed.TotalMilliseconds);
            (bool ok, string note) = await CompareAsync(runner, path, info, preview, frame, target);
            checkedCount++;
            matched += ok ? 1 : 0;
            if (!ok && notes.Count < 2)
            {
                notes.Add(note);
            }
        }

        string format = $"{info.VideoCodec} {Path.GetExtension(path).ToLowerInvariant()} {info.Width}x{info.Height}" + (info.Rotation != 0 ? $" rot{info.Rotation}" : "");
        string how = preview.UsesProxy ? "プロキシ" : "そのまま";
        string decode = (frames.UsesHardware ? "HW" : "SW") + (frames.UsesRgbOutput ? " RGB" : " NV12");
        string fps = string.Create(CultureInfo.InvariantCulture, $"{rate.Fps:0.###} / {frames.Clock.Origin.Seconds * 1000:0.#}ms");
        Console.WriteLine($"| {Path.GetFileName(path)} | {format} | {how} | {decode} | {fps} | {openMs:F0} | {matched}/{checkedCount} | "
            + $"{Median(seekTimes):F1} | {Median(backTimes):F1} | {string.Join("; ", notes)} |");
        return matched == checkedCount;
    }

    /// <summary>
    /// フレームサーバーの絵と、ffmpeg がそのタイムラインの時刻に出す絵（前後のフレームも）を比べる。
    /// プロキシは元の素材とは画質が違うので、比べる相手はプロキシのファイル（同じ時間軸）。
    /// </summary>
    private static async Task<(bool Ok, string Note)> CompareAsync(FFmpegRunner runner, string path, MediaInfo info, PreviewSource preview,
        DecodedFrame frame, long target)
    {
        string reference = preview.UsesProxy ? preview.PlaybackPath : path;
        byte[] ours = Thumbnail(frame, preview.Rotation);
        FrameRate rate = preview.Frames.Clock.Rate;
        var differences = new SortedDictionary<long, double>();
        foreach (long candidate in new[] { target - 1, target, target + 1 })
        {
            if (candidate < 0)
            {
                continue;
            }

            byte[]? theirs = await FFmpegThumbnailAsync(runner, reference, rate, candidate, info.StartTime, preview.UsesProxy);
            if (theirs is not null)
            {
                differences[candidate] = MeanAbsoluteDifference(ours, theirs);
            }
        }

        if (!differences.TryGetValue(target, out double own))
        {
            return (false, $"#{target}: ffmpeg からフレームを得られない");
        }

        // 同じ絵が続く（動きの無い場面・抜けたフレーム）なら隣も同じ差になる: 自分の差が最小なら一致
        bool ok = own <= differences.Values.Min() + 0.5 && own < 12;
        return (ok, string.Create(CultureInfo.InvariantCulture,
            $"#{target}: 差 {string.Join(" ", differences.Select(d => $"{d.Key}={d.Value:F1}"))}"));
    }

    /// <summary>ffmpeg がタイムラインのフレーム index に表示する絵（その開始の 1/4 フレーム前から、最初のフレーム）。</summary>
    private static async Task<byte[]?> FFmpegThumbnailAsync(FFmpegRunner runner, string path, FrameRate rate, long index, MediaTime startTime, bool proxy)
    {
        double seconds = Math.Max(0, (rate.TimeOfFrame(index) - (rate.FrameDuration / 4)).Seconds + (proxy ? 0 : startTime.Seconds));
        string output = Path.Combine(Path.GetTempPath(), "split-mediacheck-" + Guid.NewGuid().ToString("N")[..8] + ".gray");
        try
        {
            await runner.RunAsync(FFmpegTool.FFmpeg,
            [
                "-y", "-v", "error", "-ss", seconds.ToString("F6", CultureInfo.InvariantCulture), "-copyts", .. FFmpegArguments.Input(path),
                "-frames:v", "1", "-vf", $"scale={ThumbWidth}:{ThumbHeight}:flags=area", "-f", "rawvideo", "-pix_fmt", "gray", FFmpegArguments.File(output),
            ]);
            byte[] data = await File.ReadAllBytesAsync(output);
            return data.Length >= ThumbWidth * ThumbHeight ? data[..(ThumbWidth * ThumbHeight)] : null;
        }
        catch (FFmpegException)
        {
            return null;
        }
        finally
        {
            File.Delete(output);
        }
    }

    /// <summary>BGRA を 64×36 の灰色へ（ffmpeg の自動回転と同じ向きにするため、回転を反映してから）。</summary>
    private static byte[] Thumbnail(DecodedFrame frame, int rotation)
    {
        (byte[] pixels, int width, int height) = Rotate(frame.Pixels, frame.Width, frame.Height, rotation);
        byte[] result = new byte[ThumbWidth * ThumbHeight];
        for (int ty = 0; ty < ThumbHeight; ty++)
        {
            for (int tx = 0; tx < ThumbWidth; tx++)
            {
                int x0 = tx * width / ThumbWidth, x1 = Math.Max(x0 + 1, (tx + 1) * width / ThumbWidth);
                int y0 = ty * height / ThumbHeight, y1 = Math.Max(y0 + 1, (ty + 1) * height / ThumbHeight);
                double sum = 0;
                int count = 0;
                for (int y = y0; y < y1; y += 2)
                {
                    for (int x = x0; x < x1; x += 2)
                    {
                        int offset = ((y * width) + x) * 4;
                        sum += (0.0722 * pixels[offset]) + (0.7152 * pixels[offset + 1]) + (0.2126 * pixels[offset + 2]);
                        count++;
                    }
                }

                result[(ty * ThumbWidth) + tx] = (byte)Math.Clamp(sum / count, 0, 255);
            }
        }

        return result;
    }

    private static (byte[] Pixels, int Width, int Height) Rotate(byte[] pixels, int width, int height, int rotation)
    {
        if (rotation is not (90 or 180 or 270))
        {
            return (pixels, width, height);
        }

        int outWidth = rotation == 180 ? width : height, outHeight = rotation == 180 ? height : width;
        byte[] output = new byte[pixels.Length];
        for (int y = 0; y < height; y++)
        {
            for (int x = 0; x < width; x++)
            {
                (int tx, int ty) = rotation switch { 90 => (height - 1 - y, x), 180 => (width - 1 - x, height - 1 - y), _ => (y, width - 1 - x) };
                Buffer.BlockCopy(pixels, ((y * width) + x) * 4, output, ((ty * outWidth) + tx) * 4, 4);
            }
        }

        return (output, outWidth, outHeight);
    }

    private static double MeanAbsoluteDifference(byte[] a, byte[] b) => a.Zip(b, (x, y) => Math.Abs(x - y)).Average();

    private static double Median(List<double> values) =>
        values.Count == 0 ? double.NaN : values.Order().ElementAt(values.Count / 2);
}
