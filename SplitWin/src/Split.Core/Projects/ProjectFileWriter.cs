using System.Globalization;
using System.Text.Json;
using Split.Core.Editing;
using Split.Core.Export;
using Split.Core.Time;

namespace Split.Core.Projects;

/// <summary>
/// プロジェクトファイルを形式 2 で書く（spec/SPEC-CORE.md §7.1。Mac 版と同じ形）。キーは辞書順、秒は小数 4 桁で併記し、
/// 読むときは flicks を優先する。`relative` は `/` 区切り。上書きの設定とエンコーダーの選択は書かない。
/// </summary>
public static class ProjectFileWriter
{
    private static readonly JsonWriterOptions WriterOptions = new() { Indented = true };

    public static byte[] Encode(ProjectFile file, string? projectPath, string appVersion, DateTimeOffset now)
    {
        ArgumentNullException.ThrowIfNull(file);
        string? projectDirectory = projectPath is null ? null : Path.GetDirectoryName(Path.GetFullPath(projectPath));
        using var stream = new MemoryStream();
        using (var writer = new Utf8JsonWriter(stream, WriterOptions))
        {
            writer.WriteStartObject();
            writer.WriteString("app", "Split");
            writer.WriteString("app_version", appVersion);

            writer.WriteStartObject("edit");
            writer.WriteStartArray("clips");
            foreach (Clip clip in file.Edit.Clips)
            {
                writer.WriteStartObject();
                writer.WriteBoolean("enabled", clip.Enabled);
                writer.WriteNumber("end", Round4(clip.End));
                writer.WriteNumber("end_flicks", clip.End.Flicks);
                writer.WriteString("id", clip.Id.ToString("D").ToUpperInvariant());
                writer.WriteString("name", clip.Name);
                writer.WriteString("note", clip.Note);
                writer.WriteNumber("seq", clip.Seq);
                writer.WriteNumber("start", Round4(clip.Start));
                writer.WriteNumber("start_flicks", clip.Start.Flicks);
                writer.WriteEndObject();
            }

            writer.WriteEndArray();
            if (file.Edit.InPoint is MediaTime inPoint)
            {
                writer.WriteNumber("in_flicks", inPoint.Flicks);
                writer.WriteNumber("in_point", Round4(inPoint));
            }
            else
            {
                writer.WriteNull("in_point");
            }

            if (file.Edit.OutPoint is MediaTime outPoint)
            {
                writer.WriteNumber("out_flicks", outPoint.Flicks);
                writer.WriteNumber("out_point", Round4(outPoint));
            }
            else
            {
                writer.WriteNull("out_point");
            }

            writer.WriteNumber("position", Round4(file.Position));
            writer.WriteNumber("position_flicks", file.Position.Flicks);
            writer.WriteEndObject();

            ExportSettings export = file.Export;
            writer.WriteStartObject("export");
            writer.WriteString("audio_mode", ExportRawValues.AudioModes[export.AudioMode]);
            writer.WriteString("codec", ExportRawValues.Codecs[export.Codec]);
            writer.WriteString("container", ExportRawValues.Containers[export.Container]);
            if (export.Crop is CropRatio crop)
            {
                writer.WriteStartArray("crop");
                writer.WriteNumberValue(crop.X);
                writer.WriteNumberValue(crop.Y);
                writer.WriteNumberValue(crop.Width);
                writer.WriteNumberValue(crop.Height);
                writer.WriteEndArray();
            }
            else
            {
                writer.WriteNull("crop");
            }

            writer.WriteString("cut_accuracy", ExportRawValues.CutAccuracies[export.CutAccuracy]);
            writer.WriteBoolean("merge_clips", export.MergeClips);
            writer.WriteString("name_template", export.NameTemplate);
            writer.WriteString("output_dir", file.OutputDirectory ?? "");
            writer.WriteBoolean("snap_keyframes", file.SnapToKeyframes);
            writer.WriteBoolean("stream_copy", export.StreamCopy);
            writer.WriteString("video_preset", ExportRawValues.VideoPresets[export.VideoPreset]);
            writer.WriteEndObject();

            writer.WriteNumber("format", ProjectFile.FormatVersion);
            writer.WriteString("saved_at", now.ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss'Z'", CultureInfo.InvariantCulture));

            writer.WriteStartArray("sources");
            foreach (string source in file.Sources)
            {
                writer.WriteStartObject();
                writer.WriteString("path", source);
                if (projectDirectory is not null && ProjectPaths.IsWindowsAbsolute(source)
                    && ProjectPaths.RelativePath(source, projectDirectory) is string relative)
                {
                    writer.WriteString("relative", relative);
                }

                writer.WriteEndObject();
            }

            writer.WriteEndArray();

            writer.WriteStartObject("view");
            writer.WriteBoolean("loop", file.Loop);
            writer.WriteString("mode", ExportRawValues.Modes[file.Mode]);
            writer.WriteBoolean("show_waveform", file.ShowWaveform);
            writer.WriteEndObject();
            writer.WriteEndObject();
        }

        return stream.ToArray();
    }

    /// <summary>一時ファイルへ書いてから置き換える（書きかけのプロジェクトを残さない）。</summary>
    public static void Write(ProjectFile file, string path, string appVersion)
    {
        ArgumentNullException.ThrowIfNull(path);
        string full = Path.GetFullPath(path);
        byte[] data = Encode(file, full, appVersion, DateTimeOffset.Now);
        string temporary = full + ".tmp-" + Guid.NewGuid().ToString("N")[..8];
        try
        {
            File.WriteAllBytes(temporary, data);
            File.Move(temporary, full, overwrite: true);
        }
        finally
        {
            if (File.Exists(temporary))
            {
                File.Delete(temporary);
            }
        }
    }

    private static double Round4(MediaTime time) => Math.Round(time.Seconds * 10_000, MidpointRounding.AwayFromZero) / 10_000;
}
