using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.WindowsRuntime;
using Windows.Graphics.DirectX;
using Windows.Graphics.Imaging;
using Windows.Media;
using Windows.Media.Core;
using Windows.Media.Playback;

namespace Split.PreviewBench;

/// <summary>計測する素材（フレーム番号を 2 つの灰色の帯に埋め込んである）。</summary>
internal sealed record BenchMedia(string Name, string Path, int Width, int Height, int Fps, int FrameCount)
{
    public long FrameTicks(int index) => (long)Math.Round(index * 10_000_000.0 / Fps);

    /// <summary>フレームの中央の時刻（100ns）。境界の丸めで隣のフレームにならないように。</summary>
    public long MidFrameTicks(int index) => (long)Math.Round((index + 0.5) * 10_000_000.0 / Fps);
}

/// <summary>
/// 帯の明るさからフレーム番号を読む。生成は全範囲の灰色 v = 16 + 13 × (N mod 16)（左）/ 16 + 13 × ⌊N / 16⌋（右）で、
/// yuv420p へは限定範囲（Y = 16 + v × 219 / 255）で入っている。全範囲の値（ffmpeg の gray・BGRA）はそのまま、
/// デコーダーの Y（限定範囲）は <see cref="FromLimited"/> で全範囲へ戻してから読む。
/// </summary>
internal static class FrameCode
{
    public static int Decode(double leftFull, double rightFull) => Digit(leftFull) + (16 * Digit(rightFull));

    private static int Digit(double full) => (int)Math.Clamp(Math.Round((full - 16) / 13), 0, 15);

    /// <summary>限定範囲の Y → 全範囲の値。</summary>
    public static double FromLimited(double luma) => (luma - 16) * 255 / 219;
}

internal interface IPreviewEngine : IDisposable
{
    string Name { get; }

    /// <summary>開いて最初のフレームを得るまで。</summary>
    Task OpenAsync(BenchMedia media);

    /// <summary>そのフレームの中央の時刻へ移り、表示できるフレームの番号を返す。</summary>
    Task<int> SeekAsync(int frame);

    Task<int> StepForwardAsync();

    Task<int> StepBackwardAsync();
}

/// <summary>
/// Windows.Media.Playback.MediaPlayer（MediaPlayerElement の中身）。フレームサーバーのモードで D3D のサーフェスへ
/// 写してから読む（実際の表示も同じ経路で SwapChainPanel / Win2D に描く）。
/// </summary>
internal sealed class MediaPlayerEngine : IPreviewEngine
{
    private const int ReadWidth = 256;
    private const int ReadHeight = 144;
    private readonly MediaPlayer _player = new() { IsVideoFrameServerEnabled = true, AutoPlay = false, IsMuted = true };
    private readonly VideoFrame _surface = VideoFrame.CreateAsDirect3D11SurfaceBacked(DirectXPixelFormat.B8G8R8A8UIntNormalized, ReadWidth, ReadHeight);
    private readonly VideoFrame _software = new(BitmapPixelFormat.Bgra8, ReadWidth, ReadHeight);
    private TaskCompletionSource? _frame;

    public MediaPlayerEngine()
    {
        _player.VideoFrameAvailable += (_, _) =>
        {
            _player.CopyFrameToVideoSurface(_surface.Direct3DSurface);
            _frame?.TrySetResult();
        };
    }

    /// <summary>最初のフレームの時刻を原点にする（false なら Media Foundation の時刻のまま）</summary>
    public bool Compensate { get; init; } = true;

    public string Name => Compensate ? "MediaPlayer (frame server)" : "MediaPlayer, MF time as is";

    public async Task OpenAsync(BenchMedia media)
    {
        Media = media;
        if (Compensate)
        {
            OriginTicks = SourceReaderEngine.FirstSampleTicks(media.Path);
        }

        var opened = new TaskCompletionSource();
        _player.MediaOpened += (_, _) => opened.TrySetResult();
        _player.MediaFailed += (_, e) => opened.TrySetException(new InvalidOperationException(e.ErrorMessage));
        _player.Source = MediaSource.CreateFromUri(new Uri(media.Path));
        await opened.Task.WaitAsync(TimeSpan.FromSeconds(10));
        await SeekAsync(0);
    }

    public async Task<int> SeekAsync(int frame)
    {
        await AwaitFrame(() => _player.PlaybackSession.Position = TimeSpan.FromTicks(FrameTicksOf(frame)));
        return await ReadAsync();
    }

    public async Task<int> StepForwardAsync()
    {
        await AwaitFrame(_player.StepForwardOneFrame);
        return await ReadAsync();
    }

    public async Task<int> StepBackwardAsync()
    {
        await AwaitFrame(_player.StepBackwardOneFrame);
        return await ReadAsync();
    }

    public BenchMedia? Media { get; set; }

    /// <summary>最初のフレームの時刻（B フレームの遅れ。Media Foundation は MP4 の編集リストを差し引かない）</summary>
    public long OriginTicks { get; set; }

    private long FrameTicksOf(int frame) => Media!.MidFrameTicks(frame) + OriginTicks;

    private async Task AwaitFrame(Action request)
    {
        _frame = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        request();
        await _frame.Task.WaitAsync(TimeSpan.FromSeconds(5));
    }

    private async Task<int> ReadAsync()
    {
        await _surface.CopyToAsync(_software);
        var buffer = new Windows.Storage.Streams.Buffer(ReadWidth * ReadHeight * 4);
        _software.SoftwareBitmap.CopyToBuffer(buffer);
        byte[] pixels = buffer.ToArray();
        double Gray(int cx, int cy)
        {
            double sum = 0;
            int count = 0;
            for (int y = cy - 8; y < cy + 8; y++)
            {
                for (int x = cx - 8; x < cx + 8; x++)
                {
                    sum += pixels[((y * ReadWidth) + x) * 4 + 1];   // G
                    count++;
                }
            }

            return sum / count;   // BGRA はすでに全範囲
        }

        return FrameCode.Decode(Gray(ReadWidth / 4, ReadHeight / 2), Gray(ReadWidth * 3 / 4, ReadHeight / 2));
    }

    public void Dispose()
    {
        _player.Dispose();
        _surface.Dispose();
        _software.Dispose();
    }
}

/// <summary>
/// IMFSourceReader（同期）。シークは前のキーフレームへ移ってから、目的のフレームまでデコードして捨てる（正確なシーク）。
/// hardware が true なら D3D11 のデバイスマネージャーを渡してハードウェアでデコードする（読み出しのコピーも含めて計る）。
/// </summary>
internal sealed class SourceReaderEngine(bool hardware) : IPreviewEngine
{
    private IMFSourceReader? _reader;
    private BenchMedia? _media;
    private int _current = -1;
    private long _lastTime;
    private long _origin;

    /// <summary>最初のフレームの時刻を原点にする（false なら Media Foundation の時刻のまま）</summary>
    public bool Compensate { get; init; } = true;

    /// <summary>最初に読めるフレームの時刻（100ns）。</summary>
    public static long FirstSampleTicks(string path)
    {
        using var probe = new SourceReaderEngine(false) { Compensate = false };
        probe.OpenAsync(new BenchMedia("probe", path, 64, 36, 30, 1)).GetAwaiter().GetResult();
        return probe._lastTime;
    }

    public string Name => (hardware ? "IMFSourceReader (D3D11 / hardware)" : "IMFSourceReader (software)") + (Compensate ? "" : ", MF time as is");

    public Task OpenAsync(BenchMedia media)
    {
        _media = media;
        Mf.Check(Mf.MFStartup(0x00020070, 0), "MFStartup");
        Mf.Check(Mf.MFCreateAttributes(out IMFAttributes attributes, 4), "MFCreateAttributes");
        if (hardware)
        {
            Mf.Check(Mf.D3D11CreateDevice(IntPtr.Zero, 1 /* HARDWARE */, IntPtr.Zero, 0x800 /* VIDEO_SUPPORT */ | 0x20 /* BGRA */,
                IntPtr.Zero, 0, 7, out IntPtr device, out _, out IntPtr context), "D3D11CreateDevice");
            Marshal.Release(context);
            Mf.Check(Marshal.QueryInterface(device, in Mf.IidMultithread, out IntPtr multithreadPtr), "QI ID3D10Multithread");
            var multithread = (ID3D10Multithread)Marshal.GetObjectForIUnknown(multithreadPtr);
            multithread.SetMultithreadProtected(1);
            Marshal.Release(multithreadPtr);
            Mf.Check(Mf.MFCreateDXGIDeviceManager(out int token, out IMFDXGIDeviceManager manager), "MFCreateDXGIDeviceManager");
            Mf.Check(manager.ResetDevice(device, token), "ResetDevice");
            Mf.Check(attributes.SetUnknown(ref Mf.D3DManager, manager), "SetUnknown D3D manager");
            Mf.Check(attributes.SetUINT32(ref Mf.EnableAdvancedVideoProcessing, 1), "advanced video processing");
        }
        else
        {
            Mf.Check(attributes.SetUINT32(ref Mf.EnableVideoProcessing, 1), "video processing");
        }

        Mf.Check(Mf.MFCreateSourceReaderFromURL(media.Path, attributes, out IMFSourceReader reader), "MFCreateSourceReaderFromURL");
        Mf.Check(reader.SetStreamSelection(Mf.AllStreams, 0), "deselect");
        Mf.Check(reader.SetStreamSelection(Mf.FirstVideoStream, 1), "select video");
        Mf.Check(Mf.MFCreateMediaType(out IMFMediaType type), "MFCreateMediaType");
        Mf.Check(type.SetGUID(ref Mf.MajorType, ref Mf.MediaTypeVideo), "major type");
        Mf.Check(type.SetGUID(ref Mf.Subtype, ref Mf.FormatNv12), "subtype");
        Mf.Check(reader.SetCurrentMediaType(Mf.FirstVideoStream, IntPtr.Zero, type), "SetCurrentMediaType NV12");
        _reader = reader;
        _current = ReadNext() ?? throw new InvalidOperationException("no first frame");
        _origin = Compensate ? _lastTime : 0;
        return Task.CompletedTask;
    }

    public Task<int> SeekAsync(int frame)
    {
        long target = _media!.MidFrameTicks(frame) + _origin;
        Guid format = Guid.Empty;
        PropVariant position = PropVariant.FromInt64(_media.FrameTicks(frame) + _origin);
        Mf.Check(_reader!.SetCurrentPosition(ref format, ref position), "SetCurrentPosition");
        // 前のキーフレームから、目的の時刻を含むフレームまでデコードして捨てる
        int? found;
        do
        {
            found = ReadNext();
        }
        while (found is not null && _lastTime + (10_000_000L / _media.Fps) <= target);

        _current = found ?? _current;
        return Task.FromResult(_current);
    }

    public Task<int> StepForwardAsync()
    {
        _current = ReadNext() ?? _current;
        return Task.FromResult(_current);
    }

    public Task<int> StepBackwardAsync() => SeekAsync(Math.Max(0, _current - 1));

    /// <summary>次のフレームを読み、帯からフレーム番号を返す（終わりなら null）。</summary>
    private int? ReadNext()
    {
        while (true)
        {
            Mf.Check(_reader!.ReadSample(Mf.FirstVideoStream, 0, out _, out int flags, out long time, out IMFSample? sample), "ReadSample");
            if ((flags & Mf.EndOfStream) != 0)
            {
                return null;
            }

            if (sample is null)
            {
                continue;   // 形式の変更などの知らせ
            }

            _lastTime = time;
            try
            {
                return ReadCode(sample);
            }
            finally
            {
                Marshal.ReleaseComObject(sample);
            }
        }
    }

    private int ReadCode(IMFSample sample)
    {
        Mf.Check(sample.GetBufferByIndex(0, out IMFMediaBuffer buffer), "GetBufferByIndex");
        try
        {
            var buffer2D = (IMF2DBuffer)buffer;
            Mf.Check(buffer2D.Lock2D(out IntPtr scanline0, out int pitch), "Lock2D");
            try
            {
                int width = _media!.Width, height = _media.Height;
                double Luma(int cx, int cy)
                {
                    double sum = 0;
                    int count = 0;
                    for (int y = cy - 16; y < cy + 16; y++)
                    {
                        for (int x = cx - 16; x < cx + 16; x++)
                        {
                            sum += Marshal.ReadByte(scanline0, (y * pitch) + x);
                            count++;
                        }
                    }

                    return FrameCode.FromLimited(sum / count);
                }

                return FrameCode.Decode(Luma(width / 4, height / 2), Luma(width * 3 / 4, height / 2));
            }
            finally
            {
                buffer2D.Unlock2D();
            }
        }
        finally
        {
            Marshal.ReleaseComObject(buffer);
        }
    }

    public void Dispose()
    {
        if (_reader is not null)
        {
            Marshal.ReleaseComObject(_reader);
        }
    }
}

/// <summary>
/// 旧 Python 版のやり方: シークのたびに ffmpeg を起動して 1 フレームだけ正確にデコードする（-ss を入力の前、灰色で縮小して受け取る）。
/// </summary>
internal sealed class FFmpegPerSeekEngine(string ffmpegPath) : IPreviewEngine
{
    private BenchMedia? _media;
    private int _current;

    public string Name => "ffmpeg per seek (old version)";

    public async Task OpenAsync(BenchMedia media)
    {
        _media = media;
        _current = await SeekAsync(0);
    }

    public async Task<int> SeekAsync(int frame)
    {
        // -ss は「その時刻以降の最初のフレーム」を出すので、フレームの開始の 1/4 フレーム前を渡す
        double seconds = Math.Max(0, (frame - 0.25) / _media!.Fps);
        var info = new ProcessStartInfo(ffmpegPath) { UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true };
        foreach (string argument in new[]
        {
            "-hide_banner", "-nostdin", "-v", "error", "-ss", seconds.ToString("F6", System.Globalization.CultureInfo.InvariantCulture),
            "-protocol_whitelist", "file", "-i", "file:" + _media.Path, "-frames:v", "1", "-vf", "scale=64:36:flags=area", "-f", "rawvideo",
            "-pix_fmt", "gray", "-",
        })
        {
            info.ArgumentList.Add(argument);
        }

        using Process process = Process.Start(info)!;
        _ = process.StandardError.ReadToEndAsync();
        using var memory = new MemoryStream();
        await process.StandardOutput.BaseStream.CopyToAsync(memory);
        await process.WaitForExitAsync();
        byte[] pixels = memory.ToArray();
        if (pixels.Length < 64 * 36)
        {
            throw new InvalidOperationException("ffmpeg returned no frame");
        }

        double Luma(int cx) => Enumerable.Range(14, 8).SelectMany(y => Enumerable.Range(cx - 4, 8).Select(x => (double)pixels[(y * 64) + x])).Average();
        _current = FrameCode.Decode(Luma(16), Luma(48));
        return _current;
    }

    public Task<int> StepForwardAsync() => SeekAsync(Math.Min(_media!.FrameCount - 1, _current + 1));

    public Task<int> StepBackwardAsync() => SeekAsync(Math.Max(0, _current - 1));

    public void Dispose()
    {
    }
}
