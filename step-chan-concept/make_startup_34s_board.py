from pathlib import Path
import math

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageSequence

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "startup-34s"
OUT.mkdir(parents=True, exist_ok=True)
W, H = 640, 360
FONT = "/System/Library/Fonts/Hiragino Sans GB.ttc"
MONO = "/System/Library/Fonts/Menlo.ttc"
CHAR = Image.open(ROOT / "prototype" / "assets" / "step-chan.png").convert("RGBA")
VIDEO = Image.open(ROOT / "video" / "vidu-idle-alpha.webp")
VIDEO.seek(0)
VIDEO_CHAR = VIDEO.convert("RGBA")


def font(size, mono=False):
    return ImageFont.truetype(MONO if mono else FONT, size)


def background(style="dark"):
    y, x = np.mgrid[0:H, 0:W]
    top = np.array([18, 16, 30] if style == "dark" else [10, 12, 22])
    bottom = np.array([8, 8, 14] if style == "dark" else [5, 6, 12])
    t = (y / H)[..., None]
    arr = (top * (1 - t) + bottom * t).astype(np.uint8)
    arr = np.repeat(arr, W, axis=1) if arr.shape[1] == 1 else arr
    im = Image.fromarray(arr, "RGB").convert("RGBA")
    d = ImageDraw.Draw(im)
    for gx in range(0, W, 40):
        d.line((gx, 0, gx, H), fill=(170, 145, 240, 14), width=1)
    for gy in range(0, H, 40):
        d.line((0, gy, W, gy), fill=(170, 145, 240, 14), width=1)
    return im


def glow(im, cx, cy, radius, color=(0, 169, 255), strength=100):
    layer = Image.new("RGBA", im.size, (0, 0, 0, 0))
    ImageDraw.Draw(layer).ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=(*color, strength))
    im.alpha_composite(layer.filter(ImageFilter.GaussianBlur(radius * 0.55)))


def core(im, cx, cy, scale=1.0, opacity=255):
    d = ImageDraw.Draw(im)
    for i in range(5):
        s = 38 * scale
        x = cx + (i - 2) * 7 * scale
        y = cy + (i - 2) * 8 * scale
        points = [(x, y - s), (x + s, y - s / 2), (x, y), (x - s, y - s / 2)]
        a = int(opacity * (0.35 + i * 0.13))
        d.polygon(points, fill=(0, 169, 255, a // 4), outline=(170, 145, 240, a))
        d.polygon([(x - s, y - s / 2), (x, y), (x, y + s), (x - s, y + s / 2)], fill=(124, 92, 255, a // 5), outline=(170, 145, 240, a))
        d.polygon([(x + s, y - s / 2), (x, y), (x, y + s), (x + s, y + s / 2)], fill=(255, 246, 220, a // 6), outline=(170, 145, 240, a))


def character(im, cx, bottom, height, opacity=255, video=False):
    src = VIDEO_CHAR if video else CHAR
    ratio = height / src.height
    layer = src.resize((int(src.width * ratio), height), Image.Resampling.LANCZOS)
    if opacity < 255:
        layer.putalpha(layer.getchannel("A").point(lambda v: v * opacity // 255))
    im.alpha_composite(layer, (int(cx - layer.width / 2), int(bottom - height)))


def terminal(im, x, y, lines, width=300):
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((x, y, x + width, y + 26 + len(lines) * 22), radius=8, fill=(5, 5, 10, 205), outline=(0, 169, 255, 90))
    for i, line in enumerate(lines):
        d.text((x + 12, y + 10 + i * 22), line, font=font(11, True), fill=(170, 220, 255, 230))


def ui_shell(im, x=30, y=54, w=580, h=260, alpha=235):
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((x, y, x + w, y + h), radius=18, fill=(247, 247, 247, alpha), outline=(255, 246, 220, 100), width=1)
    d.rounded_rectangle((x + 10, y + 10, x + 116, y + h - 10), radius=10, fill=(36, 33, 50, 18))
    for i in range(4):
        d.rounded_rectangle((x + 140, y + 28 + i * 44, x + w - 24, y + 50 + i * 44), radius=6, fill=(36, 33, 50, 18))


def label(im, index, title, time_text, note):
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((16, 14, 58, 42), radius=8, fill=(0, 169, 255, 225))
    d.text((26, 18), f"{index:02d}", font=font(14, True), fill=(24, 20, 36, 255))
    d.text((70, 16), title, font=font(17), fill=(255, 246, 220, 255))
    d.text((W - 18, 18), time_text, font=font(12, True), fill=(170, 145, 240, 255), anchor="ra")
    d.rounded_rectangle((16, H - 40, W - 16, H - 12), radius=8, fill=(8, 7, 13, 200))
    d.text((28, H - 34), note, font=font(11), fill=(190, 183, 208, 255))


def frame1():
    im = background(); glow(im, W / 2, H / 2, 70, (0, 169, 255), 90)
    d = ImageDraw.Draw(im); d.rectangle((W / 2 - 3, H / 2 - 3, W / 2 + 3, H / 2 + 3), fill=(0, 169, 255, 255))
    terminal(im, 70, 80, ["> stepcode.boot --init", "> core seed ......... OK", "> waiting for agent ..."], 330)
    label(im, 1, "冷启动", "0.0–1.5s", "黑幕 · 像素 · 终端日志")
    return im


def frame2():
    im = background(); glow(im, W / 2, 190, 120, (0, 169, 255), 80)
    for i in range(5):
        core(im, W / 2 + (i - 2) * 18, 180 + (i - 2) * 12, 0.9 - i * 0.05, 150 + i * 18)
    label(im, 2, "五层核心聚合", "1.5–3.5s", "数据流 · 五次滴答 · 上升音")
    return im


def frame3():
    im = background(); glow(im, W / 2, 220, 160, (0, 169, 255), 95)
    character(im, W / 2, H + 4, 330, 235, video=True)
    d = ImageDraw.Draw(im)
    for y in range(70, 330, 8):
        d.line((180, y, 460, y), fill=(0, 169, 255, 28), width=1)
    label(im, 3, "角色显影", "3.5–5.5s", "扫描光 · Vidu 待机视频 · 核心上线")
    return im


def frame4():
    im = background(); glow(im, 300, 210, 140, (124, 92, 255), 70)
    character(im, 250, H + 4, 320, 240, video=True)
    d = ImageDraw.Draw(im); d.text((390, 140), "STEP", font=font(50, True), fill=(255, 246, 220, 255)); d.text((390, 196), "CODE", font=font(50, True), fill=(170, 145, 240, 255))
    label(im, 4, "品牌显影", "5.5–7.0s", "代码阶梯描边 · 三音 Sonic Logo")
    return im


def frame5():
    im = background(); glow(im, 470, 180, 150, (0, 169, 255), 60)
    character(im, 470, H + 2, 310, 245, video=True)
    d = ImageDraw.Draw(im); d.rounded_rectangle((40, 92, 330, 292), radius=14, fill=(10, 10, 18, 225), outline=(0, 169, 255, 120), width=1)
    d.text((58, 110), "STEP-01", font=font(13, True), fill=(0, 169, 255, 255)); d.text((58, 142), "StepCode 娘", font=font(25), fill=(255, 246, 220, 255)); d.text((58, 184), "导航型智能体", font=font(14), fill=(170, 145, 240, 255))
    d.line((58, 216, 312, 216), fill=(170, 145, 240, 70), width=1); d.text((58, 232), "STATUS · STANDBY", font=font(12, True), fill=(127, 176, 105, 255))
    label(im, 5, "身份卡展开", "7.0–11.0s", "工坊轮廓 · 角色落位 · 身份确认")
    return im


def frame6():
    im = background(); character(im, 470, H + 2, 310, 245, video=True)
    d = ImageDraw.Draw(im); d.rounded_rectangle((34, 76, 360, 306), radius=14, fill=(10, 10, 18, 228), outline=(0, 169, 255, 110), width=1)
    d.text((52, 94), "ACCESS PERMIT", font=font(13, True), fill=(0, 169, 255, 255))
    fields = [("MODEL", "step / step-5"), ("PROFILE", "step_plan"), ("POLICY", "ask / confirm / deny")]
    for i, (k, v) in enumerate(fields):
        y = 132 + i * 48; d.text((52, y), k, font=font(10, True), fill=(130, 123, 150, 255)); d.text((52, y + 16), v, font=font(14, True), fill=(247, 244, 234, 255))
    label(im, 6, "访问许可", "11.0–13.0s", "模型 · Profile · 审批策略")
    return im


def frame7():
    im = background(); character(im, 470, H + 2, 310, 245, video=True)
    d = ImageDraw.Draw(im); d.rounded_rectangle((34, 76, 360, 306), radius=14, fill=(10, 10, 18, 228), outline=(127, 176, 105, 130), width=1)
    d.text((52, 94), "IDENTITY VERIFIED", font=font(13, True), fill=(127, 176, 105, 255))
    d.text((52, 140), "核验完成", font=font(30), fill=(255, 246, 220, 255))
    d.text((52, 192), "STEP-01 · StepCode 娘", font=font(14), fill=(170, 145, 240, 255))
    d.rounded_rectangle((52, 236, 230, 268), radius=8, fill=(127, 176, 105, 40), outline=(127, 176, 105, 120))
    d.text((66, 244), "AUTHORIZED", font=font(12, True), fill=(127, 176, 105, 255))
    label(im, 7, "身份核验完成", "13.0–15.0s", "扫描线 · 锁定音 · 角色点头")
    return im


def frame8():
    im = background(); glow(im, 480, 180, 150, (0, 169, 255), 60)
    ui_shell(im, 24, 58, 592, 254, 225); character(im, 520, H + 2, 300, 245, video=True)
    label(im, 8, "工坊装配", "15.0–18.0s", "背景点亮 · 工作台外壳 · 角色落位")
    return im


def frame9():
    im = background(); ui_shell(im, 24, 58, 592, 254, 225); character(im, 520, H + 2, 300, 245, video=True)
    d = ImageDraw.Draw(im); d.rounded_rectangle((150, 86, 500, 250), radius=12, fill=(15, 13, 25, 230), outline=(0, 169, 255, 100))
    rows = [("PLUGINS", "12"), ("SKILLS", "08"), ("TOOLS", "24"), ("MCP", "06")]
    for i, (k, v) in enumerate(rows):
        y = 106 + i * 32; d.text((170, y), k, font=font(11, True), fill=(130, 123, 150, 255)); d.text((460, y), v, font=font(13, True), fill=(0, 169, 255, 255), anchor="ra")
    label(im, 9, "工具注册", "18.0–21.0s", "真实本地数据 · 挂载 tick · 发光阶梯")
    return im


def frame10():
    im = background(); glow(im, 320, 180, 150, (124, 92, 255), 70); character(im, 520, H + 2, 300, 245, video=True)
    d = ImageDraw.Draw(im)
    for i in range(6):
        r = 35 + i * 22; d.ellipse((320 - r, 180 - r, 320 + r, 180 + r), outline=(0, 169, 255, 40 + i * 12), width=1)
    for i in range(5):
        x = 160 + i * 70; y = 270 - i * 28; d.rounded_rectangle((x, y, x + 58, y + 9), radius=4, fill=(0, 169, 255, 130 + i * 18))
    label(im, 10, "上下文装配", "21.0–24.0s", "轨道收束 · 代码阶梯 · 思考动作")
    return im


def frame11():
    im = background(); ui_shell(im, 24, 58, 592, 254, 225); character(im, 520, H + 2, 300, 245, video=True)
    d = ImageDraw.Draw(im); d.rounded_rectangle((150, 100, 500, 210), radius=14, fill=(15, 13, 25, 230), outline=(127, 176, 105, 120))
    d.text((176, 122), "MODEL CONNECTED", font=font(12, True), fill=(127, 176, 105, 255)); d.text((176, 152), "step / step-5", font=font(24, True), fill=(247, 244, 234, 255))
    label(im, 11, "模型连接完成", "24.0–26.0s", "五层核心合拢 · 工具与上下文就绪")
    return im


def frame12():
    im = background(); glow(im, 500, 180, 140, (0, 169, 255), 55); ui_shell(im, 24, 58, 592, 254, 225); character(im, 520, H + 2, 300, 255, video=True)
    d = ImageDraw.Draw(im); d.text((70, 92), "欢迎回来", font=font(34), fill=(36, 33, 50, 255)); d.rounded_rectangle((400, 82, 610, 122), radius=12, fill=(255, 246, 220, 240)); d.text((416, 92), "开始吧。", font=font(16), fill=(36, 33, 50, 255))
    label(im, 12, "欢迎与交接", "26.0–34.0s", "欢迎语 · 角色待机 · 启动层淡出")
    return im


def build_board(frames):
    cols, rows = 4, 3
    margin, gap, title_h = 20, 14, 70
    board = Image.new("RGB", (margin * 2 + cols * W + (cols - 1) * gap, title_h + margin + rows * H + (rows - 1) * gap + margin), (10, 9, 17))
    d = ImageDraw.Draw(board)
    d.text((margin, 18), "StepCode 娘 · 34 秒启动动画", font=font(27), fill=(255, 246, 220))
    d.text((margin, 50), "冷启动 → 身份许可 → 环境装配 → 欢迎回来", font=font(13), fill=(170, 145, 240))
    for i, frame in enumerate(frames):
        x = margin + (i % cols) * (W + gap)
        y = title_h + margin + (i // cols) * (H + gap)
        board.paste(frame.convert("RGB"), (x, y))
    board.save(OUT / "startup-34s-board.png")
    print("saved", OUT / "startup-34s-board.png", board.size)


if __name__ == "__main__":
    frames = [frame1(), frame2(), frame3(), frame4(), frame5(), frame6(), frame7(), frame8(), frame9(), frame10(), frame11(), frame12()]
    for i, frame in enumerate(frames, 1):
        frame.convert("RGB").save(OUT / f"frame-{i:02d}.png")
    build_board(frames)
