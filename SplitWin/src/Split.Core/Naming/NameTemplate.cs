using System.Globalization;
using Split.Core.Editing;
using Split.Core.Text;
using Split.Core.Time;

namespace Split.Core.Naming;

/// <summary>テンプレートへ渡す値（文字列か整数）。</summary>
public readonly record struct TemplateValue
{
    private TemplateValue(string? text, int number)
    {
        Text = text;
        Number = number;
    }

    /// <summary>文字列なら値、整数なら null。</summary>
    public string? Text { get; }

    public int Number { get; }

    public static TemplateValue Of(string text) => new(text ?? "", 0);

    public static TemplateValue Of(int number) => new(null, number);
}

public enum TemplateError
{
    None,
    UnknownVariable,
    InvalidFormat,

    /// <summary>展開するとファイル名が空になる（入力欄の検査だけ）</summary>
    EmptyName,
}

/// <summary>展開の結果。</summary>
public readonly record struct TemplateResult(string Text, TemplateError Error, string VariableName = "")
{
    public bool IsSuccess => Error == TemplateError.None;
}

/// <summary>入力欄の検査の結果。</summary>
public readonly record struct TemplateValidation(TemplateError Error, string VariableName = "")
{
    /// <summary>表示の原文（spec/SPEC-CORE.md §4.3）。%@ には VariableName を入れる。</summary>
    public string? SourceText => Error switch
    {
        TemplateError.UnknownVariable => "使用できない変数 {%@} が含まれています。",
        TemplateError.InvalidFormat => "書式の指定が不正です (例: {index:02d})。",
        TemplateError.EmptyName => "ファイル名が空になります。",
        _ => null,
    };
}

/// <summary>出力ファイル名のテンプレート（例: {stem}_{index:02d}）。spec/SPEC-CORE.md §4。</summary>
public static class NameTemplate
{
    public const string DefaultTemplate = "{stem}_{index:02d}";
    public const string MergeSuffix = "_merged";
    private const int MaxFieldWidth = 255;

    /// <summary>テンプレートへ渡す変数の一覧。</summary>
    public static Dictionary<string, TemplateValue> Context(string stem, int index, Clip clip, DateTime? date = null)
    {
        ArgumentNullException.ThrowIfNull(clip);
        DateTime moment = date ?? DateTime.Now;
        return new Dictionary<string, TemplateValue>(StringComparer.Ordinal)
        {
            ["stem"] = TemplateValue.Of(FileNameSanitizer.Sanitize(stem, "clip")),
            ["index"] = TemplateValue.Of(index),
            ["start_tc"] = TemplateValue.Of(Timecode.ForFilename(clip.Start)),
            ["end_tc"] = TemplateValue.Of(Timecode.ForFilename(clip.End)),
            ["duration"] = TemplateValue.Of(Timecode.ForFilename(clip.Duration)),
            ["name"] = TemplateValue.Of(TextRules.TrimWhitespace(clip.Name).Length == 0 ? "" : FileNameSanitizer.Sanitize(clip.Name, "")),
            ["note"] = TemplateValue.Of(TextRules.TrimWhitespace(clip.Note).Length == 0 ? "" : FileNameSanitizer.Sanitize(clip.Note, "")),
            ["date"] = TemplateValue.Of(moment.ToString("yyyyMMdd", CultureInfo.InvariantCulture)),
            ["time"] = TemplateValue.Of(moment.ToString("HHmm", CultureInfo.InvariantCulture)),
        };
    }

    /// <summary>テンプレートを展開する（ファイル名としての整形はしない）。</summary>
    public static TemplateResult Expand(string template, IReadOnlyDictionary<string, TemplateValue> context)
    {
        ArgumentNullException.ThrowIfNull(template);
        ArgumentNullException.ThrowIfNull(context);
        List<string> chars = TextRules.Graphemes(template);
        chars.Add("\0");
        var output = new System.Text.StringBuilder();
        int index = 0;
        while (index < chars.Count - 1)
        {
            string c = chars[index];
            if (c == "{")
            {
                if (chars[index + 1] == "{")
                {
                    output.Append('{');
                    index += 2;
                    continue;
                }

                int close = chars.IndexOf("}", index + 1);
                if (close < 0)
                {
                    return Failure(TemplateError.InvalidFormat);
                }

                List<string> field = chars.GetRange(index + 1, close - index - 1);
                if (field.Contains("{"))
                {
                    return Failure(TemplateError.InvalidFormat);
                }

                TemplateResult rendered = RenderField(field, context);
                if (!rendered.IsSuccess)
                {
                    return rendered;
                }

                output.Append(rendered.Text);
                index = close + 1;
            }
            else if (c == "}")
            {
                if (chars[index + 1] != "}")
                {
                    return Failure(TemplateError.InvalidFormat);
                }

                output.Append('}');
                index += 2;
            }
            else
            {
                output.Append(c);
                index++;
            }
        }

        return new TemplateResult(output.ToString(), TemplateError.None);
    }

    /// <summary>
    /// テンプレートを展開して拡張子なしのファイル名を作る。展開できない・空になるときは既定のテンプレートへ黙って落とす
    /// （入力欄で警告する）。それもだめなら stem_番号。
    /// </summary>
    public static string Render(string template, string stem, int index, Clip clip, DateTime? date = null)
    {
        Dictionary<string, TemplateValue> context = Context(stem, index, clip, date);
        foreach (string candidate in new[] { template, DefaultTemplate })
        {
            if (TextRules.TrimWhitespace(candidate).Length == 0)
            {
                continue;
            }

            TemplateResult result = Expand(candidate, context);
            if (!result.IsSuccess)
            {
                continue;
            }

            string name = FileNameSanitizer.Sanitize(result.Text, "");
            if (name.Length > 0)
            {
                return name;
            }
        }

        return string.Create(CultureInfo.InvariantCulture, $"{FileNameSanitizer.Sanitize(stem, "clip")}_{index:00}");
    }

    /// <summary>入力欄の検査。空白だけなら問題なし。</summary>
    public static TemplateValidation Validate(string template)
    {
        string trimmed = TextRules.TrimWhitespace(template ?? "");
        if (trimmed.Length == 0)
        {
            return new TemplateValidation(TemplateError.None);
        }

        var sample = new Clip(new TimeRange(MediaTime.Zero, MediaTime.FromSeconds(1)));
        TemplateResult result = Expand(trimmed, Context("sample", 1, sample));
        if (!result.IsSuccess)
        {
            return new TemplateValidation(result.Error, result.VariableName);
        }

        return FileNameSanitizer.Sanitize(result.Text, "").Length == 0
            ? new TemplateValidation(TemplateError.EmptyName)
            : new TemplateValidation(TemplateError.None);
    }

    /// <summary>クリップの出力ファイル名（拡張子込み）。個別の名前があれば最優先する。</summary>
    public static string OutputFilename(Clip clip, string stem, int index, string extension, string template, DateTime? date = null)
    {
        ArgumentNullException.ThrowIfNull(clip);
        ArgumentNullException.ThrowIfNull(extension);
        string name = TextRules.TrimWhitespace(clip.Name).Length == 0
            ? Render(template, stem, index, clip, date)
            : FileNameSanitizer.Sanitize(clip.Name);
        return name + (extension.StartsWith('.') ? extension : "." + extension);
    }

    private static TemplateResult Failure(TemplateError error, string name = "") => new("", error, name);

    private static TemplateResult RenderField(List<string> field, IReadOnlyDictionary<string, TemplateValue> context)
    {
        int colon = field.IndexOf(":");
        List<string> nameChars = colon < 0 ? field : field.GetRange(0, colon);
        List<string> spec = colon < 0 ? [] : field.GetRange(colon + 1, field.Count - colon - 1);
        string name = string.Concat(nameChars);
        // 位置引数（{} / {0}）や属性参照は使えない
        bool valid = nameChars.Count > 0 && nameChars.All(c => TextRules.IsLetter(c) || TextRules.IsNumber(c) || c == "_")
            && !TextRules.IsNumber(nameChars[0]);
        if (!valid)
        {
            return nameChars.Count == 0 || TextRules.IsNumber(nameChars[0])
                ? Failure(TemplateError.InvalidFormat)
                : Failure(TemplateError.UnknownVariable, name);
        }

        return context.TryGetValue(name, out TemplateValue value)
            ? Apply(spec, value)
            : Failure(TemplateError.UnknownVariable, name);
    }

    private static bool IsAsciiDigit(string grapheme) => grapheme.Length == 1 && grapheme[0] is >= '0' and <= '9';

    private static TemplateResult Apply(List<string> spec, TemplateValue value)
    {
        var chars = new List<string>(spec);
        string fill = " ";
        string? align = null;
        if (chars.Count >= 2 && chars[1] is "<" or ">" or "^" or "=")
        {
            fill = chars[0];
            align = chars[1];
            chars.RemoveRange(0, 2);
        }
        else if (chars.Count >= 1 && chars[0] is "<" or ">" or "^" or "=")
        {
            align = chars[0];
            chars.RemoveAt(0);
        }

        string? sign = null;
        if (chars.Count > 0 && chars[0] is "+" or "-" or " ")
        {
            sign = chars[0];
            chars.RemoveAt(0);
        }

        bool zeroPad = false;
        if (chars.Count > 0 && chars[0] == "0")
        {
            zeroPad = true;
            chars.RemoveAt(0);
        }

        string widthText = "";
        while (chars.Count > 0 && IsAsciiDigit(chars[0]))
        {
            widthText += chars[0];
            chars.RemoveAt(0);
        }

        int? precision = null;
        if (chars.Count > 0 && chars[0] == ".")
        {
            chars.RemoveAt(0);
            string text = "";
            while (chars.Count > 0 && IsAsciiDigit(chars[0]))
            {
                text += chars[0];
                chars.RemoveAt(0);
            }

            if (text.Length is 0 or > 3)
            {
                return Failure(TemplateError.InvalidFormat);
            }

            precision = int.Parse(text, CultureInfo.InvariantCulture);
        }

        string? type = chars.Count > 0 ? chars[0] : null;
        if (chars.Count > 1 || widthText.Length > 3)
        {
            return Failure(TemplateError.InvalidFormat);
        }

        int width = widthText.Length == 0 ? 0 : int.Parse(widthText, CultureInfo.InvariantCulture);
        if (width > MaxFieldWidth || (precision ?? 0) > MaxFieldWidth)
        {
            return Failure(TemplateError.InvalidFormat);
        }

        string body;
        string defaultAlign;
        if (value.Text is null)
        {
            if (type is not (null or "d" or "n") || precision is not null)
            {
                return Failure(TemplateError.InvalidFormat);
            }

            int number = value.Number;
            body = Math.Abs((long)number).ToString(CultureInfo.InvariantCulture);
            string signText = number < 0 ? "-" : sign == "+" ? "+" : sign == " " ? " " : "";
            if (zeroPad && align is null)
            {
                int zeros = Math.Max(0, width - signText.Length - body.Length);
                return new TemplateResult(signText + new string('0', zeros) + body, TemplateError.None);
            }

            body = signText + body;
            defaultAlign = ">";
        }
        else
        {
            if (type is not (null or "s") || sign is not null || align == "=")
            {
                return Failure(TemplateError.InvalidFormat);
            }

            body = precision is int count ? TextRules.PrefixGraphemes(value.Text, count) : value.Text;
            defaultAlign = "<";
            if (zeroPad && align is null)
            {
                fill = "0";
            }
        }

        if (zeroPad && align is null && fill == " ")
        {
            fill = "0";
        }

        int padding = Math.Max(0, width - TextRules.GraphemeCount(body));
        if (padding == 0)
        {
            return new TemplateResult(body, TemplateError.None);
        }

        string Repeat(int n) => string.Concat(Enumerable.Repeat(fill, n));
        string padded = (align ?? defaultAlign) switch
        {
            "<" => body + Repeat(padding),
            "^" => Repeat(padding / 2) + body + Repeat(padding - (padding / 2)),
            _ => Repeat(padding) + body,
        };
        return new TemplateResult(padded, TemplateError.None);
    }
}
