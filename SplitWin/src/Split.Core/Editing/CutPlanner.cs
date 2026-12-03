using Split.Core.Time;

namespace Split.Core.Editing;

/// <summary>吸着関数: (位置, 許される下限, 上限) → 吸着後の位置。</summary>
public delegate MediaTime CutSnapper(MediaTime time, MediaTime low, MediaTime high);

/// <summary>カット 1 回ぶんの計画。Targets が空でなければ登録済みのクリップを分け、空なら Base（未登録の区間）を 2 つにする。</summary>
public sealed record CutPlan(MediaTime At, MediaTime Raw, MediaTime Low, MediaTime High, IReadOnlyList<Guid> Targets, TimeRange? Base)
{
    /// <summary>吸着で位置が動いたか（0.5ms 以上）</summary>
    public bool Snapped => (At - Raw).Magnitude >= MediaTime.FromMilliseconds(1) / 2;
}

/// <summary>t の位置で切るとき、何をどこで分けるかを決める（spec/SPEC-CORE.md §5.2）。</summary>
public static class CutPlanner
{
    /// <summary>
    /// 未登録の区間を探す範囲。In と Out が両方あり、その内側（端を含まない）に t があれば In〜Out、そうでなければタイムライン全体
    /// （Mac 版の EditorModel.cutPlan と同じ）。
    /// </summary>
    public static TimeRange Region(TimeRange? inOut, MediaTime time, MediaTime duration) =>
        inOut is TimeRange range && range.ContainsStrictly(time) ? range : new TimeRange(MediaTime.Zero, duration);

    public static CutPlan? Plan(IReadOnlyList<Clip> clips, MediaTime time, TimeRange region, CutSnapper? snap = null)
    {
        ArgumentNullException.ThrowIfNull(clips);
        Clip[] targets = [.. clips.Where(c => c.Range.ContainsStrictly(time))];
        MediaTime low, high;
        TimeRange? baseRange = null;
        if (targets.Length > 0)
        {
            low = targets.Max(c => c.Start);
            high = targets.Min(c => c.End);
        }
        else
        {
            low = region.Start;
            high = region.End;
            if (!(low < time && time < high))
            {
                return null;
            }

            foreach (Clip clip in clips)
            {
                if (clip.End <= time)
                {
                    low = MediaTime.Max(low, clip.End);
                }
                else if (clip.Start >= time)
                {
                    high = MediaTime.Min(high, clip.Start);
                }
            }

            baseRange = new TimeRange(low, high);
        }

        MediaTime innerLow = low + EditConstants.MinClipDuration;
        MediaTime innerHigh = high - EditConstants.MinClipDuration;
        if (innerLow > innerHigh)
        {
            return null;
        }

        MediaTime at = snap?.Invoke(time, innerLow, innerHigh) ?? time;
        if (!(innerLow <= at && at <= innerHigh))
        {
            return null;
        }

        return new CutPlan(at, time, low, high, [.. targets.Select(c => c.Id)], baseRange);
    }
}

/// <summary>キーフレームへの吸着（spec/SPEC-CORE.md §5.3）。keyframes は昇順。</summary>
public static class Snapping
{
    /// <summary>
    /// 最も近いキーフレーム。low / high があればその範囲（両端を含む）だけから選ぶ。等距離なら t 以上の方。
    /// tolerance より遠ければ null。
    /// </summary>
    public static MediaTime? NearestKeyframe(IReadOnlyList<MediaTime> keyframes, MediaTime time, MediaTime? tolerance = null,
        MediaTime? low = null, MediaTime? high = null)
    {
        ArgumentNullException.ThrowIfNull(keyframes);
        if (keyframes.Count == 0)
        {
            return null;
        }

        int first = low is MediaTime l ? LowerBound(keyframes, l, 0, keyframes.Count) : 0;
        int stop = high is MediaTime h ? UpperBound(keyframes, h, 0, keyframes.Count) : keyframes.Count;
        if (first >= stop)
        {
            return null;
        }

        int index = LowerBound(keyframes, time, first, stop);
        MediaTime? best = index < stop ? keyframes[index] : null;
        if (index > first)
        {
            MediaTime before = keyframes[index - 1];
            if (best is not MediaTime found || (time - before).Magnitude < (found - time).Magnitude)
            {
                best = before;
            }
        }

        if (best is MediaTime result && tolerance is MediaTime limit && (result - time).Magnitude > limit)
        {
            return null;
        }

        return best;
    }

    /// <summary>In / Out 用（有効なときだけ、5 秒以内の最寄りのキーフレームへ）。</summary>
    public static MediaTime SnapToKeyframe(MediaTime time, IReadOnlyList<MediaTime> keyframes, bool enabled) =>
        enabled ? NearestKeyframe(keyframes, time, EditConstants.KeyframeSnapTolerance) ?? time : time;

    /// <summary>カット用の吸着関数。分ける区間の外のキーフレームへは寄せない。無効・キーフレームが無ければ null。</summary>
    public static CutSnapper? CutSnapper(IReadOnlyList<MediaTime> keyframes, bool enabled)
    {
        ArgumentNullException.ThrowIfNull(keyframes);
        if (!enabled || keyframes.Count == 0)
        {
            return null;
        }

        return (time, low, high) => NearestKeyframe(keyframes, time, EditConstants.KeyframeSnapTolerance, low, high) ?? time;
    }

    /// <summary>t 以下で最大の要素。</summary>
    public static MediaTime? AtOrBefore(IReadOnlyList<MediaTime> values, MediaTime time)
    {
        ArgumentNullException.ThrowIfNull(values);
        int index = UpperBound(values, time, 0, values.Count);
        return index > 0 ? values[index - 1] : null;
    }

    private static int LowerBound(IReadOnlyList<MediaTime> values, MediaTime value, int low, int high)
    {
        while (low < high)
        {
            int mid = (low + high) / 2;
            if (values[mid] < value)
            {
                low = mid + 1;
            }
            else
            {
                high = mid;
            }
        }

        return low;
    }

    private static int UpperBound(IReadOnlyList<MediaTime> values, MediaTime value, int low, int high)
    {
        while (low < high)
        {
            int mid = (low + high) / 2;
            if (values[mid] <= value)
            {
                low = mid + 1;
            }
            else
            {
                high = mid;
            }
        }

        return low;
    }
}
