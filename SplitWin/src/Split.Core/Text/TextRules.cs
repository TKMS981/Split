using System.Globalization;
using System.Text;

namespace Split.Core.Text;

/// <summary>
/// 文字列の扱いを Mac 版（Swift の String / CharacterSet）とそろえるための小道具。
/// 「文字数」は書記素（拡張書記素クラスター、Swift の Character）で数える。
/// </summary>
internal static class TextRules
{
    /// <summary>空白（Unicode の Zs とタブ）。Swift の CharacterSet.whitespaces。</summary>
    public static bool IsWhitespace(char c) => c == '\t' || CharUnicodeInfo.GetUnicodeCategory(c) == UnicodeCategory.SpaceSeparator;

    /// <summary>空白と改行（U+000A〜000D・U+0085・U+2028・U+2029）。Swift の CharacterSet.whitespacesAndNewlines。</summary>
    public static bool IsWhitespaceOrNewline(char c) =>
        IsWhitespace(c) || c is '\n' or '\v' or '\f' or '\r' or '\u0085' or '\u2028' or '\u2029';

    public static string Trim(string text, Func<char, bool> predicate)
    {
        int start = 0;
        int end = text.Length;
        while (start < end && predicate(text[start]))
        {
            start++;
        }

        while (end > start && predicate(text[end - 1]))
        {
            end--;
        }

        return text[start..end];
    }

    public static string TrimWhitespace(string text) => Trim(text, IsWhitespace);

    public static string TrimWhitespaceAndNewlines(string text) => Trim(text, IsWhitespaceOrNewline);

    /// <summary>書記素の列。</summary>
    public static List<string> Graphemes(string text)
    {
        var result = new List<string>();
        TextElementEnumerator enumerator = StringInfo.GetTextElementEnumerator(text);
        while (enumerator.MoveNext())
        {
            result.Add(enumerator.GetTextElement());
        }

        return result;
    }

    public static int GraphemeCount(string text) => new StringInfo(text).LengthInTextElements;

    /// <summary>先頭から count 書記素。</summary>
    public static string PrefixGraphemes(string text, int count)
    {
        var info = new StringInfo(text);
        return info.LengthInTextElements <= count ? text : info.SubstringByTextElements(0, count);
    }

    public static bool IsAsciiDigits(ReadOnlySpan<char> text)
    {
        if (text.IsEmpty)
        {
            return false;
        }

        foreach (char c in text)
        {
            if (c is < '0' or > '9')
            {
                return false;
            }
        }

        return true;
    }

    /// <summary>書記素の最初のコードポイントの分類（Swift の Character.isLetter / isNumber の判定に使う）。</summary>
    public static UnicodeCategory Category(string grapheme) =>
        Rune.TryGetRuneAt(grapheme, 0, out Rune rune) ? Rune.GetUnicodeCategory(rune) : UnicodeCategory.OtherNotAssigned;

    public static bool IsLetter(string grapheme) => Category(grapheme) is UnicodeCategory.UppercaseLetter or UnicodeCategory.LowercaseLetter
        or UnicodeCategory.TitlecaseLetter or UnicodeCategory.ModifierLetter or UnicodeCategory.OtherLetter;

    public static bool IsNumber(string grapheme) => Category(grapheme) is UnicodeCategory.DecimalDigitNumber
        or UnicodeCategory.LetterNumber or UnicodeCategory.OtherNumber;
}
