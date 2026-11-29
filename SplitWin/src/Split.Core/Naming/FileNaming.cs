using System.Text;

namespace Split.Core.Naming;

/// <summary>出力ファイル名の衝突回避（spec/SPEC-CORE.md §3.2・§3.3）。</summary>
public static class FileNaming
{
    /// <summary>
    /// 同じファイルを指すかを比べる鍵。NTFS と APFS（既定）は大文字・小文字と Unicode の正規化の違いを区別しないので、
    /// NFC にそろえて小文字にする。
    /// </summary>
    public static string CollisionKey(string path)
    {
        ArgumentNullException.ThrowIfNull(path);
        return path.Normalize(NormalizationForm.FormC).ToLowerInvariant().Normalize(NormalizationForm.FormC);
    }

    /// <summary>
    /// 既存のファイル（exists）と、同じバッチで先に決めたパス（taken）を避けて、`stem_1.ext` … `stem_999.ext` の番号を付ける。
    /// 999 まで埋まっていても元の名前に戻さず（上書きになる）、ランダムな 8 文字を付ける。
    /// パスの区切りは `/` と `\` のどちらでもよく、元のパスの区切りのまま返す。
    /// </summary>
    public static string UniquePath(string path, IEnumerable<string> taken, Func<string, bool> exists)
    {
        ArgumentNullException.ThrowIfNull(path);
        ArgumentNullException.ThrowIfNull(taken);
        ArgumentNullException.ThrowIfNull(exists);
        var takenKeys = taken.Select(CollisionKey).ToHashSet(StringComparer.Ordinal);
        bool IsFree(string candidate) => !exists(candidate) && !takenKeys.Contains(CollisionKey(candidate));

        if (IsFree(path))
        {
            return path;
        }

        int separator = path.LastIndexOfAny(['/', '\\']);
        string directory = separator < 0 ? "" : path[..(separator + 1)];
        string name = path[(separator + 1)..];
        // 拡張子は最後の . より後ろ（先頭の . は拡張子ではない。Foundation の pathExtension と同じ）
        int dot = name.LastIndexOf('.');
        string stem = dot > 0 ? name[..dot] : name;
        string extension = dot > 0 ? name[dot..] : "";
        string Numbered(string suffix) => directory + stem + "_" + suffix + extension;

        for (int counter = 1; counter < 1000; counter++)
        {
            string candidate = Numbered(counter.ToString(System.Globalization.CultureInfo.InvariantCulture));
            if (IsFree(candidate))
            {
                return candidate;
            }
        }

        string last = Numbered(RandomSuffix());
        for (int attempt = 0; attempt < 16 && !IsFree(last); attempt++)
        {
            last = Numbered(RandomSuffix());
        }

        return last;
    }

    private static string RandomSuffix() => Guid.NewGuid().ToString("N")[..8].ToUpperInvariant();
}
