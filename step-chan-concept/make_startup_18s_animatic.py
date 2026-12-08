from pathlib import Path
import subprocess

from PIL import Image

ROOT = Path(__file__).resolve().parent
FRAMES_DIR = ROOT / "startup-18s"
OUT = ROOT / "startup-18s" / "startup-18s-animatic.mp4"
W, H, FPS = 640, 360, 12
DURATIONS = [2.0, 2.0, 1.5, 1.5, 2.0, 3.0, 3.0, 3.0]
frames = [Image.open(FRAMES_DIR / f"frame-{i:02d}.png").convert("RGB") for i in range(1, 9)]


def zoomed(image, progress):
    scale = 1.0 + 0.025 * progress
    w, h = int(W * scale), int(H * scale)
    resized = image.resize((w, h), Image.Resampling.LANCZOS)
    left = (w - W) // 2
    top = (h - H) // 2
    return resized.crop((left, top, left + W, top + H))


command = [
    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
    "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(OUT)
]
process = subprocess.Popen(command, stdin=subprocess.PIPE)

for index, (image, duration) in enumerate(zip(frames, DURATIONS)):
    count = round(duration * FPS)
    next_image = frames[(index + 1) % len(frames)]
    for frame_index in range(count):
        progress = frame_index / max(1, count - 1)
        current = zoomed(image, progress)
        if index < len(frames) - 1 and frame_index >= count - 3:
            blend = (frame_index - (count - 3)) / 3
            current = Image.blend(current, zoomed(next_image, 0), blend * 0.35)
        process.stdin.write(current.tobytes())

process.stdin.close()
code = process.wait()
if code != 0:
    raise SystemExit(code)
print("saved", OUT, OUT.stat().st_size)
