"""把 Vidu 生成的绿幕视频抠成透明素材。

用法：
    python3 make_alpha.py clips/idle-raw.mp4 ../panel/assets/idle --fps 12 --loop-pingpong --scale 0.75 --face 0.46,0.155,0.04
    python3 make_alpha.py clips/think-raw.mp4 ../panel/assets/think --fps 12 --loop-pingpong --face 0.46,0.157,0.04 --meta-name stepThinkMeta
    python3 make_alpha.py clips/wake-raw.mp4 ../panel/assets/wake --fps 24 --duration 2.5 --meta-name stepFaceMeta --face 0.416155,0.526227,0.32026
    python3 make_alpha.py clips/pushin-raw.mp4 ../panel/assets/pull --fps 24 --start 0.3 --reverse --bbox-frame -1 --meta-name stepPullMeta --closeup-face 0.4735,0.517,0.215

输出：
    <前缀>.webm      VP9 带透明通道（面板首选，体积小）
    <前缀>.webp      动画 WebP（加 --webp 才生成，体积大，只做备用）
    <前缀>.json      画面尺寸 + 人物包围盒 + 脚底锚点
    <前缀>.meta.js   同一份元数据的 JS 版本，面板用 <script> 引入

整帧保留、不裁切：免费档画面右下角有「Vidu AI 生成」标识，它是 AI 生成内容的显式标识
（法规禁止恶意删除、隐匿），也是 Vidu 区分免费和付费的方式，不靠技术手段去除，所以整帧
保留，抠像时也不能把它抠掉。

判键用「绿度」= G - max(R, B)：绿幕绿度很高，白外套、黑丝袜、冰蓝头发绿度接近 0 或为负。
绿幕色值和亮度每条片子都不同，同一条片子里还会随时间变化（实测从纯绿 (5,246,1) 到
浅草绿 (115,228,110)，开头几帧是原图到成片的过渡），所以阈值按片子自动定：

- 每帧取四边窄带的绿度众数当背景；开头背景还没稳定的过渡帧自动丢弃，丢掉超过一半时视为异常退出
- 全透明线 = 整段背景的最低端 - 余量（要低于背景最低值才不留绿雾）
- 全保留线 = 背景与 28 之间的 30% 处（要高于发梢的薄荷绿）
- 水印是约五成不透明的白字压在绿幕上，绿度约为背景的一半。全透明线只要高于背景绿度的
  一半，水印的绿度就落在阈值带以内、保持半透明，不可能被完全抠掉——自动阈值天然满足；
  手动 --high 不满足时直接退出

镜头在推近或拉远的片子（景别一直在变）要用 --bbox-frame 指定按哪一帧取人物包围盒，
否则特写帧会把包围盒撑满整幅画面；--reverse 把片子倒过来放，--closeup-face 记下首帧
特写的面部位置，供启动动画从上一镜接到这一镜时对位。

wake 的面部锚点要按第 42 帧量、按叠影最小定：面板在眨眼前的睁眼稳定帧暂停，拉远卡从这一帧接出去，
停留期间只对人像卡做极缓慢推近。两镜里脸的比例不同，按眼到下巴对齐会让双眼错开。做法是把第 42 帧
和拉远片首帧配准，在缩放 1.45–1.85 里扫，取三个区域（眼睛、嘴和下巴、全脸）配准后灰度相关之和
最大的一档，锚点 = 第 42 帧的眼睛中点，eyeChin 按同一档缩放换算。拉远片首帧的 --closeup-face 是
它的对位基准，两条片子的锚点要成对使用。

角色状态片（从待机姿势起势、做完再回到待机的片子）：包围盒和面部锚点都按开头那段
待机姿势里的一帧量（--bbox-frame 指到那一帧，--face 手工量），面板拿它们把状态片对到
常驻角色上；要循环播放的片子用 --loop-range 记下循环段，让面板只在这一段里打转。

循环播放的片子不能直接首尾相接（片头片尾的姿势对不上，接缝处会跳）。--loop-pingpong（正反放）每一步都是
原片相邻的两帧，接缝不跳；折返点取末尾 8 帧里最平稳的一帧，它之后的原片尾段不进循环。代价是后半段把前半段
倒着演一遍，有明确方向的动作不能用；倒放在面板的尺寸下明不明显没有实测过，以用户的观感为准。
--loop-cut 截在片子里和第 0 帧姿势最像的一帧：全程正着演，但第 0 帧是原图、其余帧是模型渲染，接缝那一帧
会有轮廓和相位的小跳（整幅帧差看不出来，要分区量），截点之后的动作也丢了。--loop-blend 交叉淡化段里
两个姿势叠在一起。三种做法片头第 0 帧都不动，做法写进元数据的 loopMode（面板不读它，验证按它决定量什么）。
出完要量接缝，整幅和分区都要量；正反放的接缝按构造不跳，验证量的是结构（面板的 verify.py 里都有）。

需要手动指定时用 --low / --high / --start。
"""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image

FLOOR = 28.0       # 人物内部（发梢）绿度的上限量级
MARGIN = 6.0       # 全透明线相对背景最低端的余量
KEEP_RATIO = 0.3   # 全保留线落在背景与 FLOOR 之间的位置
STABLE = 12.0      # 背景众数偏离整段中位数超过这个值，算还没稳定的过渡帧
# 右下角水印区从这个位置开始（占画面宽、高的比例）
WATERMARK = (0.68, 0.93)


LOOP_BG = np.array([16, 18, 28], np.int16)  # 量帧差时透明处衬的深色底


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


def greenness(rgb: np.ndarray) -> np.ndarray:
    arr = rgb.astype(np.float32)
    return arr[:, :, 1] - np.maximum(arr[:, :, 0], arr[:, :, 2])


def frame_profile(rgb: np.ndarray):
    """四边窄带的背景估计，返回 (绿度众数, 背景低端)；四边基本被人物占满时返回 None。"""
    g = greenness(rgb)
    h, w = g.shape
    bw = max(4, int(min(h, w) * 0.02))
    strip = np.concatenate([g[:bw].ravel(), g[-bw:].ravel(), g[:, :bw].ravel(), g[:, -bw:].ravel()])
    hist, edges = np.histogram(strip, bins=np.arange(60, 300, 4))
    i = int(np.argmax(hist))
    if hist[i] < strip.size * 0.12:
        return None
    mode = float(edges[i] + 2)
    near = strip[strip > mode - 40]
    return mode, float(np.percentile(near, 2))


def auto_threshold(frames):
    """返回 (全保留线, 全透明线, 第一帧稳定帧的下标, 背景绿度低端)。"""
    profiles = [frame_profile(f) for f in frames]
    modes = np.array([p[0] for p in profiles if p])
    if modes.size < 2:
        sys.exit("四边都看不到绿幕，没法自动定阈值，请用 --low / --high / --start 指定")
    reference = float(np.median(modes))

    # 从结尾往前找第一段背景稳定的连续帧，之前的都算过渡帧
    first_stable = len(frames) - 1
    for i in range(len(frames) - 1, -1, -1):
        p = profiles[i]
        if p and abs(p[0] - reference) > STABLE:
            break
        first_stable = i

    stable = [p for p in profiles[first_stable:] if p]
    if not stable:
        sys.exit("每一帧的四边都被人物占满，看不到绿幕，没法自动定阈值，请用 --low / --high 指定")
    bg_low = min(p[1] for p in stable)
    if first_stable == 0 and float(modes.max() - modes.min()) > STABLE:
        print(f"提示：背景绿度整段在慢慢漂移（{modes.min():.0f}–{modes.max():.0f}），没有哪一段算稳定，"
              "阈值按最低的一端定，人物边缘可能略带绿色；介意的话用 --start 截取背景稳定的一段")
    high = bg_low - MARGIN
    low = FLOOR + (high - FLOOR) * KEEP_RATIO
    return low, high, first_stable, bg_low


def key_frame(rgb: np.ndarray, low: float, high: float) -> Image.Image:
    arr = rgb.astype(np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]

    alpha = 1.0 - np.clip((greenness(rgb) - low) / (high - low), 0.0, 1.0)

    # 去溢色：保留的像素里绿色不得超过 max(R,B)，否则边缘会带绿边
    g_despilled = np.minimum(g, np.maximum(r, b))
    out = np.dstack([r, g_despilled, b, alpha * 255.0])
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8), "RGBA")


def figure_bbox(frames, threshold: int = 24, min_ratio: float = 0.002, index=None):
    """人物（含悬浮道具）的包围盒：alpha 并集里够大的连通块；给了 index 就只看那一帧。

    连通块要在水印区之外还有足够面积才算人物：水印压在绿幕上时是独立的一块（540p 下笔画
    连成一整块，单按面积筛不掉），压在人物上时本来就属于人物所在的连通块。"""
    from scipy import ndimage

    union = None
    for frame in frames if index is None else [frames[index]]:
        mask = np.array(frame.getchannel("A")) > threshold
        union = mask if union is None else (union | mask)
    if union is None or not union.any():
        sys.exit("所有帧都是全透明，检查绿幕是否正常")

    h, w = union.shape
    outside = union.copy()
    outside[int(h * WATERMARK[1]):, int(w * WATERMARK[0]):] = False
    labels, count = ndimage.label(union)
    sizes = ndimage.sum(outside, labels, range(1, count + 1))
    keep = [i + 1 for i, size in enumerate(sizes) if size >= union.size * min_ratio]
    if not keep:
        sys.exit("水印区之外没有够大的连通块，检查绿幕是否正常")
    ys, xs = np.where(np.isin(labels, keep))
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def watermark_visibility(keyed) -> float:
    """参考数字：右下角水印区里「抠完仍半透明可见」的像素占比。

    免费档水印是约五成不透明的白字压在绿幕上，绿度约为背景的一半，落在阈值带内，
    抠完保持部分透明。水印整个压在背景上时这项在 10% 上下；水印大部分压在人物上时
    （人物本来就不透明、不计入）会低到 1% 左右，不代表水印丢了。水印是否会被抠掉
    由全透明线与背景绿度的关系决定，见 main 里的守卫；这个数只用来看个大概。
    """
    w, h = keyed.size
    alpha = np.array(keyed.crop((int(w * 0.76), int(h * 0.915), int(w * 0.985), int(h * 0.985))).getchannel("A")) / 255.0
    return float(((alpha > 0.15) & (alpha < 0.97)).mean())


def frame_distance(a, b):
    """两帧合成到深色底之后的平均差（隔一个像素取样），用来找循环点、量接缝。"""
    def composite(frame):
        arr = np.asarray(frame)[::2, ::2].astype(np.int16)
        alpha = arr[:, :, 3:4] / 255.0
        return arr[:, :, :3] * alpha + LOOP_BG * (1 - alpha)
    return float(np.abs(composite(a) - composite(b)).mean())


def loop_cut(frames):
    """循环点：第 1 秒之后和第 0 帧最像的一帧，截在那里，不做淡化。返回（截断后的帧，循环点的帧号）。"""
    pick = min(range(min(12, len(frames) - 1), len(frames)), key=lambda k: frame_distance(frames[k], frames[0]))
    return frames[:pick + 1], pick


def loop_pingpong(frames):
    """正反放：正放到折返点，再倒着放回第 1 帧，不做淡化。折返点取末尾 8 帧里「进入它」那一步最小的一帧，
    折返处动作反向最不显眼。返回（拼好的帧，折返点的帧号）。"""
    end = min(range(max(1, len(frames) - 8), len(frames)), key=lambda e: frame_distance(frames[e - 1], frames[e]))
    return frames[:end + 1] + frames[end - 1:0:-1], end


def loop_blend(frames, count: int):
    """把结尾 count 帧交叉淡化到第 0 帧，让循环播放首尾相接。淡化目标必须是固定的第 0 帧——循环回去看到的
    正是它；逐帧混向开头的第 i 帧时，最后一帧落在第 count-1 帧的姿势上，接回第 0 帧等于把几帧的动作倒回去。
    淡化段里两个姿势叠在一起，能用 --loop-pingpong 就别用它。"""
    if count <= 0 or len(frames) <= count + 1:
        return frames
    head, tail = frames[:-count], frames[-count:]
    blended = []
    for i, frame in enumerate(tail):
        k = (i + 1) / (count + 1)
        blended.append(Image.blend(frame, head[0], k))
    return head + blended


def save_webm(frames, path: Path, fps: float, crf: int):
    tmp = Path(tempfile.mkdtemp(prefix="stepchan-alpha-"))
    try:
        for i, frame in enumerate(frames):
            frame.save(tmp / f"f{i:04d}.png")
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y", "-framerate", f"{fps}", "-i", str(tmp / "f%04d.png"),
                "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-b:v", "0", "-crf", str(crf),
                "-auto-alt-ref", "0", "-an", str(path),
            ],
            check=True,
        )
    finally:
        # 临时帧序列一律入废纸篓，不直接删
        subprocess.run(["trash", str(tmp)], check=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dst", help="输出前缀，会生成 .webm / .webp / .json / .meta.js")
    ap.add_argument("--fps", type=float, default=12.0)
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--quality", type=int, default=80, help="动画 WebP 质量")
    ap.add_argument("--crf", type=int, default=24, help="WebM 质量，越小越清晰")
    ap.add_argument("--start", type=float, default=0.0, help="跳过开头若干秒")
    ap.add_argument("--duration", type=float, default=0.0, help="只取若干秒，0 表示到结尾")
    ap.add_argument("--loop-blend", type=int, default=0, help="结尾若干帧交叉淡化到第 0 帧（淡化段有叠影，能用下两种就别用它）")
    ap.add_argument("--loop-cut", action="store_true", help="截在和第 0 帧最像的一帧当循环点，不做淡化；接缝处有轮廓和相位的小跳，截点之后的动作丢失")
    ap.add_argument("--loop-pingpong", action="store_true", help="正反放：正放到末尾 8 帧里最平稳的一帧再倒着放回来，不做淡化；它之后的尾段不进循环")
    ap.add_argument("--low", type=float, default=None, help="全保留线（绿度），默认自动")
    ap.add_argument("--high", type=float, default=None, help="全透明线（绿度），默认自动")
    ap.add_argument("--meta-name", default="stepFigureMeta", help="元数据挂到 window 上的变量名")
    ap.add_argument("--webp", action="store_true", help="同时输出动画 WebP（体积大，只在需要时生成）")
    ap.add_argument("--face", default=None, help="眼睛中点位置与眼到下巴的距离，写成 x,y,eyeChin（都占画面比例），写进元数据供镜头对位")
    ap.add_argument("--reverse", action="store_true", help="倒放：把片子倒过来（镜头推近的片子倒过来就是拉远）")
    ap.add_argument("--bbox-frame", type=int, default=None, help="按第几帧取人物包围盒（0 起，-1 为末帧），默认取所有帧的并集；景别在变的片子必须指定")
    ap.add_argument("--closeup-face", default=None, help="首帧特写的眼睛中点与眼到下巴的距离，写成 x,y,eyeChin（都占画面比例），写进元数据供上一镜接到这一镜时对位")
    ap.add_argument("--loop-range", default=None, help="循环段的起止秒数，写成 start,end（按输出片子的时间轴），写进元数据；面板播到 end 跳回 start")
    args = ap.parse_args()
    # 循环做法只能给一种：混着给会同时写出 loopMode 和循环段，面板按循环段跳、验证按 loopMode 量结构，两边对不上
    loop_options = [name for name, on in (("--loop-blend", args.loop_blend), ("--loop-cut", args.loop_cut),
                                          ("--loop-pingpong", args.loop_pingpong), ("--loop-range", args.loop_range)) if on]
    if len(loop_options) > 1:
        sys.exit("--loop-blend / --loop-cut / --loop-pingpong / --loop-range 只能给一个，收到：" + "、".join(loop_options))
    loop_range = None
    if args.loop_range:
        values = args.loop_range.split(",")
        if len(values) != 2:
            sys.exit(f"--loop-range {args.loop_range} 要写成 start,end")
        try:
            loop_range = tuple(float(v) for v in values)
        except ValueError:
            sys.exit(f"--loop-range {args.loop_range} 里有不认识的数字")
        if not 0 <= loop_range[0] < loop_range[1]:
            sys.exit(f"--loop-range {args.loop_range} 要满足 0 ≤ start < end")

    src = Path(args.src)
    dst = Path(args.dst)
    dst.parent.mkdir(parents=True, exist_ok=True)

    size = probe_size(src)
    raw_frames = read_frames(src, args.fps, size, args.start, args.duration)
    if not raw_frames:
        sys.exit("no frames decoded")

    low, high, first_stable, bg_low = auto_threshold(raw_frames)
    low = args.low if args.low is not None else low
    high = args.high if args.high is not None else high
    if high <= low + 8:
        sys.exit(f"阈值不合理（全保留线 {low:.0f}、全透明线 {high:.0f}）：绿幕太弱或不是绿幕素材，请用 --low / --high 指定")
    # 水印是约五成不透明的白字压在绿幕上，绿度约为背景的一半；全透明线高于它，水印才落在阈值带内不被抠掉
    if high <= bg_low * 0.5:
        sys.exit(f"全透明线 {high:.0f} 不高于背景绿度的一半（{bg_low * 0.5:.0f}），会把半透明的水印一起抠掉；"
                 "请调高 --high 或去掉手动阈值改用自动值")
    if first_stable and len(raw_frames) - first_stable < len(raw_frames) // 2:
        sys.exit(f"开头 {first_stable}/{len(raw_frames)} 帧被判为过渡帧，丢得太多不对劲："
                 "背景绿度可能在整段里慢慢漂移，请用 --start 指定从几秒开始")
    if first_stable:
        print(f"丢弃开头 {first_stable} 帧过渡帧（背景绿度还没稳定）")
        raw_frames = raw_frames[first_stable:]
    if args.reverse:
        raw_frames = raw_frames[::-1]
    print(f"绿度阈值：{low:.0f} 以下全保留，{high:.0f} 以上全透明（背景绿度低端 {bg_low:.0f}）")

    keyed = [key_frame(f, low, high) for f in raw_frames]
    x0, y0, x1, y1 = figure_bbox(keyed, index=args.bbox_frame)
    if args.scale != 1.0:
        w, h = keyed[0].size
        keyed = [f.resize((int(w * args.scale), int(h * args.scale)), Image.LANCZOS) for f in keyed]
        x0, y0, x1, y1 = (round(v * args.scale) for v in (x0, y0, x1, y1))
    step = max(1, len(keyed) // 6)
    mark = float(np.mean([watermark_visibility(f) for f in keyed[::step]]))
    loop_mode, loop_note = None, ""
    if args.loop_cut and len(keyed) > 12:
        keyed, pick = loop_cut(keyed)
        loop_mode, loop_note = "cut", f"，循环点第 {pick} 帧"
    elif args.loop_pingpong and len(keyed) > 8:
        keyed, turn = loop_pingpong(keyed)
        loop_mode, loop_note = "pingpong", f"，折返点第 {turn} 帧"
    keyed = loop_blend(keyed, args.loop_blend)
    if loop_mode is None:
        loop_mode = "blend" if args.loop_blend else ("range" if loop_range else None)
    if args.loop_cut or args.loop_pingpong or args.loop_blend or loop_range:
        seam = frame_distance(keyed[0], keyed[-1])
        steps = [frame_distance(keyed[i], keyed[i - 1]) for i in range(1, len(keyed))]
        middle = float(np.median(steps)) if steps else 0.0
        ratio = f"{seam / middle:.2f}" if middle else "算不出（片内各步都是 0）"
        print(f"循环接缝：末帧接回首帧的帧差 {seam:.2f}，是片内平常一步的 {ratio} 倍（超过 1.5 倍接缝会跳）{loop_note}")
    # 写任何文件之前先核循环段：超出了片长就别白编一遍
    if loop_range and loop_range[1] > len(keyed) / args.fps:
        sys.exit(f"--loop-range {args.loop_range} 的终点超出了片长（输出片子 {len(keyed)} 帧、{args.fps:g}fps，"
                 f"共 {len(keyed) / args.fps:.2f} 秒）")

    frame_ms = int(round(1000 / args.fps))
    if args.webp:
        keyed[0].save(
            dst.with_suffix(".webp"),
            save_all=True,
            append_images=keyed[1:],
            duration=frame_ms,
            loop=0,
            lossless=False,
            quality=args.quality,
            method=6,
        )
    save_webm(keyed, dst.with_suffix(".webm"), args.fps, args.crf)

    fw, fh = keyed[0].size
    meta = {
        "name": dst.name,
        "frame": {"w": fw, "h": fh, "fps": args.fps, "frames": len(keyed)},
        "figure": {"x0": x0, "y0": y0, "x1": x1, "y1": y1},
        # 脚底锚点（占画面比例）：人物包围盒的水平中点、底部往上 1.2% 处
        "feet": {
            "x": round((x0 + x1) / 2 / fw, 4),
            "y": round((y1 - 0.012 * (y1 - y0)) / fh, 4),
        },
    }
    if args.face:
        meta["face"] = dict(zip(("x", "y", "eyeChin"), (float(v) for v in args.face.split(","))))
    if args.closeup_face:
        meta["closeup"] = dict(zip(("x", "y", "eyeChin"), (float(v) for v in args.closeup_face.split(","))))
    if loop_range:
        meta["loop"] = {"start": loop_range[0], "end": loop_range[1]}
    # 循环的做法写进元数据（pingpong / cut / blend / range）：面板不读它，验证按它决定量什么（正反放量结构，
    #截断 / 淡化量接缝），循环播放的素材缺了它验证直接判不过。键名不能叫 loop——面板把 meta.loop 当「循环段的起止秒数」用
    if loop_mode:
        meta["loopMode"] = loop_mode
    dst.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # 面板用 <script> 引入（file:// 下 fetch 不可用），视频路径约定为 assets/<name>.webm
    dst.with_suffix(".meta.js").write_text(
        f"window.{args.meta_name} = " + json.dumps(meta, ensure_ascii=False) + ";\n", encoding="utf-8"
    )

    opaque = sum(int((np.array(f)[:, :, 3] > 128).sum()) for f in keyed)
    total = fw * fh * len(keyed)
    print(f"{src.name} -> {dst.name}.webm  {fw}x{fh}  {len(keyed)} 帧  {frame_ms}ms/帧  "
          f"不透明占比 {opaque / total:.1%}  水印区半透明像素占比 {mark:.1%}  "
          f"webm {dst.with_suffix('.webm').stat().st_size // 1024}KB")
    print("人物包围盒", (x0, y0, x1, y1), "脚底锚点", meta["feet"], "面部锚点", meta.get("face"), "首帧特写", meta.get("closeup"),
          "循环段", meta.get("loop"), "循环做法", loop_mode)


if __name__ == "__main__":
    main()
