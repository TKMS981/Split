using System.Text.Json;
using Split.Core.Editing;
using Split.Core.Export;
using Split.Core.Naming;
using Split.Core.Projects;
using Split.Core.Time;

namespace Split.Core.Tests;

/// <summary>
/// 共通仕様のベクタ（リポジトリの spec/vectors/*.json）を 1 件ずつ確かめる。Mac 版（SplitMac の SpecVectorTests）も
/// 同じファイルを読むので、ここが通れば両方の版が同じ結果を出す。形式は spec/SPEC-CORE.md §10。
/// </summary>
public sealed class SpecVectorTests
{
    private static readonly Dictionary<string, JsonElement[]> Loaded = [];
    private static readonly Lock Gate = new();

    private static JsonElement[] Load(string file)
    {
        lock (Gate)
        {
            if (!Loaded.TryGetValue(file, out JsonElement[]? cases))
            {
                using FileStream stream = File.OpenRead(Path.Combine(AppContext.BaseDirectory, "vectors", file));
                using JsonDocument document = JsonDocument.Parse(stream);
                Assert.Equal(1, document.RootElement.GetProperty("schema").GetInt32());
                cases = [.. document.RootElement.GetProperty("cases").EnumerateArray().Select(c => c.Clone())];
                Loaded[file] = cases;
            }

            return cases;
        }
    }

    public static TheoryData<string, int> Cases(string file)
    {
        var data = new TheoryData<string, int>();
        for (int index = 0; index < Load(file).Length; index++)
        {
            data.Add(file, index);
        }

        return data;
    }

    [Fact]
    public void Vector_count_matches_the_spec()
    {
        string[] files = ["mediatime.json", "framerate.json", "timecode.json", "filename.json", "nametemplate.json", "cut.json",
                          "snapping.json", "clamp.json", "timeline.json", "export.json", "project.json"];
        Assert.Equal(384, files.Sum(file => Load(file).Length));
    }

    // MARK: 値の取り出し

    private static JsonElement Get(JsonElement item, string name) => item.GetProperty(name);

    private static bool Has(JsonElement item, string name) =>
        item.TryGetProperty(name, out JsonElement value) && value.ValueKind != JsonValueKind.Null;

    private static long Long(JsonElement item, string name) => Get(item, name).GetInt64();

    private static MediaTime Time(JsonElement item, string name) => new(Long(item, name));

    private static MediaTime? OptionalTime(JsonElement item, string name) => Has(item, name) ? Time(item, name) : null;

    private static MediaTime[] Times(JsonElement value) => [.. value.EnumerateArray().Select(v => new MediaTime(v.GetInt64()))];

    private static string Text(JsonElement item, string name) => Get(item, name).GetString() ?? "";

    private static TimeRange Range(JsonElement pair)
    {
        MediaTime[] values = Times(pair);
        return new TimeRange(values[0], values[1]);
    }

    // MARK: 列挙値のコード（SPEC-CORE.md §7.4）

    private static readonly Dictionary<string, Container> Containers = new()
    {
        ["same_as_source"] = Container.SameAsSource, ["mp4"] = Container.Mp4, ["mov"] = Container.Mov,
        ["mkv"] = Container.Mkv, ["webm"] = Container.Webm,
    };

    private static readonly Dictionary<string, AudioMode> AudioModes = new()
    {
        ["both"] = AudioMode.Both, ["video_only"] = AudioMode.VideoOnly, ["audio_mp3"] = AudioMode.AudioMp3,
        ["audio_aac"] = AudioMode.AudioAac, ["audio_wav"] = AudioMode.AudioWav,
    };

    private static readonly Dictionary<string, VideoPreset> VideoPresets = new()
    {
        ["original"] = VideoPreset.Original, ["p720"] = VideoPreset.P720, ["p480"] = VideoPreset.P480, ["gif"] = VideoPreset.Gif,
    };

    private static readonly Dictionary<string, CutAccuracy> CutAccuracies = new()
    {
        ["round_to_keyframe"] = CutAccuracy.RoundToKeyframe, ["exact"] = CutAccuracy.Exact,
    };

    private static readonly Dictionary<string, VideoCodec> Codecs = new() { ["h264"] = VideoCodec.H264, ["hevc"] = VideoCodec.Hevc };

    private static readonly Dictionary<string, EditMode> Modes = new() { ["single"] = EditMode.SingleRange, ["batch"] = EditMode.Batch };

    private static readonly Dictionary<string, ReencodeReason> Reasons = new()
    {
        ["wav_conversion"] = ReencodeReason.WavConversion, ["audio_conversion"] = ReencodeReason.AudioConversion,
        ["gif_conversion"] = ReencodeReason.GifConversion, ["resolution_change"] = ReencodeReason.ResolutionChange,
        ["crop"] = ReencodeReason.Crop, ["stream_copy_off"] = ReencodeReason.StreamCopyOff,
        ["container_incompatible"] = ReencodeReason.ContainerIncompatible, ["no_keyframe_info"] = ReencodeReason.NoKeyframeInfo,
        ["start_off_keyframe"] = ReencodeReason.StartOffKeyframe,
    };

    private static string Code<T>(Dictionary<string, T> table, T value) where T : struct, Enum =>
        table.First(pair => EqualityComparer<T>.Default.Equals(pair.Value, value)).Key;

    private static ExportSettings Settings(JsonElement value)
    {
        var settings = new ExportSettings();
        if (value.TryGetProperty("container", out JsonElement container)) { settings.Container = Containers[container.GetString()!]; }
        if (value.TryGetProperty("audio_mode", out JsonElement audio)) { settings.AudioMode = AudioModes[audio.GetString()!]; }
        if (value.TryGetProperty("video_preset", out JsonElement preset)) { settings.VideoPreset = VideoPresets[preset.GetString()!]; }
        if (value.TryGetProperty("cut_accuracy", out JsonElement accuracy)) { settings.CutAccuracy = CutAccuracies[accuracy.GetString()!]; }
        if (value.TryGetProperty("stream_copy", out JsonElement copy)) { settings.StreamCopy = copy.GetBoolean(); }
        if (value.TryGetProperty("crop", out JsonElement crop))
        {
            double[] v = [.. crop.EnumerateArray().Select(x => x.GetDouble())];
            settings.Crop = new CropRatio(v[0], v[1], v[2], v[3]);
        }

        return settings;
    }

    private static string Describe(ExportMethod method) => method.Kind switch
    {
        ExportMethodKind.PassthroughExact => "passthrough_exact",
        ExportMethodKind.PassthroughRounded => $"passthrough_rounded shift={method.Shift.Flicks}",
        _ => $"reencode reason={Code(Reasons, method.Reason!.Value)}",
    };

    private static string DescribeExpected(JsonElement expected)
    {
        string method = Text(expected, "method");
        return method switch
        {
            "passthrough_rounded" => $"passthrough_rounded shift={Long(expected, "shift")}",
            "reencode" => $"reencode reason={Text(expected, "reason")}",
            _ => method,
        };
    }

    // MARK: 各ファイル

    [Theory]
    [MemberData(nameof(Cases), "mediatime.json")]
    public void MediaTime_conversions_and_arithmetic(string file, int index)
    {
        JsonElement item = Load(file)[index];
        MediaTime a = Has(item, "a") ? Time(item, "a") : MediaTime.Zero;
        long actual = Text(item, "op") switch
        {
            "from_seconds" => MediaTime.FromSeconds(Get(item, "seconds").GetDouble()).Flicks,
            "from_value" => MediaTime.FromValue(Long(item, "value"), (int)Long(item, "timescale")).Flicks,
            "to_value" => Time(item, "flicks").ToValue((int)Long(item, "timescale")),
            "add" => (a + Time(item, "b")).Flicks,
            "sub" => (a - Time(item, "b")).Flicks,
            "neg" => (-a).Flicks,
            "mul" => (a * Long(item, "b")).Flicks,
            "div" => (a / Long(item, "b")).Flicks,
            "milliseconds" => MediaTime.FromMilliseconds(Long(item, "value")).Flicks,
            "microseconds" => MediaTime.FromMicroseconds(Long(item, "value")).Flicks,
            string op => throw new InvalidOperationException($"知らない op {op}"),
        };
        Assert.Equal(Long(item, "expected"), actual);
    }

    [Theory]
    [MemberData(nameof(Cases), "framerate.json")]
    public void FrameRate_recovery_and_frame_math(string file, int index)
    {
        JsonElement item = Load(file)[index];
        FrameRate rate = Has(item, "rate")
            ? new FrameRate(Get(item, "rate")[0].GetInt64(), Get(item, "rate")[1].GetInt64())
            : new FrameRate(30, 1);
        switch (Text(item, "op"))
        {
            case "approximately":
                FrameRate? found = FrameRate.Approximately(Get(item, "fps").GetDouble());
                long[]? expected = Has(item, "expected") ? [.. Get(item, "expected").EnumerateArray().Select(v => v.GetInt64())] : null;
                Assert.Equal(expected, found is { } value ? [value.Numerator, value.Denominator] : null);
                break;
            case "frame_duration":
                Assert.Equal(Long(item, "expected"), rate.FrameDuration.Flicks);
                break;
            case "frame_index":
                Assert.Equal(Long(item, "expected"), rate.FrameIndex(Time(item, "time")));
                break;
            case "time_of_frame":
                Assert.Equal(Long(item, "expected"), rate.TimeOfFrame(Long(item, "index")).Flicks);
                break;
            default:
                Assert.Fail($"知らない op {Text(item, "op")}");
                break;
        }
    }

    [Theory]
    [MemberData(nameof(Cases), "timecode.json")]
    public void Timecode_format_and_parse(string file, int index)
    {
        JsonElement item = Load(file)[index];
        switch (Text(item, "op"))
        {
            case "format":
                bool withMilliseconds = !item.TryGetProperty("with_ms", out JsonElement flag) || flag.GetBoolean();
                Assert.Equal(Text(item, "expected"), Timecode.Format(Time(item, "flicks"), withMilliseconds));
                break;
            case "format_seconds":
                // NaN は JSON に書けないので seconds が無い（note に書いてある）
                double seconds = Has(item, "seconds") ? Get(item, "seconds").GetDouble() : double.NaN;
                Assert.Equal(Text(item, "expected"), Timecode.FormatSeconds(seconds));
                break;
            case "format_duration":
                Assert.Equal(Text(item, "expected"), Timecode.FormatDuration(Time(item, "flicks")));
                break;
            case "for_filename":
                Assert.Equal(Text(item, "expected"), Timecode.ForFilename(Time(item, "flicks")));
                break;
            case "parse":
                Assert.Equal(OptionalTime(item, "expected"), Timecode.Parse(Text(item, "text")));
                break;
            case "parse_error":
                string code = Timecode.ParseError(Text(item, "text")) switch
                {
                    TimecodeError.None => "none",
                    TimecodeError.TooLong => "too_long",
                    _ => "invalid",
                };
                Assert.Equal(Text(item, "expected"), code);
                break;
            default:
                Assert.Fail($"知らない op {Text(item, "op")}");
                break;
        }
    }

    [Theory]
    [MemberData(nameof(Cases), "filename.json")]
    public void File_names_collisions_and_numbering(string file, int index)
    {
        JsonElement item = Load(file)[index];
        switch (Text(item, "op"))
        {
            case "sanitize":
                // 正規化（NFC）まで一致すること（C# の文字列比較は序数なので、そのまま比べればよい）
                Assert.Equal(Text(item, "expected"), FileNameSanitizer.Sanitize(Text(item, "name"), Text(item, "fallback")));
                break;
            case "collision_equal":
                bool equal = FileNaming.CollisionKey(Text(item, "a")) == FileNaming.CollisionKey(Text(item, "b"));
                Assert.Equal(Get(item, "expected").GetBoolean(), equal);
                break;
            case "unique":
                string[] taken = [.. Get(item, "taken").EnumerateArray().Select(v => v.GetString()!)];
                var existing = Get(item, "existing").EnumerateArray().Select(v => v.GetString()!).ToHashSet(StringComparer.Ordinal);
                string path = Text(item, "directory") + "/" + Text(item, "filename");
                Assert.Equal(Text(item, "expected"), FileNaming.UniquePath(path, taken, existing.Contains));
                break;
            default:
                Assert.Fail($"知らない op {Text(item, "op")}");
                break;
        }
    }

    [Theory]
    [MemberData(nameof(Cases), "nametemplate.json")]
    public void Name_templates(string file, int index)
    {
        JsonElement item = Load(file)[index];
        string template = Text(item, "template");
        switch (Text(item, "op"))
        {
            case "expand":
                var context = new Dictionary<string, TemplateValue>(StringComparer.Ordinal);
                foreach (JsonProperty property in Get(item, "context").EnumerateObject())
                {
                    context[property.Name] = property.Value.ValueKind == JsonValueKind.String
                        ? TemplateValue.Of(property.Value.GetString()!)
                        : TemplateValue.Of(property.Value.GetInt32());
                }

                TemplateResult result = NameTemplate.Expand(template, context);
                JsonElement expected = Get(item, "expected");
                if (expected.TryGetProperty("ok", out JsonElement ok))
                {
                    Assert.Equal(TemplateError.None, result.Error);
                    Assert.Equal(ok.GetString(), result.Text);
                }
                else
                {
                    string code = result.Error switch
                    {
                        TemplateError.UnknownVariable => "unknown_variable",
                        TemplateError.InvalidFormat => "invalid_format",
                        _ => "none",
                    };
                    Assert.Equal(Text(expected, "error"), code);
                    if (code == "unknown_variable")
                    {
                        Assert.Equal(Text(expected, "name"), result.VariableName);
                    }
                }

                break;
            case "render":
                var clip = new Clip(new TimeRange(Time(item, "start"), Time(item, "end")), Text(item, "name"), Text(item, "note"));
                Assert.Equal(Text(item, "expected"), NameTemplate.Render(template, Text(item, "stem"), Get(item, "index").GetInt32(), clip));
                break;
            case "validation_error":
                TemplateValidation validation = NameTemplate.Validate(template);
                string actual = validation.Error switch
                {
                    TemplateError.None => "none",
                    TemplateError.EmptyName => "empty_name",
                    TemplateError.InvalidFormat => "invalid_format",
                    _ => "unknown_variable:" + validation.VariableName,
                };
                Assert.Equal(Text(item, "expected"), actual);
                break;
            case "output_filename":
                var named = new Clip(new TimeRange(Time(item, "start"), Time(item, "end")), Text(item, "clip_name"));
                Assert.Equal(Text(item, "expected"),
                    NameTemplate.OutputFilename(named, Text(item, "stem"), Get(item, "index").GetInt32(), Text(item, "ext"), template));
                break;
            default:
                Assert.Fail($"知らない op {Text(item, "op")}");
                break;
        }
    }

    [Theory]
    [MemberData(nameof(Cases), "cut.json")]
    public void Cut_planning_and_applying(string file, int index)
    {
        JsonElement item = Load(file)[index];
        TimeRange region = Range(Get(item, "region"));
        if (item.TryGetProperty("sequence", out JsonElement sequence))
        {
            // 連続カット（同じ状態に続けて切る）
            var state = new EditState();
            foreach (JsonElement step in sequence.EnumerateArray())
            {
                CutPlan plan = CutPlanner.Plan(state.Clips, Time(step, "at"), region) ?? throw new InvalidOperationException("切れるはず");
                state.ApplyCut(plan);
                string[] expectedRanges = [.. Get(step, "ranges_after").EnumerateArray().Select(r => $"{r[0].GetInt64()}-{r[1].GetInt64()}")];
                Assert.Equal(expectedRanges, state.Clips.Select(c => $"{c.Start.Flicks}-{c.End.Flicks}"));
            }

            return;
        }

        var ids = new Dictionary<Guid, string>();
        var clips = new List<Clip>();
        foreach (JsonElement raw in Get(item, "clips").EnumerateArray())
        {
            var clip = new Clip(new TimeRange(Time(raw, "start"), Time(raw, "end")));
            ids[clip.Id] = Text(raw, "id");
            clips.Add(clip);
        }

        CutSnapper? snapper = Snapping.CutSnapper(Times(Get(item, "keyframes")), Get(item, "snap").GetBoolean());
        CutPlan? found = CutPlanner.Plan(clips, Time(item, "at"), region, snapper);
        if (!Has(item, "expected"))
        {
            Assert.Null(found);
            return;
        }

        JsonElement expected = Get(item, "expected");
        Assert.NotNull(found);
        Assert.Equal(Time(expected, "at"), found.At);
        Assert.Equal(Time(expected, "low"), found.Low);
        Assert.Equal(Time(expected, "high"), found.High);
        Assert.Equal(Get(expected, "targets").EnumerateArray().Select(v => v.GetString()), found.Targets.Select(id => ids[id]));
        Assert.Equal(Has(expected, "base") ? Range(Get(expected, "base")) : null, found.Base);

        var applied = new EditState(clips);
        applied.ApplyCut(found);
        string[] after = [.. Get(expected, "clips_after").EnumerateArray()
            .Select(c => $"{Long(c, "start")}-{Long(c, "end")}-{(Has(c, "from") ? Text(c, "from") : "new")}")];
        Assert.Equal(after, applied.Clips.Select(c => $"{c.Start.Flicks}-{c.End.Flicks}-{ids.GetValueOrDefault(c.Id, "new")}"));
    }

    [Theory]
    [MemberData(nameof(Cases), "snapping.json")]
    public void Nearest_keyframe(string file, int index)
    {
        JsonElement item = Load(file)[index];
        MediaTime? found = Snapping.NearestKeyframe(Times(Get(item, "keyframes")), Time(item, "time"),
            OptionalTime(item, "tolerance"), OptionalTime(item, "low"), OptionalTime(item, "high"));
        Assert.Equal(OptionalTime(item, "expected"), found);
    }

    [Theory]
    [MemberData(nameof(Cases), "clamp.json")]
    public void Clamping_loaded_projects(string file, int index)
    {
        JsonElement item = Load(file)[index];
        var state = new EditState();
        foreach (JsonElement pair in Get(item, "clips").EnumerateArray())
        {
            state.Add(Range(pair));
        }

        state.InPoint = OptionalTime(item, "in_point");
        state.OutPoint = OptionalTime(item, "out_point");
        (int removed, int trimmed) = state.Clamp(Time(item, "duration"));
        JsonElement expected = Get(item, "expected");
        Assert.Equal(Get(expected, "removed").GetInt32(), removed);
        Assert.Equal(Get(expected, "trimmed").GetInt32(), trimmed);
        Assert.Equal(Get(expected, "clips").EnumerateArray().Select(Range), state.Clips.Select(c => c.Range));
        Assert.Equal(OptionalTime(expected, "in_point"), state.InPoint);
        Assert.Equal(OptionalTime(expected, "out_point"), state.OutPoint);
    }

    [Theory]
    [MemberData(nameof(Cases), "timeline.json")]
    public void Timeline_mapping(string file, int index)
    {
        JsonElement item = Load(file)[index];
        MediaTime[] durations = Times(Get(item, "durations"));
        Guid[] ids = [.. durations.Select(_ => Guid.NewGuid())];
        var timeline = new Timeline(ids.Zip(durations));
        IReadOnlyList<SourceRange> ranges = timeline.SourceRanges(new TimeRange(Time(item, "start"), Time(item, "end")));
        string[] expected = [.. Get(item, "expected").EnumerateArray()
            .Select(r => $"{Long(r, "part")}:{Long(r, "start")}-{Long(r, "end")}@{Long(r, "timeline_start")}")];
        Assert.Equal(expected, ranges.Select(r =>
            $"{Array.IndexOf(ids, r.AssetId)}:{r.Range.Start.Flicks}-{r.Range.End.Flicks}@{r.TimelineStart.Flicks}"));
    }

    [Theory]
    [MemberData(nameof(Cases), "export.json")]
    public void Export_decisions(string file, int index)
    {
        JsonElement item = Load(file)[index];
        ExportSettings settings = item.TryGetProperty("settings", out JsonElement raw) ? Settings(raw) : new ExportSettings();
        // capability が文字列なら「無劣化コピーできない」。理由はメディア層の文言の代わりに既定（コンテナ非互換）
        PassthroughCapability capability = Has(item, "capability") ? PassthroughCapability.Unsupported() : PassthroughCapability.Supported;
        switch (Text(item, "op"))
        {
            case "segment":
            {
                var source = new SourceRange(Guid.NewGuid(), new TimeRange(Time(item, "start"), Time(item, "end")), MediaTime.Zero);
                SegmentDecision decision = ExportStrategy.Decide(source, Times(Get(item, "keyframes")), settings, capability);
                JsonElement expected = Get(item, "expected");
                Assert.Equal(DescribeExpected(expected), Describe(decision.Method));
                Assert.Equal(new TimeRange(Time(expected, "start"), Time(expected, "end")), decision.ActualRange);
                break;
            }

            case "output":
            {
                var keyframes = new Dictionary<Guid, MediaTime[]>();
                var segments = new List<SourceRange>();
                foreach (JsonElement segment in Get(item, "segments").EnumerateArray())
                {
                    var id = Guid.NewGuid();
                    keyframes[id] = Times(Get(segment, "keyframes"));
                    segments.Add(new SourceRange(id, new TimeRange(Time(segment, "start"), Time(segment, "end")), MediaTime.Zero));
                }

                OutputDecision decision = ExportStrategy.Decide(segments, id => keyframes[id], settings, capability);
                JsonElement expected = Get(item, "expected");
                Assert.Equal(DescribeExpected(expected), Describe(decision.Method));
                Assert.Equal(Get(expected, "segments").EnumerateArray().Select(s => new TimeRange(Time(s, "start"), Time(s, "end"))),
                    decision.Segments.Select(s => s.ActualRange));
                break;
            }

            case "pixel_rect":
            {
                double[] crop = [.. Get(item, "crop").EnumerateArray().Select(v => v.GetDouble())];
                PixelRect? rect = new CropRatio(crop[0], crop[1], crop[2], crop[3])
                    .ToPixelRect(Get(item, "width").GetInt32(), Get(item, "height").GetInt32());
                PixelRect? expected = Has(item, "expected")
                    ? new PixelRect(Get(item, "expected").GetProperty("x").GetInt32(), Get(item, "expected").GetProperty("y").GetInt32(),
                        Get(item, "expected").GetProperty("width").GetInt32(), Get(item, "expected").GetProperty("height").GetInt32())
                    : null;
                Assert.Equal(expected, rect);
                break;
            }

            case "output_extension":
                Assert.Equal(Text(item, "expected"), settings.OutputExtension(Text(item, "source_extension")));
                break;
            default:
                Assert.Fail($"知らない op {Text(item, "op")}");
                break;
        }
    }

    [Theory]
    [MemberData(nameof(Cases), "project.json")]
    public void Project_files(string file, int index)
    {
        JsonElement item = Load(file)[index];
        byte[] data = JsonSerializer.SerializeToUtf8Bytes(Get(item, "json"));
        JsonElement expected = Get(item, "expected");
        ProjectFile project;
        try
        {
            project = ProjectFile.Decode(data);
        }
        catch (ProjectFileException failure)
        {
            string code = failure.Failure switch
            {
                ProjectFileFailure.NewerFormat => $"newer_format:{failure.Version}",
                ProjectFileFailure.TooLarge => "too_large",
                ProjectFileFailure.NotAFile => "not_a_file",
                _ => "malformed",
            };
            Assert.Equal(expected.TryGetProperty("error", out JsonElement error) ? error.GetString() : "(成功するはず)", code);
            return;
        }

        Assert.True(expected.TryGetProperty("ok", out JsonElement ok), $"誤りになるはず: {expected}");
        string[] clips = [.. Get(ok, "clips").EnumerateArray().Select(c =>
            $"{Long(c, "start")}-{Long(c, "end")}|{Text(c, "name")}|{Text(c, "note")}|{Long(c, "seq")}|{Get(c, "enabled").GetBoolean()}")];
        Assert.Equal(clips, project.Edit.Clips.Select(c => $"{c.Start.Flicks}-{c.End.Flicks}|{c.Name}|{c.Note}|{c.Seq}|{c.Enabled}"));
        Assert.Equal(OptionalTime(ok, "in_point"), project.Edit.InPoint);
        Assert.Equal(OptionalTime(ok, "out_point"), project.Edit.OutPoint);
        Assert.Equal(Time(ok, "position"), project.Position);
        JsonElement export = Get(ok, "export");
        Assert.Equal(Text(export, "container"), Code(Containers, project.Export.Container));
        Assert.Equal(Text(export, "audio_mode"), Code(AudioModes, project.Export.AudioMode));
        Assert.Equal(Text(export, "video_preset"), Code(VideoPresets, project.Export.VideoPreset));
        Assert.Equal(Text(export, "cut_accuracy"), Code(CutAccuracies, project.Export.CutAccuracy));
        Assert.Equal(Text(export, "codec"), Code(Codecs, project.Export.Codec));
        Assert.Equal(Get(export, "stream_copy").GetBoolean(), project.Export.StreamCopy);
        Assert.Equal(Get(export, "merge_clips").GetBoolean(), project.Export.MergeClips);
        Assert.Equal(Text(export, "name_template"), project.Export.NameTemplate);
        CropRatio? crop = Has(export, "crop")
            ? new CropRatio(Get(export, "crop")[0].GetDouble(), Get(export, "crop")[1].GetDouble(),
                Get(export, "crop")[2].GetDouble(), Get(export, "crop")[3].GetDouble())
            : null;
        Assert.Equal(crop, project.Export.Crop);
        Assert.Equal(Get(ok, "snap_keyframes").GetBoolean(), project.SnapToKeyframes);
        Assert.Equal(Text(ok, "mode"), Code(Modes, project.Mode));
        Assert.Equal(Get(ok, "show_waveform").GetBoolean(), project.ShowWaveform);
        Assert.Equal(Get(ok, "loop").GetBoolean(), project.Loop);
    }
}
