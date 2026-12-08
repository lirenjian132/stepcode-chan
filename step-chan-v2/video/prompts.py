"""从 PROMPT-PACK.md 里抽出每条镜头的提示词，写成单独的 txt，供页面自动填入。

用法：
    python3 prompts.py
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PACK = ROOT / "PROMPT-PACK.md"
OUT = ROOT / "prompts"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    text = PACK.read_text(encoding="utf-8")
    blocks = re.split(r"\n---\n", text)
    written = []
    for block in blocks:
        match = re.match(r"\s*##\s+(\w+)\s+·[^\n]*\n(.*)", block, re.S)
        if not match:
            continue
        name, body = match.group(1), match.group(2).strip()
        (OUT / f"{name}.txt").write_text(body + "\n", encoding="utf-8")
        written.append((name, len(body)))
    for name, size in written:
        print(f"{name}.txt  {size} 字")
    if not written:
        raise SystemExit("没解析到提示词，检查 PROMPT-PACK.md 的段落格式")


if __name__ == "__main__":
    main()
