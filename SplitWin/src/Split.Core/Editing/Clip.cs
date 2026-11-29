using Split.Core.Time;

namespace Split.Core.Editing;

/// <summary>
/// 切り出し区間。元動画を複製せず、タイムライン上の時間範囲を参照する（spec/SPEC-CORE.md §5.2）。
/// Name が空なら書き出し時にテンプレートで自動命名する。Seq は登録した順番、Enabled は書き出しの対象か。
/// </summary>
public sealed record Clip(Guid Id, TimeRange Range, string Name, string Note, int Seq, bool Enabled)
{
    public Clip(TimeRange range, string name = "", string note = "", int seq = 0, bool enabled = true)
        : this(Guid.NewGuid(), range, name, note, seq, enabled)
    {
    }

    public MediaTime Start => Range.Start;

    public MediaTime End => Range.End;

    public MediaTime Duration => Range.Duration;
}

public static class EditConstants
{
    /// <summary>これより短い区間は作らない・書き出さない（50ms）</summary>
    public static readonly MediaTime MinClipDuration = MediaTime.FromMilliseconds(50);

    /// <summary>キーフレームへの吸着の最大距離</summary>
    public static readonly MediaTime KeyframeSnapTolerance = MediaTime.FromSeconds(5);

    public const int HistoryLimit = 200;

    public static readonly MediaTime SceneMinGap = MediaTime.FromMilliseconds(500);
}

/// <summary>編集モード。保存する値は日本語の原文（spec/SPEC-CORE.md §7.4）。</summary>
public enum EditMode
{
    /// <summary>単一（In〜Out の 1 箇所）</summary>
    SingleRange,

    /// <summary>複数一括（クリップ一覧）</summary>
    Batch,
}
