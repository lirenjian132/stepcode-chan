"""给状态片（think / done / error）做接入前的体检，判断它能不能和待机片无缝切换。

用法：
    python3 check_clip.py clips/think-raw.mp4 [clips/error-raw.mp4 ...]
    python3 check_clip.py clips/done-raw.mp4 --idle clips/idle-raw.mp4
    python3 check_clip.py clips/error-raw.mp4 --start 2.583 --duration 2.458   # 从别的片子里截出来的状态片

检查两项：
- 硬切：相邻帧的平均差。景别突变会出现远高于平常的尖峰，合格的片子最大值和中位数在同一量级。
- 配准：把开头几帧的头部区域、身体区域分别和待机片做相位相关，求「缩放 + 平移」。两条片子按同一张
  参考图、同一构图生成，合格的片子缩放接近 1、平移接近 0。镜头推近或人物漂移时两个区域一起偏离；
  点头、摇头时只有头部偏离。头部和身体分开量，是为了在头在动的片子里仍能看出身体有没有漂。
  开头 0.5 秒之内头部和身体都查；之后每一秒（以及 4.5 秒处）再查一次身体——头可以按分镜动，身体
  全程不能动。镜头推近是第一秒内就开始、越推越快的，但推得慢的片子开头 0.5 秒还看不出来，只查开头
  会把它放过去。每一秒的缩放读数同时是推近快慢的趋势线。

配准结果同时是写 make_alpha.py --face 的依据。报出来的 dy / dx 是「把状态片对齐到待机片要挪的量」，所以
状态片的面部锚点 = 待机片的面部锚点 − 平移（占画面比例）：dy = -2 表示状态片里的人物比待机片低 2px，
锚点 y 要加 2/880；缩放为 1、平移为 0 时直接照抄待机片的锚点。

有任何一条不合格时以非零状态退出。参考：clips/think-v1-raw.mp4 是硬切的反面例子；
clips/done-v1-raw.mp4、done-v3-raw.mp4、done-v4-raw.mp4 是镜头慢慢推近的反面例子（后两条开头 0.25 秒、
0.5 秒就超了容差，所以都是开头那三帧拦下来的；每秒一次的身体检查防的是比它们更慢的推近）。
"""

import argparse
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent
W, H = 586, 880                 # 统一到 540p 档的尺寸上比较，像素坐标才有可比性
HEAD = (0.30, 0.05, 0.62, 0.30)  # 头部区域（占画面比例）
BODY = (0.28, 0.38, 0.72, 0.95)  # 躯干、腿、靴子
TIMES = (0.083, 0.25, 0.5)       # 交叉淡化落在开头这段上，头部和身体都按这几帧量
BODY_TIMES = (1.0, 2.0, 3.0, 4.0, 4.5)  # 之后每隔一秒再量一次身体
CUT_RATIO = 8.0                  # 相邻帧差 最大 / 中位 超过它算硬切
SCALE_TOL, SHIFT_TOL = 0.015, 4  # 缩放偏离超过 1.5%、平移超过 4px 算镜头或人物在动


def frame(path, t, start=0.0):
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{start + t:.3f}", "-i", str(path), "-frames:v", "1", "-vf", f"scale={W}:{H}",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    ).stdout
    if len(raw) < W * H * 3:
        sys.exit(f"{Path(path).name}：在 {start + t:.3f} 秒处取不到画面")
    return np.asarray(Image.frombytes("RGB", (W, H), raw[: W * H * 3]), dtype=np.float32)


def edges(rgb, crop):
    """区域内的线条（梯度幅值），压掉平坦区域的噪声。"""
    x0, y0, x1, y1 = (int(v * n) for v, n in zip(crop, (W, H, W, H)))
    g = rgb[y0:y1, x0:x1].mean(axis=2)
    gy = np.abs(np.diff(g, axis=0, prepend=g[:1]))
    gx = np.abs(np.diff(g, axis=1, prepend=g[:, :1]))
    return np.minimum(np.hypot(gx, gy), 60.0)


def phase_corr(a, b):
    """返回把 b 对齐到 a 要挪的量（dy, dx）——b 里的人物比 a 低 2px 时报 dy = -2——以及相关峰。"""
    A = np.fft.fft2(a - a.mean())
    B = np.fft.fft2(b - b.mean())
    R = A * np.conj(B)
    R /= np.abs(R) + 1e-6
    r = np.fft.ifft2(R).real
    iy, ix = np.unravel_index(int(np.argmax(r)), r.shape)
    if iy > a.shape[0] // 2:
        iy -= a.shape[0]
    if ix > a.shape[1] // 2:
        ix -= a.shape[1]
    return iy, ix, float(r.max())


def scaled(img, s):
    """把边缘图绕中心缩放 s 倍，画幅不变，空出来的地方补零（补零区没有线条，不会产生假边缘）。"""
    if abs(s - 1) < 1e-9:
        return img
    big = Image.fromarray(img).resize((int(round(img.shape[1] * s)), int(round(img.shape[0] * s))), Image.BILINEAR)
    out = Image.new(big.mode, (img.shape[1], img.shape[0]))
    out.paste(big, ((img.shape[1] - big.width) // 2, (img.shape[0] - big.height) // 2))
    return np.asarray(out, dtype=np.float32)


def register(base, test):
    """先按 0.01 再按 0.002 的步长找让相关峰最高的缩放，返回 (缩放, dy, dx)。"""
    best = None
    for step, reach in ((0.01, 12), (0.002, 5)):
        center = 1.0 if best is None else best[0]
        for s in np.arange(center - reach * step, center + reach * step + 1e-9, step):
            dy, dx, peak = phase_corr(base, scaled(test, s))
            if best is None or peak > best[3]:
                best = (float(s), dy, dx, peak)
    return best[:3]


def probe(path, query):
    """ffprobe 取一个值。query 形如 "-select_streams v:0 -show_entries stream=duration"。"""
    return subprocess.run(
        ["ffprobe", "-v", "error", *query.split(), "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def probe_fps(path):
    num, _, den = probe(path, "-select_streams v:0 -show_entries stream=r_frame_rate").partition("/")
    return float(num) / float(den or 1)


def segment_length(path, start, duration):
    """要体检的那一段有多长：没给 --duration 就到结尾。按画面流的时长算，不看容器的——带音轨的片子（Q3 的成片）
    容器可能比画面长，按容器取样会取到画面之外的时刻。个别容器不记画面流时长（报 N/A），才退回容器时长。"""
    for query in ("-select_streams v:0 -show_entries stream=duration", "-show_entries format=duration"):
        try:
            total = float(probe(path, query))
            break
        except ValueError:
            continue
    else:
        sys.exit(f"{path.name}：读不出片长")
    return total - start if duration <= 0 else min(duration, total - start)


def cut_check(path, start, duration):
    seek = ["-ss", f"{start:.3f}"] if start > 0 else []
    limit = ["-t", f"{duration:.3f}"] if duration > 0 else []
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", *seek, "-i", str(path), *limit, "-vf", f"scale={W // 4}:{H // 4}",
         "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        capture_output=True, check=True,
    ).stdout
    w, h = W // 4, H // 4
    frames = np.frombuffer(raw, np.uint8).reshape(-1, h, w).astype(np.int16)
    diffs = np.abs(np.diff(frames, axis=0)).mean(axis=(1, 2))
    median, top = float(np.median(diffs)), float(diffs.max())
    fps = probe_fps(path)
    spikes = [f"{(i + 1) / fps:.2f}s" for i in np.where(diffs > median * CUT_RATIO)[0]]
    return median, top, spikes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("clips", nargs="+")
    ap.add_argument("--idle", default=str(ROOT / "clips" / "idle-raw.mp4"), help="待机片，默认 clips/idle-raw.mp4")
    ap.add_argument("--start", type=float, default=0.0, help="只体检从这一秒起的片段（从别的片子里截出来的状态片）")
    ap.add_argument("--duration", type=float, default=0.0, help="片段长度，0 表示到结尾")
    args = ap.parse_args()
    if args.start < 0 or args.duration < 0:
        sys.exit("--start 和 --duration 不能是负数")
    if not Path(args.idle).exists():
        sys.exit(f"找不到待机片 {args.idle}，用 --idle 指定")

    idle_img = frame(args.idle, 0.333)
    bases = {name: edges(idle_img, crop) for name, crop in (("头部", HEAD), ("身体", BODY))}
    bad = []
    for clip in args.clips:
        path = Path(clip)
        fps = probe_fps(path)
        length = segment_length(path, args.start, args.duration)
        if length <= 0:
            sys.exit(f"{path.name}：从 {args.start:.3f} 秒起已经没有画面了")
        label = path.name + (f"（{args.start:.3f} 秒起的 {length:.3f} 秒）" if args.start or args.duration else "")
        # 取某一时刻的帧，要求这个时刻之后至少还有一帧
        times = [t for t in TIMES if t + 1 / fps <= length]
        body_times = [t for t in BODY_TIMES if t + 1 / fps <= length]
        if not times:
            sys.exit(f"{label}：太短了（{length:.3f} 秒），开头这段没法量")

        median, top, spikes = cut_check(path, args.start, args.duration)
        print(f"{label}：相邻帧差 中位 {median:.2f}、最大 {top:.2f}"
              + (f"，{len(spikes)} 处尖峰（{'、'.join(spikes)}）" if spikes else "，无尖峰"))
        if len(times) < len(TIMES):
            print(f"   片子不到 {TIMES[-1]} 秒，开头只量到 {times[-1]:.3f} 秒")
        drift = []
        for t in times:
            img = frame(path, t, args.start)
            parts = []
            for name, crop in (("头部", HEAD), ("身体", BODY)):
                s, dy, dx = register(bases[name], edges(img, crop))
                parts.append(f"{name} 缩放 {s:.3f} dy {dy:+d} dx {dx:+d}")
                if abs(s - 1) > SCALE_TOL or abs(dy) > SHIFT_TOL or abs(dx) > SHIFT_TOL:
                    drift.append((name, t))
            print(f"   t={t:.3f}s  " + "  ".join(parts))
        for t in body_times:
            s, dy, dx = register(bases["身体"], edges(frame(path, t, args.start), BODY))
            print(f"   t={t:.1f}s    身体 缩放 {s:.3f} dy {dy:+d} dx {dx:+d}")
            if abs(s - 1) > SCALE_TOL or abs(dy) > SHIFT_TOL or abs(dx) > SHIFT_TOL:
                drift.append(("身体", t))
        if spikes:
            bad.append(f"{label} 有硬切")
        if drift:
            first = {}
            for name, t in drift:
                first[name] = min(t, first.get(name, t))
            if len(set(first.values())) == 1:
                bad.append(f"{label} 的{'、'.join(first)}在动（{next(iter(first.values())):.2f}s 起偏离）")
            else:
                bad.append(f"{label} 的" + "、".join(f"{name}（{t:.2f}s 起偏离）" for name, t in first.items()) + "在动")
        if not spikes and not drift:
            print("   可用：没有硬切，头部和身体都和待机片对得上")
    if bad:
        sys.exit("不可用：" + "；".join(bad))


if __name__ == "__main__":
    main()
