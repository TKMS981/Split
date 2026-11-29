namespace Split.Core.Time;

/// <summary>
/// メディア上の時刻。符号付き 64 ビット整数の flicks（1 秒 = 705,600,000）で持つ（spec/SPEC-CORE.md §1）。
/// 演算はあふれるときに上限・下限に張り付く（飽和演算）。壊れた素材や細工したプロジェクトの巨大な値で落ちないため。
/// </summary>
public readonly record struct MediaTime(long Flicks) : IComparable<MediaTime>
{
    public const long TicksPerSecond = 705_600_000;

    public static readonly MediaTime Zero;
    public static readonly MediaTime MaxValue = new(long.MaxValue);
    public static readonly MediaTime MinValue = new(long.MinValue);

    public double Seconds => (double)Flicks / TicksPerSecond;

    /// <summary>秒から作る。最も近い flick へ丸める（0.5 は 0 から遠い方）。NaN は 0、範囲外は上限・下限。</summary>
    public static MediaTime FromSeconds(double seconds)
    {
        if (double.IsNaN(seconds))
        {
            return Zero;
        }

        double value = Math.Round(seconds * TicksPerSecond, MidpointRounding.AwayFromZero);
        if (value >= 9.223372036854775807e18)
        {
            return MaxValue;
        }

        return value <= -9.223372036854775808e18 ? MinValue : new MediaTime((long)value);
    }

    /// <summary>value / timescale 秒（CMTime・タイムベースの表現）から作る。timescale が 0 以下なら 0。</summary>
    public static MediaTime FromValue(long value, int timescale) =>
        timescale <= 0 ? Zero : new MediaTime(Scaled(value, TicksPerSecond, timescale, rounding: true));

    /// <summary>timescale 単位の値へ変換する。timescale が 0 以下なら 0。</summary>
    public long ToValue(int timescale) => timescale <= 0 ? 0 : Scaled(Flicks, timescale, TicksPerSecond, rounding: true);

    public static MediaTime FromMilliseconds(long value) => new(Scaled(value, TicksPerSecond, 1000, rounding: false));

    /// <summary>1µs は 705.6 flicks で割り切れないので、0 の方向へ切り捨てる。</summary>
    public static MediaTime FromMicroseconds(long value) => new(Scaled(value, TicksPerSecond, 1_000_000, rounding: false));

    public MediaTime Magnitude => new(Flicks == long.MinValue ? long.MaxValue : Math.Abs(Flicks));

    public MediaTime Clamped(MediaTime low, MediaTime high) => Max(low, Min(this, high));

    public static MediaTime Max(MediaTime a, MediaTime b) => a.Flicks >= b.Flicks ? a : b;

    public static MediaTime Min(MediaTime a, MediaTime b) => a.Flicks <= b.Flicks ? a : b;

    public static MediaTime operator +(MediaTime a, MediaTime b) => new(Saturate((Int128)a.Flicks + b.Flicks));

    public static MediaTime operator -(MediaTime a, MediaTime b) => new(Saturate((Int128)a.Flicks - b.Flicks));

    public static MediaTime operator -(MediaTime a) => new(Saturate(-(Int128)a.Flicks));

    public static MediaTime operator *(MediaTime a, long b) => new(Saturate((Int128)a.Flicks * b));

    /// <summary>0 の方向へ切り捨て。0 で割るのは呼び出し側の誤り（定数でしか割らない）。</summary>
    public static MediaTime operator /(MediaTime a, long b)
    {
        if (b == 0)
        {
            throw new DivideByZeroException();
        }

        return new MediaTime(Saturate((Int128)a.Flicks / b));
    }

    public static bool operator <(MediaTime a, MediaTime b) => a.Flicks < b.Flicks;

    public static bool operator >(MediaTime a, MediaTime b) => a.Flicks > b.Flicks;

    public static bool operator <=(MediaTime a, MediaTime b) => a.Flicks <= b.Flicks;

    public static bool operator >=(MediaTime a, MediaTime b) => a.Flicks >= b.Flicks;

    public int CompareTo(MediaTime other) => Flicks.CompareTo(other.Flicks);

    public override string ToString() => Timecode.Format(this);

    /// <summary>value × multiplier ÷ divisor（divisor は正）を 128 ビットで計算し、Int64 に収める。</summary>
    internal static long Scaled(long value, long multiplier, long divisor, bool rounding)
    {
        Int128 product = (Int128)value * multiplier;
        Int128 quotient = product / divisor;   // 0 の方向へ切り捨て
        if (rounding)
        {
            Int128 remainder = product % divisor;
            if (Int128.Abs(remainder) * 2 >= divisor)
            {
                quotient += product >= 0 ? 1 : -1;
            }
        }

        return Saturate(quotient);
    }

    internal static long Saturate(Int128 value)
    {
        if (value > long.MaxValue)
        {
            return long.MaxValue;
        }

        return value < long.MinValue ? long.MinValue : (long)value;
    }
}
