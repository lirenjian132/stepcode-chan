"""把绿幕视频抠成透明动画 WebP。

用法：
    python3 make_alpha_clips.py <输入.mp4> <输出.webp> [--fps 12] [--scale 1.0]

绿幕色值每条镜头都不同（实测从 (8,242,1) 到 (71,234,94)），所以不按固定色值抠，
改用「绿度」= G - max(R, B) 判键：纯绿幕绿度很高，白外套/黑袜/冰蓝头发/紫核心
绿度接近 0 或为负，不会被误抠。
"""

import argparse
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image

# 绿度阈值：低于 LOW 完全不透明，高于 HIGH 完全透明，中间线性过渡
LOW = 28.0
HIGH = 110.0


def probe_size(path: Path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    w, h = out.split(",")[:2]
    return int(w), int(h)


def read_frames(path: Path, fps: float, size, start: float = 0.0, duration: float = 0.0):
    """用 ffmpeg 按目标帧率抽帧，返回 RGB 数组列表。"""
    w, h = size
    cmd = ["ffmpeg", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start}"]
    cmd += ["-i", str(path)]
    if duration > 0:
        cmd += ["-t", f"{duration}"]
    cmd += ["-vf", f"fps={fps}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    frame_bytes = w * h * 3
    count = len(raw) // frame_bytes
    return [np.frombuffer(raw, np.uint8, frame_bytes, i * frame_bytes).reshape(h, w, 3) for i in range(count)]


def key_frame(rgb: np.ndarray) -> Image.Image:
    arr = rgb.astype(np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    greenness = g - np.maximum(r, b)

    alpha = 1.0 - np.clip((greenness - LOW) / (HIGH - LOW), 0.0, 1.0)

    # 去溢色：保留的像素里绿色不得超过 max(R,B)，否则边缘会带绿边
    g_despilled = np.minimum(g, np.maximum(r, b))
    out = np.dstack([r, g_despilled, b, alpha * 255.0])
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8), "RGBA")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--fps", type=float, default=12.0)
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--quality", type=int, default=80)
    ap.add_argument("--start", type=float, default=0.0, help="跳过开头若干秒")
    ap.add_argument("--duration", type=float, default=0.0, help="只取若干秒，0 表示到结尾")
    args = ap.parse_args()

    src, dst = Path(args.src), Path(args.dst)
    dst.parent.mkdir(parents=True, exist_ok=True)

    size = probe_size(src)
    frames = read_frames(src, args.fps, size, args.start, args.duration)
    if not frames:
        sys.exit("no frames decoded")

    keyed = [key_frame(f) for f in frames]
    if args.scale != 1.0:
        w, h = keyed[0].size
        keyed = [f.resize((int(w * args.scale), int(h * args.scale)), Image.LANCZOS) for f in keyed]

    duration = int(round(1000 / args.fps))
    keyed[0].save(
        dst,
        save_all=True,
        append_images=keyed[1:],
        duration=duration,
        loop=0,
        lossless=False,
        quality=args.quality,
        method=6,
    )

    opaque = sum(int((np.array(f)[:, :, 3] > 128).sum()) for f in keyed)
    total = keyed[0].width * keyed[0].height * len(keyed)
    print(f"{src.name} -> {dst.name}  {keyed[0].size[0]}x{keyed[0].size[1]}  {len(keyed)} 帧  {duration}ms/帧  不透明占比 {opaque / total:.1%}  {dst.stat().st_size / 1024:.0f}KB")


if __name__ == "__main__":
    main()
