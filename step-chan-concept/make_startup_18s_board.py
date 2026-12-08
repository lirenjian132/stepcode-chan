from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from make_startup_34s_board import (
    ROOT, W, H, CHAR, font, background, glow, core, character, ui_shell, label
)

OUT = ROOT / "startup-18s"
OUT.mkdir(parents=True, exist_ok=True)


def closeup(im, cx, bottom, height, opacity=255):
    src = CHAR.crop((150, 0, 680, 540))
    ratio = height / src.height
    layer = src.resize((int(src.width * ratio), height), Image.Resampling.LANCZOS)
    if opacity < 255:
        layer.putalpha(layer.getchannel("A").point(lambda v: v * opacity // 255))
    im.alpha_composite(layer, (int(cx - layer.width / 2), int(bottom - height)))


def frame1():
    im = background(); glow(im, W / 2, 210, 150, (0, 169, 255), 85)
    closeup(im, W / 2, H + 20, 390, 245)
    d = ImageDraw.Draw(im)
    d.ellipse((W / 2 - 5, 70, W / 2 + 5, 80), fill=(0, 169, 255, 255))
    label(im, 1, "醒来", "0.0–2.0s", "面部特写 · 睁眼 · 核心种子")
    return im


def frame2():
    im = background(); glow(im, 330, 180, 150, (0, 169, 255), 80)
    character(im, 300, H + 4, 330, 245, video=True)
    core(im, 410, 130, 0.75, 220)
    label(im, 2, "托起核心", "2.0–4.0s", "舒展肩膀 · 核心升起 · 我醒了")
    return im


def frame3():
    im = background(); glow(im, 350, 220, 130, (124, 92, 255), 65)
    character(im, 270, H + 4, 330, 250, video=True)
    d = ImageDraw.Draw(im)
    d.line((360, 300, 450, 190), fill=(255, 246, 220, 230), width=4)
    d.ellipse((442, 178, 458, 194), fill=(0, 169, 255, 255))
    label(im, 3, "执笔", "4.0–5.5s", "拔出绘图笔 · 笔尖亮起")
    return im


def frame4():
    im = background(); glow(im, 390, 200, 150, (0, 169, 255), 85)
    character(im, 245, H + 4, 330, 250, video=True)
    d = ImageDraw.Draw(im)
    for i in range(5):
        x = 350 + i * 42; y = 278 - i * 30
        d.rounded_rectangle((x, y, x + 62, y + 10), radius=4, fill=(0, 169, 255, 130 + i * 20))
    core(im, 430, 120, 0.9, 240)
    label(im, 4, "画出阶梯", "5.5–7.0s", "五级阶梯 · 核心逐层点亮")
    return im


def frame5():
    im = background(); glow(im, 420, 190, 170, (0, 169, 255), 75)
    character(im, 420, H + 4, 335, 250, video=True)
    d = ImageDraw.Draw(im)
    for i in range(4):
        x = 40 + i * 135; y = 80 + (i % 2) * 26
        d.rounded_rectangle((x, y, x + 110, y + 190), radius=12, fill=(15, 13, 25, 120), outline=(0, 169, 255, 60), width=1)
    label(im, 5, "点亮工坊", "7.0–9.0s", "转身 · 手掌引导 · 背景展开")
    return im


def frame6():
    im = background(); ui_shell(im, 24, 58, 592, 254, 225)
    character(im, 520, H + 2, 300, 250, video=True)
    d = ImageDraw.Draw(im)
    cards = [("PLUGINS", 150, 92), ("SKILLS", 260, 120), ("TOOLS", 370, 96), ("MCP", 180, 176)]
    for i, (text, x, y) in enumerate(cards):
        d.rounded_rectangle((x, y, x + 92, y + 42), radius=9, fill=(15, 13, 25, 225), outline=(0, 169, 255, 100), width=1)
        d.text((x + 10, y + 13), text, font=font(10, True), fill=(170, 220, 255, 255))
    label(im, 6, "装配工作台", "9.0–12.0s", "发光卡片飞入 · 持笔手勾画")
    return im


def frame7():
    im = background(); glow(im, 500, 180, 140, (0, 169, 255), 55)
    ui_shell(im, 24, 58, 592, 254, 225)
    character(im, 520, H + 2, 300, 255, video=True)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((70, 104, 360, 210), radius=14, fill=(15, 13, 25, 230), outline=(127, 176, 105, 120))
    d.text((92, 124), "MODEL CONNECTED", font=font(12, True), fill=(127, 176, 105, 255))
    d.text((92, 154), "step / step-5", font=font(23, True), fill=(247, 244, 234, 255))
    label(im, 7, "就位", "12.0–15.0s", "模型连接 · 角色落到右侧 · 托起核心")
    return im


def frame8():
    im = background(); glow(im, 500, 180, 140, (0, 169, 255), 55)
    ui_shell(im, 24, 58, 592, 254, 225)
    character(im, 520, H + 2, 300, 255, video=True)
    d = ImageDraw.Draw(im)
    d.text((66, 90), "欢迎回来", font=font(32), fill=(36, 33, 50, 255))
    d.rounded_rectangle((400, 82, 610, 122), radius=12, fill=(255, 246, 220, 240))
    d.text((416, 92), "开始吧。", font=font(16), fill=(36, 33, 50, 255))
    label(im, 8, "交接", "15.0–18.0s", "呼吸眨眼 · 欢迎回来 · 启动层淡出")
    return im


def build_board(frames):
    cols, rows = 4, 2
    margin, gap, title_h = 20, 14, 70
    board = Image.new("RGB", (margin * 2 + cols * W + (cols - 1) * gap, title_h + margin + rows * H + (rows - 1) * gap + margin), (10, 9, 17))
    d = ImageDraw.Draw(board)
    d.text((margin, 18), "StepCode 娘 · 18 秒角色主导启动", font=font(27), fill=(255, 246, 220))
    d.text((margin, 50), "醒来 → 托核心 → 执笔画阶梯 → 点亮工坊 → 就位交接", font=font(13), fill=(170, 145, 240))
    for i, frame in enumerate(frames):
        x = margin + (i % cols) * (W + gap)
        y = title_h + margin + (i // cols) * (H + gap)
        board.paste(frame.convert("RGB"), (x, y))
    board.save(OUT / "startup-18s-board.png")
    print("saved", OUT / "startup-18s-board.png", board.size)


if __name__ == "__main__":
    frames = [frame1(), frame2(), frame3(), frame4(), frame5(), frame6(), frame7(), frame8()]
    for i, frame in enumerate(frames, 1):
        frame.convert("RGB").save(OUT / f"frame-{i:02d}.png")
    build_board(frames)
