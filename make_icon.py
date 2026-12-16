# -*- coding: utf-8 -*-
"""生成 KLinePro 的 TV 风格图标（PNG + 多尺寸 ICO）。"""
import os
from PIL import Image, ImageDraw

S = 512                      # 主画布
OUT_DIR = os.path.dirname(os.path.abspath(__file__))

BG      = (19, 23, 34, 255)      # #131722 TradingView 深色
BORDER  = (42, 46, 51, 255)
UP      = (38, 166, 154, 255)    # #26A69A
DOWN    = (239, 83, 80, 255)     # #EF5350
GRID    = (255, 255, 255, 22)


def rounded_rect_mask(size, radius):
    m = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(m)
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=radius, fill=255)
    return m


def draw_icon(size=S):
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    r = int(size * 0.22)
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=r, fill=BG)

    # 细网格，营造行情软件质感
    for i in range(1, 4):
        y = size * i / 4
        d.line([(size * 0.10, y), (size * 0.90, y)], fill=GRID, width=max(1, size // 400))

    # 四根蜡烛：位置、实体上下、影线上下（归一化 0..1，y 向下）
    candles = [
        # x,    bodyTop, bodyBot, wickTop, wickBot, up?
        (0.20, 0.52, 0.74, 0.44, 0.82, True),
        (0.40, 0.34, 0.56, 0.24, 0.66, False),
        (0.60, 0.40, 0.62, 0.30, 0.70, True),
        (0.80, 0.22, 0.46, 0.14, 0.56, False),
    ]
    bw = size * 0.105
    wick = max(2, int(size * 0.018))

    for (x, bt, bb, wt, wb, up) in candles:
        col = UP if up else DOWN
        cx = size * x
        # 影线
        d.rounded_rectangle(
            [cx - wick / 2, size * wt, cx + wick / 2, size * wb],
            radius=wick / 2, fill=col)
        # 实体
        d.rounded_rectangle(
            [cx - bw / 2, size * bt, cx + bw / 2, size * bb],
            radius=max(2, int(size * 0.012)), fill=col)

    # 边框
    d.rounded_rectangle([1, 1, size - 2, size - 2], radius=r,
                        outline=BORDER, width=max(2, size // 128))
    return img


def main():
    big = draw_icon(S)
    # 只保留圆角内的像素（外部透明）
    mask = rounded_rect_mask(S, int(S * 0.22))
    out = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    out.paste(big, (0, 0), mask)

    png = os.path.join(OUT_DIR, "icon.png")
    out.resize((256, 256), Image.LANCZOS).save(png)
    print(f"  PNG: {png}")

    ico = os.path.join(OUT_DIR, "icon.ico")
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    frames = [out.resize(s, Image.LANCZOS) for s in sizes]
    frames[0].save(ico, format="ICO", sizes=sizes, append_images=frames[1:])
    print(f"  ICO: {ico}  ({os.path.getsize(ico)/1024:.1f} KB, {len(sizes)} 种尺寸)")


if __name__ == "__main__":
    main()
