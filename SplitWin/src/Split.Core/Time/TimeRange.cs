namespace Split.Core.Time;

/// <summary>半開区間 [Start, End)。作るときに Start &gt; End なら入れ替える（spec/SPEC-CORE.md §1.1）。</summary>
public readonly record struct TimeRange
{
    public TimeRange(MediaTime start, MediaTime end)
    {
        if (start <= end)
        {
            Start = start;
            End = end;
        }
        else
        {
            Start = end;
            End = start;
        }
    }

    public MediaTime Start { get; }

    public MediaTime End { get; }

    public static TimeRange Empty => default;

    public static TimeRange FromSeconds(double start, double end) => new(MediaTime.FromSeconds(start), MediaTime.FromSeconds(end));

    public MediaTime Duration => End - Start;

    public bool IsEmpty => End <= Start;

    /// <summary>端を含まない内側に t があるか（カットの対象の判定）。</summary>
    public bool ContainsStrictly(MediaTime time) => Start < time && time < End;

    public bool Contains(MediaTime time) => Start <= time && time < End;

    public TimeRange? Intersection(TimeRange other)
    {
        MediaTime low = MediaTime.Max(Start, other.Start);
        MediaTime high = MediaTime.Min(End, other.End);
        return low < high ? new TimeRange(low, high) : null;
    }

    public TimeRange Clamped(TimeRange bounds) =>
        new(Start.Clamped(bounds.Start, bounds.End), End.Clamped(bounds.Start, bounds.End));

    public override string ToString() => $"{Timecode.Format(Start)} – {Timecode.Format(End)}";
}
