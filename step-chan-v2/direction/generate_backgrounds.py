"""生成三张视觉方向板的背景图（纯文生图，不带参考图）。

用法：
    python3 generate_backgrounds.py            # 三张都生成
    python3 generate_backgrounds.py a          # 只生成 A
"""

import base64
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "backgrounds"
MODEL = "MiniMax-H3-Image"

SAMPLES = [
    {"name": "bg-a-deepspace", "prompt": ROOT / "prompts" / "bg-a-deepspace.txt"},
    {"name": "bg-b-workshop", "prompt": ROOT / "prompts" / "bg-b-workshop.txt"},
    {"name": "bg-c-stage", "prompt": ROOT / "prompts" / "bg-c-stage.txt"},
]


def gateway_config():
    # gpt-load 的 minimax-image 组固定在 3001；models.json 里的 baseUrl 端口已失效
    key = Path("/Users/lirenjian/Desktop/Zcode/sj/gpt-load/data/access-key-minimax-image.txt").read_text().strip()
    return "http://127.0.0.1:3001/v1/images/generations", key


def generate(sample, area):
    api_url, api_key = gateway_config()
    payload = {
        "model": MODEL,
        "prompt": sample["prompt"].read_text(encoding="utf-8"),
        "size": "auto",
        "aspect_ratio": "16:9",
        "area": area,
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
        raise RuntimeError(f"HTTP {response.status_code} for {sample['name']}: {response.text}")
    item = response.json()["data"][0]
    image_bytes = base64.b64decode(item["b64_json"]) if item.get("b64_json") else requests.get(item["url"], timeout=120).content
    output = OUT / f"{sample['name']}.png"
    output.write_bytes(image_bytes)
    print(f"saved {output.name} ({len(image_bytes) // 1024}KB)")


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    args = sys.argv[1:]
    area = "1K"
    if args and args[0].startswith("--area="):
        area = args.pop(0).split("=", 1)[1]
    requested = set(args)
    todo = [s for s in SAMPLES if not requested or s["name"] in requested or s["name"].split("-")[1] in requested]
    for index, sample in enumerate(todo):
        generate(sample, area)
        if index < len(todo) - 1:
            time.sleep(20)
