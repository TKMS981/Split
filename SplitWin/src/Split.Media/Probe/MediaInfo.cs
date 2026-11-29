using Split.Core.Time;

namespace Split.Media.Probe;

/// <summary>素材の性質（ffprobe から調べた値）。Mac 版の MediaInfo と同じ項目。</summary>
public sealed record MediaInfo
{
    public MediaTime Duration { get; init; }

    /// <summary>映像の開始時刻（コンテナの start_time。キーフレームの時刻はここを 0 にそろえる）</summary>
    public MediaTime StartTime { get; init; }

    public int Width { get; init; }

    public int Height { get; init; }

    /// <summary>表示時の回転（度、時計回り 0〜359）</summary>
    public int Rotation { get; init; }

    public FrameRate? FrameRate { get; init; }

    /// <summary>可変フレームレート（平均と公称が大きく違う）</summary>
    public bool IsVariableFrameRate { get; init; }

    /// <summary>"h264" / "hevc" など（音声のみなら空）</summary>
    public string VideoCodec { get; init; } = "";

    public string PixelFormat { get; init; } = "";

    public int BitDepth { get; init; } = 8;

    public string AudioCodec { get; init; } = "";

    public int AudioTrackCount { get; init; }

    public int AudioSampleRate { get; init; }

    public int AudioChannels { get; init; }

    /// <summary>".mp4" など（元の拡張子、小文字）</summary>
    public string ContainerExtension { get; init; } = ".mp4";

    /// <summary>ffprobe の format_name（"mov,mp4,m4a,3gp,3g2,mj2" など）</summary>
    public string FormatName { get; init; } = "";

    public bool HasVideo => VideoCodec.Length > 0 && Width > 0 && Height > 0;

    public bool HasAudio => AudioTrackCount > 0;

    /// <summary>表示上の大きさ（90 / 270 度なら縦横を入れ替える）。</summary>
    public (int Width, int Height) DisplaySize => Rotation % 180 == 0 ? (Width, Height) : (Height, Width);
}
