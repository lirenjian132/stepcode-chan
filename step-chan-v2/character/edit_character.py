"""在原图上只改两处：手机 → 触控笔、删掉像素鸭。

做法是局部裁切 → 送 H3 图生图改图 → 贴回原图，其余像素完全不动。

用法：
    python3 edit_character.py gen pen      # 只生成笔的局部改图
    python3 edit_character.py gen duck     # 只生成去鸭的局部改图
    python3 edit_character.py compose      # 把改好的局部贴回，输出 front.png 和对比图
"""

import base64
import json
import sys
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent
REFERENCE = ROOT.parent / "reference" / "original.png"
PROMPTS = ROOT / "prompts"
CROPS = ROOT / "work" / "crops"
EDITS = ROOT / "edits"
MODEL = "MiniMax-H3-Image"

# 裁切框都取正方形，避开脸和身体主体；feather 是 (左, 上, 右, 下) 四边羽化宽度
JOBS = {
    "pen": {"prompt": PROMPTS / "pen.txt", "box": (140, 260, 500, 620), "feather": (26, 26, 26, 26)},
    # 左边只压着外套内衬，羽化放宽；上边紧贴鸭头，收窄以免留残影
    "duck": {"prompt": PROMPTS / "duck.txt", "box": (800, 1248, 1344, 1792), "feather": (64, 12, 12, 12)},
}


def data_uri(path: Path) -> str:
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def gateway_config():
    # gpt-load 的 minimax-image 组固定在 3001；models.json 里的 baseUrl 端口已失效
    key = Path("/Users/lirenjian/Desktop/Zcode/sj/gpt-load/data/access-key-minimax-image.txt").read_text().strip()
    return "http://127.0.0.1:3001/v1/images/edits", key


def generate(name: str):
    job = JOBS[name]
    CROPS.mkdir(parents=True, exist_ok=True)
    EDITS.mkdir(parents=True, exist_ok=True)

    source = Image.open(REFERENCE).convert("RGB")
    crop = source.crop(job["box"])
    crop_path = CROPS / f"{name}-in.png"
    crop.save(crop_path)
    print("crop", crop_path.name, crop.size)

    api_url, api_key = gateway_config()
    payload = {
        "model": MODEL,
        "prompt": job["prompt"].read_text(encoding="utf-8"),
        "images": [{"image_url": data_uri(crop_path)}],
        "size": "auto",
        "aspect_ratio": "1:1",
        "area": "1K",
        "n": 1,
        "output_format": "png",
        "response_format": "b64_json",
        "stream": False,
    }
    response = requests.post(
        api_url,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=payload,
        proxies={"http": None, "https": None},
        timeout=600,
    )
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code} for {name}: {response.text}")
    item = response.json()["data"][0]
    image_bytes = base64.b64decode(item["b64_json"]) if item.get("b64_json") else requests.get(item["url"], timeout=120).content
    output = EDITS / f"{name}.png"
    output.write_bytes(image_bytes)
    print("saved", output.name, Image.open(output).size)


def paste(base: Image.Image, name: str) -> Image.Image:
    """把改好的局部按裁切框贴回，四边羽化。"""
    job = JOBS[name]
    x0, y0, x1, y1 = job["box"]
    size = (x1 - x0, y1 - y0)
    patch = Image.open(EDITS / f"{name}.png").convert("RGB").resize(size, Image.LANCZOS)

    left, top, right, bottom = job["feather"]
    mask = Image.new("L", size, 0)
    d = ImageDraw.Draw(mask)
    d.rectangle((left, top, size[0] - right, size[1] - bottom), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(max(left, top, right, bottom) / 3))

    out = base.copy()
    out.paste(patch, (x0, y0), mask)
    return out


def compose():
    base = Image.open(REFERENCE).convert("RGB")
    result = base
    for name in JOBS:
        if (EDITS / f"{name}.png").exists():
            result = paste(result, name)
        else:
            print(f"缺 edits/{name}.png，跳过")

    # 右下角画师水印在纯白底上，涂白（署名改由 UI 和 ATTRIBUTION.md 承担）
    d = ImageDraw.Draw(result)
    d.rectangle((980, 1700, 1344, 1792), fill=(255, 255, 255))

    out = ROOT / "front.png"
    result.save(out)
    print("saved", out.name, result.size)

    # 对比图：原图 | 改后
    scale = 0.5
    w, h = int(base.width * scale), int(base.height * scale)
    board = Image.new("RGB", (w * 2 + 24, h), (24, 24, 30))
    board.paste(base.resize((w, h), Image.LANCZOS), (0, 0))
    board.paste(result.resize((w, h), Image.LANCZOS), (w + 24, 0))
    compare = ROOT / "work" / "compare-front.png"
    compare.parent.mkdir(parents=True, exist_ok=True)
    board.save(compare)
    print("saved", compare.name, board.size)


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] not in {"gen", "compose"}:
        raise SystemExit(__doc__)
    if args[0] == "gen":
        for name in args[1:] or list(JOBS):
            generate(name)
    else:
        compose()
