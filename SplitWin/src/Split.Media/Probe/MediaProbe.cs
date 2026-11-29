using System.Globalization;
using System.Text.Json;
using Split.Core.Time;
using Split.Media.FFmpeg;

namespace Split.Media.Probe;

/// <summary>素材を開けない（壊れている・映像も音声も無い）。</summary>
public sealed class MediaProbeException : Exception
{
    public MediaProbeException()
    {
    }

    public MediaProbeException(string message)
        : base(message)
    {
    }

    public MediaProbeException(string message, Exception innerException)
        : base(message, innerException)
    {
    }
}

/// <summary>ffprobe で素材の情報とキーフレームを調べる。数値は素材の中身をそのまま映すので、範囲を確かめてから使う（§8）。</summary>
public sealed class MediaProbe(FFmpegRunner runner)
{
    /// <summary>寸法の上限（16K の 4 倍）</summary>
    public const int MaxPixelDimension = 65_536;

    private readonly FFmpegRunner _runner = runner ?? throw new ArgumentNullException(nameof(runner));

    public async Task<MediaInfo> ProbeAsync(string path, CancellationToken cancellationToken = default)
    {
        string json = await _runner.RunAsync(FFmpegTool.FFprobe,
            ["-v", "error", "-print_format", "json", "-show_format", "-show_streams", .. FFmpegArguments.Input(path)],
            new FFmpegRunOptions { StallTimeout = TimeSpan.FromSeconds(30) }, cancellationToken).ConfigureAwait(false);
        return Parse(json, Path.GetExtension(path));
    }

    /// <summary>ffprobe の JSON から読む（テストできるように分けたもの）。</summary>
    public static MediaInfo Parse(string json, string extension)
    {
        ArgumentNullException.ThrowIfNull(extension);
        JsonDocument document;
        try
        {
            document = JsonDocument.Parse(json);
        }
        catch (JsonException exception)
        {
            throw new MediaProbeException("ffprobe returned invalid JSON", exception);
        }

        using (document)
        {
            JsonElement root = document.RootElement;
            JsonElement format = root.TryGetProperty("format", out JsonElement f) && f.ValueKind == JsonValueKind.Object ? f : default;
            JsonElement[] streams = root.TryGetProperty("streams", out JsonElement s) && s.ValueKind == JsonValueKind.Array
                ? [.. s.EnumerateArray()]
                : [];
            JsonElement? video = streams.Cast<JsonElement?>().FirstOrDefault(x => Text(x!.Value, "codec_type") == "video"
                && !IsAttachedPicture(x.Value));
            JsonElement[] audio = [.. streams.Where(x => Text(x, "codec_type") == "audio")];

            MediaTime duration = Seconds(format, "duration") ?? (video is { } v ? Seconds(v, "duration") : null) ?? MediaTime.Zero;
            var info = new MediaInfo
            {
                Duration = duration,
                StartTime = (video is { } vs ? Seconds(vs, "start_time") : null) ?? Seconds(format, "start_time") ?? MediaTime.Zero,
                ContainerExtension = extension.ToLowerInvariant(),
                FormatName = Text(format, "format_name"),
                AudioTrackCount = audio.Length,
                AudioCodec = audio.Length > 0 ? Text(audio[0], "codec_name") : "",
                AudioSampleRate = audio.Length > 0 ? Bounded(Number(audio[0], "sample_rate"), 0, 1_000_000) : 0,
                AudioChannels = audio.Length > 0 ? Bounded(Number(audio[0], "channels"), 0, 64) : 0,
            };
            if (video is { } stream)
            {
                FrameRate? average = Rate(Text(stream, "avg_frame_rate"));
                FrameRate? nominal = Rate(Text(stream, "r_frame_rate"));
                info = info with
                {
                    Width = Bounded(Number(stream, "width"), 0, MaxPixelDimension),
                    Height = Bounded(Number(stream, "height"), 0, MaxPixelDimension),
                    VideoCodec = Text(stream, "codec_name"),
                    PixelFormat = Text(stream, "pix_fmt"),
                    BitDepth = Bounded(Number(stream, "bits_per_raw_sample") ?? BitDepthOf(Text(stream, "pix_fmt")), 1, 16, fallback: 8),
                    FrameRate = average ?? nominal,
                    IsVariableFrameRate = average is { } a && nominal is { } n && Math.Abs(a.Fps - n.Fps) > 0.01 * n.Fps,
                    Rotation = Rotation(stream),
                };
            }

            if (info.Duration <= MediaTime.Zero || !(info.HasVideo || info.HasAudio))
            {
                throw new MediaProbeException("no playable video or audio");
            }

            return info;
        }
    }

    /// <summary>
    /// キーフレームの時刻（パケットのフラグから。デコードしない）。開始時刻を 0 にそろえ、昇順にする。
    /// </summary>
    public async Task<IReadOnlyList<MediaTime>> KeyframesAsync(string path, MediaTime startTime, CancellationToken cancellationToken = default)
    {
        string csv = await _runner.RunAsync(FFmpegTool.FFprobe,
            ["-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time,flags", "-of", "csv=print_section=0",
             .. FFmpegArguments.Input(path)],
            new FFmpegRunOptions { StallTimeout = TimeSpan.FromSeconds(30) }, cancellationToken).ConfigureAwait(false);
        return ParseKeyframes(csv, startTime);
    }

    /// <summary>ffprobe の CSV（`pts_time,flags`）から読む。</summary>
    public static IReadOnlyList<MediaTime> ParseKeyframes(string csv, MediaTime startTime)
    {
        ArgumentNullException.ThrowIfNull(csv);
        var times = new List<MediaTime>();
        foreach (string line in csv.Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
        {
            string[] fields = line.Split(',');
            if (fields.Length >= 2 && fields[1].Contains('K', StringComparison.Ordinal)
                && double.TryParse(fields[0], NumberStyles.Float, CultureInfo.InvariantCulture, out double seconds) && double.IsFinite(seconds))
            {
                MediaTime time = MediaTime.FromSeconds(seconds) - startTime;
                times.Add(time < MediaTime.Zero ? MediaTime.Zero : time);
            }
        }

        times.Sort();
        return times.Distinct().ToList();
    }

    private static bool IsAttachedPicture(JsonElement stream) =>
        stream.TryGetProperty("disposition", out JsonElement d) && d.TryGetProperty("attached_pic", out JsonElement p)
        && p.ValueKind == JsonValueKind.Number && p.GetInt32() == 1;

    private static string Text(JsonElement element, string name) =>
        element.ValueKind == JsonValueKind.Object && element.TryGetProperty(name, out JsonElement value) && value.ValueKind == JsonValueKind.String
            ? value.GetString() ?? ""
            : "";

    /// <summary>数、または数の文字列（ffprobe は sample_rate などを文字列で出す）。</summary>
    private static double? Number(JsonElement element, string name)
    {
        if (element.ValueKind != JsonValueKind.Object || !element.TryGetProperty(name, out JsonElement value))
        {
            return null;
        }

        if (value.ValueKind == JsonValueKind.Number)
        {
            return value.GetDouble();
        }

        return value.ValueKind == JsonValueKind.String
            && double.TryParse(value.GetString(), NumberStyles.Float, CultureInfo.InvariantCulture, out double parsed)
            ? parsed
            : null;
    }

    private static MediaTime? Seconds(JsonElement element, string name) =>
        Number(element, name) is double seconds && double.IsFinite(seconds) && seconds >= 0 && seconds <= 3.15576e9
            ? MediaTime.FromSeconds(seconds)
            : null;

    /// <summary>NaN・無限大・範囲外は fallback（寸法は 0〜65536 に収める）。</summary>
    private static int Bounded(double? value, int low, int high, int fallback = 0)
    {
        if (value is not double number || !double.IsFinite(number))
        {
            return fallback;
        }

        return (int)Math.Clamp(Math.Round(Math.Abs(number)), low, high);
    }

    /// <summary>"30000/1001" → FrameRate（"0/0" や範囲外は null）。</summary>
    private static FrameRate? Rate(string text)
    {
        string[] parts = text.Split('/');
        return parts.Length == 2
            && double.TryParse(parts[0], NumberStyles.Float, CultureInfo.InvariantCulture, out double numerator)
            && double.TryParse(parts[1], NumberStyles.Float, CultureInfo.InvariantCulture, out double denominator)
            && denominator > 0
            ? Split.Core.Time.FrameRate.Approximately(numerator / denominator)
            : null;
    }

    /// <summary>ffprobe の表示行列の回転（反時計回り）を、時計回り 0〜359 度にする。</summary>
    private static int Rotation(JsonElement stream)
    {
        double? degrees = null;
        if (stream.TryGetProperty("side_data_list", out JsonElement list) && list.ValueKind == JsonValueKind.Array)
        {
            foreach (JsonElement side in list.EnumerateArray())
            {
                degrees ??= Number(side, "rotation");
            }
        }

        if (degrees is null && stream.TryGetProperty("tags", out JsonElement tags) && Number(tags, "rotate") is double rotate)
        {
            degrees = -rotate;   // 古い rotate タグは時計回り
        }

        if (degrees is not double value || !double.IsFinite(value))
        {
            return 0;
        }

        int clockwise = (int)Math.Round(-value) % 360;
        return clockwise < 0 ? clockwise + 360 : clockwise;
    }

    private static double? BitDepthOf(string pixelFormat) =>
        pixelFormat.Contains("10", StringComparison.Ordinal) ? 10 : pixelFormat.Contains("12", StringComparison.Ordinal) ? 12 : null;
}
