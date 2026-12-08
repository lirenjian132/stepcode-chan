import base64
import json
import os
import sys
import time
import uuid
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT / "outputs" / "variants"
MODEL = "MiniMax-H3-Image"
FULL_BODY = ROOT / "selected" / "full-body.png"
HALF_BODY = ROOT / "selected" / "half-body.png"

KINDS = {
    "front": (ROOT / "prompts" / "production-front.txt", FULL_BODY, "2:3"),
    "side": (ROOT / "prompts" / "production-side.txt", FULL_BODY, "2:3"),
    "back": (ROOT / "prompts" / "production-back.txt", FULL_BODY, "2:3"),
    "expressions": (ROOT / "prompts" / "production-expressions.txt", HALF_BODY, "1:1"),
}


def data_uri(path: Path) -> str:
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def gateway_config():
    config = json.loads(Path("/Users/lirenjian/.stepcode/models.json").read_text())
    provider = config["providers"]["minimax-main"]
    key = Path("/Users/lirenjian/Desktop/Zcode/sj/gpt-load/data/access-key-minimax-image.txt").read_text().strip()
    return provider["baseUrl"].rstrip("/") + "/v1/images/edits", key


def direct_config():
    root = Path("/Users/lirenjian/Desktop/Zcode/sj/gpt-load")
    auth = (root / "data" / "auth.key").read_text().strip()
    credential_id = os.environ.get("MINIMAX_CREDENTIAL_ID", "23")
    response = requests.post(
        f"http://127.0.0.1:3001/api/groups/12/credentials/{credential_id}/reveal",
        headers={"Authorization": f"Bearer {auth}", "Idempotency-Key": str(uuid.uuid4())},
        timeout=20,
    )
    response.raise_for_status()
    api_key = response.json()["data"]["credential"]["api_key"]
    return "https://api.minimaxi.com/v1/images/edits", api_key


def generate(kind, index):
    prompt, reference, aspect_ratio = KINDS[kind]
    api_url, api_key = direct_config() if os.environ.get("MINIMAX_FORCE_DIRECT") == "1" else gateway_config()
    payload = {
        "model": MODEL,
        "prompt": prompt.read_text(encoding="utf-8"),
        "images": [{"image_url": data_uri(reference)}],
        "size": "auto",
        "aspect_ratio": aspect_ratio,
        "area": "2K",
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
        raise RuntimeError(f"HTTP {response.status_code} for {kind}-v{index}: {response.text}")
    item = response.json()["data"][0]
    image_bytes = base64.b64decode(item["b64_json"]) if item.get("b64_json") else requests.get(item["url"], timeout=120).content
    output = OUTPUT_DIR / f"{kind}-v{index}.png"
    output.write_bytes(image_bytes)
    print(f"saved {output} ({len(image_bytes)} bytes)")


if __name__ == "__main__":
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    requested = sys.argv[1:] or list(KINDS)
    for kind in requested:
        for index in range(1, 4):
            generate(kind, index)
            if not (kind == requested[-1] and index == 3):
                time.sleep(20)
