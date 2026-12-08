"""生成面部特写（用于启动动画开场的眨眼镜头）。

做法：把定稿立绘的头部裁出来放大当参考图，让 H3 重绘成高清特写；再由特写派生闭眼版。

用法：
    python3 gen_face.py            # 两个都生成
    python3 gen_face.py closeup    # 只生成睁眼特写
    python3 gen_face.py closed     # 只生成闭眼版
"""

import base64
import sys
from pathlib import Path

import requests
from PIL import Image

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "front.png"
WORK = ROOT / "work"
MODEL = "MiniMax-H3-Image"
HEAD_BOX = (440, 130, 780, 470)  # 头部裁切框（正方形）

JOBS = {
    "closeup": {
        "reference": "head-crop",
        "prompt": ROOT / "prompts" / "face-closeup.txt",
        "out": ROOT / "face-closeup.png",
    },
    "closed": {
        "reference": ROOT / "face-closeup.png",
        "prompt": ROOT / "prompts" / "face-closed.txt",
        "out": ROOT / "face-closed.png",
    },
}


def gateway_config():
    key = Path("/Users/lirenjian/Desktop/Zcode/sj/gpt-load/data/access-key-minimax-image.txt").read_text().strip()
    return "http://127.0.0.1:3001/v1/images/edits", key


def reference_path(kind) -> Path:
    if kind != "head-crop":
        return kind
    WORK.mkdir(parents=True, exist_ok=True)
    head = Image.open(SOURCE).convert("RGB").crop(HEAD_BOX).resize((1024, 1024), Image.LANCZOS)
    ref = WORK / "head-ref.png"
    head.save(ref)
    return ref


def generate(name: str):
    job = JOBS[name]
    ref = reference_path(job["reference"])
    api_url, api_key = gateway_config()
    payload = {
        "model": MODEL,
        "prompt": job["prompt"].read_text(encoding="utf-8"),
        "images": [{"image_url": "data:image/png;base64," + base64.b64encode(ref.read_bytes()).decode("ascii")}],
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
        raise SystemExit(f"HTTP {response.status_code} for {name}: {response.text}")
    item = response.json()["data"][0]
    image_bytes = base64.b64decode(item["b64_json"]) if item.get("b64_json") else requests.get(item["url"], timeout=120).content
    job["out"].write_bytes(image_bytes)
    print("saved", job["out"].name, Image.open(job["out"]).size)


if __name__ == "__main__":
    for name in sys.argv[1:] or list(JOBS):
        generate(name)
