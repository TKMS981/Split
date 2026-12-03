using Split.Core.Time;

namespace Split.Playback;

/// <summary>デコードしたフレーム（BGRA、上から下、行の詰め物なし）。</summary>
public sealed class DecodedFrame(long index, MediaTime time, int width, int height, byte[] pixels)
{
    public long Index { get; } = index;

    /// <summary>タイムライン上の開始時刻</summary>
    public MediaTime Time { get; } = time;

    public int Width { get; } = width;

    public int Height { get; } = height;

    public byte[] Pixels { get; } = pixels;

    public long Bytes => Pixels.LongLength;
}

/// <summary>
/// 前後のフレームのキャッシュ（新しく使った順。合計のバイト数で上限）。前のキーフレームから目的のフレームまでデコードした途中の
/// フレームも入れるので、コマ戻しはたいていキャッシュから返る。
/// </summary>
public sealed class FrameCache(long capacityBytes)
{
    private readonly Dictionary<long, LinkedListNode<DecodedFrame>> _byIndex = [];
    private readonly LinkedList<DecodedFrame> _recent = new();

    public long CapacityBytes { get; } = Math.Max(1, capacityBytes);

    public long Bytes { get; private set; }

    public int Count => _byIndex.Count;

    public bool TryGet(long index, out DecodedFrame frame)
    {
        if (_byIndex.TryGetValue(index, out LinkedListNode<DecodedFrame>? node))
        {
            _recent.Remove(node);
            _recent.AddFirst(node);
            frame = node.Value;
            return true;
        }

        frame = null!;
        return false;
    }

    public void Add(DecodedFrame frame)
    {
        ArgumentNullException.ThrowIfNull(frame);
        if (_byIndex.TryGetValue(frame.Index, out LinkedListNode<DecodedFrame>? existing))
        {
            Bytes -= existing.Value.Bytes;
            _recent.Remove(existing);
        }

        LinkedListNode<DecodedFrame> node = _recent.AddFirst(frame);
        _byIndex[frame.Index] = node;
        Bytes += frame.Bytes;
        while (Bytes > CapacityBytes && _recent.Count > 1)
        {
            DecodedFrame oldest = _recent.Last!.Value;
            _recent.RemoveLast();
            _byIndex.Remove(oldest.Index);
            Bytes -= oldest.Bytes;
        }
    }

    public void Clear()
    {
        _byIndex.Clear();
        _recent.Clear();
        Bytes = 0;
    }
}
