using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using Split.Media.FFmpeg;
using Split.Media.Probe;

namespace Split.Media.Proxy;

/// <summary>
/// Media Foundation でそのまま開けない素材（ProRes・一部の MKV / WebM / AVI など）のプレビュー用の写し（プロキシ）を作る。
/// H.264（B フレーム無し・0.5 秒ごとのキーフレーム・最大 720p）と AAC。時刻は元の素材と同じ 0 起点のまま（可変フレームレートも保つ）。
/// 書き出しは常に元の素材から行う。
///
/// キャッシュは %LOCALAPPDATA%\Split\Cache\proxy。名前は元のファイルの場所・大きさ・更新日時のハッシュで、
/// 元のファイルが変われば作り直す。
/// </summary>
public sealed class ProxyService(FFmpegRunner runner, string cacheDirectory)
{
    /// <summary>作り方を変えたら上げる（古いプロキシを使わない）。</summary>
    private const string Version = "1";

    private readonly FFmpegRunner _runner = runner ?? throw new ArgumentNullException(nameof(runner));

    public string CacheDirectory { get; } = Path.Combine(cacheDirectory ?? throw new ArgumentNullException(nameof(cacheDirectory)), "proxy");

    public static string DefaultCacheRoot =>
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Split", "Cache");

    /// <summary>そのファイルのプロキシの場所（作ったかどうかに関わらず）。</summary>
    public string PathFor(string source)
    {
        var file = new FileInfo(source);
        string key = string.Join('|', Version, file.FullName.ToUpperInvariant(), file.Length.ToString(CultureInfo.InvariantCulture),
            file.LastWriteTimeUtc.Ticks.ToString(CultureInfo.InvariantCulture));
        string hash = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(key)))[..32];
        return Path.Combine(CacheDirectory, hash + ".mp4");
    }

    /// <summary>プロキシを返す（無ければ作る）。作りかけのファイルは残さない。</summary>
    public async Task<string> GetOrCreateAsync(string source, MediaInfo info, IProgress<double>? progress = null,
        CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(info);
        string target = PathFor(source);
        if (File.Exists(target))
        {
            return target;
        }

        Directory.CreateDirectory(CacheDirectory);
        string partial = Path.Combine(CacheDirectory, Path.GetFileNameWithoutExtension(target) + ".partial-" + Guid.NewGuid().ToString("N")[..8] + ".mp4");
        try
        {
            string[] audio = info.HasAudio ? ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "160k"] : ["-an"];
            await _runner.RunAsync(FFmpegTool.FFmpeg,
            [
                "-y", .. FFmpegArguments.Input(source), "-map", "0:v:0", .. audio, "-sn", "-dn",
                "-vf", @"scale=w=-2:h=min(720\,ih),format=yuv420p", "-fps_mode", "passthrough",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-g", "15", "-bf", "0",
                "-movflags", "+faststart", "-f", "mp4", FFmpegArguments.File(partial),
            ], new FFmpegRunOptions { Duration = info.Duration, Progress = progress }, cancellationToken).ConfigureAwait(false);
            File.Move(partial, target, overwrite: true);
            return target;
        }
        finally
        {
            if (File.Exists(partial))
            {
                File.Delete(partial);
            }
        }
    }
}
