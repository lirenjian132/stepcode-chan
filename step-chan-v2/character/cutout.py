"""白底立绘抠成透明图。"""

from __future__ import annotations

from collections import deque

import numpy as np
from PIL import Image, ImageFilter


def cutout(image: Image.Image, min_hole_area: int | None = None) -> Image.Image:
    """白底抠像。

    min_hole_area：额外把面积不小于该值的近白色连通块也抠掉。用于特写图里被头发
    围住、边缘泛洪够不到的背景缝隙；眼睛高光面积很小，不会被误伤。
    """
    arr = np.array(image.convert("RGB"))
    h, w = arr.shape[:2]
    r, g, b = arr[:, :, 0].astype(int), arr[:, :, 1].astype(int), arr[:, :, 2].astype(int)
    low, high = np.minimum(np.minimum(r, g), b), np.maximum(np.maximum(r, g), b)
    candidate = (low >= 236) & ((high - low) <= 20)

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

    if min_hole_area:
        from scipy import ndimage

        labels, count = ndimage.label(candidate)
        sizes = ndimage.sum(candidate, labels, range(1, count + 1))
        holes = np.isin(labels, [i + 1 for i, size in enumerate(sizes) if size >= min_hole_area])
        filled |= holes

    alpha = np.where(filled, 0, 255).astype(np.uint8)
    # 向内收 1px 再轻微羽化，去掉白底残留的亮边
    alpha_img = Image.fromarray(alpha).filter(ImageFilter.MinFilter(3)).filter(ImageFilter.GaussianBlur(0.6))
    out = image.convert("RGBA")
    out.putalpha(alpha_img)
    return out


def bbox(cut: Image.Image, threshold: int = 16):
    return cut.getchannel("A").point(lambda v: 255 if v > threshold else 0).getbbox()
