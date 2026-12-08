"""从定稿立绘生成 Vidu 用的绿幕参考图。

输入：front.png（白底）
输出：refs/ 下的绿幕图
    full-green.png   2:3 全身，人物占画面高度 96%，用于常驻待机视频
    half-green.png   1:1 半身（头顶到腰线），用于中景镜头
    face-green.png   1:1 面部特写（需要先有 face-closeup.png）
"""

import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cutout import bbox, cutout  # noqa: E402

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "front.png"
FACE = ROOT / "face-closeup.png"
OUT = ROOT / "refs"
GREEN = (0, 255, 0)


def on_green(piece: Image.Image, size, fill=0.94) -> Image.Image:
    """把透明人物放进指定画幅的绿幕里，按高度占比缩放并居中，四周留出余量。"""
    canvas = Image.new("RGBA", size, GREEN + (255,))
    scale = size[1] * fill / piece.height
    fig = piece.resize((round(piece.width * scale), round(piece.height * scale)), Image.LANCZOS)
    canvas.alpha_composite(fig, ((size[0] - fig.width) // 2, round((size[1] - fig.height) * 0.6)))
    return canvas.convert("RGB")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    cut = cutout(Image.open(SOURCE))
    box = bbox(cut)
    figure = cut.crop(box)
    print("figure", figure.size, "aspect", round(figure.width / figure.height, 4))

    on_green(figure, (1024, 1536), fill=0.94).save(OUT / "full-green.png")

    # 半身：头顶到腰线（人物高度的 56%），左右各留 4%
    w, h = figure.size
    half = figure.crop((int(-w * 0.04), int(-h * 0.02), int(w * 1.04), int(h * 0.56)))
    on_green(half, (1024, 1024), fill=0.9).save(OUT / "half-green.png")

    if FACE.exists():
        face = cutout(Image.open(FACE), min_hole_area=1000)
        face = face.crop(bbox(face))
        on_green(face, (1024, 1024), fill=0.9).save(OUT / "face-green.png")
        print("face-green.png 已生成")
    else:
        print("缺 face-closeup.png，跳过面部特写绿幕图")

    closed = ROOT / "face-closed.png"
    if closed.exists():
        face = cutout(Image.open(closed), min_hole_area=1000)
        face = face.crop(bbox(face))
        on_green(face, (1024, 1024), fill=0.9).save(OUT / "face-closed-green.png")
        print("face-closed-green.png 已生成")
    else:
        print("缺 face-closed.png，跳过闭眼绿幕图")


if __name__ == "__main__":
    main()
