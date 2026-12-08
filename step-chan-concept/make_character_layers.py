from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "prototype" / "assets" / "step-chan.png"
OUT = ROOT / "prototype" / "assets"

im = Image.open(SOURCE).convert("RGBA")
arr = np.array(im)
h, w = arr.shape[:2]

body_alpha = arr[:, :, 3].copy()
head_alpha = arr[:, :, 3].copy()
arm_alpha = arr[:, :, 3].copy()
hair_alpha = arr[:, :, 3].copy()

body_alpha[:360, :] = 0
head_alpha[400:, :] = 0
arm_alpha[:, :] = 0
hair_alpha[:, :] = 0

arm_polygon = [(292, 405), (252, 440), (222, 520), (214, 610), (238, 686), (282, 724), (326, 700), (348, 632), (330, 562), (344, 486), (324, 432)]
arm_mask = Image.new("L", (w, h), 0)
ImageDraw.Draw(arm_mask).polygon(arm_polygon, fill=255)
arm_mask = arm_mask.filter(ImageFilter.GaussianBlur(1.2))
arm_array = np.array(arm_mask)
arm_alpha = np.where(arm_array > 20, arr[:, :, 3], 0)
body_alpha = np.where(arm_array > 20, 0, body_alpha)

r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
y, x = np.mgrid[0:h, 0:w]
hair_color = (b > r * 1.12) & (b > g * 0.92) & (g > 105) & (r < 225)
hair_region = (y > 390) & (y < 900) & (((x > 165) & (x < 385)) | ((x > 445) & (x < 625)))
hair_mask = hair_color & hair_region & (arr[:, :, 3] > 0)
hair_alpha = np.where(hair_mask, arr[:, :, 3], 0)
body_alpha = np.where(hair_mask, 0, body_alpha)


def save_layer(name, alpha):
    layer = arr.copy()
    layer[:, :, 3] = alpha
    Image.fromarray(layer, "RGBA").save(OUT / name)
    print("saved", name, int((alpha > 0).sum()))


save_layer("character-body.png", body_alpha)
save_layer("character-head.png", head_alpha)
save_layer("character-arm.png", arm_alpha)
save_layer("character-hair-back.png", hair_alpha)

scale = 4
blink = Image.new("RGBA", (w * scale, h * scale), (0, 0, 0, 0))
blink_draw = ImageDraw.Draw(blink)
skin = (243, 215, 207, 255)
line = (48, 30, 54, 255)
for box in [(340, 195, 405, 225), (468, 191, 533, 221)]:
    x0, y0, x1, y1 = [value * scale for value in box]
    blink_draw.ellipse((x0, y0, x1, y1), fill=skin)
    blink_draw.arc((x0, y0 - 3 * scale, x1, y1 + 8 * scale), start=8, end=172, fill=line, width=4 * scale)
blink.resize((w, h), Image.Resampling.LANCZOS).save(OUT / "character-blink.png")
print("saved character-blink.png")

checker = Image.new("RGBA", (w, h), (30, 28, 42, 255))
draw = ImageDraw.Draw(checker)
for cy in range(0, h, 40):
    for cx in range(0, w, 40):
        if (cx // 40 + cy // 40) % 2 == 0:
            draw.rectangle((cx, cy, cx + 39, cy + 39), fill=(42, 39, 56, 255))
for name in ["character-hair-back.png", "character-body.png", "character-arm.png", "character-head.png"]:
    checker.alpha_composite(Image.open(OUT / name).convert("RGBA"))
checker.convert("RGB").save(ROOT / "prototype" / "screenshots" / "character-layers.png")
print("saved character-layers.png")
