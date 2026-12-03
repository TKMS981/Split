namespace Split.Playback;

/// <summary>
/// NV12（限定範囲の YUV 4:2:0）を、縮小しながら BGRA に変える（Media Foundation が RGB32 を出せないときの予備）。
/// 縮小は最も近い画素を取る（プレビュー用）。幅 720 以上は BT.709、それ未満は BT.601 の係数を使う。
/// </summary>
internal static class Nv12Converter
{
    /// <param name="source">Y 面の先頭</param>
    /// <param name="pitch">1 行のバイト数</param>
    /// <param name="width">映像の幅（画素）</param>
    /// <param name="height">映像の高さ（画素）</param>
    /// <param name="allocatedHeight">Y 面の行数（詰め物を含む。UV 面は Y 面の後ろ）</param>
    public static unsafe byte[] ToBgra(byte* source, int pitch, int width, int height, int allocatedHeight, int outputWidth, int outputHeight)
    {
        byte[] output = new byte[outputWidth * outputHeight * 4];
        byte* uvPlane = source + ((long)pitch * allocatedHeight);
        bool bt709 = height >= 720;
        // 係数（×1024）: R = Y + a·V, G = Y − b·U − c·V, B = Y + d·U（Y は 255/219 倍、U・V は 255/224 倍）
        int a = bt709 ? 1836 : 1634, b = bt709 ? 218 : 401, c = bt709 ? 546 : 832, d = bt709 ? 2163 : 2066;
        fixed (byte* outputStart = output)
        {
            byte* target = outputStart;
            for (int oy = 0; oy < outputHeight; oy++)
            {
                int sy = (int)((long)oy * height / outputHeight);
                byte* row = source + ((long)sy * pitch);
                byte* uvRow = uvPlane + ((long)(sy / 2) * pitch);
                for (int ox = 0; ox < outputWidth; ox++)
                {
                    int sx = (int)((long)ox * width / outputWidth);
                    int y = ((row[sx] - 16) * 1192) + 512;   // 255/219 × 1024（+512 で四捨五入）
                    int u = uvRow[sx & ~1] - 128;
                    int v = uvRow[(sx & ~1) + 1] - 128;
                    target[0] = Clamp((y + (d * u)) >> 10);
                    target[1] = Clamp((y - (b * u) - (c * v)) >> 10);
                    target[2] = Clamp((y + (a * v)) >> 10);
                    target[3] = 255;
                    target += 4;
                }
            }
        }

        return output;
    }

    private static byte Clamp(int value) => (byte)Math.Clamp(value, 0, 255);
}
