"""生成背景板的深空底图（不带阶梯，阶梯由代码绘制）。

用法：
    python3 generate_base.py              # 1K
    python3 generate_base.py --area=2K
"""

import base64
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
PROMPT = ROOT / "prompts" / "bg-base.txt"
OUT = ROOT / "assets"
MODEL = "MiniMax-H3-Image"


def gateway_config():
    # gpt-load 的 minimax-image 组固定在 3001；models.json 里的 baseUrl 端口已失效
    key = Path("/Users/lirenjian/Desktop/Zcode/sj/gpt-load/data/access-key-minimax-image.txt").read_text().strip()
    return "http://127.0.0.1:3001/v1/images/generations", key


def generate(area: str):
    OUT.mkdir(parents=True, exist_ok=True)
    api_url, api_key = gateway_config()
    payload = {
        "model": MODEL,
        "prompt": PROMPT.read_text(encoding="utf-8"),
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
        raise RuntimeError(f"HTTP {response.status_code}: {response.text}")
    item = response.json()["data"][0]
    image_bytes = base64.b64decode(item["b64_json"]) if item.get("b64_json") else requests.get(item["url"], timeout=120).content
    output = OUT / "bg-base.png"
    output.write_bytes(image_bytes)
    print("saved", output, len(image_bytes) // 1024, "KB")


if __name__ == "__main__":
    args = sys.argv[1:]
    area = "1K"
    if args and args[0].startswith("--area="):
        area = args[0].split("=", 1)[1]
    generate(area)
