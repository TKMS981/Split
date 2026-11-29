namespace Split.Core.Export;

// 保存する値はすべて日本語の原文（spec/SPEC-CORE.md §7.4）。対応は ExportRawValues にある。

public enum Container { SameAsSource, Mp4, Mov, Mkv, Webm }

public enum AudioMode { Both, VideoOnly, AudioMp3, AudioAac, AudioWav }

public enum VideoPreset { Original, P720, P480, Gif }

public enum CutAccuracy
{
    /// <summary>キーフレームに丸めて無劣化</summary>
    RoundToKeyframe,

    /// <summary>正確さ優先（必要なら再エンコード）</summary>
    Exact,
}

public enum VideoCodec { H264, Hevc }

public enum EncoderPreference { Hardware, Software }

/// <summary>割合（0〜1）で持つ切り抜き範囲。解像度に依存しない。</summary>
public readonly record struct CropRatio(double X, double Y, double Width, double Height)
{
    /// <summary>
    /// 実ピクセルの矩形（位置と大きさを偶数に丸めて枠内へ収める）。全面・幅か高さが 0 以下なら null
    /// （spec/SPEC-CORE.md §6.5）。
    /// </summary>
    public PixelRect? ToPixelRect(int frameWidth, int frameHeight)
    {
        if (frameWidth <= 0 || frameHeight <= 0)
        {
            return null;
        }

        static int Even(double value) => (int)Math.Round(value, MidpointRounding.AwayFromZero) / 2 * 2;
        int x = Math.Max(0, Math.Min(Even(X * frameWidth), Math.Max(0, frameWidth - 2)));
        int y = Math.Max(0, Math.Min(Even(Y * frameHeight), Math.Max(0, frameHeight - 2)));
        int width = Math.Max(2, Math.Min(Even(Width * frameWidth), frameWidth - x));
        int height = Math.Max(2, Math.Min(Even(Height * frameHeight), frameHeight - y));
        return width >= frameWidth && height >= frameHeight ? null : new PixelRect(x, y, width, height);
    }

    /// <summary>0〜1 の範囲で面積があり、枠からはみ出さないものだけ（受け取ったプロジェクトの値の検査）。</summary>
    public bool IsValid =>
        new[] { X, Y, Width, Height }.All(v => double.IsFinite(v) && v is >= 0 and <= 1)
        && Width > 0 && Height > 0 && X + Width <= 1 + 1e-6 && Y + Height <= 1 + 1e-6;
}

public readonly record struct PixelRect(int X, int Y, int Width, int Height);

/// <summary>書き出しの設定。</summary>
public sealed class ExportSettings
{
    public bool StreamCopy { get; set; } = true;

    public CutAccuracy CutAccuracy { get; set; } = CutAccuracy.RoundToKeyframe;

    public Container Container { get; set; } = Container.SameAsSource;

    public AudioMode AudioMode { get; set; } = AudioMode.Both;

    public VideoPreset VideoPreset { get; set; } = VideoPreset.Original;

    public CropRatio? Crop { get; set; }

    public VideoCodec Codec { get; set; } = VideoCodec.H264;

    /// <summary>プロジェクトには保存しない（spec/SPEC-CORE.md §7.1）</summary>
    public EncoderPreference Encoder { get; set; } = EncoderPreference.Hardware;

    public bool MergeClips { get; set; }

    public string NameTemplate { get; set; } = Naming.NameTemplate.DefaultTemplate;

    /// <summary>同名のファイルを上書きする。プロジェクトには保存しない（受け取ったプロジェクトで有効にならない）</summary>
    public bool Overwrite { get; set; }

    public bool IsAudioOnly => AudioMode is AudioMode.AudioMp3 or AudioMode.AudioAac or AudioMode.AudioWav;

    public bool IsGif => VideoPreset == VideoPreset.Gif;

    public bool HasCrop => Crop is not null && !IsAudioOnly;

    /// <summary>再エンコードが必要になる理由（無ければ null）。</summary>
    public ReencodeReason? ReencodeReason
    {
        get
        {
            if (IsAudioOnly)
            {
                return AudioMode == AudioMode.AudioWav ? Export.ReencodeReason.WavConversion : Export.ReencodeReason.AudioConversion;
            }

            if (IsGif)
            {
                return Export.ReencodeReason.GifConversion;
            }

            if (VideoPreset is VideoPreset.P720 or VideoPreset.P480)
            {
                return Export.ReencodeReason.ResolutionChange;
            }

            return HasCrop ? Export.ReencodeReason.Crop : null;
        }
    }

    /// <summary>出力の拡張子（spec/SPEC-CORE.md §6.4）。</summary>
    public string OutputExtension(string sourceExtension)
    {
        ArgumentNullException.ThrowIfNull(sourceExtension);
        switch (AudioMode)
        {
            case AudioMode.AudioMp3: return ".mp3";
            case AudioMode.AudioAac: return ".m4a";
            case AudioMode.AudioWav: return ".wav";
        }

        if (IsGif)
        {
            return ".gif";
        }

        if (Container != Container.SameAsSource)
        {
            return ExportRawValues.Containers[Container];
        }

        string extension = sourceExtension.ToLowerInvariant();
        if (extension.Length == 0)
        {
            return ".mp4";
        }

        return extension.StartsWith('.') ? extension : "." + extension;
    }

    public ExportSettings Clone() => (ExportSettings)MemberwiseClone();
}

/// <summary>保存する列挙値の原文（両 OS 共通。言語の設定によらず変えない）。</summary>
public static class ExportRawValues
{
    public static readonly IReadOnlyDictionary<Container, string> Containers = new Dictionary<Container, string>
    {
        [Container.SameAsSource] = "元と同じ", [Container.Mp4] = ".mp4", [Container.Mov] = ".mov",
        [Container.Mkv] = ".mkv", [Container.Webm] = ".webm",
    };

    public static readonly IReadOnlyDictionary<AudioMode, string> AudioModes = new Dictionary<AudioMode, string>
    {
        [AudioMode.Both] = "映像＋音声（標準）", [AudioMode.VideoOnly] = "映像のみ（無音）", [AudioMode.AudioMp3] = "音声のみ（MP3）",
        [AudioMode.AudioAac] = "音声のみ（AAC）", [AudioMode.AudioWav] = "音声のみ（WAV）",
    };

    public static readonly IReadOnlyDictionary<VideoPreset, string> VideoPresets = new Dictionary<VideoPreset, string>
    {
        [VideoPreset.Original] = "元の解像度", [VideoPreset.P720] = "720p (HD)", [VideoPreset.P480] = "480p (SD)",
        [VideoPreset.Gif] = "GIF アニメ",
    };

    public static readonly IReadOnlyDictionary<CutAccuracy, string> CutAccuracies = new Dictionary<CutAccuracy, string>
    {
        [CutAccuracy.RoundToKeyframe] = "キーフレームに丸めて無劣化", [CutAccuracy.Exact] = "正確さ優先（必要なら再エンコード）",
    };

    public static readonly IReadOnlyDictionary<VideoCodec, string> Codecs = new Dictionary<VideoCodec, string>
    {
        [VideoCodec.H264] = "H.264", [VideoCodec.Hevc] = "HEVC (H.265)",
    };

    public static readonly IReadOnlyDictionary<Editing.EditMode, string> Modes = new Dictionary<Editing.EditMode, string>
    {
        [Editing.EditMode.SingleRange] = "単一", [Editing.EditMode.Batch] = "複数一括",
    };

    /// <summary>原文から値へ（知らない原文は null）。</summary>
    public static T? Parse<T>(IReadOnlyDictionary<T, string> table, string? raw) where T : struct
    {
        ArgumentNullException.ThrowIfNull(table);
        foreach (KeyValuePair<T, string> pair in table)
        {
            if (string.Equals(pair.Value, raw, StringComparison.Ordinal))
            {
                return pair.Key;
            }
        }

        return null;
    }
}
