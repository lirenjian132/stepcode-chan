"""从修正版正面立绘抠像，并生成 Vidu 用的绿幕参考图。

输入：outputs/fix/front.png（白底 2K）
输出：video/refs-v2/ 下的透明抠像与四张绿幕参考图
"""

from collections import deque
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "outputs" / "fix" / "front.png"
OUT = ROOT / "video" / "refs-v2"
GREEN = (0, 255, 0)


def cutout(image: Image.Image) -> Image.Image:
    arr = np.array(image.convert("RGB"))
    h, w = arr.shape[:2]
    r, g, b = arr[:, :, 0].astype(int), arr[:, :, 1].astype(int), arr[:, :, 2].astype(int)
    low, high = np.minimum(np.minimum(r, g), b), np.maximum(np.maximum(r, g), b)
    candidate = (low >= 232) & ((high - low) <= 18)

    filled = np.zeros((h, w), dtype=bool)
    queue = deque()
    for x in range(w):
        for y in (0, h - 1):
            if candidate[y, x] and not filled[y, x]:
                filled[y, x] = True
                queue.append((y, x))
    for y in range(h):
        for x in (0, w - 1):
            if candidate[y, x] and not filled[y, x]:
                filled[y, x] = True
                queue.append((y, x))
    while queue:
        y, x = queue.popleft()
        for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
            if 0 <= ny < h and 0 <= nx < w and candidate[ny, nx] and not filled[ny, nx]:
                filled[ny, nx] = True
                queue.append((ny, nx))

    alpha = np.where(filled, 0, 255).astype(np.uint8)
    alpha_img = Image.fromarray(alpha, "L").filter(ImageFilter.MinFilter(3)).filter(ImageFilter.GaussianBlur(0.8))
    out = image.convert("RGBA")
    out.putalpha(alpha_img)
    return out


def on_green(cut: Image.Image) -> Image.Image:
    canvas = Image.new("RGBA", cut.size, GREEN + (255,))
    canvas.alpha_composite(cut)
    return canvas.convert("RGB")


def bbox(cut: Image.Image):
    box = cut.getchannel("A").point(lambda v: 255 if v > 24 else 0).getbbox()
    return box


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    image = Image.open(SOURCE)
    cut = cutout(image)
    cut.save(OUT / "front-cutout.png")
    box = bbox(cut)
    print("source", image.size, "bbox", box)

    on_green(cut).save(OUT / "source-full-green.png")

    x0, y0, x1, y1 = box
    fig_h = y1 - y0
    fig_w = x1 - x0

    crops = {
        # 面部特写：以脸为中心，头顶到锁骨
        "source-closeup-green.png": (
            int(x0 + fig_w * 0.26), int(y0 - fig_h * 0.01),
            int(x0 + fig_w * 0.78), int(y0 + fig_h * 0.24),
        ),
        # 半身：头顶到腰线，笔与核心完整入画
        "source-half-green.png": (
            int(x0 - fig_w * 0.04), int(y0 - fig_h * 0.02),
            int(x1 + fig_w * 0.04), int(y0 + fig_h * 0.56),
        ),
    }
    for name, box_ in crops.items():
        piece = cut.crop(box_)
        on_green(piece).save(OUT / name)
        print("saved", name, piece.size)


if __name__ == "__main__":
    main()
