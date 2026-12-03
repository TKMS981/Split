using Split.Core.Time;

namespace Split.Playback;

/// <summary>
/// Media Foundation の時刻（MediaPlayer の再生位置・SourceReader のサンプル時刻）とタイムラインの時刻・フレーム番号の対応。
///
/// B フレームのある MP4 では、Media Foundation の時刻は編集リストを差し引かないので、最初のフレームの時刻（Origin）だけ遅い
/// （docs/PREVIEW-EXPERIMENT.md）。タイムライン（キーフレームの索引・カット位置・書き出し）は Origin を 0 にした時刻で数える。
/// 再生（MediaPlayer）と停止中の表示（フレームサーバー）を切り替えるときは、必ずここを通してフレームをそろえる。
/// </summary>
public readonly record struct PlaybackClock(MediaTime Origin, FrameRate Rate)
{
    /// <summary>100ns への丸めで前のフレームに落ちないよう、フレームを探すときに足すわずかな時間（1µs）。</summary>
    private static readonly MediaTime Epsilon = MediaTime.FromMicroseconds(1);

    /// <summary>
    /// サンプルの時刻（100ns 単位。フレームの開始を表す）のフレーム番号。コンテナの時刻は丸められている（MKV / WebM はミリ秒）ので、
    /// 境界の 1/4 フレーム手前までは次のフレームとみなす（1233ms は 30fps の 37 番 = 1233.33ms）。
    /// </summary>
    public long FrameAtSampleTime(long ticks100ns) =>
        Math.Max(0, Rate.FrameIndex(MediaTime.FromValue(ticks100ns, 10_000_000) - Origin + (Rate.FrameDuration / 4)));

    /// <summary>MediaPlayer の再生位置に表示されているフレームの番号（位置はフレームの途中のどこでもありうるので切り捨て）。</summary>
    public long FrameAtPlayerPosition(TimeSpan position) =>
        Math.Max(0, Rate.FrameIndex(MediaTime.FromValue(position.Ticks, 10_000_000) - Origin + Epsilon));

    /// <summary>
    /// そのフレームを MediaPlayer に表示させる再生位置。フレームの開始から 1/4 フレーム後（境界の丸めで隣のフレームにならない）。
    /// </summary>
    public TimeSpan PlayerPosition(long frame) =>
        TimeSpan.FromTicks((Rate.TimeOfFrame(frame) + Origin + (Rate.FrameDuration / 4)).ToValue(10_000_000));

    /// <summary>フレームのタイムライン上の開始時刻。</summary>
    public MediaTime TimelineTime(long frame) => Rate.TimeOfFrame(frame);

    /// <summary>タイムラインの時刻を含むフレーム。</summary>
    public long FrameAt(MediaTime timelineTime) => Math.Max(0, Rate.FrameIndex(timelineTime + Epsilon));

    /// <summary>Media Foundation のシークに渡す位置（100ns）。</summary>
    public long SeekTicks(long frame) => (Rate.TimeOfFrame(frame) + Origin).ToValue(10_000_000);
}
