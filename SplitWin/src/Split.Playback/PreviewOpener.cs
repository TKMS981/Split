using Split.Media.Probe;
using Split.Media.Proxy;

namespace Split.Playback;

/// <summary>開いたプレビュー。</summary>
public sealed record PreviewSource(SourceReaderFrameServer Frames, string PlaybackPath, bool UsesProxy) : IDisposable
{
    /// <summary>表示で回す角度（時計回り）。プロキシは ffmpeg が回転を画素に反映しているので 0。</summary>
    public int Rotation { get; init; }

    public void Dispose() => Frames.Dispose();
}

/// <summary>
/// プレビューを開く。まず Media Foundation でそのまま開き、開けなければ（コンテナ・コーデックに対応していない）
/// ffmpeg でプロキシを作って開く。ffmpeg が無ければ <see cref="MediaNotSupportedException"/> のまま返す（アプリが案内を出す）。
/// </summary>
public static class PreviewOpener
{
    public static async Task<PreviewSource> OpenAsync(string path, MediaInfo? info, ProxyService? proxies, FrameServerOptions? options = null,
        IProgress<double>? proxyProgress = null, CancellationToken cancellationToken = default)
    {
        FrameServerOptions direct = (options ?? new FrameServerOptions()) with { FrameRate = info?.FrameRate };
        try
        {
            SourceReaderFrameServer frames = await SourceReaderFrameServer.OpenAsync(path, direct).ConfigureAwait(false);
            return new PreviewSource(frames, path, UsesProxy: false) { Rotation = info?.Rotation ?? 0 };
        }
        catch (MediaNotSupportedException) when (proxies is not null && info is not null)
        {
            string proxy = await proxies.GetOrCreateAsync(path, info, proxyProgress, cancellationToken).ConfigureAwait(false);
            SourceReaderFrameServer frames = await SourceReaderFrameServer.OpenAsync(proxy, direct).ConfigureAwait(false);
            return new PreviewSource(frames, proxy, UsesProxy: true) { Rotation = 0 };
        }
    }
}
