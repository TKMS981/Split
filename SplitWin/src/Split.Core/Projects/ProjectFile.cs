using System.Globalization;
using System.Text.Json;
using Split.Core.Editing;
using Split.Core.Export;
using Split.Core.Text;
using Split.Core.Time;

namespace Split.Core.Projects;

public enum ProjectFileFailure
{
    /// <summary>JSON として読めない・最上位がオブジェクトでない・format が不正</summary>
    Malformed,

    /// <summary>新しい版の形式</summary>
    NewerFormat,

    /// <summary>32MB を超える</summary>
    TooLarge,

    /// <summary>通常のファイルではない（フォルダ・デバイスなど）</summary>
    NotAFile,
}

/// <summary>プロジェクトファイルを開けない理由。</summary>
public sealed class ProjectFileException : Exception
{
    public ProjectFileException()
    {
    }

    public ProjectFileException(string message)
        : base(message)
    {
    }

    public ProjectFileException(string message, Exception innerException)
        : base(message, innerException)
    {
    }

    public ProjectFileException(ProjectFileFailure failure, int version = 0, Exception? innerException = null)
        : base(SourceText(failure), innerException)
    {
        Failure = failure;
        Version = version;
    }

    public ProjectFileFailure Failure { get; }

    /// <summary>NewerFormat のときの形式番号</summary>
    public int Version { get; }

    /// <summary>表示の原文（spec/SPEC-CORE.md §7.2。%lld には Version を入れる）。</summary>
    public static string SourceText(ProjectFileFailure failure) => failure switch
    {
        ProjectFileFailure.NewerFormat => "このプロジェクトは新しい版の Split で作られています (format %lld)。Split を更新してから開いてください。",
        ProjectFileFailure.TooLarge => "プロジェクトファイルが大きすぎます（32MB まで）。動画ではなく .splitproj を選んでください。",
        ProjectFileFailure.NotAFile => "プロジェクトとして開けるのは通常のファイルだけです（フォルダなどは開けません）。",
        _ => "プロジェクトファイルを読み取れません。壊れているか、Split のプロジェクトではありません。",
    };
}

/// <summary>
/// プロジェクトファイル（.splitproj）の中身（spec/SPEC-CORE.md §7）。形式 2 で書き、形式 1（旧 Python 版）も読む。
/// 元ファイルと保存先のパス（§7.3）はアプリ側で扱う。
/// </summary>
public sealed class ProjectFile
{
    public const int FormatVersion = 2;
    public const string FileExtension = "splitproj";
    public const int MaxFileSize = 32 << 20;

    /// <summary>時刻として受け付ける大きさ（±100 年）</summary>
    public static readonly MediaTime MaxTimeMagnitude = MediaTime.FromSeconds(100 * 365.25 * 86_400);

    public const int MaxSequence = 1_000_000_000;
    public const int MaxTextLength = 1000;
    public const int MaxTemplateLength = 1024;

    public EditState Edit { get; set; } = new();

    public MediaTime Position { get; set; }

    public ExportSettings Export { get; set; } = new();

    public bool SnapToKeyframes { get; set; } = true;

    public EditMode Mode { get; set; } = EditMode.SingleRange;

    public bool ShowWaveform { get; set; } = true;

    public bool Loop { get; set; }

    /// <summary>元ファイル（見つからないものも、見つからない場所のまま入る）</summary>
    public List<string> Sources { get; } = [];

    /// <summary>保存先のフォルダ（null なら元の動画と同じフォルダ）</summary>
    public string? OutputDirectory { get; set; }

    /// <summary>見つからない元ファイル。</summary>
    public IEnumerable<string> MissingSources(PathEnvironment environment)
    {
        ArgumentNullException.ThrowIfNull(environment);
        return Sources.Where(source => !environment.FileExists(source));
    }

    /// <summary>
    /// ファイルから読む。通常のファイルだけを読み（フォルダ・デバイスは <see cref="ProjectFileFailure.NotAFile"/>）、
    /// 32MB を超えれば <see cref="ProjectFileFailure.TooLarge"/>。リンクは指す先で判断する。
    /// </summary>
    public static ProjectFile Read(string path, PathEnvironment? environment = null)
    {
        ArgumentNullException.ThrowIfNull(path);
        if (!ProjectPaths.IsAcceptable(path) || Directory.Exists(path))
        {
            throw new ProjectFileException(ProjectFileFailure.NotAFile);
        }

        var info = new FileInfo(path);
        if (info.LinkTarget is not null && info.ResolveLinkTarget(returnFinalTarget: true) is FileInfo target)
        {
            info = target;
        }

        if (!info.Exists)
        {
            throw new FileNotFoundException(path);
        }

        if ((info.Attributes & (FileAttributes.Directory | FileAttributes.Device)) != 0)
        {
            throw new ProjectFileException(ProjectFileFailure.NotAFile);
        }

        if (info.Length > MaxFileSize)
        {
            throw new ProjectFileException(ProjectFileFailure.TooLarge);
        }

        return Decode(File.ReadAllBytes(info.FullName), Path.GetFullPath(path), environment ?? PathEnvironment.System);
    }

    /// <summary>JSON から読む（パスは解決しない）。読めなければ <see cref="ProjectFileException"/>。</summary>
    public static ProjectFile Decode(ReadOnlyMemory<byte> data) => Decode(data, null, PathEnvironment.System, resolvePaths: false);

    /// <summary>JSON から読み、元ファイルと保存先をプロジェクトの場所から解決する（§7.3）。</summary>
    public static ProjectFile Decode(ReadOnlyMemory<byte> data, string? projectPath, PathEnvironment environment) =>
        Decode(data, projectPath, environment, resolvePaths: true);

    private static ProjectFile Decode(ReadOnlyMemory<byte> data, string? projectPath, PathEnvironment environment, bool resolvePaths)
    {
        // メモ帳などで保存し直したファイルは先頭に BOM が付くことがある（Mac 版の JSONSerialization は読める）
        if (data.Span.StartsWith((ReadOnlySpan<byte>)[0xEF, 0xBB, 0xBF]))
        {
            data = data[3..];
        }

        JsonDocument document;
        try
        {
            document = JsonDocument.Parse(data);
        }
        catch (JsonException exception)
        {
            throw new ProjectFileException(ProjectFileFailure.Malformed, innerException: exception);
        }

        using (document)
        {
            JsonElement root = document.RootElement;
            if (root.ValueKind != JsonValueKind.Object)
            {
                throw new ProjectFileException(ProjectFileFailure.Malformed);
            }

            if (root.TryGetProperty("format", out JsonElement format))
            {
                int version = BoundedInt(format, 0, 10_000) ?? throw new ProjectFileException(ProjectFileFailure.Malformed);
                if (version > FormatVersion)
                {
                    throw new ProjectFileException(ProjectFileFailure.NewerFormat, version);
                }
            }

            ProjectFile file = Read(root);
            if (resolvePaths)
            {
                ReadPaths(file, root, projectPath is null ? null : Path.GetDirectoryName(projectPath), environment);
            }

            return file;
        }
    }

    private static void ReadPaths(ProjectFile file, JsonElement root, string? projectDirectory, PathEnvironment environment)
    {
        if (root.TryGetProperty("sources", out JsonElement sources) && sources.ValueKind == JsonValueKind.Array)
        {
            foreach (JsonElement entry in sources.EnumerateArray())
            {
                string? resolved = entry.ValueKind switch
                {
                    JsonValueKind.String => ProjectPaths.ResolveSource(entry.GetString(), entry.GetString(), projectDirectory, environment),
                    JsonValueKind.Object => ProjectPaths.ResolveSource(ReadString(entry, "path"), ReadString(entry, "relative"), projectDirectory, environment),
                    _ => null,
                };
                if (resolved is not null)
                {
                    file.Sources.Add(resolved);
                }
            }
        }

        file.OutputDirectory = ProjectPaths.ExistingOutputDirectory(ReadString(Child(root, "export"), "output_dir"), environment);
    }

    private static ProjectFile Read(JsonElement root)
    {
        var file = new ProjectFile();
        JsonElement edit = Child(root, "edit");
        var state = new EditState();
        if (edit.TryGetProperty("clips", out JsonElement clips) && clips.ValueKind == JsonValueKind.Array)
        {
            foreach (JsonElement raw in clips.EnumerateArray())
            {
                if (raw.ValueKind != JsonValueKind.Object || ReadTime(raw, "end_flicks", "end") is not MediaTime end)
                {
                    continue;
                }

                MediaTime start = ReadTime(raw, "start_flicks", "start") ?? MediaTime.Zero;
                Guid id = raw.TryGetProperty("id", out JsonElement rawId) && rawId.ValueKind == JsonValueKind.String
                    && Guid.TryParse(rawId.GetString(), out Guid parsed) ? parsed : Guid.NewGuid();
                bool enabled = !raw.TryGetProperty("enabled", out JsonElement rawEnabled) || rawEnabled.ValueKind != JsonValueKind.False;
                int seq = raw.TryGetProperty("seq", out JsonElement rawSeq) ? BoundedInt(rawSeq, 0, MaxSequence) ?? 0 : 0;
                state.Add(new Clip(id, new TimeRange(start, end), ReadText(raw, "name"), ReadText(raw, "note"), seq, enabled));
            }
        }

        state.InPoint = ReadTime(edit, "in_flicks", "in_point");
        state.OutPoint = ReadTime(edit, "out_flicks", "out_point");
        file.Edit = state;
        file.Position = ReadTime(edit, "position_flicks", "position") ?? MediaTime.Zero;

        JsonElement export = Child(root, "export");
        var settings = new ExportSettings
        {
            Container = ExportRawValues.Parse(ExportRawValues.Containers, ReadString(export, "container")) ?? Container.SameAsSource,
            AudioMode = ExportRawValues.Parse(ExportRawValues.AudioModes, ReadString(export, "audio_mode")) ?? AudioMode.Both,
            VideoPreset = ExportRawValues.Parse(ExportRawValues.VideoPresets, ReadString(export, "video_preset")) ?? VideoPreset.Original,
            CutAccuracy = ExportRawValues.Parse(ExportRawValues.CutAccuracies, ReadString(export, "cut_accuracy")) ?? CutAccuracy.RoundToKeyframe,
            Codec = ExportRawValues.Parse(ExportRawValues.Codecs, ReadString(export, "codec")) ?? VideoCodec.H264,
            StreamCopy = ReadBool(export, "stream_copy") ?? true,
            MergeClips = ReadBool(export, "merge_clips") ?? false,
        };
        string template = ReadString(export, "name_template") ?? "";
        settings.NameTemplate = template.Length == 0 || TextRules.GraphemeCount(template) > MaxTemplateLength
            ? Naming.NameTemplate.DefaultTemplate
            : template;
        if (export.TryGetProperty("crop", out JsonElement crop) && crop.ValueKind == JsonValueKind.Array && crop.GetArrayLength() == 4)
        {
            double[] values = [.. crop.EnumerateArray().Select(ReadDouble).OfType<double>()];
            if (values.Length == 4)
            {
                var ratio = new CropRatio(values[0], values[1], values[2], values[3]);
                settings.Crop = ratio.IsValid ? ratio : null;
            }
        }

        file.Export = settings;
        file.SnapToKeyframes = ReadBool(export, "snap_keyframes") ?? true;

        JsonElement view = Child(root, "view");
        file.Mode = ExportRawValues.Parse(ExportRawValues.Modes, ReadString(view, "mode"))
            ?? (state.Count > 0 ? EditMode.Batch : EditMode.SingleRange);
        file.ShowWaveform = ReadBool(view, "show_waveform") ?? true;
        file.Loop = ReadBool(view, "loop") ?? false;
        return file;
    }

    /// <summary>子のオブジェクト（オブジェクトでなければ空のオブジェクトとして扱う）。</summary>
    private static JsonElement Child(JsonElement parent, string name) =>
        parent.TryGetProperty(name, out JsonElement value) && value.ValueKind == JsonValueKind.Object ? value : EmptyObject;

    private static readonly JsonElement EmptyObject = JsonDocument.Parse("{}").RootElement.Clone();

    /// <summary>
    /// 時刻。flicks（数）を優先し、絶対値が 100 年以下なら整数部をそのまま使う。そうでなければ秒（数か文字列）を使う。
    /// 真偽値・範囲外・NaN は時刻として読まない。
    /// </summary>
    private static MediaTime? ReadTime(JsonElement parent, string flicksKey, string secondsKey)
    {
        if (parent.TryGetProperty(flicksKey, out JsonElement flicks) && flicks.ValueKind == JsonValueKind.Number)
        {
            double approximate = flicks.GetDouble();
            if (double.IsFinite(approximate) && Math.Abs(approximate) <= MaxTimeMagnitude.Flicks)
            {
                return new MediaTime(flicks.TryGetInt64(out long exact) ? exact : (long)Math.Truncate(approximate));
            }
        }

        if (parent.TryGetProperty(secondsKey, out JsonElement seconds) && ReadDouble(seconds) is double value
            && double.IsFinite(value) && Math.Abs(value) <= MaxTimeMagnitude.Seconds)
        {
            return MediaTime.FromSeconds(value);
        }

        return null;
    }

    /// <summary>数、または数の文字列（前後に空白の無いもの）。</summary>
    private static double? ReadDouble(JsonElement value) => value.ValueKind switch
    {
        JsonValueKind.Number => value.GetDouble(),
        JsonValueKind.String when value.GetString() is string text && text.Length > 0 && text == text.Trim()
            && double.TryParse(text, NumberStyles.Float, CultureInfo.InvariantCulture, out double parsed) => parsed,
        _ => null,
    };

    /// <summary>範囲内の整数だけ（数、または符号と ASCII の数字だけの文字列）。巨大な数・小数・真偽値は null。</summary>
    private static int? BoundedInt(JsonElement value, int low, int high)
    {
        if (value.ValueKind == JsonValueKind.Number)
        {
            double approximate = value.GetDouble();
            if (!double.IsFinite(approximate) || approximate != Math.Round(approximate) || approximate < low || approximate > high)
            {
                return null;
            }

            return (int)approximate;
        }

        if (value.ValueKind == JsonValueKind.String)
        {
            string text = TextRules.TrimWhitespace(value.GetString() ?? "");
            string digits = text.StartsWith('+') || text.StartsWith('-') ? text[1..] : text;
            if (TextRules.IsAsciiDigits(digits) && long.TryParse(text, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out long number)
                && number >= low && number <= high)
            {
                return (int)number;
            }
        }

        return null;
    }

    private static string? ReadString(JsonElement parent, string name) =>
        parent.TryGetProperty(name, out JsonElement value) && value.ValueKind == JsonValueKind.String ? value.GetString() : null;

    private static bool? ReadBool(JsonElement parent, string name) =>
        parent.TryGetProperty(name, out JsonElement value) && value.ValueKind is JsonValueKind.True or JsonValueKind.False
            ? value.GetBoolean()
            : null;

    /// <summary>名前・メモ。文字列でなければ空、1000 書記素を超えれば切る。</summary>
    private static string ReadText(JsonElement parent, string name) =>
        ReadString(parent, name) is string text ? TextRules.PrefixGraphemes(text, MaxTextLength) : "";
}
