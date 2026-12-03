using System.Collections.Concurrent;
using System.Runtime.InteropServices;
using Split.Core.Time;
using Split.Playback.Interop;

namespace Split.Playback;

/// <summary>Media Foundation でそのまま開けない（コンテナ・コーデックに対応していない）。プロキシを作れば開ける。</summary>
public sealed class MediaNotSupportedException : Exception
{
    public MediaNotSupportedException()
    {
    }

    public MediaNotSupportedException(string message)
        : base(message)
    {
    }

    public MediaNotSupportedException(string message, Exception innerException)
        : base(message, innerException)
    {
    }
}

public sealed record FrameServerOptions
{
    /// <summary>出力（プレビュー）の大きさの上限。縦横比を保って収める</summary>
    public int MaxWidth { get; init; } = 1280;

    public int MaxHeight { get; init; } = 720;

    /// <summary>前後のフレームのキャッシュの上限（バイト）</summary>
    public long CacheBytes { get; init; } = 256L << 20;

    /// <summary>ハードウェアデコード（D3D11）を先に試す</summary>
    public bool PreferHardware { get; init; } = true;

    /// <summary>素材のフレームレート（ffprobe の値）。無ければ Media Foundation の値</summary>
    public FrameRate? FrameRate { get; init; }
}

/// <summary>計測・テスト用の数。</summary>
public sealed class FrameServerStats
{
    public int Seeks { get; internal set; }

    public int Decoded { get; internal set; }

    public int CacheHits { get; internal set; }
}

/// <summary>
/// IMFSourceReader によるフレームサーバー（停止中の表示・シーク・コマ送り・コマ戻し）。docs/PREVIEW-EXPERIMENT.md の結論。
///
/// - 最初のフレームの時刻を原点にする（B フレームの遅れ。<see cref="PlaybackClock"/>）
/// - 正確なシーク: 前のキーフレームへ移ってから、目的のフレームまでデコードする。途中のフレームもキャッシュに入れる
/// - 少し先へのフレーム要求はシークせずにデコードを続ける
/// - 要求は最新のものだけを処理する（スクラブで古い要求を溜めない）。古い要求は取り消される
/// - Media Foundation の呼び出しはすべて専用のスレッドで行う
/// </summary>
public sealed class SourceReaderFrameServer : IDisposable
{
    private readonly FrameServerOptions _options;
    private readonly Thread _thread;
    private readonly AutoResetEvent _wake = new(false);
    private readonly ConcurrentQueue<Action> _work = new();
    private readonly Lock _gate = new();
    private readonly FrameCache _cache;
    private (long Index, TaskCompletionSource<DecodedFrame> Done)? _pending;
    private volatile bool _stopping;

    // ここから下は専用のスレッドだけが触る
    private IMFSourceReader? _reader;
    private bool _rgbOutput;
    private int _stride;
    private long _nextIndex = -1;

    private SourceReaderFrameServer(FrameServerOptions options)
    {
        _options = options;
        _cache = new FrameCache(options.CacheBytes);
        _thread = new Thread(Run) { IsBackground = true, Name = "Split frame server" };
        _thread.Start();
    }

    public PlaybackClock Clock { get; private set; }

    public int SourceWidth { get; private set; }

    public int SourceHeight { get; private set; }

    public int OutputWidth { get; private set; }

    public int OutputHeight { get; private set; }

    /// <summary>Media Foundation が報告する長さ（無ければ 0）</summary>
    public MediaTime Duration { get; private set; }

    public bool UsesHardware { get; private set; }

    /// <summary>Media Foundation が RGB32 を出している（ソフトウェアの経路。false なら NV12 を CPU で変換）</summary>
    public bool UsesRgbOutput => _rgbOutput;

    public FrameServerStats Stats { get; } = new();

    /// <summary>開く。Media Foundation で開けなければ <see cref="MediaNotSupportedException"/>。</summary>
    public static async Task<SourceReaderFrameServer> OpenAsync(string path, FrameServerOptions? options = null)
    {
        ArgumentNullException.ThrowIfNull(path);
        var server = new SourceReaderFrameServer(options ?? new FrameServerOptions());
        var opened = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        server.Post(() =>
        {
            try
            {
                server.OpenOnWorker(Path.GetFullPath(path));
                opened.SetResult();
            }
            catch (Exception exception)
            {
                opened.SetException(exception);
            }
        });
        try
        {
            await opened.Task.ConfigureAwait(false);
        }
        catch
        {
            server.Dispose();
            throw;
        }

        return server;
    }

    /// <summary>
    /// フレームを返す。新しい要求が来ると、まだ始めていない古い要求は取り消される（<see cref="OperationCanceledException"/>）。
    /// </summary>
    public Task<DecodedFrame> GetFrameAsync(long index)
    {
        var done = new TaskCompletionSource<DecodedFrame>(TaskCreationOptions.RunContinuationsAsynchronously);
        lock (_gate)
        {
            _pending?.Done.TrySetCanceled();
            _pending = (Math.Max(0, index), done);
        }

        _wake.Set();
        return done.Task;
    }

    private void Post(Action action)
    {
        _work.Enqueue(action);
        _wake.Set();
    }

    private void Run()
    {
        while (!_stopping)
        {
            _wake.WaitOne();
            while (_work.TryDequeue(out Action? action))
            {
                action();
            }

            while (true)
            {
                (long Index, TaskCompletionSource<DecodedFrame> Done)? request;
                lock (_gate)
                {
                    request = _pending;
                    _pending = null;
                }

                if (request is not { } item)
                {
                    break;
                }

                try
                {
                    item.Done.TrySetResult(Serve(item.Index));
                }
                catch (Exception exception)
                {
                    item.Done.TrySetException(exception);
                }
            }
        }

        Release();
    }

    // ------------------------------------------------------------------ 開く

    private void OpenOnWorker(string path)
    {
        Mf.Check(Mf.MFStartup(0x00020070, 0), "MFStartup");
        Exception? hardwareFailure = null;
        if (_options.PreferHardware)
        {
            try
            {
                CreateReader(path, hardware: true);
                UsesHardware = true;
            }
            catch (Exception exception) when (exception is COMException or MediaNotSupportedException)
            {
                hardwareFailure = exception;
                ReleaseReader();
            }
        }

        if (_reader is null)
        {
            try
            {
                CreateReader(path, hardware: false);
            }
            catch (COMException exception)
            {
                throw new MediaNotSupportedException($"Media Foundation cannot open this file (0x{exception.HResult:X8})", hardwareFailure ?? exception);
            }
        }

        // 最初のフレーム: その時刻を原点にする
        if (ReadSample() is not (long firstTicks, DecodedFrameData data))
        {
            throw new MediaNotSupportedException("no video frame could be decoded");
        }

        MediaTime origin = MediaTime.FromValue(firstTicks, 10_000_000);
        Clock = new PlaybackClock(origin, _options.FrameRate ?? ReadFrameRate() ?? new FrameRate(30));
        _cache.Add(data.ToFrame(0, MediaTime.Zero));
        _nextIndex = 1;
        Stats.Decoded++;
    }

    private void CreateReader(string path, bool hardware)
    {
        Mf.Check(Mf.MFCreateAttributes(out IMFAttributes attributes, 4), "MFCreateAttributes");
        if (hardware)
        {
            Mf.Check(Mf.D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0x800 | 0x20, IntPtr.Zero, 0, 7, out IntPtr device, out _, out IntPtr context),
                "D3D11CreateDevice");
            Marshal.Release(context);
            try
            {
                Mf.Check(Marshal.QueryInterface(device, in Mf.IidMultithread, out IntPtr multithreadPointer), "ID3D10Multithread");
                var multithread = (ID3D10Multithread)Marshal.GetObjectForIUnknown(multithreadPointer);
                multithread.SetMultithreadProtected(1);
                Marshal.Release(multithreadPointer);
                Mf.Check(Mf.MFCreateDXGIDeviceManager(out int token, out IMFDXGIDeviceManager manager), "MFCreateDXGIDeviceManager");
                Mf.Check(manager.ResetDevice(device, token), "ResetDevice");
                Mf.Check(attributes.SetUnknown(ref Mf.D3DManager, manager), "D3D manager");
            }
            finally
            {
                Marshal.Release(device);
            }

            // 映像処理（advanced video processing）は入れない。入れるとフレームレートの変換が働き、Media Foundation の
            // Matroska が報告する誤ったフレームレート（30fps の MKV / WebM を 15fps）に合わせてフレームを間引いた。
            // デコーダーの NV12 をそのまま受け取り、色の変換と縮小は CPU で行う
        }
        else
        {
            Mf.Check(attributes.SetUINT32(ref Mf.EnableVideoProcessing, 1), "video processing");
        }

        Mf.Check(Mf.MFCreateSourceReaderFromURL(path, attributes, out IMFSourceReader reader), "MFCreateSourceReaderFromURL");
        _reader = reader;
        Mf.Check(reader.SetStreamSelection(Mf.AllStreams, 0), "deselect streams");
        if (reader.SetStreamSelection(Mf.FirstVideoStream, 1) < 0)
        {
            throw new MediaNotSupportedException("no video stream");
        }

        Mf.Check(reader.GetNativeMediaType(Mf.FirstVideoStream, 0, out IMFMediaType native), "native type");
        Mf.Check(native.GetUINT64(ref Mf.FrameSize, out long size), "frame size");
        SourceWidth = (int)(size >> 32);
        SourceHeight = (int)(size & 0xFFFFFFFF);

        (OutputWidth, OutputHeight) = Fit(SourceWidth, SourceHeight, _options.MaxWidth, _options.MaxHeight);
        Marshal.ReleaseComObject(native);

        // ハードウェア: デコーダーの NV12（CPU で変換・縮小）。ソフトウェア: 映像処理で RGB32（元の大きさ。CPU で縮小）、だめなら NV12
        if (hardware)
        {
            _rgbOutput = false;
            if (!TrySetOutput(Mf.FormatNv12, 0, 0))
            {
                throw new MediaNotSupportedException("no hardware decoder output for this video");
            }
        }
        else
        {
            _rgbOutput = TrySetOutput(Mf.FormatRgb32, 0, 0);
            if (!_rgbOutput && !TrySetOutput(Mf.FormatNv12, 0, 0))
            {
                throw new MediaNotSupportedException("no decoder for this video");
            }
        }

        if (reader.GetPresentationAttribute(Mf.MediaSource, ref Mf.PresentationDuration, out PropVariant duration) >= 0)
        {
            Duration = MediaTime.FromValue(duration.Value, 10_000_000);
        }
    }

    private bool TrySetOutput(Guid subtype, int width, int height)
    {
        Mf.Check(Mf.MFCreateMediaType(out IMFMediaType type), "MFCreateMediaType");
        try
        {
            type.SetGUID(ref Mf.MajorType, ref Mf.MediaTypeVideo);
            Guid subtypeKey = Mf.Subtype;
            type.SetGUID(ref subtypeKey, ref subtype);
            if (width > 0)
            {
                type.SetUINT64(ref Mf.FrameSize, ((long)width << 32) | (uint)height);
            }

            if (_reader!.SetCurrentMediaType(Mf.FirstVideoStream, IntPtr.Zero, type) < 0)
            {
                return false;
            }

            Mf.Check(_reader.GetCurrentMediaType(Mf.FirstVideoStream, out IMFMediaType current), "current type");
            current.GetUINT64(ref Mf.FrameSize, out long actual);
            _stride = current.GetUINT32(ref Mf.DefaultStride, out int stride) >= 0 ? stride : 0;
            Marshal.ReleaseComObject(current);
            return width == 0 || ((int)(actual >> 32) == width && (int)(actual & 0xFFFFFFFF) == height);
        }
        finally
        {
            Marshal.ReleaseComObject(type);
        }
    }

    private FrameRate? ReadFrameRate()
    {
        if (_reader!.GetNativeMediaType(Mf.FirstVideoStream, 0, out IMFMediaType native) < 0)
        {
            return null;
        }

        try
        {
            if (native.GetUINT64(ref Mf.FrameRate, out long packed) < 0)
            {
                return null;
            }

            long numerator = packed >> 32, denominator = packed & 0xFFFFFFFF;
            return numerator > 0 && denominator > 0 ? FrameRate.Approximately((double)numerator / denominator) : null;
        }
        finally
        {
            Marshal.ReleaseComObject(native);
        }
    }

    private static (int Width, int Height) Fit(int width, int height, int maxWidth, int maxHeight)
    {
        if (width <= 0 || height <= 0)
        {
            return (2, 2);
        }

        double scale = Math.Min(1, Math.Min((double)maxWidth / width, (double)maxHeight / height));
        int w = Math.Max(2, (int)Math.Round(width * scale / 2) * 2);
        int h = Math.Max(2, (int)Math.Round(height * scale / 2) * 2);
        return (w, h);
    }

    // ------------------------------------------------------------------ フレーム

    private DecodedFrame Serve(long index)
    {
        if (_cache.TryGet(index, out DecodedFrame cached))
        {
            Stats.CacheHits++;
            return cached;
        }

        long forwardWindow = Math.Max(30, (long)Math.Ceiling(Clock.Rate.Fps * 2));
        if (_nextIndex < 0 || index < _nextIndex || index - _nextIndex > forwardWindow)
        {
            Guid format = Guid.Empty;
            // 長さより後へはシークできない（Media Foundation が失敗する）ので、最後のフレームの手前に収める
            long ticks = Clock.SeekTicks(index);
            if (Duration > MediaTime.Zero)
            {
                long lastTicks = (Duration - Clock.Rate.FrameDuration).ToValue(10_000_000);
                ticks = Math.Max(0, Math.Min(ticks, lastTicks));
            }

            PropVariant position = PropVariant.FromInt64(ticks);
            Mf.Check(_reader!.SetCurrentPosition(ref format, ref position), "SetCurrentPosition");
            Stats.Seeks++;
            _nextIndex = -1;
        }

        // 表示されるフレーム = 開始がその時刻以前の最後のフレーム。フレームの抜け（AVI の空き・可変フレームレート）では
        // 前のフレームが表示され続ける（ffmpeg の時間軸と同じ）
        DecodedFrame? last = null;
        while (ReadSample() is (long ticks, DecodedFrameData data))
        {
            long frameIndex = Clock.FrameAtSampleTime(ticks);
            DecodedFrame frame = data.ToFrame(frameIndex, Clock.TimelineTime(frameIndex));
            _cache.Add(frame);
            Stats.Decoded++;
            _nextIndex = frameIndex + 1;
            if (frameIndex == index || (frameIndex > index && last is null))
            {
                return frame;
            }

            if (frameIndex > index)
            {
                return last!;
            }

            last = frame;
        }

        // 終わりまで読んだ（最後のフレームより後を求められた）: 最後に読めたフレームを返す
        _nextIndex = -1;
        return last ?? (_cache.TryGet(index - 1, out DecodedFrame previous) ? previous : throw new InvalidOperationException("no frame at the end"));
    }

    private readonly record struct DecodedFrameData(byte[] Pixels, int Width, int Height)
    {
        public DecodedFrame ToFrame(long index, MediaTime time) => new(index, time, Width, Height, Pixels);
    }

    /// <summary>次のサンプルを読んで BGRA にする。終わりなら null。</summary>
    private (long Ticks, DecodedFrameData Data)? ReadSample()
    {
        while (true)
        {
            Mf.Check(_reader!.ReadSample(Mf.FirstVideoStream, 0, out _, out int flags, out long ticks, out IMFSample? sample), "ReadSample");
            if ((flags & Mf.EndOfStream) != 0)
            {
                if (sample is not null)
                {
                    Marshal.ReleaseComObject(sample);
                }

                return null;
            }

            if (sample is null)
            {
                continue;
            }

            try
            {
                return (ticks, Convert(sample));
            }
            finally
            {
                Marshal.ReleaseComObject(sample);
            }
        }
    }

    private unsafe DecodedFrameData Convert(IMFSample sample)
    {
        Mf.Check(sample.GetBufferByIndex(0, out IMFMediaBuffer buffer), "GetBufferByIndex");
        try
        {
            if (buffer is IMF2DBuffer buffer2D && buffer2D.Lock2D(out IntPtr scanline0, out int pitch) >= 0)
            {
                try
                {
                    return ConvertLocked((byte*)scanline0, pitch, buffer);
                }
                finally
                {
                    buffer2D.Unlock2D();
                }
            }

            // 2D で読めない緩衝: 連続した形で読む（行の幅は既定の stride、無ければ幅）
            Mf.Check(buffer.Lock(out IntPtr start, out _, out int length), "Lock");
            try
            {
                int fallbackPitch = _stride != 0 ? Math.Abs(_stride) : (_rgbOutput ? OutputWidth * 4 : SourceWidth);
                return ConvertLocked((byte*)start, fallbackPitch, buffer, length);
            }
            finally
            {
                buffer.Unlock();
            }
        }
        finally
        {
            Marshal.ReleaseComObject(buffer);
        }
    }

    private unsafe DecodedFrameData ConvertLocked(byte* scanline0, int pitch, IMFMediaBuffer buffer, int knownLength = 0)
    {
        if (_rgbOutput)
        {
            // 元の大きさの RGB32 を、最も近い画素を取って縮小する（下から上の画像は pitch が負）
            int width = OutputWidth, height = OutputHeight;
            byte[] pixels = new byte[width * height * 4];
            fixed (byte* target = pixels)
            {
                uint* destination = (uint*)target;
                for (int y = 0; y < height; y++)
                {
                    uint* row = (uint*)(scanline0 + ((long)(y * (long)SourceHeight / height) * pitch));
                    for (int x = 0; x < width; x++)
                    {
                        *destination++ = row[x * (long)SourceWidth / width] | 0xFF000000;
                    }
                }
            }

            return new DecodedFrameData(pixels, width, height);
        }

        int length = knownLength;
        if (length == 0)
        {
            buffer.GetCurrentLength(out length);
        }

        // NV12: Y 面の行数（詰め物を含む）は長さから求める（1080 → 1088 など）
        int allocatedHeight = pitch > 0 && length > 0 ? Math.Max(SourceHeight, (int)((long)length * 2 / 3 / pitch)) : SourceHeight;
        byte[] bgra = Nv12Converter.ToBgra(scanline0, pitch, SourceWidth, SourceHeight, allocatedHeight, OutputWidth, OutputHeight);
        return new DecodedFrameData(bgra, OutputWidth, OutputHeight);
    }

    // ------------------------------------------------------------------ 後始末

    private void ReleaseReader()
    {
        if (_reader is not null)
        {
            Marshal.ReleaseComObject(_reader);
            _reader = null;
        }
    }

    private void Release()
    {
        ReleaseReader();
        _cache.Clear();
        lock (_gate)
        {
            _pending?.Done.TrySetCanceled();
            _pending = null;
        }
    }

    public void Dispose()
    {
        if (_stopping)
        {
            return;
        }

        _stopping = true;
        _wake.Set();
        if (Thread.CurrentThread != _thread)
        {
            _thread.Join(TimeSpan.FromSeconds(5));
        }

        _wake.Dispose();
    }
}
