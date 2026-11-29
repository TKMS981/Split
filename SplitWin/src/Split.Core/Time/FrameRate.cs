namespace Split.Core.Time;

/// <summary>有理数のフレームレート（例: 30000/1001）。spec/SPEC-CORE.md §1.3。</summary>
public readonly record struct FrameRate
{
    public FrameRate(long numerator, long denominator = 1)
    {
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(numerator);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(denominator);
        Numerator = numerator;
        Denominator = denominator;
    }

    public long Numerator { get; }

    public long Denominator { get; }

    /// <summary>受け付ける fps。外れる値は壊れた素材の情報とみなす。</summary>
    public const double MinimumFps = 0.01;

    public const double MaximumFps = 10_000;

    public double Fps => (double)Numerator / Denominator;

    private static readonly double[] NtscBases = [24, 30, 48, 60, 120, 240];

    /// <summary>浮動小数の fps から、よく使われる NTSC 系の値を正確に復元する。範囲外・NaN・無限大は null。</summary>
    public static FrameRate? Approximately(double fps)
    {
        if (!double.IsFinite(fps) || fps < MinimumFps || fps > MaximumFps)
        {
            return null;
        }

        foreach (double baseRate in NtscBases)
        {
            if (Math.Abs(fps - (baseRate * 1000 / 1001)) < 0.005)
            {
                return new FrameRate((long)(baseRate * 1000), 1001);
            }
        }

        double rounded = Math.Round(fps, MidpointRounding.AwayFromZero);
        if (Math.Abs(fps - rounded) < 0.001)
        {
            return new FrameRate((long)rounded);
        }

        return new FrameRate((long)Math.Round(fps * 1000, MidpointRounding.AwayFromZero), 1000);
    }

    /// <summary>1 フレームの長さ（最も近い flicks）。</summary>
    public MediaTime FrameDuration =>
        new(MediaTime.Saturate(((Int128)MediaTime.TicksPerSecond * Denominator + (Numerator / 2)) / Numerator));

    /// <summary>t を含むフレームの番号（床関数。負の時刻は前のフレーム）。</summary>
    public long FrameIndex(MediaTime time)
    {
        Int128 product = (Int128)time.Flicks * Numerator;
        Int128 divisor = (Int128)Denominator * MediaTime.TicksPerSecond;
        Int128 quotient = product / divisor;
        return MediaTime.Saturate(product % divisor < 0 ? quotient - 1 : quotient);
    }

    /// <summary>フレーム番号の開始時刻（0 の方向へ切り捨て）。</summary>
    public MediaTime TimeOfFrame(long index)
    {
        Int128 partial = (Int128)index * Denominator;
        Int128 limit = Int128.MaxValue / MediaTime.TicksPerSecond;
        if (Int128.Abs(partial) > limit)
        {
            return index < 0 ? MediaTime.MinValue : MediaTime.MaxValue;
        }

        return new MediaTime(MediaTime.Saturate(partial * MediaTime.TicksPerSecond / Numerator));
    }
}
