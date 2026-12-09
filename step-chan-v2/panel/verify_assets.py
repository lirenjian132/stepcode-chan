"""素材检查：清单、画幅/帧数/时长、逐帧水印、alpha、循环接缝与正反放结构。"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import numpy as np

from verify_core import ROOT, Report, source

LOOP_BG = (16, 18, 28)
LOOP_SEAM_RATIO = 1.5
LOOP_SEAM_REGION_RATIO = 1.5
LOOP_REGION_MOTION = 0.3
LOOP_PINGPONG_MIRROR_RATIO = 0.75
LOOP_TURN_RATIO = 1.5
LOOP_MODES = ("pingpong", "cut", "blend", "range")
MARK = (0.70, 0.94, 0.95, 0.975)
ASSET_NAMES = ("idle", "wake", "pull", "think", "done", "error")


def loop_composite(frames):
    bg = np.array(LOOP_BG, np.int16)
    comp = []
    for frame in frames:
        small = frame[::2, ::2].astype(np.int16)
        alpha = small[:, :, 3:4] / 255.0
        comp.append((small[:, :, :3] * alpha + bg * (1 - alpha)).astype(np.int16))
    return np.array(comp)


def loop_seam_ratio(frames):
    if len(frames) < 4:
        return None
    comp = loop_composite(frames)
    steps = np.abs(np.diff(comp, axis=0)).mean(axis=(1, 2, 3))
    seam = float(np.abs(comp[0] - comp[-1]).mean())
    middle = float(np.median(steps))
    return round(seam / middle, 2) if middle > 0 else None


def figure_cells(y0, y1, x0, x1, rows, cols):
    return [(r, c, y0 + (y1 - y0) * r // rows, y0 + (y1 - y0) * (r + 1) // rows,
             x0 + (x1 - x0) * c // cols, x0 + (x1 - x0) * (c + 1) // cols)
            for r in range(rows) for c in range(cols)]


def sampled_figure_box(comp, figure, stride):
    h, w = comp.shape[1], comp.shape[2]
    y0, y1 = sorted((min(h, max(0, figure["y0"] // stride)), min(h, max(0, figure["y1"] // stride))))
    x0, x1 = sorted((min(w, max(0, figure["x0"] // stride)), min(w, max(0, figure["x1"] // stride))))
    return y0, y1, x0, x1


def loop_seam_regions(frames, figure, rows=12, cols=8, motion=LOOP_REGION_MOTION, stride=2):
    if len(frames) < 4 or not figure:
        return None, 0
    comp = loop_composite(frames)
    y0, y1, x0, x1 = sampled_figure_box(comp, figure, stride)
    if y1 - y0 < rows or x1 - x0 < cols:
        return None, 0
    step_map = np.abs(np.diff(comp, axis=0)).mean(axis=3)
    seam_map = np.abs(comp[0] - comp[-1]).mean(axis=2)
    worst, hot = 0.0, 0
    for _, _, ya, yb, xa, xb in figure_cells(y0, y1, x0, x1, rows, cols):
        top = float(step_map[:, ya:yb, xa:xb].mean(axis=(1, 2)).max())
        ratio = float(seam_map[ya:yb, xa:xb].mean()) / max(top, motion)
        worst = max(worst, ratio)
        hot += ratio > LOOP_SEAM_REGION_RATIO
    return round(worst, 2), hot


def pingpong_structure(frames):
    comp = loop_composite(frames)
    n = len(comp)
    at = n // 2
    steps = np.abs(np.diff(comp[:at + 1], axis=0)).mean(axis=(1, 2, 3))
    middle = float(np.median(steps)) if len(steps) else 0.0
    if middle <= 0 or n - at - 1 < 1:
        return None
    mirror = max(float(np.abs(comp[j] - comp[2 * at - j]).mean()) for j in range(at + 1, n))
    turn = float(np.abs(comp[at + 1] - comp[at]).mean())
    return {"mirror": round(mirror / middle, 2), "turn": round(turn / middle, 2), "at": at}


def loop_static_cell_drift(frames, figure, rows=12, cols=8, motion=LOOP_REGION_MOTION, stride=2, tail=24):
    comp = loop_composite(frames)
    y0, y1, x0, x1 = sampled_figure_box(comp, figure, stride)
    if y1 - y0 < rows or x1 - x0 < cols:
        return None
    step_map = np.abs(np.diff(comp, axis=0)).mean(axis=3)
    chosen = None
    for r, c, ya, yb, xa, xb in figure_cells(y0, y1, x0, x1, rows, cols):
        if max(int(frame[ya * stride:yb * stride, xa * stride:xb * stride, 3].max()) for frame in frames) == 0:
            chosen = (r, c, ya, yb, xa, xb, False)
            break
    if chosen is None:
        quiet = min(figure_cells(y0, y1, x0, x1, rows, cols),
                    key=lambda cell: float(step_map[:, cell[2]:cell[3], cell[4]:cell[5]].mean(axis=(1, 2)).max()))
        chosen = quiet + (True,)
    r, c, ya, yb, xa, xb, cleared = chosen
    out = np.array(frames)
    if cleared:
        out[:, ya * stride:yb * stride, xa * stride:xb * stride] = 0
    side = max(2, int(round(((yb - ya) * (xb - xa) * 0.011) ** 0.5))) * stride
    cy, cx = (ya + yb) // 2 * stride, (xa + xb) // 2 * stride
    for t in range(tail):
        level = round(255 * (t + 1) / tail)
        out[len(out) - tail + t][cy - side // 2:cy + side // 2, cx - side // 2:cx + side // 2] = (level, level, level, 255)
    top = round(float(np.abs(np.diff(loop_composite(out), axis=0)).mean(axis=3)[:, ya:yb, xa:xb].mean(axis=(1, 2)).max()), 3)
    return out, (r, c), top, cleared


def read_meta(name):
    json_meta = json.loads((ROOT / "assets" / f"{name}.json").read_text(encoding="utf-8"))
    js_text = (ROOT / "assets" / f"{name}.meta.js").read_text(encoding="utf-8")
    match = re.search(r"=\s*(\{.*\})\s*;?\s*$", js_text, re.S)
    js_meta = json.loads(match.group(1)) if match else None
    return json_meta, js_meta


def probe_duration(path):
    try:
        result = subprocess.run([
            "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path),
        ], capture_output=True, text=True, check=True)
        return float(json.loads(result.stdout)["format"]["duration"])
    except Exception:
        return None


def decode_asset(name, meta):
    webm = ROOT / "assets" / f"{name}.webm"
    w, h = meta["frame"]["w"], meta["frame"]["h"]
    result = subprocess.run([
        "ffmpeg", "-v", "error", "-c:v", "libvpx-vp9", "-i", str(webm),
        "-f", "rawvideo", "-pix_fmt", "rgba", "-",
    ], capture_output=True, check=True)
    size = w * h * 4
    count = len(result.stdout) // size
    frames = np.frombuffer(result.stdout, np.uint8, count * size, 0).reshape(count, h, w, 4)
    return frames


def alpha_bbox_ok(frames, meta):
    if not len(frames):
        return {"ok": False, "reason": "empty"}
    h, w = frames.shape[1:3]
    box = meta.get("figure")
    if not box:
        return {"ok": False, "reason": "no figure box"}
    box_ok = 0 <= box["x0"] < box["x1"] <= w and 0 <= box["y0"] < box["y1"] <= h
    rows = []
    for index in sorted({0, len(frames) // 2, len(frames) - 1}):
        alpha = frames[index, :, :, 3]
        ys, xs = np.where(alpha > 16)
        if not len(xs):
            rows.append({"frame": index, "empty": True})
            continue
        bbox = [int(xs.min()), int(ys.min()), int(xs.max() + 1), int(ys.max() + 1)]
        overlap = not (bbox[2] <= box["x0"] or bbox[0] >= box["x1"] or bbox[3] <= box["y0"] or bbox[1] >= box["y1"])
        rows.append({"frame": index, "bbox": bbox, "overlap": overlap,
                     "coverage": round(float((alpha > 16).mean()), 4)})
    ok = box_ok and all(r.get("overlap") and r.get("coverage", 0) > .02 for r in rows)
    return {"ok": ok, "boxOk": box_ok, "samples": rows}


def seam_checks(frames, figure):
    whole = loop_seam_ratio(frames)
    worst, hot = loop_seam_regions(frames, figure)
    return whole, worst, hot


def assets(report: Report):
    required = [ROOT / "assets" / f"{name}.{ext}" for name in ASSET_NAMES for ext in ("webm", "json", "meta.js")]
    required += [ROOT / "assets" / name for name in ("character.webp", "face.webp", "face-closed.webp", "bg-base.webp")]
    missing = [str(path) for path in required if not path.exists()]
    report.add("assets 资产清单齐全（六条视频、元数据、静态角色与背景）", not missing, missing=missing)
    if missing:
        return

    summaries = {}
    loop_data = {}
    frame_problems = []
    watermark_problems = []
    alpha_problems = []
    loop_mode_problems = []

    for name in ASSET_NAMES:
        meta, js_meta = read_meta(name)
        summaries[name] = {"meta": meta, "jsMetaMatches": js_meta == meta}
        if js_meta != meta:
            frame_problems.append(f"{name}: json 与 meta.js 不一致")
        frames = decode_asset(name, meta)
        w, h = meta["frame"]["w"], meta["frame"]["h"]
        count = len(frames)
        duration = probe_duration(ROOT / "assets" / f"{name}.webm")
        expected_duration = meta["frame"]["frames"] / meta["frame"]["fps"]
        summaries[name].update({"frames": count, "duration": duration, "expectedDuration": expected_duration})
        if count != meta["frame"]["frames"]:
            frame_problems.append(f"{name}: 帧数 {count} != {meta['frame']['frames']}")
        if frames.shape[1:3] != (h, w):
            frame_problems.append(f"{name}: 解码画幅 {frames.shape[2]}x{frames.shape[1]} != {w}x{h}")
        if duration is None:
            frame_problems.append(f"{name}: ffprobe 未读到时长")
        elif abs(duration - expected_duration) > .15:
            frame_problems.append(f"{name}: 时长 {duration:.3f} != {expected_duration:.3f}")

        shares = []
        zone_h = slice(int(h * MARK[1]), int(h * MARK[3]))
        zone_w = slice(int(w * MARK[0]), int(w * MARK[2]))
        for frame in frames:
            zone = frame[zone_h, zone_w]
            text = (zone[:, :, 3] > 100) & (zone[:, :, :3].min(axis=2) > 80)
            shares.append(float(text.mean()))
        summaries[name]["watermarkMin"] = round(min(shares), 4) if shares else None
        summaries[name]["watermarkMax"] = round(max(shares), 4) if shares else None
        if not shares or min(shares) < .03:
            watermark_problems.append(name)

        alpha = alpha_bbox_ok(frames, meta)
        summaries[name]["alpha"] = alpha
        if not alpha["ok"]:
            alpha_problems.append(name)

        if name in ("idle", "think"):
            mode = meta.get("loopMode")
            if mode not in LOOP_MODES:
                loop_mode_problems.append(f"{name}:{mode}")
            loop_frames = frames
            if meta.get("loop"):
                fps = meta["frame"]["fps"]
                a = min(int(round(meta["loop"]["start"] * fps)), count - 4)
                b = max(a + 4, min(int(round(meta["loop"]["end"] * fps)), count))
                loop_frames = frames[a:b]
            whole, worst, hot = seam_checks(loop_frames, meta.get("figure"))
            structure = pingpong_structure(loop_frames) if mode == "pingpong" else None
            loop_data[name] = {"frames": loop_frames, "figure": meta.get("figure"),
                               "whole": whole, "worst": worst, "hot": hot, "structure": structure}
            summaries[name].update({"loopMode": mode, "seam": whole, "regionWorst": worst,
                                    "regionHot": hot, "structure": structure})
        del frames

    report.add("assets 六条素材的画幅、帧数、时长与双份元数据一致", not frame_problems,
               problems=frame_problems, assets={k: {kk: vv for kk, vv in v.items() if kk not in ("meta", "alpha")}
                                               for k, v in summaries.items()})
    report.add("assets 每条素材每一帧都保留 Vidu 水印", not watermark_problems,
               problems=watermark_problems,
               min={k: v["watermarkMin"] for k, v in summaries.items()})
    report.add("assets alpha 通道与人物包围盒有效", not alpha_problems,
               problems=alpha_problems, samples={k: v["alpha"] for k, v in summaries.items()})
    report.add("assets 循环素材写明 loopMode", not loop_mode_problems, problems=loop_mode_problems,
               modes={k: v.get("loopMode") for k, v in summaries.items() if k in ("idle", "think")})

    whole_bad = [f"{k}:{v['whole']}" for k, v in loop_data.items()
                 if v["whole"] is None or v["whole"] > LOOP_SEAM_RATIO]
    report.add("assets 循环整幅接缝不超过平常一步的 1.5 倍", not whole_bad,
               problems=whole_bad, ratios={k: v["whole"] for k, v in loop_data.items()})
    region_bad = [f"{k}:{v['worst']}/{v['hot']}" for k, v in loop_data.items()
                  if v["worst"] is None or v["worst"] > LOOP_SEAM_REGION_RATIO or v["hot"]]
    report.add("assets 循环 12×8 分区接缝不超过本区 max(最大步长, 0.3) 的 1.5 倍", not region_bad,
               problems=region_bad, regions={k: {"worst": v["worst"], "hot": v["hot"]} for k, v in loop_data.items()})

    structure_bad = []
    for name, data in loop_data.items():
        st = data["structure"]
        if st is None or st["mirror"] > LOOP_PINGPONG_MIRROR_RATIO or st["turn"] > LOOP_TURN_RATIO:
            structure_bad.append(f"{name}:{st}")
    report.add("assets pingpong 后半段真倒放且折返平稳", not structure_bad,
               problems=structure_bad, structures={k: v["structure"] for k, v in loop_data.items()})

    # 反面对照一：把末帧换成片中段的一帧，制造硬切；只有接缝指标应坏掉。
    hard_results = {}
    for name, data in loop_data.items():
        frames = data["frames"]
        broken = np.concatenate([frames[:-1], frames[len(frames) // 2:len(frames) // 2 + 1]])
        whole, worst, hot = seam_checks(broken, data["figure"])
        hard_results[name] = {"whole": whole, "worst": worst, "hot": hot}
    report.add("反面对照：素材末帧硬切到片中段，被循环接缝检查判下",
               all(v["whole"] is not None and v["whole"] > LOOP_SEAM_RATIO for v in hard_results.values()),
               results=hard_results)

    # 反面对照二：静止格在末尾逐渐长出一小块，整幅放过、分区拦下。
    drift_results = {}
    for name, data in loop_data.items():
        drifted = loop_static_cell_drift(data["frames"], data["figure"])
        if not drifted:
            drift_results[name] = {"made": False}
            continue
        whole, worst, hot = seam_checks(drifted[0], data["figure"])
        drift_results[name] = {"made": True, "whole": whole, "worst": worst, "hot": hot,
                               "maxStepInCell": drifted[2], "cell": drifted[1]}
        del drifted
    report.add("反面对照：静止分区渐渐多出一小块，整幅接缝放过、12×8 分区判下",
               all(v.get("made") and v["whole"] is not None and v["whole"] <= LOOP_SEAM_RATIO
                   and v["worst"] is not None and v["worst"] > LOOP_SEAM_REGION_RATIO and v["hot"] >= 1
                   and v["maxStepInCell"] < LOOP_REGION_MOTION for v in drift_results.values()),
               results=drift_results)

    # 反面对照三/四：镜像错一帧、折返点对称错位，各自只坏一个结构指标。
    mirror_results, turn_results = {}, {}
    for name, data in loop_data.items():
        frames, st = data["frames"], data["structure"]
        if not st:
            continue
        at = st["at"]
        j = min(len(frames) - 2, at + 12)
        broken = frames.copy()
        broken[j] = frames[max(0, 2 * at - j - 6)]
        bs = pingpong_structure(broken)
        whole, worst, hot = seam_checks(broken, data["figure"])
        mirror_results[name] = {"mirror": bs and bs["mirror"], "turn": bs and bs["turn"],
                                "seamsOk": whole is not None and whole <= LOOP_SEAM_RATIO
                                and worst is not None and worst <= LOOP_SEAM_REGION_RATIO and hot == 0}
        del broken
        broken = frames.copy()
        broken[at + 1] = broken[at - 1] = frames[max(1, at - 6)]
        ts = pingpong_structure(broken)
        whole, worst, hot = seam_checks(broken, data["figure"])
        turn_results[name] = {"mirror": ts and ts["mirror"], "turn": ts and ts["turn"],
                              "seamsOk": whole is not None and whole <= LOOP_SEAM_RATIO
                              and worst is not None and worst <= LOOP_SEAM_REGION_RATIO and hot == 0}
        del broken
    report.add("反面对照：pingpong 后半段放错一帧，接缝与折返正常、只有镜像检查判下",
               bool(mirror_results) and all(v["seamsOk"] and v["mirror"] > LOOP_PINGPONG_MIRROR_RATIO
                                            and v["turn"] <= LOOP_TURN_RATIO for v in mirror_results.values()),
               results=mirror_results)
    report.add("反面对照：pingpong 折返点对称错位，接缝与镜像正常、只有折返检查判下",
               bool(turn_results) and all(v["seamsOk"] and v["turn"] > LOOP_TURN_RATIO
                                          and v["mirror"] <= LOOP_PINGPONG_MIRROR_RATIO for v in turn_results.values()),
               results=turn_results)
