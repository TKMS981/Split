using Split.Core.Time;

namespace Split.Core.Editing;

/// <summary>編集状態（クリップ一覧・In/Out・最後の通し番号）。Undo の単位（spec/SPEC-CORE.md §5）。</summary>
public sealed class EditState
{
    private readonly List<Clip> _clips = [];

    public EditState()
    {
    }

    public EditState(IEnumerable<Clip> clips)
    {
        ArgumentNullException.ThrowIfNull(clips);
        foreach (Clip clip in clips)
        {
            Add(clip);
        }
    }

    public IReadOnlyList<Clip> Clips => _clips;

    public MediaTime? InPoint { get; set; }

    public MediaTime? OutPoint { get; set; }

    /// <summary>最後に振った通し番号</summary>
    public int LastSeq { get; private set; }

    public int Count => _clips.Count;

    /// <summary>In と Out が両方あるときの範囲（逆順なら入れ替える）。</summary>
    public TimeRange? InOutRange => InPoint is MediaTime a && OutPoint is MediaTime b ? new TimeRange(a, b) : null;

    public int IndexOf(Guid id) => _clips.FindIndex(c => c.Id == id);

    /// <summary>写し（Undo の記録用）。</summary>
    public EditState Clone()
    {
        var copy = new EditState { InPoint = InPoint, OutPoint = OutPoint, LastSeq = LastSeq };
        copy._clips.AddRange(_clips);
        return copy;
    }

    /// <summary>中身が同じか（クリップの並び・In/Out・最後の番号）。</summary>
    public bool ContentEquals(EditState other)
    {
        ArgumentNullException.ThrowIfNull(other);
        return InPoint == other.InPoint && OutPoint == other.OutPoint && LastSeq == other.LastSeq && _clips.SequenceEqual(other._clips);
    }

    public int EnabledCount => _clips.Count(c => c.Enabled);

    public MediaTime EnabledDuration => _clips.Where(c => c.Enabled).Aggregate(MediaTime.Zero, (sum, c) => sum + c.Duration);

    public void Remove(Guid id) => _clips.RemoveAll(c => c.Id == id);

    public void RemoveAll()
    {
        _clips.Clear();
        LastSeq = 0;
    }

    public void SetEnabled(Guid id, bool enabled)
    {
        int index = IndexOf(id);
        if (index >= 0)
        {
            _clips[index] = _clips[index] with { Enabled = enabled };
        }
    }

    public void Rename(Guid id, string name)
    {
        int index = IndexOf(id);
        if (index >= 0)
        {
            _clips[index] = _clips[index] with { Name = Text.TextRules.TrimWhitespaceAndNewlines(name ?? "") };
        }
    }

    public void SetNote(Guid id, string note)
    {
        int index = IndexOf(id);
        if (index >= 0)
        {
            _clips[index] = _clips[index] with { Note = Text.TextRules.TrimWhitespaceAndNewlines(note ?? "") };
        }
    }

    /// <summary>末尾に追加し、その番号を返す。Seq が 0 以下なら新しい通し番号を振る。</summary>
    public int Add(Clip clip)
    {
        ArgumentNullException.ThrowIfNull(clip);
        Clip item = clip;
        if (item.Seq <= 0)
        {
            LastSeq++;
            item = item with { Seq = LastSeq };
        }
        else
        {
            LastSeq = Math.Max(LastSeq, item.Seq);
        }

        _clips.Add(item);
        return _clips.Count - 1;
    }

    public int Add(TimeRange range, string name = "", string note = "") => Add(new Clip(range, name, note));

    /// <summary>
    /// index の項目を time で前後に分ける。前半は元の id と seq、後半は新しい id と seq で直後に入れる。
    /// 両側に最短の長さが残らなければ何もしない。
    /// </summary>
    public bool Split(int index, MediaTime time)
    {
        if (index < 0 || index >= _clips.Count)
        {
            return false;
        }

        Clip clip = _clips[index];
        if (!(clip.Start + EditConstants.MinClipDuration <= time && time <= clip.End - EditConstants.MinClipDuration))
        {
            return false;
        }

        LastSeq++;
        _clips[index] = clip with { Range = new TimeRange(clip.Start, time) };
        _clips.Insert(index + 1, new Clip(new TimeRange(time, clip.End), clip.Name, clip.Note, LastSeq, clip.Enabled));
        return true;
    }

    /// <summary>カット計画を適用する。未登録の区間なら 2 つ追加し、そうでなければ対象を後ろから順に分ける。</summary>
    public void ApplyCut(CutPlan plan)
    {
        ArgumentNullException.ThrowIfNull(plan);
        if (plan.Base is TimeRange baseRange)
        {
            if (baseRange.Start + EditConstants.MinClipDuration <= plan.At && plan.At <= baseRange.End - EditConstants.MinClipDuration)
            {
                Add(new TimeRange(baseRange.Start, plan.At));
                Add(new TimeRange(plan.At, baseRange.End));
            }

            return;
        }

        var targets = new HashSet<Guid>(plan.Targets);
        for (int index = _clips.Count - 1; index >= 0; index--)
        {
            if (targets.Contains(_clips[index].Id))
            {
                Split(index, plan.At);
            }
        }
    }

    /// <summary>
    /// クリップと In / Out を動画の長さ [0, duration] に収める（プロジェクトを開いたとき）。
    /// 収めると最短の長さより短くなるクリップは取り除く。長さが分からない（0 以下）なら何もしない。
    /// </summary>
    public (int Removed, int Trimmed) Clamp(MediaTime duration)
    {
        if (duration <= MediaTime.Zero)
        {
            return (0, 0);
        }

        var bounds = new TimeRange(MediaTime.Zero, duration);
        int removed = 0, trimmed = 0;
        for (int index = _clips.Count - 1; index >= 0; index--)
        {
            Clip clip = _clips[index];
            TimeRange range = clip.Range.Clamped(bounds);
            if (range.Duration < EditConstants.MinClipDuration)
            {
                _clips.RemoveAt(index);
                removed++;
            }
            else if (range != clip.Range)
            {
                _clips[index] = clip with { Range = range };
                trimmed++;
            }
        }

        InPoint = InPoint?.Clamped(MediaTime.Zero, duration);
        OutPoint = OutPoint?.Clamped(MediaTime.Zero, duration);
        return (removed, trimmed);
    }
}
