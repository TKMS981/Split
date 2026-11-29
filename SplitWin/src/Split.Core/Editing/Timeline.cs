using Split.Core.Time;

namespace Split.Core.Editing;

/// <summary>元ファイル上の範囲。書き出し・解析はすべてこの単位で行う。</summary>
public readonly record struct SourceRange(Guid AssetId, TimeRange Range, MediaTime TimelineStart);

/// <summary>複数の素材を順に繋いだ 1 本の時間軸（単一ファイルなら 1 パート）。spec/SPEC-CORE.md §6.1。</summary>
public sealed class Timeline
{
    private readonly List<(Guid AssetId, MediaTime Start, MediaTime Duration)> _parts = [];

    /// <summary>素材の (id, 長さ) を順に繋ぐ。長さ 0 以下の素材は飛ばす。</summary>
    public Timeline(IEnumerable<(Guid AssetId, MediaTime Duration)> assets)
    {
        ArgumentNullException.ThrowIfNull(assets);
        MediaTime cursor = MediaTime.Zero;
        foreach ((Guid id, MediaTime duration) in assets)
        {
            if (duration > MediaTime.Zero)
            {
                _parts.Add((id, cursor, duration));
                cursor += duration;
            }
        }
    }

    public MediaTime Duration => _parts.Count == 0 ? MediaTime.Zero : _parts[^1].Start + _parts[^1].Duration;

    /// <summary>ファイルの切れ目（先頭と末尾は含まない）。</summary>
    public IEnumerable<MediaTime> Boundaries => _parts.Skip(1).Select(p => p.Start);

    /// <summary>
    /// タイムライン上の範囲を素材ごとの区間へ割り戻す。共通部分が 100µs を超えるパートだけを返し、
    /// 1 件も無ければ開始位置を含むパートへ寄せる（丸め誤差の救済）。
    /// </summary>
    public IReadOnlyList<SourceRange> SourceRanges(TimeRange range)
    {
        var result = new List<SourceRange>();
        if (range.IsEmpty)
        {
            return result;
        }

        MediaTime epsilon = MediaTime.FromMicroseconds(100);
        foreach ((Guid id, MediaTime start, MediaTime duration) in _parts)
        {
            MediaTime low = MediaTime.Max(range.Start, start);
            MediaTime high = MediaTime.Min(range.End, start + duration);
            if (high - low <= epsilon)
            {
                continue;
            }

            result.Add(new SourceRange(id, new TimeRange(low - start, high - start), low));
        }

        if (result.Count == 0 && _parts.Count > 0)
        {
            (Guid id, MediaTime start, _) = _parts[PartIndex(range.Start)];
            MediaTime a = MediaTime.Max(MediaTime.Zero, range.Start - start);
            MediaTime b = MediaTime.Max(MediaTime.Zero, range.End - start);
            result.Add(new SourceRange(id, new TimeRange(a, b), range.Start));
        }

        return result;
    }

    /// <summary>t が属するパートの番号（範囲外は端のパート）。</summary>
    private int PartIndex(MediaTime time)
    {
        int low = 0, high = _parts.Count - 1;
        while (low < high)
        {
            int mid = (low + high) / 2;
            if (time < _parts[mid].Start + _parts[mid].Duration)
            {
                high = mid;
            }
            else
            {
                low = mid + 1;
            }
        }

        return low;
    }
}
