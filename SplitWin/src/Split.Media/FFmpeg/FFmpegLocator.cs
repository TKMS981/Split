namespace Split.Media.FFmpeg;

public enum FFmpegTool
{
    FFmpeg,
    FFprobe,
}

/// <summary>見つけた ffmpeg と ffprobe の絶対パス。</summary>
public sealed record FFmpegTools(string FFmpegPath, string FFprobePath)
{
    public string PathOf(FFmpegTool tool) => tool == FFmpegTool.FFmpeg ? FFmpegPath : FFprobePath;
}

/// <summary>探す場所（テストで差し替えられるように、環境から集めた値を持つ）。</summary>
public sealed record FFmpegSearchContext(
    Func<string, string?> Environment,
    Func<string, bool> FileExists,
    string CurrentDirectory,
    string AppDirectory,
    string LocalAppData,
    string ProgramFiles,
    Func<string, IEnumerable<string>> Directories)
{
    public static FFmpegSearchContext FromSystem() => new(
        System.Environment.GetEnvironmentVariable,
        File.Exists,
        System.Environment.CurrentDirectory,
        AppContext.BaseDirectory,
        // winget も環境変数の場所を使う（変数が無ければ既知のフォルダ）
        System.Environment.GetEnvironmentVariable("LOCALAPPDATA")
            ?? System.Environment.GetFolderPath(System.Environment.SpecialFolder.LocalApplicationData),
        System.Environment.GetEnvironmentVariable("ProgramFiles")
            ?? System.Environment.GetFolderPath(System.Environment.SpecialFolder.ProgramFiles),
        path => Directory.Exists(path) ? Directory.EnumerateDirectories(path) : []);
}

/// <summary>
/// ffmpeg / ffprobe を探す（spec/SPEC-CORE.md §8）。Split は ffmpeg を同梱せず、利用者に winget で入れてもらう。
///
/// 探す順: 環境変数（SPLIT_FFMPEG / SPLIT_FFPROBE）→ winget のリンク（利用者・全員）→ winget のパッケージ（Gyan.FFmpeg ほか）
/// → PATH。どれも**絶対パスの通常ファイル**だけを候補にし、名前だけでは起動しない（Windows はカレントディレクトリと
/// アプリのフォルダを先に探すので、そこに置かれた偽物を拾わない）。PATH のうち相対パス・カレントディレクトリ・
/// アプリのフォルダは除く。
/// </summary>
public static class FFmpegLocator
{
    /// <summary>入れ方の案内に出すコマンド。</summary>
    public const string WingetCommand = "winget install --id Gyan.FFmpeg -e";

    /// <summary>見つからないときの案内の原文（%@ には WingetCommand を入れる）。</summary>
    public const string NotFoundSourceText =
        "ffmpeg が見つかりません。MKV / WebM などの読み込みと書き出しに必要です。ターミナルで %@ を実行してから、Split を開き直してください。";

    private static readonly string[] WingetPackagePrefixes = ["Gyan.FFmpeg", "BtbN.FFmpeg"];

    public static FFmpegTools? Locate() => Locate(FFmpegSearchContext.FromSystem());

    public static FFmpegTools? Locate(FFmpegSearchContext context)
    {
        ArgumentNullException.ThrowIfNull(context);
        string? ffmpeg = Find(FFmpegTool.FFmpeg, context);
        string? ffprobe = Find(FFmpegTool.FFprobe, context);
        return ffmpeg is null || ffprobe is null ? null : new FFmpegTools(ffmpeg, ffprobe);
    }

    /// <summary>一方だけを探す（見つからなければ null）。</summary>
    public static string? Find(FFmpegTool tool, FFmpegSearchContext context)
    {
        ArgumentNullException.ThrowIfNull(context);
        string file = tool == FFmpegTool.FFmpeg ? "ffmpeg.exe" : "ffprobe.exe";
        foreach (string candidate in Candidates(tool, file, context))
        {
            if (IsAcceptable(candidate, file, context))
            {
                return Path.GetFullPath(candidate);
            }
        }

        return null;
    }

    private static IEnumerable<string> Candidates(FFmpegTool tool, string file, FFmpegSearchContext context)
    {
        string? overrideValue = context.Environment(tool == FFmpegTool.FFmpeg ? "SPLIT_FFMPEG" : "SPLIT_FFPROBE");
        if (!string.IsNullOrWhiteSpace(overrideValue))
        {
            yield return overrideValue.Trim().Trim('"');
        }

        foreach (string root in new[] { context.LocalAppData, context.ProgramFiles })
        {
            if (string.IsNullOrEmpty(root))
            {
                continue;
            }

            string winget = Path.Combine(root, "Microsoft", "WinGet");
            yield return Path.Combine(winget, "Links", file);
            foreach (string package in context.Directories(Path.Combine(winget, "Packages")).Order(StringComparer.OrdinalIgnoreCase))
            {
                string name = Path.GetFileName(package);
                if (!WingetPackagePrefixes.Any(prefix => name.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)))
                {
                    continue;
                }

                // Gyan.FFmpeg_…\ffmpeg-9.0.2-full_build\bin\ffmpeg.exe。新しい版を先に試す
                foreach (string build in context.Directories(package).Order(StringComparer.OrdinalIgnoreCase).Reverse())
                {
                    yield return Path.Combine(build, "bin", file);
                }
            }
        }

        foreach (string directory in (context.Environment("PATH") ?? "").Split(';', StringSplitOptions.RemoveEmptyEntries))
        {
            string trimmed = directory.Trim().Trim('"');
            if (!Path.IsPathFullyQualified(trimmed) || SameDirectory(trimmed, context.CurrentDirectory) || SameDirectory(trimmed, context.AppDirectory))
            {
                continue;
            }

            yield return Path.Combine(trimmed, file);
        }
    }

    private static bool IsAcceptable(string candidate, string file, FFmpegSearchContext context) =>
        Path.IsPathFullyQualified(candidate)
        && !candidate.StartsWith(@"\\?\", StringComparison.Ordinal) && !candidate.StartsWith(@"\\.\", StringComparison.Ordinal)
        && string.Equals(Path.GetFileName(candidate), file, StringComparison.OrdinalIgnoreCase)
        && context.FileExists(candidate);

    private static bool SameDirectory(string a, string b)
    {
        if (string.IsNullOrEmpty(b))
        {
            return false;
        }

        try
        {
            return string.Equals(Path.TrimEndingDirectorySeparator(Path.GetFullPath(a)), Path.TrimEndingDirectorySeparator(Path.GetFullPath(b)),
                StringComparison.OrdinalIgnoreCase);
        }
        catch (ArgumentException)
        {
            return false;
        }
    }
}
