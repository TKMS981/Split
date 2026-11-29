using Split.Core.Editing;
using Split.Core.Time;

namespace Split.Core.Export;

/// <summary>再エンコードになる理由（spec/SPEC-CORE.md §6.2）。</summary>
public enum ReencodeReason
{
    WavConversion,
    AudioConversion,
    GifConversion,
    ResolutionChange,
    Crop,
    StreamCopyOff,
    ContainerIncompatible,
    NoKeyframeInfo,
    StartOffKeyframe,
}

public enum ExportMethodKind
{
    /// <summary>無劣化（フレーム一致）</summary>
    PassthroughExact,

    /// <summary>無劣化（開始を直前のキーフレームへ Shift だけ早めた）</summary>
    PassthroughRounded,

    Reencode,
}

/// <summary>実際の書き出し方式。表示とログはこの値から作る（表示と実際が食い違わない）。</summary>
public readonly record struct ExportMethod(ExportMethodKind Kind, MediaTime Shift = default, ReencodeReason? Reason = null,
    string? ReasonDetail = null)
{
    public static ExportMethod Exact => new(ExportMethodKind.PassthroughExact);

    public static ExportMethod Rounded(MediaTime shift) => new(ExportMethodKind.PassthroughRounded, shift);

    public static ExportMethod Reencode(ReencodeReason reason, string? detail = null) => new(ExportMethodKind.Reencode, default, reason, detail);

    public bool IsPassthrough => Kind != ExportMethodKind.Reencode;

    /// <summary>理由の原文（ReasonDetail はメディア層が出した説明。あればそちら）。</summary>
    public static string ReasonSourceText(ReencodeReason reason) => reason switch
    {
        ReencodeReason.WavConversion => "WAV への変換",
        ReencodeReason.AudioConversion => "音声の変換",
        ReencodeReason.GifConversion => "GIF への変換",
        ReencodeReason.ResolutionChange => "解像度の変更",
        ReencodeReason.Crop => "クロップ",
        ReencodeReason.StreamCopyOff => "無劣化カットが OFF",
        ReencodeReason.ContainerIncompatible => "コンテナ非互換",
        ReencodeReason.NoKeyframeInfo => "キーフレーム情報なし",
        _ => "開始がキーフレーム外",
    };
}

/// <summary>コーデックとコンテナの組で無劣化コピーできるか（メディア層が調べて渡す）。</summary>
public readonly record struct PassthroughCapability(bool IsSupported, string? Reason = null)
{
    public static PassthroughCapability Supported => new(true);

    public static PassthroughCapability Unsupported(string? reason = null) => new(false, reason);
}

public readonly record struct SegmentDecision(SourceRange Source, ExportMethod Method, TimeRange ActualRange);

public sealed record OutputDecision(IReadOnlyList<SegmentDecision> Segments)
{
    /// <summary>1 本の中で方式はそろえる。再エンコードがあればそれ、無ければずれ量の最大の丸め、無ければフレーム一致。</summary>
    public ExportMethod Method
    {
        get
        {
            foreach (SegmentDecision segment in Segments)
            {
                if (!segment.Method.IsPassthrough)
                {
                    return segment.Method;
                }
            }

            MediaTime[] shifts = [.. Segments.Where(s => s.Method.Kind == ExportMethodKind.PassthroughRounded).Select(s => s.Method.Shift)];
            return shifts.Length > 0 ? ExportMethod.Rounded(shifts.Max()) : ExportMethod.Exact;
        }
    }
}

/// <summary>書き出し方式の判定（spec/SPEC-CORE.md §6.2）。</summary>
public static class ExportStrategy
{
    /// <summary>区間 1 つの方式を決める。keyframes は素材内の時刻（昇順）。</summary>
    public static SegmentDecision Decide(SourceRange segment, IReadOnlyList<MediaTime> keyframes, ExportSettings settings,
        PassthroughCapability capability)
    {
        ArgumentNullException.ThrowIfNull(keyframes);
        ArgumentNullException.ThrowIfNull(settings);
        TimeRange range = segment.Range;
        SegmentDecision Reencode(ReencodeReason reason, string? detail = null) => new(segment, ExportMethod.Reencode(reason, detail), range);

        if (settings.ReencodeReason is ReencodeReason forced)
        {
            return Reencode(forced);
        }

        if (!settings.StreamCopy)
        {
            return Reencode(ReencodeReason.StreamCopyOff);
        }

        if (!capability.IsSupported)
        {
            return Reencode(ReencodeReason.ContainerIncompatible, capability.Reason);
        }

        // 先頭は常にキーフレーム（キーフレームの一覧が空の素材は、それ以外をキーとみなせない）
        MediaTime? keyframe = Snapping.AtOrBefore(keyframes, range.Start) ?? (range.Start == MediaTime.Zero ? MediaTime.Zero : null);
        if (keyframe is not MediaTime start)
        {
            return Reencode(ReencodeReason.NoKeyframeInfo);
        }

        if (start == range.Start)
        {
            return new SegmentDecision(segment, ExportMethod.Exact, range);
        }

        return settings.CutAccuracy == CutAccuracy.RoundToKeyframe
            ? new SegmentDecision(segment, ExportMethod.Rounded(range.Start - start), new TimeRange(start, range.End))
            : Reencode(ReencodeReason.StartOffKeyframe);
    }

    /// <summary>出力 1 本の方式を決める。1 区間でも再エンコードなら、全区間を指定どおりの範囲で再エンコードする。</summary>
    public static OutputDecision Decide(IReadOnlyList<SourceRange> segments, Func<Guid, IReadOnlyList<MediaTime>> keyframes,
        ExportSettings settings, PassthroughCapability capability)
    {
        ArgumentNullException.ThrowIfNull(segments);
        ArgumentNullException.ThrowIfNull(keyframes);
        SegmentDecision[] decisions = [.. segments.Select(s => Decide(s, keyframes(s.AssetId), settings, capability))];
        foreach (SegmentDecision decision in decisions)
        {
            if (!decision.Method.IsPassthrough)
            {
                return new OutputDecision([.. segments.Select(s => new SegmentDecision(s, decision.Method, s.Range))]);
            }
        }

        return new OutputDecision(decisions);
    }
}
