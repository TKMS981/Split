namespace Split.Core.Projects;

/// <summary>ファイルの有無の調べ方（テストで差し替える）。</summary>
public sealed record PathEnvironment(Func<string, bool> FileExists, Func<string, bool> DirectoryExists, string UserProfile)
{
    public static PathEnvironment System { get; } = new(File.Exists, Directory.Exists,
        Environment.GetFolderPath(Environment.SpecialFolder.UserProfile));
}

/// <summary>
/// プロジェクトファイルの中のパスを Windows で扱う（spec/SPEC-CORE.md §7.3）。
///
/// - 絶対パスはドライブ（`C:\` / `C:/`）と UNC（`\\server\share\`）。`/` で始まるパス（Mac で保存したもの）は、
///   見つからない絶対パスとして扱い、`relative` で探す。`~/` はユーザーのフォルダへ展開する
/// - 受け付けない: NUL・`\\?\` と `\\.\`（デバイスの名前空間）・ドライブ名以外の `:`（代替データストリーム）・
///   予約名（CON など）の部分
/// - `relative` は `/` と `\` のどちらの区切りも読み、プロジェクトのフォルダから解決する（カレントディレクトリは使わない）
/// - 書くときの `relative` は `/` 区切り
/// </summary>
public static class ProjectPaths
{
    private static readonly HashSet<string> ReservedNames = BuildReserved();

    private static HashSet<string> BuildReserved()
    {
        var names = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$" };
        for (int i = 1; i <= 9; i++)
        {
            names.Add($"COM{i}");
            names.Add($"LPT{i}");
        }

        return names;
    }

    /// <summary>Windows のパスとして使ってよいか（上の「受け付けない」に当たらないか）。</summary>
    public static bool IsAcceptable(string path)
    {
        if (string.IsNullOrEmpty(path) || path.Contains('\0', StringComparison.Ordinal))
        {
            return false;
        }

        if (path.StartsWith(@"\\?\", StringComparison.Ordinal) || path.StartsWith(@"\\.\", StringComparison.Ordinal)
            || path.StartsWith("//?/", StringComparison.Ordinal) || path.StartsWith("//./", StringComparison.Ordinal))
        {
            return false;
        }

        int colon = path.IndexOf(':', StringComparison.Ordinal);
        bool driveColon = colon == 1 && char.IsAsciiLetter(path[0]);
        if (colon >= 0 && !(driveColon && path.IndexOf(':', 2) < 0))
        {
            return false;
        }

        foreach (string part in path.Split('\\', '/'))
        {
            string stem = part.Split('.')[0].TrimEnd(' ');
            if (ReservedNames.Contains(stem))
            {
                return false;
            }
        }

        return true;
    }

    /// <summary>ドライブか UNC から始まる絶対パスか。</summary>
    public static bool IsWindowsAbsolute(string path) =>
        (path.Length >= 3 && char.IsAsciiLetter(path[0]) && path[1] == ':' && path[2] is '\\' or '/')
        || path.StartsWith(@"\\", StringComparison.Ordinal) || path.StartsWith("//", StringComparison.Ordinal);

    /// <summary>
    /// 元ファイルの場所。<paramref name="path"/> が在ればそれ、無ければ <paramref name="relative"/> をプロジェクトのフォルダから
    /// 解決して在ればそれ、どちらも無ければ <paramref name="path"/>（見つからないファイルとして示す）。使えないパスは null。
    /// </summary>
    public static string? ResolveSource(string? path, string? relative, string? projectDirectory, PathEnvironment environment)
    {
        ArgumentNullException.ThrowIfNull(environment);
        string? absolute = path is null ? null : Local(path, projectDirectory, environment);
        if (absolute is not null && IsWindowsAbsolute(absolute) && environment.FileExists(absolute))
        {
            return absolute;
        }

        if (!string.IsNullOrEmpty(relative) && projectDirectory is not null && !relative.StartsWith('/') && !relative.StartsWith('\\')
            && !IsWindowsAbsolute(relative) && IsAcceptable(relative))
        {
            string candidate = Normalize(Path.Combine(projectDirectory, relative.Replace('/', '\\')));
            if (environment.FileExists(candidate))
            {
                return candidate;
            }
        }

        return absolute;
    }

    /// <summary>保存先のフォルダ。実在する絶対パスのフォルダだけ（それ以外は null = 元の動画と同じフォルダ）。</summary>
    public static string? ExistingOutputDirectory(string? path, PathEnvironment environment)
    {
        ArgumentNullException.ThrowIfNull(environment);
        if (string.IsNullOrEmpty(path) || !IsWindowsAbsolute(path) || !IsAcceptable(path))
        {
            return null;
        }

        string full = Normalize(path);
        return environment.DirectoryExists(full) ? full : null;
    }

    /// <summary>プロジェクトのフォルダからの相対パス（`/` 区切り）。別のドライブなど書けなければ null。</summary>
    public static string? RelativePath(string file, string projectDirectory)
    {
        ArgumentNullException.ThrowIfNull(file);
        ArgumentNullException.ThrowIfNull(projectDirectory);
        string relative = Path.GetRelativePath(projectDirectory, file);
        if (Path.IsPathRooted(relative) || relative == ".")
        {
            return null;
        }

        return relative.Replace('\\', '/');
    }

    /// <summary>
    /// プロジェクトに書かれていた保存先を、書き出す前に確かめる必要があるか（C6）。保存先が無い、またはどれかの元動画のフォルダと
    /// 同じなら確かめない。比較は大文字・小文字を区別しない（NTFS）。
    /// </summary>
    public static bool RequiresOutputDirectoryConfirmation(string? outputDirectory, IEnumerable<string> sources)
    {
        ArgumentNullException.ThrowIfNull(sources);
        if (outputDirectory is null)
        {
            return false;
        }

        string target = Path.TrimEndingDirectorySeparator(Normalize(outputDirectory));
        return !sources.Any(source => Path.GetDirectoryName(Normalize(source)) is string folder
            && string.Equals(Path.TrimEndingDirectorySeparator(folder), target, StringComparison.OrdinalIgnoreCase));
    }

    private static string? Local(string path, string? projectDirectory, PathEnvironment environment)
    {
        if (!IsAcceptable(path))
        {
            return null;
        }

        if (path.StartsWith("~/", StringComparison.Ordinal) || path.StartsWith(@"~\", StringComparison.Ordinal))
        {
            return Normalize(Path.Combine(environment.UserProfile, path[2..].Replace('/', '\\')));
        }

        if (IsWindowsAbsolute(path))
        {
            return Normalize(path);
        }

        if (path.StartsWith('/'))
        {
            return path;   // Mac の絶対パス: Windows には無い。見つからないファイルとして示す
        }

        return projectDirectory is null ? null : Normalize(Path.Combine(projectDirectory, path.Replace('/', '\\')));
    }

    private static string Normalize(string path)
    {
        try
        {
            return Path.GetFullPath(path.Replace('/', '\\'));
        }
        catch (Exception exception) when (exception is ArgumentException or NotSupportedException or PathTooLongException)
        {
            return path;
        }
    }
}
