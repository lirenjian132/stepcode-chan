import base64
import json
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT / "outputs" / "fix"
MODEL = "MiniMax-H3-Image"
FULL_BODY = ROOT / "selected" / "full-body.png"
FIXED_FRONT = OUTPUT_DIR / "front.png"

SAMPLES = [
    {"name": "front", "prompt": ROOT / "prompts" / "fix-front.txt", "reference": FULL_BODY, "aspect_ratio": "2:3"},
    {"name": "half", "prompt": ROOT / "prompts" / "fix-half.txt", "reference": FIXED_FRONT, "aspect_ratio": "1:1"},
    {"name": "side", "prompt": ROOT / "prompts" / "fix-side.txt", "reference": FIXED_FRONT, "aspect_ratio": "2:3"},
    {"name": "back", "prompt": ROOT / "prompts" / "fix-back.txt", "reference": FIXED_FRONT, "aspect_ratio": "2:3"},
]


def data_uri(path: Path) -> str:
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def gateway_config():
    config = json.loads(Path("/Users/lirenjian/.stepcode/models.json").read_text())
    provider = config["providers"]["minimax-main"]
    key = Path("/Users/lirenjian/Desktop/Zcode/sj/gpt-load/data/access-key-minimax-image.txt").read_text().strip()
    return provider["baseUrl"].rstrip("/") + "/v1/images/edits", key


def generate(sample, area):
    api_url, api_key = gateway_config()
    payload = {
        "model": MODEL,
        "prompt": sample["prompt"].read_text(encoding="utf-8"),
        "images": [{"image_url": data_uri(sample["reference"])}],
        "size": "auto",
        "aspect_ratio": sample["aspect_ratio"],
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
        timeout=600,
    )
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code} for {sample['name']}: {response.text}")
    item = response.json()["data"][0]
    image_bytes = base64.b64decode(item["b64_json"]) if item.get("b64_json") else requests.get(item["url"], timeout=120).content
    output = OUTPUT_DIR / f"{sample['name']}.png"
    output.write_bytes(image_bytes)
    print(f"saved {output} ({len(image_bytes)} bytes)")


if __name__ == "__main__":
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    args = sys.argv[1:]
    area = "2K"
    if args and args[0].startswith("--area="):
        area = args.pop(0).split("=", 1)[1]
    requested = set(args)
    generated = 0
    for sample in SAMPLES:
        if requested and sample["name"] not in requested:
            continue
        generate(sample, area)
        generated += 1
        if generated < len(requested or SAMPLES):
            time.sleep(20)
