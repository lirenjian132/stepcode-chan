from pathlib import Path
import math

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "storyboard"
OUT.mkdir(parents=True, exist_ok=True)
W, H = 640, 360
FONT_PATH = "/System/Library/Fonts/Hiragino Sans GB.ttc"
MONO_PATH = "/System/Library/Fonts/Menlo.ttc"


def font(size, mono=False):
    return ImageFont.truetype(MONO_PATH if mono else FONT_PATH, size)


def remove_white_background(path):
    im = Image.open(path).convert("RGB")
    arr = np.array(im)
    near_white = (arr.min(axis=2) > 235) & ((arr.max(axis=2) - arr.min(axis=2)) < 24)
    height, width = near_white.shape
    background = np.zeros_like(near_white)
    stack = []
    for x in range(width):
        if near_white[0, x]: stack.append((0, x))
        if near_white[height - 1, x]: stack.append((height - 1, x))
    for y in range(height):
        if near_white[y, 0]: stack.append((y, 0))
        if near_white[y, width - 1]: stack.append((y, width - 1))
    while stack:
        y, x = stack.pop()
        if background[y, x] or not near_white[y, x]:
            continue
        background[y, x] = True
        if y > 0: stack.append((y - 1, x))
        if y + 1 < height: stack.append((y + 1, x))
        if x > 0: stack.append((y, x - 1))
        if x + 1 < width: stack.append((y, x + 1))
    alpha = Image.fromarray(np.where(background, 0, 255).astype("uint8"), "L")
    im.putalpha(alpha)
    return im


CHAR = remove_white_background(ROOT / "selected" / "full-body.png")


def background(style="dark"):
    y, x = np.mgrid[0:H, 0:W]
    if style == "night":
        top = np.array([12, 14, 26])
        bottom = np.array([24, 20, 40])
    else:
        top = np.array([20, 17, 34])
        bottom = np.array([10, 10, 18])
    t = (y / H)[..., None]
    arr = (top * (1 - t) + bottom * t).astype(np.uint8)
    arr = np.repeat(arr, W, axis=1) if arr.shape[1] == 1 else arr
    im = Image.fromarray(arr, "RGB").convert("RGBA")
    draw = ImageDraw.Draw(im)
    for gx in range(0, W, 40):
        draw.line((gx, 0, gx, H), fill=(170, 145, 240, 12), width=1)
    for gy in range(0, H, 40):
        draw.line((0, gy, W, gy), fill=(170, 145, 240, 12), width=1)
    return im


def add_glow(im, cx, cy, radius, color=(0, 169, 255), strength=120):
    layer = Image.new("RGBA", im.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=(*color, strength))
    layer = layer.filter(ImageFilter.GaussianBlur(radius * 0.55))
    im.alpha_composite(layer)


def paste_character(im, cx, bottom, height, opacity=255):
    ratio = height / CHAR.height
    layer = CHAR.resize((int(CHAR.width * ratio), height), Image.Resampling.LANCZOS)
    if opacity < 255:
        layer.putalpha(layer.getchannel("A").point(lambda value: value * opacity // 255))
    im.alpha_composite(layer, (int(cx - layer.width / 2), int(bottom - height)))


def cube(im, cx, cy, size, alpha=180):
    draw = ImageDraw.Draw(im)
    s = size
    points = [(cx, cy - s), (cx + s, cy - s / 2), (cx, cy), (cx - s, cy - s / 2)]
    draw.polygon(points, fill=(0, 169, 255, alpha // 3), outline=(170, 145, 240, alpha))
    draw.polygon([(cx - s, cy - s / 2), (cx, cy), (cx, cy + s), (cx - s, cy + s / 2)], fill=(124, 92, 255, alpha // 4), outline=(170, 145, 240, alpha))
    draw.polygon([(cx + s, cy - s / 2), (cx, cy), (cx, cy + s), (cx + s, cy + s / 2)], fill=(255, 246, 220, alpha // 5), outline=(170, 145, 240, alpha))


def ui_shell(im, x=34, y=58, w=572, h=250):
    draw = ImageDraw.Draw(im)
    draw.rounded_rectangle((x, y, x + w, y + h), radius=16, fill=(247, 247, 247, 235), outline=(255, 246, 220, 90), width=1)
    draw.rounded_rectangle((x + 10, y + 10, x + 118, y + h - 10), radius=10, fill=(36, 33, 50, 18))
    draw.line((x + 128, y + 10, x + 128, y + h - 10), fill=(36, 33, 50, 28), width=1)
    for i in range(4):
        draw.rounded_rectangle((x + 150, y + 30 + i * 42, x + w - 24, y + 50 + i * 42), radius=6, fill=(36, 33, 50, 18))


def caption(im, index, title, time_text, sound_text):
    draw = ImageDraw.Draw(im)
    draw.rounded_rectangle((18, 16, 62, 44), radius=8, fill=(0, 169, 255, 220))
    draw.text((28, 20), f"{index:02d}", font=font(15, True), fill=(24, 20, 36, 255))
    draw.text((74, 18), title, font=font(18), fill=(255, 246, 220, 255))
    draw.text((W - 20, 20), time_text, font=font(13, True), fill=(170, 145, 240, 255), anchor="ra")
    draw.rounded_rectangle((18, H - 42, W - 18, H - 14), radius=8, fill=(10, 10, 18, 190))
    draw.text((30, H - 35), f"声音：{sound_text}", font=font(12), fill=(200, 193, 216, 255))


def frame1():
    im = background()
    add_glow(im, W / 2, H / 2, 70, (0, 169, 255), 90)
    draw = ImageDraw.Draw(im)
    draw.rectangle((W / 2 - 3, H / 2 - 3, W / 2 + 3, H / 2 + 3), fill=(0, 169, 255, 255))
    draw.text((W / 2 + 16, H / 2 - 10), ">_", font=font(20, True), fill=(255, 246, 220, 220))
    caption(im, 1, "像素点亮", "0.0–0.5s", "低频底噪、电流声")
    return im


def frame2():
    im = background()
    for i in range(5):
        cube(im, W / 2 + (i - 2) * 16, 170 + (i - 2) * 10, 42 - i * 2, 150 + i * 15)
    add_glow(im, W / 2, 175, 90, (0, 169, 255), 80)
    caption(im, 2, "五层核心聚合", "0.5–1.2s", "五次电子滴答")
    return im


def frame3():
    im = background()
    add_glow(im, W / 2, 210, 150, (0, 169, 255), 90)
    paste_character(im, W / 2, H + 6, 330, 235)
    caption(im, 3, "角色显影", "1.2–2.0s", "柔和上升 whoosh")
    return im


def frame4():
    im = background()
    add_glow(im, 300, 245, 130, (0, 169, 255), 80)
    paste_character(im, 235, H + 4, 320)
    draw = ImageDraw.Draw(im)
    for i in range(5):
        x = 360 + i * 38
        y = 270 - i * 24
        draw.rounded_rectangle((x, y, x + 54, y + 10), radius=4, fill=(0, 169, 255, 150 + i * 15))
    cube(im, 400, 150, 38, 220)
    caption(im, 4, "绘图笔生成阶梯", "2.0–2.9s", "笔尖脉冲、阶梯点亮")
    return im


def frame5():
    im = background()
    add_glow(im, 250, 180, 150, (124, 92, 255, ) if False else (124, 92, 255), 75)
    paste_character(im, 180, H + 4, 300, 220)
    draw = ImageDraw.Draw(im)
    draw.text((350, 145), "STEP", font=font(46, True), fill=(255, 246, 220, 255))
    draw.text((350, 198), "CODE", font=font(46, True), fill=(170, 145, 240, 255))
    cube(im, 420, 285, 30, 210)
    caption(im, 5, "字标定稿", "2.9–3.7s", "三音上行 Sonic Logo")
    return im


def frame6():
    im = background("night")
    add_glow(im, 470, 170, 150, (0, 169, 255), 60)
    ui_shell(im, 24, 62, 590, 252)
    paste_character(im, 520, H + 2, 300, 245)
    caption(im, 6, "工坊淡入、角色落位", "3.7–4.6s", "环境铺底、界面装配")
    return im


def frame7():
    im = background("night")
    add_glow(im, 500, 180, 140, (0, 169, 255), 55)
    ui_shell(im, 24, 62, 590, 252)
    paste_character(im, 520, H + 2, 300)
    draw = ImageDraw.Draw(im)
    draw.rounded_rectangle((400, 82, 610, 122), radius=12, fill=(255, 246, 220, 240))
    draw.text((416, 92), "开始吧。", font=font(17), fill=(36, 33, 50, 255))
    cube(im, 470, 275, 26, 220)
    caption(im, 7, "进入空闲状态", "4.6–5.6s", "尾音淡出")
    return im


def build_board(frames):
    margin, gap = 24, 16
    cols, rows = 4, 2
    board_w = margin * 2 + cols * W + (cols - 1) * gap
    board_h = 92 + rows * H + (rows - 1) * gap + margin
    board = Image.new("RGB", (board_w, board_h), (13, 12, 22))
    draw = ImageDraw.Draw(board)
    draw.text((margin, 22), "StepCode 娘 · 启动动画分镜", font=font(28), fill=(255, 246, 220))
    draw.text((margin, 58), "5.6 秒 / 7 镜头 / 角色点亮终端 → 核心生成阶梯 → 让位给工作台", font=font(14), fill=(170, 145, 240))
    for index, frame in enumerate(frames):
        col = index % cols
        row = index // cols
        x = margin + col * (W + gap)
        y = 92 + row * (H + gap)
        board.paste(frame.convert("RGB"), (x, y))
    board.save(OUT / "storyboard-board.png")
    print("saved", OUT / "storyboard-board.png", board.size)


if __name__ == "__main__":
    frames = [frame1(), frame2(), frame3(), frame4(), frame5(), frame6(), frame7()]
    for index, frame in enumerate(frames, start=1):
        frame.convert("RGB").save(OUT / f"frame-{index:02d}.png")
    build_board(frames)
