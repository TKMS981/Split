using Split.Media.FFmpeg;

namespace Split.Media.Tests;

/// <summary>
/// テストが使う合成素材（ffmpeg の lavfi で作る）。テストの実行ごとに一時フォルダへ 1 回だけ作る。
/// ffmpeg が無ければ、それを使うテストは飛ばす（ffmpeg は同梱せず、利用者が winget で入れる）。
/// </summary>
internal static class SyntheticMedia
{
    private static readonly Lazy<FFmpegTools?> LazyTools = new(FFmpegLocator.Locate);
    private static readonly SemaphoreSlim Gate = new(1, 1);
    private static readonly Dictionary<string, string> Made = [];

    public static readonly string Directory = Path.Combine(Path.GetTempPath(), "split-media-tests-" + Environment.ProcessId);

    /// <summary>見つけた ffmpeg（無ければテストを飛ばす）。</summary>
    public static FFmpegTools Tools => LazyTools.Value ?? throw Xunit.Sdk.SkipException.ForSkip("ffmpeg が見つかりません（" + FFmpegLocator.WingetCommand + "）");

    public static FFmpegRunner Runner => new(Tools);

    /// <summary>4 秒・640x360・30fps・H.264（GOP 15 = 0.5 秒ごとにキーフレーム、B フレーム無し）・AAC 音声。</summary>
    public static Task<string> H264Async() => MakeAsync("h264_gop15.mp4",
    [
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=4",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "15", "-keyint_min", "15", "-sc_threshold", "0", "-bf", "0",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
    ]);

    /// <summary>音声だけ（2 秒の AAC）。</summary>
    public static Task<string> AudioOnlyAsync() => MakeAsync("audio_only.m4a",
        ["-f", "lavfi", "-i", "sine=frequency=880:duration=2", "-c:a", "aac"]);

    /// <summary>H.264 の素材に表示の回転（90 度）を付けたもの。</summary>
    public static async Task<string> RotatedAsync()
    {
        string source = await H264Async().ConfigureAwait(false);
        return await MakeAsync("rotated.mp4", ["-display_rotation:v:0", "90", .. FFmpegArguments.Input(source), "-c", "copy"]).ConfigureAwait(false);
    }

    /// <summary>扱いにくい名前（先頭の -・単引用符・空白・日本語）の写し。</summary>
    public static async Task<string> AwkwardNameAsync()
    {
        string source = await H264Async().ConfigureAwait(false);
        string target = Path.Combine(Directory, "-i 動画 'quote' & %TEMP%.mp4");
        if (!File.Exists(target))
        {
            File.Copy(source, target);
        }

        return target;
    }

    private static async Task<string> MakeAsync(string name, string[] arguments)
    {
        FFmpegTools tools = Tools;
        await Gate.WaitAsync().ConfigureAwait(false);
        try
        {
            if (Made.TryGetValue(name, out string? existing))
            {
                return existing;
            }

            System.IO.Directory.CreateDirectory(Directory);
            string output = Path.Combine(Directory, name);
            await new FFmpegRunner(tools).RunAsync(FFmpegTool.FFmpeg, ["-y", .. arguments, FFmpegArguments.File(output)]).ConfigureAwait(false);
            Made[name] = output;
            return output;
        }
        finally
        {
            Gate.Release();
        }
    }
}
