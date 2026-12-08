"""把定稿立绘抠成透明素材，供背景板使用。

输入：../character/front.png（白底）
输出：assets/character.png（透明、裁到包围盒）、character.webp、bg-base.webp、face.webp
"""

import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "character"))
from cutout import bbox, cutout  # noqa: E402

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT.parent / "character" / "front.png"
OUT = ROOT / "assets"
PAD = 12



def main():
    OUT.mkdir(parents=True, exist_ok=True)
    cut = cutout(Image.open(SOURCE))
    x0, y0, x1, y1 = bbox(cut)
    box = (max(0, x0 - PAD), max(0, y0 - PAD), min(cut.width, x1 + PAD), min(cut.height, y1 + PAD))
    cut = cut.crop(box)
    cut.save(OUT / "character.png")
    cut.save(OUT / "character.webp", quality=92, method=6)
    print("bbox", box, "size", cut.size, "aspect", round(cut.width / cut.height, 4))
    for name in ("character.png", "character.webp"):
        print(name, (OUT / name).stat().st_size // 1024, "KB")

    # 底图压成 WebP，原图 5.6MB 太大
    base = OUT / "bg-base.png"
    if base.exists():
        Image.open(base).convert("RGB").save(OUT / "bg-base.webp", quality=90, method=6)
        print("bg-base.webp", (OUT / "bg-base.webp").stat().st_size // 1024, "KB")

    # 面部特写抠像，启动动画开场用
    face = ROOT.parent / "character" / "face-closeup.png"
    if face.exists():
        cut_face = cutout(Image.open(face), min_hole_area=1000)
        cut_face = cut_face.crop(bbox(cut_face))
        cut_face.save(OUT / "face.webp", quality=92, method=6)
        print("face.webp", cut_face.size, (OUT / "face.webp").stat().st_size // 1024, "KB")

    closed = ROOT.parent / "character" / "face-closed.png"
    if closed.exists():
        cut_face = cutout(Image.open(closed), min_hole_area=1000)
        cut_face = cut_face.crop(bbox(cut_face))
        cut_face.save(OUT / "face-closed.webp", quality=92, method=6)
        print("face-closed.webp", cut_face.size, (OUT / "face-closed.webp").stat().st_size // 1024, "KB")


if __name__ == "__main__":
    main()
