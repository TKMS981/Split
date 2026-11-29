using System.Text;
using Split.Core.Text;

namespace Split.Core.Naming;

/// <summary>
/// 出力ファイル名（拡張子なし）を、macOS・Windows・exFAT のどれでも使える形にする（spec/SPEC-CORE.md §3.1）。
/// 規則は Mac 版と同じなので、どちらの OS で書き出しても同じ名前になる。
/// </summary>
public static class FileNameSanitizer
{
    public const int MaxCharacters = 120;

    /// <summary>UTF-8 のバイト数の上限（衝突回避の _999 と拡張子を足しても 255 バイトに収める）。</summary>
    public const int MaxUtf8Bytes = 200;

    private static readonly HashSet<string> ReservedNames = BuildReservedNames();

    private static HashSet<string> BuildReservedNames()
    {
        var names = new HashSet<string>(StringComparer.Ordinal) { "CON", "PRN", "AUX", "NUL" };
        for (int number = 1; number <= 9; number++)
        {
            names.Add($"COM{number}");
            names.Add($"LPT{number}");
        }

        return names;
    }

    public static string Sanitize(string name, string fallback = "clip")
    {
        ArgumentNullException.ThrowIfNull(name);
        string normalized = TextRules.TrimWhitespaceAndNewlines(name).Normalize(NormalizationForm.FormC);
        var builder = new StringBuilder(normalized.Length);
        foreach (Rune rune in normalized.EnumerateRunes())
        {
            if (IsInvisibleFormatting(rune.Value))
            {
                continue;
            }

            if (rune.IsAscii && "<>:\"/\\|?*".Contains((char)rune.Value, StringComparison.Ordinal) || IsControl(rune.Value))
            {
                builder.Append('_');
            }
            else
            {
                builder.Append(rune.ToString());
            }
        }

        string cleaned = TrimEdges(builder.ToString());
        if (cleaned.Length == 0)
        {
            return fallback;
        }

        List<string> characters = TextRules.Graphemes(cleaned);
        if (characters.Count > MaxCharacters)
        {
            characters.RemoveRange(MaxCharacters, characters.Count - MaxCharacters);
        }

        int bytes = characters.Sum(Encoding.UTF8.GetByteCount);
        while (bytes > MaxUtf8Bytes && characters.Count > 0)
        {
            bytes -= Encoding.UTF8.GetByteCount(characters[^1]);
            characters.RemoveAt(characters.Count - 1);
        }

        cleaned = TrimEdges(string.Concat(characters));
        return cleaned.Length == 0 ? fallback : AvoidingReservedName(cleaned);
    }

    private static string TrimEdges(string text) => TextRules.Trim(text, c => c is ' ' or '.');

    private static bool IsControl(int value) => value < 0x20 || value is >= 0x7F and <= 0x9F;

    /// <summary>見えないのに名前の見え方を変える文字。ZWJ・ZWNJ は文字の結合・絵文字に要るので残す。</summary>
    private static bool IsInvisibleFormatting(int value) =>
        value is 0x061C or 0x200B or 0x200E or 0x200F or 0xFEFF or (>= 0x202A and <= 0x202E) or (>= 0x2060 and <= 0x2064)
            or (>= 0x2066 and <= 0x2069);

    private static string AvoidingReservedName(string name)
    {
        int dot = name.IndexOf('.', StringComparison.Ordinal);
        string stem = dot < 0 ? name : name[..dot];
        return ReservedNames.Contains(stem.ToUpperInvariant()) ? stem + "_" + name[stem.Length..] : name;
    }
}
