"""把背景图 + 角色 + 工作台 UI 示意合成为视觉方向板。

用法：
    python3 make_boards.py
"""

from collections import deque
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent
BACKGROUNDS = ROOT / "backgrounds"
BOARDS = ROOT / "boards"
CHARACTER = ROOT.parent / "reference" / "original.png"

CANVAS = (1360, 768)

BOARDS_SPEC = [
    {
        "bg": "bg-a-deepspace.png",
        "out": "board-a-deepspace.png",
        "title": "方向 A · 深空领航",
        "note": "冷色克制。阶梯光轨从右下升起,角色站在最低一级台阶上。启动气质:黑幕 → 光点点亮 → 睁眼 → 阶梯逐级亮起。",
        "accent": (135, 212, 255),
        # 脚踩最低一级台阶（实测台阶面 y≈674–768、x≈1041–1350），右边只留 10px
        "right_margin": 10,
        "feet_y": 0.912,
    },
    {
        "bg": "bg-b-workshop.png",
        "out": "board-b-workshop.png",
        "title": "方向 B · 全息工坊",
        "note": "有具体场景。冷色为主、暖橙点缀,角色像在工坊里工作。启动气质:终端光标闪烁 → 代码逐行打出 → 角色从屏幕光里现身。",
        "accent": (255, 170, 90),
        "right_margin": 40,
        "feet_y": 1.008,
    },
    {
        "bg": "bg-c-stage.png",
        "out": "board-c-stage.png",
        "title": "方向 C · 舞台追光",
        "note": "最戏剧化。纯黑 + 追光 + 透视网格,角色是唯一光源焦点。启动气质:全息魔方展开 → 角色从光里走出 → 魔方变成工作台。",
        "accent": (120, 240, 230),
        "right_margin": 40,
        "feet_y": 1.008,
    },
]


def cutout(image: Image.Image) -> Image.Image:
    """白底立绘抠成透明。"""
    arr = image.convert("RGB")
    px = arr.load()
    w, h = arr.size
    seen = bytearray(w * h)
    queue = deque()

    def is_bg(x, y):
        r, g, b = px[x, y]
        return min(r, g, b) >= 236 and max(r, g, b) - min(r, g, b) <= 20

    for x in range(w):
        for y in (0, h - 1):
            if is_bg(x, y) and not seen[y * w + x]:
                seen[y * w + x] = 1
                queue.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if is_bg(x, y) and not seen[y * w + x]:
                seen[y * w + x] = 1
                queue.append((x, y))

    while queue:
        x, y = queue.popleft()
        for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if 0 <= nx < w and 0 <= ny < h and not seen[ny * w + nx] and is_bg(nx, ny):
                seen[ny * w + nx] = 1
                queue.append((nx, ny))

    alpha = Image.new("L", (w, h), 255)
    alpha.putdata([0 if seen[i] else 255 for i in range(w * h)])
    alpha = alpha.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.GaussianBlur(0.8))
    out = image.convert("RGBA")
    out.putalpha(alpha)
    return out


def ui_panel(canvas: Image.Image, accent):
    """左侧半透明工作台示意。"""
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    x0, y0, x1, y1 = 56, 84, 792, 650
    d.rounded_rectangle((x0, y0, x1, y1), radius=22, fill=(18, 16, 30, 190), outline=accent + (90,), width=1)

    # 顶栏
    d.rounded_rectangle((x0 + 24, y0 + 22, x0 + 44, y0 + 42), radius=6, fill=accent + (230,))
    d.rounded_rectangle((x0 + 56, y0 + 26, x0 + 190, y0 + 38), radius=6, fill=(255, 255, 255, 70))
    d.ellipse((x1 - 40, y0 + 24, x1 - 28, y0 + 36), fill=(120, 220, 140, 220))

    # 对话气泡
    d.rounded_rectangle((x0 + 28, y0 + 82, x0 + 420, y0 + 122), radius=16, fill=(255, 255, 255, 26))
    d.rounded_rectangle((x0 + 96, y0 + 150, x1 - 40, y0 + 250), radius=16, fill=accent + (34,))
    for i, width in enumerate((82, 64, 74)):
        d.rounded_rectangle((x0 + 120, y0 + 172 + i * 24, x0 + 120 + (x1 - x0 - 200) * width // 100, y0 + 184 + i * 24), radius=6, fill=(255, 255, 255, 60))
    d.rounded_rectangle((x0 + 28, y0 + 282, x0 + 360, y0 + 322), radius=16, fill=(255, 255, 255, 26))

    # 输入框
    d.rounded_rectangle((x0 + 28, y1 - 84, x1 - 28, y1 - 26), radius=14, fill=(255, 255, 255, 18), outline=(255, 255, 255, 40), width=1)
    d.rounded_rectangle((x1 - 116, y1 - 70, x1 - 44, y1 - 40), radius=10, fill=accent + (210,))

    # 底部状态切换条
    for i in range(8):
        bx = x0 + 28 + i * 88
        d.rounded_rectangle((bx, y1 + 14, bx + 76, y1 + 42), radius=12, fill=(255, 255, 255, 22) if i else accent + (120,))

    canvas.alpha_composite(layer)


def label(canvas: Image.Image, spec):
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    try:
        title_font = ImageFont.truetype("/System/Library/Fonts/Hiragino Sans GB.ttc", 30)
        note_font = ImageFont.truetype("/System/Library/Fonts/Hiragino Sans GB.ttc", 16)
    except OSError:
        title_font = note_font = ImageFont.load_default()
    accent = spec["accent"]
    d.rounded_rectangle((56, 22, 56 + 300, 66), radius=12, fill=(10, 10, 18, 210), outline=accent + (110,), width=1)
    d.text((74, 28), spec["title"], font=title_font, fill=accent + (255,))
    d.rounded_rectangle((56, 712, CANVAS[0] - 56, 752), radius=10, fill=(10, 10, 18, 200))
    d.text((72, 722), spec["note"], font=note_font, fill=(230, 230, 240, 255))
    canvas.alpha_composite(layer)


def main():
    BOARDS.mkdir(parents=True, exist_ok=True)
    character = cutout(Image.open(CHARACTER))

    for spec in BOARDS_SPEC:
        bg_path = BACKGROUNDS / spec["bg"]
        if not bg_path.exists():
            print(f"skip {spec['out']}：缺 {spec['bg']}")
            continue

        canvas = Image.open(bg_path).convert("RGBA").resize(CANVAS, Image.LANCZOS)

        # 角色：高度约 86% 画布，靠右，脚踩在背景的落脚面上
        target_h = int(CANVAS[1] * 0.86)
        scale = target_h / character.height
        fig = character.resize((int(character.width * scale), target_h), Image.LANCZOS)
        shadow = Image.new("RGBA", fig.size, (0, 0, 0, 0))
        shadow.putalpha(fig.getchannel("A").point(lambda v: int(v * 0.45)))
        shadow = shadow.filter(ImageFilter.GaussianBlur(18))
        cx = CANVAS[0] - spec["right_margin"] - fig.width
        cy = int(CANVAS[1] * spec["feet_y"]) - fig.height
        canvas.alpha_composite(shadow, (cx + 10, cy + 16))
        canvas.alpha_composite(fig, (cx, cy))

        ui_panel(canvas, spec["accent"])
        label(canvas, spec)

        out = BOARDS / spec["out"]
        canvas.convert("RGB").save(out, quality=92)
        print(f"saved {out.name}")


if __name__ == "__main__":
    main()
