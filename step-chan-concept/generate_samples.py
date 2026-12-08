import base64
import os
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
REFERENCE = ROOT / "reference" / "stepfun-tech-adult.png"
OUTPUT_DIR = ROOT / "outputs"
API_URL = "https://api.minimax.cn/v1/images/edits"
MODEL = os.environ.get("MINIMAX_IMAGE_MODEL", "MiniMax-H3-Image")

SAMPLES = [
    {
        "name": "full-body",
        "prompt_file": ROOT / "prompts" / "full-body.txt",
        "reference": OUTPUT_DIR / "half-body.png",
        "size": "auto",
        "aspect_ratio": "2:3",
        "area": "1K",
    },
    {
        "name": "half-body",
        "prompt_file": ROOT / "prompts" / "half-body.txt",
        "reference": OUTPUT_DIR / "full-body.png",
        "size": "auto",
        "aspect_ratio": "1:1",
        "area": "1K",
    },
]


def image_data_uri(path: Path) -> str:
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def generate(sample):
    api_key = os.environ.get("MINIMAX_API_KEY")
    if not api_key:
        raise RuntimeError("MINIMAX_API_KEY is not set")

    payload = {
        "model": MODEL,
        "prompt": sample["prompt_file"].read_text(encoding="utf-8"),
        "images": [{"image_url": image_data_uri(sample["reference"])}],
        "size": sample["size"],
        "aspect_ratio": sample["aspect_ratio"],
        "area": sample["area"],
        "n": 1,
        "output_format": "png",
        "response_format": "b64_json",
        "stream": False,
    }
    response = requests.post(
        API_URL,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=payload,
        timeout=600,
    )
    if response.status_code != 200:
        try:
            detail = response.json()
        except ValueError:
            detail = response.text
        raise RuntimeError(f"HTTP {response.status_code} for {sample['name']} ({MODEL}): {detail}")
    result = response.json()
    items = result.get("data") or []
    if not items:
        raise RuntimeError(f"No image returned for {sample['name']}: {result.get('base_resp')}")

    item = items[0]
    if item.get("b64_json"):
        image_bytes = base64.b64decode(item["b64_json"])
    elif item.get("url"):
        image_bytes = requests.get(item["url"], timeout=120).content
    else:
        raise RuntimeError(f"No image payload for {sample['name']}: {item}")

    output = OUTPUT_DIR / f"{sample['name']}.png"
    output.write_bytes(image_bytes)
    print(f"saved {output} ({len(image_bytes)} bytes)")


if __name__ == "__main__":
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    requested = set(sys.argv[1:])
    for sample in SAMPLES:
        if not requested or sample["name"] in requested:
            generate(sample)
