#!/usr/bin/env python3
"""アプリアイコンを生成する。

    python tools/make_icon.py

assets/icon.png（1024x1024）と assets/icon.ico（16〜256px のマルチサイズ）を
書き出す。macOS 用の icon.icns も、環境が対応していれば同時に作る。

意匠は「アクセントブルーの角丸タイルに、切り離された再生マーク」。
Split の accent (#0a84ff) を基調にしており、16px でも再生マークとして
判別できるよう、分割の隙間は輪郭を壊さない幅に抑えている。
"""

from __future__ import annotations

import os
import sys

from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(os.path.dirname(HERE), "assets")

MASTER = 1024                     # 原寸 (ここから各サイズへ縮小する)
SUPERSAMPLE = 2                   # 縁を滑らかにするための倍率
ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)

# 背景の角丸タイル (上から下へ少しだけ暗くする)
TOP_COLOR = (61, 155, 255)        # #3d9bff
BOTTOM_COLOR = (10, 111, 224)     # #0a6fe0
CORNER_RATIO = 0.205              # 角丸の半径 (辺に対する比率)
MARGIN_RATIO = 0.031              # 角が切れないための余白

MARK_COLOR = (255, 255, 255, 255)
SPLIT_GAP_RATIO = 0.055           # 再生マークを割る隙間の幅


def _gradient(size: int) -> Image.Image:
    """縦方向のグラデーション。"""
    base = Image.new("RGB", (1, size))
    pixels = base.load()
    for y in range(size):
        ratio = y / float(max(1, size - 1))
        pixels[0, y] = tuple(
            int(round(TOP_COLOR[i] + (BOTTOM_COLOR[i] - TOP_COLOR[i]) * ratio))
            for i in range(3)
        )
    return base.resize((size, size), Image.NEAREST)


def _tile_mask(size: int) -> Image.Image:
    """角丸タイルの形。"""
    mask = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(mask)
    margin = size * MARGIN_RATIO
    draw.rounded_rectangle(
        (margin, margin, size - margin - 1, size - margin - 1),
        radius=size * CORNER_RATIO, fill=255)
    return mask


def _play_mark(size: int) -> Image.Image:
    """切り離された再生マーク (白)。"""
    mark = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(mark)

    left = size * 0.355
    right = size * 0.735
    top = size * 0.255
    bottom = size * 0.745
    draw.polygon([(left, top), (left, bottom), (right, size / 2.0)], fill=255)

    # 縦に切れ目を入れて「切り出し」を表す
    gap = size * SPLIT_GAP_RATIO
    cut = left + (right - left) * 0.47
    draw.rectangle((cut - gap / 2.0, 0, cut + gap / 2.0, size), fill=0)
    return mark


def build_master() -> Image.Image:
    """原寸のアイコン画像 (RGBA) を作る。"""
    size = MASTER * SUPERSAMPLE
    icon = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    tile = _gradient(size).convert("RGBA")
    icon.paste(tile, (0, 0), _tile_mask(size))

    mark = Image.new("RGBA", (size, size), MARK_COLOR)
    icon.paste(mark, (0, 0), _play_mark(size))
    return icon.resize((MASTER, MASTER), Image.LANCZOS)


def main() -> int:
    os.makedirs(ASSETS, exist_ok=True)
    master = build_master()

    png_path = os.path.join(ASSETS, "icon.png")
    master.save(png_path)
    print("書き出し: {} ({}x{})".format(png_path, *master.size))

    # .ico は縮小してから詰める。Pillow に任せると小さいサイズが甘くなる。
    ico_path = os.path.join(ASSETS, "icon.ico")
    frames = [master.resize((s, s), Image.LANCZOS) for s in ICO_SIZES]
    frames[-1].save(ico_path, format="ICO",
                    sizes=[(s, s) for s in ICO_SIZES],
                    append_images=frames[:-1])
    print("書き出し: {} ({} サイズ)".format(ico_path, len(ICO_SIZES)))

    # macOS 用。Pillow が対応していない環境では飛ばす (mac 側で iconutil を使う)
    icns_path = os.path.join(ASSETS, "icon.icns")
    try:
        master.save(icns_path, format="ICNS")
        print("書き出し: {}".format(icns_path))
    except Exception as exc:
        print("icon.icns は作れませんでした ({}).".format(exc))
        print("  macOS では assets/README.md の iconutil の手順で作成してください。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
