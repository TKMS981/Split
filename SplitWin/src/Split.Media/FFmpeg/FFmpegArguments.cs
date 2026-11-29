using System.Globalization;
using Split.Core.Time;

namespace Split.Media.FFmpeg;

/// <summary>ffmpeg / ffprobe へ渡す引数の部品（spec/SPEC-CORE.md §8）。</summary>
public static class FFmpegArguments
{
    /// <summary>
    /// ファイルの引数。`file:` を付けて、名前が `-` で始まる・プロトコル名に見える（`http:` など）・`|` を含むといった
    /// 場合にもオプションや別のプロトコルとして解釈させない。
    /// </summary>
    public static string File(string path)
    {
        ArgumentNullException.ThrowIfNull(path);
        if (path.Contains('\0', StringComparison.Ordinal))
        {
            throw new ArgumentException("path contains NUL", nameof(path));
        }

        return "file:" + Path.GetFullPath(path);
    }

    /// <summary>入力の引数。読めるのはローカルファイルだけ（素材の中の HLS / concat の参照からネットワークを開かせない）。</summary>
    public static string[] Input(string path) => ["-protocol_whitelist", "file", "-i", File(path)];

    /// <summary>秒（小数 6 桁、ロケールに依存しない）。</summary>
    public static string Seconds(MediaTime time) => time.Seconds.ToString("F6", CultureInfo.InvariantCulture);

    /// <summary>
    /// concat demuxer の一覧に書くパス（単引用符の中身）。`'` は閉じて `\'` で入れる。
    /// 改行（Unicode の改行を含む）は 1 行 1 指示の一覧では書けない（別の指示を差し込める）ので拒む。
    /// </summary>
    public static string ConcatQuoted(string path)
    {
        ArgumentNullException.ThrowIfNull(path);
        if (path.Any(c => c is '\n' or '\r' or '\v' or '\f' or '\u0085' or '\u2028' or '\u2029' or '\0'))
        {
            throw new ArgumentException("path contains a line break", nameof(path));
        }

        return path.Replace("'", @"'\''", StringComparison.Ordinal);
    }
}
