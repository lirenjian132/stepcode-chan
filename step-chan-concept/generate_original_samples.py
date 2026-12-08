import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT / "outputs"
API_URL = "https://api.minimax.cn/v1/images/generations"
MODEL = os.environ.get("MINIMAX_IMAGE_MODEL", "MiniMax-H3-Image")

SAMPLES = [
    {
        "name": "original-silhouette",
        "prompt_file": ROOT / "prompts" / "original-silhouette.txt",
        "aspect_ratio": "2:3",
    },
    {
        "name": "original-head",
        "prompt_file": ROOT / "prompts" / "original-head.txt",
        "aspect_ratio": "1:1",
    },
]


def get_api_key():
    if os.environ.get("MINIMAX_USE_BACKUP") == "1":
        env_key = os.environ.get("MINIMAX_API_KEY_BACKUP")
        if env_key:
            return env_key
        result = subprocess.run(
            ["security", "find-generic-password", "-a", "step-chan", "-s", "minimax-backup", "-w"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return result.stdout.strip()
        return None
    return os.environ.get("MINIMAX_API_KEY")


def get_api_config():
    if os.environ.get("MINIMAX_USE_GATEWAY") == "1":
        config = json.loads(Path("/Users/lirenjian/.stepcode/models.json").read_text())
        provider = config["providers"]["minimax-main"]
        image_key = Path("/Users/lirenjian/Desktop/Zcode/sj/gpt-load/data/access-key-minimax-image.txt").read_text().strip()
        return provider["baseUrl"].rstrip("/") + "/v1/images/generations", image_key
    return API_URL, get_api_key()


def generate(sample):
    api_url, api_key = get_api_config()
    if not api_key:
        raise RuntimeError("MiniMax API key is not set")

    payload = {
        "model": MODEL,
        "prompt": sample["prompt_file"].read_text(encoding="utf-8"),
        "size": "auto",
        "aspect_ratio": sample["aspect_ratio"],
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
        raise RuntimeError(f"No image returned for {sample['name']}: {result}")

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
