using System.Globalization;
using System.Text;
using Split.Core.Text;

namespace Split.Core.Time;

/// <summary>入力欄の時刻を読めないときの種類（spec/SPEC-CORE.md §2.3）。</summary>
public enum TimecodeError
{
    /// <summary>空、または読める</summary>
    None,

    /// <summary>時が 7 桁以上</summary>
    TooLong,

    /// <summary>それ以外</summary>
    Invalid,
}

/// <summary>タイムコード（hh:mm:ss.mmm）の整形と解析（spec/SPEC-CORE.md §2）。</summary>
public static class Timecode
{
    /// <summary>時の桁数の上限（999999 時間。flicks の Int64 に余裕をもって収まる）。</summary>
    public const int MaxHourDigits = 6;

    public static string Format(MediaTime time, bool withMilliseconds = true) => FormatSeconds(time.Seconds, withMilliseconds);

    /// <summary>hh:mm:ss.mmm（withMilliseconds が false なら hh:mm:ss）。負・NaN は 0。</summary>
    public static string FormatSeconds(double seconds, bool withMilliseconds = true)
    {
        long totalMilliseconds = Milliseconds(seconds);
        long ms = totalMilliseconds % 1000;
        long totalSeconds = totalMilliseconds / 1000;
        long h = totalSeconds / 3600, m = totalSeconds % 3600 / 60, s = totalSeconds % 60;
        return withMilliseconds
            ? string.Create(CultureInfo.InvariantCulture, $"{h:00}:{m:00}:{s:00}.{ms:000}")
            : string.Create(CultureInfo.InvariantCulture, $"{h:00}:{m:00}:{s:00}");
    }

    /// <summary>長さの表示（1 時間未満は mm:ss.mmm）。</summary>
    public static string FormatDuration(MediaTime time)
    {
        double seconds = time.Seconds;
        if (seconds >= 3600)
        {
            return FormatSeconds(seconds);
        }

        long totalMilliseconds = Milliseconds(seconds);
        long totalSeconds = totalMilliseconds / 1000;
        return string.Create(CultureInfo.InvariantCulture, $"{totalSeconds / 60:00}:{totalSeconds % 60:00}.{totalMilliseconds % 1000:000}");
    }

    /// <summary>ファイル名に埋め込める形（hhmmss_mmm）。</summary>
    public static string ForFilename(MediaTime time) =>
        Format(time).Replace(":", "", StringComparison.Ordinal).Replace('.', '_');

    /// <summary>
    /// 'hh:mm:ss.mmm' / 'mm:ss.mmm' / 'ss.mmm'（小数点は , も可）を読む。読めなければ null。
    /// 全角の数字・記号・空白は NFKC で半角にしてから読む。分は 2 桁、時は 6 桁まで。
    /// </summary>
    public static MediaTime? Parse(string text)
    {
        string trimmed = TextRules.TrimWhitespaceAndNewlines(text.Normalize(NormalizationForm.FormKC));
        if (trimmed.Length == 0)
        {
            return null;
        }

        string[] fields = trimmed.Split(':');
        if (fields.Length is < 1 or > 3)
        {
            return null;
        }

        string secondsText = fields[^1].Replace(',', '.');
        if (!IsSecondsField(secondsText))
        {
            return null;
        }

        MediaTime total = MediaTime.FromSeconds(double.Parse(secondsText, NumberStyles.AllowDecimalPoint, CultureInfo.InvariantCulture));
        long[] units = [60, 3600];
        for (int offset = 0; offset < fields.Length - 1; offset++)
        {
            string field = fields[fields.Length - 2 - offset];
            if (!TextRules.IsAsciiDigits(field) || (offset == 0 && field.Length > 2) || (offset == 1 && field.Length > MaxHourDigits))
            {
                return null;
            }

            total += new MediaTime(long.Parse(field, NumberStyles.None, CultureInfo.InvariantCulture) * units[offset] * MediaTime.TicksPerSecond);
        }

        return total;
    }

    /// <summary>入力欄の値を読めないときの種類（空・読めるなら None）。</summary>
    public static TimecodeError ParseError(string text)
    {
        string trimmed = TextRules.TrimWhitespaceAndNewlines(text.Normalize(NormalizationForm.FormKC));
        if (trimmed.Length == 0 || Parse(trimmed) is not null)
        {
            return TimecodeError.None;
        }

        string[] fields = trimmed.Split(':');
        return fields.Length == 3 && fields[0].Length > MaxHourDigits && TextRules.IsAsciiDigits(fields[0])
            ? TimecodeError.TooLong
            : TimecodeError.Invalid;
    }

    /// <summary>表示の原文（spec/SPEC-CORE.md §2.3）。訳はアプリの表から引く。</summary>
    public static string? ErrorSourceText(TimecodeError error) => error switch
    {
        TimecodeError.TooLong => "時間が長すぎます（999999 時間まで）。",
        TimecodeError.Invalid => "時刻として読めません。例: 01:23.500 / 1:02:03 / 75.5",
        _ => null,
    };

    private static bool IsSecondsField(string text)
    {
        string[] parts = text.Split('.');
        if (parts.Length > 2 || parts[0].Length is < 1 or > 2 || !TextRules.IsAsciiDigits(parts[0]))
        {
            return false;
        }

        return parts.Length == 1 || TextRules.IsAsciiDigits(parts[1]);
    }

    private static long Milliseconds(double seconds)
    {
        if (!double.IsFinite(seconds) || seconds <= 0)
        {
            return 0;
        }

        double value = Math.Round(seconds * 1000, MidpointRounding.AwayFromZero);
        return value >= 9.0e18 ? 9_000_000_000_000_000_000 : (long)value;
    }
}
