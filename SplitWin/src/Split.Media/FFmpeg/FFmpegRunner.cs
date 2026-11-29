using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.Text;
using Split.Core.Time;

namespace Split.Media.FFmpeg;

/// <summary>ffmpeg / ffprobe が失敗した（終了コードが 0 でない・起動できない・無応答で止めた）。</summary>
public sealed class FFmpegException : Exception
{
    public FFmpegException()
    {
    }

    public FFmpegException(string message)
        : base(message)
    {
    }

    public FFmpegException(string message, Exception innerException)
        : base(message, innerException)
    {
    }

    public FFmpegException(int exitCode, string errorTail, bool stalled = false)
        : base(stalled ? "ffmpeg stopped responding" : $"ffmpeg failed ({exitCode}): {errorTail}")
    {
        ExitCode = exitCode;
        ErrorTail = errorTail;
        Stalled = stalled;
    }

    public int ExitCode { get; }

    /// <summary>標準エラーの末尾（最大 2000 文字）</summary>
    public string ErrorTail { get; } = "";

    /// <summary>無応答で止めた</summary>
    public bool Stalled { get; }
}

public sealed class FFmpegRunOptions
{
    /// <summary>進捗の分母（ffmpeg の -progress を使うとき）。0 なら進捗を出さない</summary>
    public MediaTime Duration { get; init; }

    public IProgress<double>? Progress { get; init; }

    /// <summary>出力が無く CPU も使っていない時間がこれを超えたら止める（spec/SPEC-CORE.md §8）</summary>
    public TimeSpan StallTimeout { get; init; } = TimeSpan.FromSeconds(60);
}

/// <summary>
/// ffmpeg / ffprobe を起動する。シェルを介さず引数は配列で渡し、実行ファイルは <see cref="FFmpegLocator"/> が見つけた
/// 絶対パスだけ。起動したプロセスは Job Object に入れ（アプリが落ちても終わる）、取り消し・無応答で止める。
/// </summary>
public sealed class FFmpegRunner(FFmpegTools tools)
{
    private const int ErrorTailLength = 2000;

    public FFmpegTools Tools { get; } = tools ?? throw new ArgumentNullException(nameof(tools));

    /// <summary>起動して Job に入れた直後（テスト用: Job に入ったことを確かめる）。</summary>
    internal Action<Process>? Started { get; set; }

    /// <summary>実行して標準出力を返す（-progress を使うときは空）。失敗は <see cref="FFmpegException"/>。</summary>
    public async Task<string> RunAsync(FFmpegTool tool, IReadOnlyList<string> arguments, FFmpegRunOptions? options = null,
        CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(arguments);
        options ??= new FFmpegRunOptions();
        bool reportProgress = tool == FFmpegTool.FFmpeg && options.Progress is not null && options.Duration > MediaTime.Zero;
        string executable = Tools.PathOf(tool);
        var info = new ProcessStartInfo(executable)
        {
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardOutputEncoding = new UTF8Encoding(false),
            StandardErrorEncoding = new UTF8Encoding(false),
            // ffmpeg のフォルダを作業フォルダにする（カレントディレクトリに置かれたファイルを拾わない）
            WorkingDirectory = Path.GetDirectoryName(executable) ?? "",
        };
        info.ArgumentList.Add("-hide_banner");
        if (tool == FFmpegTool.FFmpeg)
        {
            info.ArgumentList.Add("-nostdin");
        }

        if (reportProgress)
        {
            info.ArgumentList.Add("-progress");
            info.ArgumentList.Add("pipe:1");
            info.ArgumentList.Add("-nostats");
        }

        foreach (string argument in arguments)
        {
            info.ArgumentList.Add(argument);
        }

        using var process = new Process { StartInfo = info, EnableRaisingEvents = true };
        var output = new StringBuilder();
        var errors = new StringBuilder();
        long lastActivity = Environment.TickCount64;
        object gate = new();

        process.OutputDataReceived += (_, e) =>
        {
            if (e.Data is null)
            {
                return;
            }

            Interlocked.Exchange(ref lastActivity, Environment.TickCount64);
            if (reportProgress)
            {
                ReportProgress(e.Data, options);
            }
            else
            {
                lock (gate)
                {
                    output.Append(e.Data).Append('\n');
                }
            }
        };
        process.ErrorDataReceived += (_, e) =>
        {
            if (e.Data is null)
            {
                return;
            }

            Interlocked.Exchange(ref lastActivity, Environment.TickCount64);
            lock (gate)
            {
                errors.Append(e.Data).Append('\n');
                if (errors.Length > ErrorTailLength * 2)
                {
                    errors.Remove(0, errors.Length - ErrorTailLength);
                }
            }
        };

        try
        {
            process.Start();
        }
        catch (Win32Exception exception)
        {
            throw new FFmpegException($"could not start {Path.GetFileName(executable)}", exception);
        }

        if (!JobObject.Assign(process.Handle))
        {
            // Job に入らない（アプリが落ちても残る）ffmpeg は動かさない
            Kill(process);
            throw new FFmpegException("could not assign ffmpeg to the job object");
        }

        Started?.Invoke(process);
        process.BeginOutputReadLine();
        process.BeginErrorReadLine();

        using CancellationTokenRegistration registration = cancellationToken.Register(() => Kill(process));
        bool stalled = await WatchAsync(process, options.StallTimeout, () => Interlocked.Read(ref lastActivity)).ConfigureAwait(false);
        await process.WaitForExitAsync(CancellationToken.None).ConfigureAwait(false);
        cancellationToken.ThrowIfCancellationRequested();

        string tail;
        lock (gate)
        {
            string text = errors.ToString().Trim();
            tail = text.Length > ErrorTailLength ? text[^ErrorTailLength..] : text;
        }

        if (stalled)
        {
            throw new FFmpegException(process.ExitCode, tail, stalled: true);
        }

        if (process.ExitCode != 0)
        {
            throw new FFmpegException(process.ExitCode, tail);
        }

        lock (gate)
        {
            return output.ToString();
        }
    }

    /// <summary>
    /// 終わるまで見張る。出力の無い時間が timeout を超え、その間 CPU も使っていなければ止めて true
    /// （GIF のパレット生成のように、何も出さずに計算し続けることがあるので CPU も見る）。
    /// </summary>
    private static async Task<bool> WatchAsync(Process process, TimeSpan timeout, Func<long> lastActivity)
    {
        TimeSpan interval = TimeSpan.FromMilliseconds(Math.Clamp(timeout.TotalMilliseconds / 4, 50, 1000));
        TimeSpan lastCpu = TimeSpan.Zero;
        long lastCpuChange = Environment.TickCount64;
        while (!process.HasExited)
        {
            Task exited = process.WaitForExitAsync();
            await Task.WhenAny(exited, Task.Delay(interval)).ConfigureAwait(false);
            if (process.HasExited)
            {
                return false;
            }

            TimeSpan cpu = CpuTime(process);
            long now = Environment.TickCount64;
            if (cpu > lastCpu + TimeSpan.FromMilliseconds(10))
            {
                lastCpu = cpu;
                lastCpuChange = now;
            }

            if (StallRule.IsStalled(now - lastActivity(), now - lastCpuChange, (long)timeout.TotalMilliseconds))
            {
                Kill(process);
                return true;
            }
        }

        return false;
    }

    private static TimeSpan CpuTime(Process process)
    {
        try
        {
            return process.TotalProcessorTime;
        }
        catch (Exception exception) when (exception is InvalidOperationException or Win32Exception)
        {
            return TimeSpan.Zero;
        }
    }

    private static void ReportProgress(string line, FFmpegRunOptions options)
    {
        const string key = "out_time_us=";
        if (line.StartsWith(key, StringComparison.Ordinal)
            && long.TryParse(line.AsSpan(key.Length), NumberStyles.Integer, CultureInfo.InvariantCulture, out long micros))
        {
            double fraction = MediaTime.FromMicroseconds(micros).Seconds / options.Duration.Seconds;
            options.Progress!.Report(Math.Clamp(fraction, 0, 1));
        }
    }

    private static void Kill(Process process)
    {
        try
        {
            if (!process.HasExited)
            {
                process.Kill(entireProcessTree: true);
            }
        }
        catch (Exception exception) when (exception is InvalidOperationException or Win32Exception)
        {
            // もう終わっている
        }
    }
}

/// <summary>無応答の判定（テストできるように取り出したもの）。</summary>
internal static class StallRule
{
    /// <summary>出力の無い時間と CPU を使っていない時間の両方が timeout 以上なら無応答。</summary>
    public static bool IsStalled(long idleMilliseconds, long cpuIdleMilliseconds, long timeoutMilliseconds) =>
        idleMilliseconds >= timeoutMilliseconds && cpuIdleMilliseconds >= timeoutMilliseconds;
}
