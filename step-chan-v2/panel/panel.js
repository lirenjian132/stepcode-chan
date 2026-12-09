/* 深空领航背景板：代码绘制阶梯 + 星点粒子
   坐标约定：角色高度 = 1000 单位，脚底锚点在 (0, 0)，y 向下。 */

(() => {
  const STEPS = 7;
  const WIDTH = 900;          // 最低一级台阶宽度
  const SKEW = [-180, -92];   // 踏面向左上方的进深偏移
  const RISER = 46;           // 踢面高度
  const SHRINK = 0.86;        // 每级缩小
  const BOX = { l: -980, t: -640, w: 1600, h: 760 }; // 阶梯包围盒（角色单位）
  const ICE = [135, 212, 255];
  const VIOLET = [158, 124, 255];
  const NS = "http://www.w3.org/2000/svg";

  // 静态立绘的几何
  const STILL_META = {
    frame: { w: 1076, h: 1631 },
    figure: { x0: 12, y0: 12, x1: 1064, y1: 1619 },
    feet: { x: 0.484, y: 0.985 },
    face: { x: 0.459, y: 0.112, eyeChin: 0.041 },
  };
  // 素材元数据：有视频时由 assets/<name>.meta.js 提供，视频加载失败回落静态图时换回静态立绘的几何
  let META = window.stepFigureMeta || STILL_META;

  const svg = document.getElementById("stairs");
  const figure = document.getElementById("figure");
  const stage = document.getElementById("stage");
  const canvas = document.getElementById("stars");
  const ctx = canvas.getContext("2d");
  const root = document.documentElement;
  // 宿主适配（嵌进别的界面时由宿主提供；独立原型里没有 window.stepHost）：状态写在宿主给的节点上，不动宿主页面的根元素
  const host = window.stepHost || null;
  const stateRoot = (host && host.stateRoot) || root;
  // 宿主拆背景板时调用 stepStage.dispose()（独立原型里不会调）：帧循环不再续排、窗口级监听拆掉、视频暂停
  let disposed = false;
  const events = new AbortController();
  const statusText = document.querySelector(".wb__status-text");
  const stateButtons = [...document.querySelectorAll(".wb__state")];
  const flash = document.getElementById("stateFlash");
  const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const view = { u: 1, ax: 0, ay: 0, w: 0, h: 0, dpr: 1, reveal: 1 };

  /* ── 正式配音 ─────────────────────────────────────── */
  // 独立原型从 panel/ 旁边读 audio/；注入宿主时由 board.js 给出素材服务的绝对地址。
  const voiceConf = window.StepChanVoice;
  const voiceBase = voiceConf
    ? (voiceConf.enabled === false ? "" : String(voiceConf.base || ""))
    : "../audio/";
  const voiceNames = ["startup", "startup-1", "startup-2", "startup-3", "done", "error"];
  const voiceFiles = {
    startup: "startup.wav",
    "startup-1": "startup-sequence/startup-1.wav",
    "startup-2": "startup-sequence/startup-2.wav",
    "startup-3": "startup-sequence/startup-3.wav",
    done: "done.wav",
    error: "error.wav",
  };
  const publicVoiceName = (name) => name.startsWith("startup-") ? "startup" : name;
  const voiceAudios = new Map();
  let voiceCurrent = null;
  let voiceLastPlayed = null;
  let voiceLastResult = "stopped";
  let voiceAttempt = 0;
  let voiceDisposed = false;

  function makeVoiceAudio(name) {
    const audio = new Audio();
    audio.preload = "auto";
    // file:// 不走 CORS；http(s) 显式匿名，兼容注入页与素材服务不同源。
    if (/^https?:$/.test(location.protocol)) audio.crossOrigin = "anonymous";
    audio.src = voiceBase + voiceFiles[name];
    const entry = { name, publicName: publicVoiceName(name), audio, attempt: 0 };
    audio.addEventListener("playing", () => {
      if (voiceCurrent === entry && entry.attempt === voiceAttempt) voiceLastResult = "playing";
    });
    audio.addEventListener("ended", () => {
      if (voiceCurrent !== entry || entry.attempt !== voiceAttempt) return;
      voiceCurrent = null;
      voiceLastResult = "ended";
    });
    audio.addEventListener("error", () => {
      if (voiceCurrent !== entry || entry.attempt !== voiceAttempt) return;
      voiceCurrent = null;
      voiceLastResult = "error";
    });
    return entry;
  }

  if (voiceBase) {
    for (const name of voiceNames) {
      try { voiceAudios.set(name, makeVoiceAudio(name)); } catch {}
    }
  }

  function stopVoice() {
    voiceAttempt += 1;
    const entry = voiceCurrent;
    voiceCurrent = null;
    if (entry) {
      entry.audio.pause();
      try { entry.audio.currentTime = 0; } catch {}
      // 只有确实停掉一条正在播放的音才记 stopped；空调用不能把 ended / blocked / error 覆盖掉。
      voiceLastResult = "stopped";
    }
  }

  function playVoice(name) {
    if (voiceDisposed || !voiceBase || !voiceNames.includes(name)) return Promise.resolve(false);
    stopVoice();
    voiceLastPlayed = publicVoiceName(name);
    const entry = voiceAudios.get(name);
    if (!entry) {
      voiceLastResult = "error";
      return Promise.resolve(false);
    }
    voiceCurrent = entry;
    entry.attempt = ++voiceAttempt;
    voiceLastResult = "playing";
    try { entry.audio.currentTime = 0; } catch {}
    let promise;
    try {
      promise = entry.audio.play();
    } catch (error) {
      if (voiceCurrent === entry && entry.attempt === voiceAttempt) {
        voiceCurrent = null;
        voiceLastResult = "error";
      }
      return Promise.resolve(false);
    }
    if (promise && typeof promise.then === "function") {
      return promise.then(() => voiceCurrent === entry && entry.attempt === voiceAttempt, (error) => {
        if (voiceCurrent === entry && entry.attempt === voiceAttempt) {
          voiceCurrent = null;
          voiceLastResult = error && error.name === "NotAllowedError" ? "blocked" : "error";
        }
        return false;
      });
    }
    return Promise.resolve(voiceCurrent === entry && entry.attempt === voiceAttempt);
  }

  function disposeVoice() {
    if (voiceDisposed) return;
    voiceDisposed = true;
    stopVoice();
    for (const entry of voiceAudios.values()) entry.audio.pause();
    voiceAudios.clear();
  }

  window.stepVoice = {
    play: playVoice,
    stop: stopVoice,
    dispose: disposeVoice,
    get current() { return voiceCurrent ? voiceCurrent.publicName : null; },
    get lastPlayed() { return voiceLastPlayed; },
    get lastResult() { return voiceLastResult; },
  };

  const STATE_NAMES = ["idle", "think", "done", "error"];
  const STATUS_TEXT = { idle: "待命", think: "思考中", done: "完成", error: "出错了" };
  const CLIP_META = { think: "stepThinkMeta", done: "stepDoneMeta", error: "stepErrorMeta" };
  const HOLD_MS = 700; // 直接切到另一条状态片时，旧的一层最多等新的那一层这么久画出第一帧
  const FIRST_FRAME_TICKS = 90; // 状态片显示之后这么多个帧回调过去了还一帧都没画出来（seek 卡住、缓冲不动），按出错处理
  const stateClips = new Map();
  const isOnce = (name) => name === "done" || name === "error";
  let state = "idle";
  let starting = root.classList.contains("is-starting");
  let pendingState = null;
  let activeClip = null;
  let stateStartedAt = 0;
  let returnTimer = 0;
  let fuseTimer = 0;
  let flashAnim = null;
  let residentReady = false; // 常驻媒体已稳定，状态片可以叠显
  let residentStable = false; // 常驻媒体已稳定：视频淡入完成，或已回落到静态立绘
  let residentRaf = 0; // 跟着状态层调常驻角色不透明度的那条帧回调
  let residentPair = []; // 常驻角色的份额动画：和某一条状态层的淡化在同一个任务里建立，走完或对不上时就撤
  let residentTarget = 0; // 那条动画走完时的份额

  /* ── 角色素材 ─────────────────────────────────────── */

  // 静态图也要等真正解码完成才能算就绪；否则状态片会淡入到一张还没画出来的空白立绘上。
  function readyWithStill() {
    const still = figure.querySelector("img");
    const markReady = () => {
      if (!still.complete || still.naturalWidth <= 0) return;
      still.hidden = false;
      residentReady = true;
      residentStable = true;
      revealActiveClip();
    };
    if (still.complete && still.naturalWidth > 0) markReady();
    else still.addEventListener("load", markReady, { once: true });
  }

  // 启动交棒时按当前实际显示的媒体取几何：常驻视频还没出画时，舞台上占位的是静态立绘。
  function displayedMeta() {
    const video = document.getElementById("figureVideo");
    return residentStable && video && !video.hidden && video.readyState >= 2 ? META : STILL_META;
  }

  // 静态立绘在视频画面框里是 object-fit: contain，挂起时会有极窄的左右留白；交棒要按真实内容矩形算。
  function displayedRect() {
    const r = figure.getBoundingClientRect();
    const video = document.getElementById("figureVideo");
    if (residentStable && video && !video.hidden && video.readyState >= 2) {
      return { left: r.left, top: r.top, width: r.width, height: r.height };
    }
    const still = figure.querySelector("img");
    if (still && still.naturalWidth > 0 && still.naturalHeight > 0) {
      const scale = Math.min(r.width / still.naturalWidth, r.height / still.naturalHeight);
      const width = still.naturalWidth * scale;
      const height = still.naturalHeight * scale;
      return { left: r.left + (r.width - width) / 2, top: r.top + (r.height - height) / 2, width, height };
    }
    return { left: r.left, top: r.top, width: r.width, height: r.height };
  }

  function applyMeta() {
    const { frame, figure: box, feet } = META;
    figure.style.setProperty("--fig-ratio", ((box.y1 - box.y0) / frame.h).toFixed(4));
    figure.style.setProperty("--frame-aspect", (frame.w / frame.h).toFixed(4));
    figure.style.setProperty("--pad-right", ((frame.w - box.x1) / frame.w).toFixed(4));
    figure.style.setProperty("--feet-y", feet.y.toFixed(4));
    positionClips();
  }

  // 状态片和常驻角色按眼睛到下巴的距离对齐；META 回落静态图时也要重新算
  function positionClips() {
    if (!META.face) return;
    for (const clip of stateClips.values()) {
      const own = clip.meta;
      if (!own.face || !own.frame) continue;
      const h = META.face.eyeChin / own.face.eyeChin;
      const w = h * (own.frame.w / own.frame.h) / (META.frame.w / META.frame.h);
      const x = META.face.x - own.face.x * w;
      const y = META.face.y - own.face.y * h;
      clip.layer.style.setProperty("--clip-x", x.toFixed(6));
      clip.layer.style.setProperty("--clip-y", y.toFixed(6));
      clip.layer.style.setProperty("--clip-w", w.toFixed(6));
      clip.layer.style.setProperty("--clip-h", h.toFixed(6));
    }
  }

  function useVideo() {
    const video = document.getElementById("figureVideo");
    const still = figure.querySelector("img");
    if (!video || !META.name || reduced) {
      residentReady = false;
      residentStable = false;
      still.hidden = false;
      readyWithStill();
      return;
    }
    // 静态立绘一直撑到视频首帧可显示；启动早跳过时舞台上不能没有角色。
    residentReady = false;
    residentStable = false;
    still.hidden = false;
    let residentFade = null;
    let residentStillFade = null;
    video.addEventListener("loadeddata", () => {
      if (video.error) return;
      // 视频在 DOM 里排在静态图之后，天然画在上面；先淡入，淡完再藏静态图，避免头顶一帧跳变。
      video.hidden = false;
      video.style.opacity = "0";
      still.style.opacity = "1";
      residentReady = false;
      residentStable = false;
      // 静态图本来就没显示时没有可淡入的底，立即切换并通知启动动画使用视频几何。
      if (still.hidden) {
        video.style.opacity = "1";
        residentReady = true;
        residentStable = true;
        dispatchEvent(new CustomEvent("stepcode:meta", { detail: { meta: META, reason: "ready" } }));
        revealActiveClip();
        video.play().catch(() => {});
        return;
      }
      // 静态图同步退场但保持 DOM 可见，避免视频透明区让旧头顶一直穿到最后一帧突然消失。
      residentStillFade = still.animate(
        [{ opacity: "1" }, { opacity: "0" }],
        { duration: 240, easing: "linear", fill: "forwards" },
      );
      residentFade = video.animate(
        [{ opacity: "0" }, { opacity: "1" }],
        { duration: 240, easing: "linear", fill: "forwards" },
      );
      residentFade.onfinish = () => {
        if (video.hidden || video.error) return;
        still.hidden = true;
        still.style.opacity = "1";
        video.style.opacity = "1";
        if (residentStillFade) residentStillFade.cancel();
        if (residentFade) residentFade.cancel();
        residentStillFade = null;
        residentFade = null;
        // 只有淡入完成才把 display* 切成视频几何，并在同一时刻通知启动动画重规划。
        residentReady = true;
        residentStable = true;
        dispatchEvent(new CustomEvent("stepcode:meta", { detail: { meta: META, reason: "ready" } }));
        revealActiveClip();
      };
      video.play().catch(() => {});
    }, { once: true });
    video.addEventListener("error", () => {
      if (residentFade) residentFade.cancel();
      if (residentStillFade) residentStillFade.cancel();
      residentFade = null;
      residentStillFade = null;
      video.style.opacity = "0";
      video.hidden = true;
      still.hidden = false;
      still.style.opacity = "1";
      // 此刻正显示着状态片的话，由静态立绘接着让到状态片底下
      syncResidentOpacity();
      residentReady = false;
      residentStable = false;
      // 视频画面框和静态立绘的裁切不一样，几何也跟着换回去：启动动画靠这份几何给拉远末帧对位，
      // 不换的话交棒完露出来的立绘会比拉远末帧矮一截
      META = STILL_META;
      applyMeta();
      layout();
      readyWithStill();
      // 启动动画的拉远落点依赖这份几何；布局完成后通知它按当前屏幕位置重规划。
      dispatchEvent(new CustomEvent("stepcode:meta", { detail: { meta: META, reason: "fallback" } }));
    });
    video.src = `assets/${META.name}.webm`;
  }

  // 常驻角色尚未显示时（启动早跳过、idle 还在加载），状态片不能先淡入到空底上
  function residentVisible() {
    const video = document.getElementById("figureVideo");
    const still = figure.querySelector("img");
    return residentStable && Boolean((video && !video.hidden) || (still && !still.hidden && residentReady));
  }

  function revealActiveClip() {
    const clip = activeClip;
    if (clip && state === clip.name && !clip.failed && !clip.shown && residentVisible()) revealClip(clip);
  }

  /* ── 角色状态 ─────────────────────────────────────── */

  function buildStateClips() {
    if (reduced) return;
    for (const [name, key] of Object.entries(CLIP_META)) {
      const meta = window[key];
      if (!meta || !meta.face || !meta.frame) continue;
      const layer = document.createElement("div");
      layer.className = "stage__clip";
      layer.dataset.state = name;
      layer.hidden = true;
      const video = document.createElement("video");
      video.className = "stage__clip-video";
      video.muted = true;
      video.playsInline = true;
      video.preload = "auto";
      // 状态片上屏走画布，视频元素只解码、不直接显示（原因见样式里 .stage__clip-video 的注释）
      const canvas = document.createElement("canvas");
      canvas.className = "stage__clip-canvas";
      canvas.width = meta.frame.w;
      canvas.height = meta.frame.h;
      const clip = { name, meta, layer, video, canvas, ctx: canvas.getContext("2d"),
        failed: false, shown: false, ending: false, fade: null, raf: 0,
        painted: false, // 这一回已经把片子的画面画到画布上了
        fadePending: false, // 层显示出来了、还没开始淡入：等画出这一回的第一帧
        draws: 0, ticks: 0, // 这一回显示之后画了几帧、首帧之前走了几个帧回调（给「迟迟画不出画面」的保险用）
        heldFor: null, holdTimer: 0 }; // 在给哪一条状态片让路（那一条画出第一帧时两条一起交叉淡化）
      video.addEventListener("loadeddata", () => {
        if (activeClip === clip && state === name && !clip.failed) revealClip(clip);
      });
      video.addEventListener("loadedmetadata", () => {
        if (activeClip === clip && state === name && isOnce(name)) armFuse(clip);
      });
      video.addEventListener("error", () => failClip(clip));
      video.addEventListener("ended", () => {
        if (activeClip !== clip || state !== name) return;
        if (name === "think" && clip.meta.loop) {
          video.currentTime = clip.meta.loop.start;
          video.play().catch(() => {});
        } else if (isOnce(name) && !clip.ending) {
          // 收尾淡出还没起（长帧把「播完前 0.2 秒」那一帧跳过去了，视频先到了结尾）：补一条 200ms 淡出再回待机，不一帧硬切
          clip.ending = true;
          fadeClip(clip, 0, 200, () => finishOnce(clip));
        }
        // 淡出已经在走的让它走完，收尾在它的 onfinish 里：在这里收尾会把淡到一半的层瞬间隐藏
      });
      layer.append(video, canvas);
      figure.append(layer);
      stateClips.set(name, clip);
      video.src = `assets/${meta.name}.webm`;
    }
  }

  function failClip(clip) {
    if (clip.failed) return;
    clip.failed = true;
    cancelAnimationFrame(clip.raf);
    clearTimeout(clip.holdTimer);
    clip.holdTimer = 0;
    clip.heldFor = null;
    clip.fadePending = false;
    if (clip.fade) clip.fade.cancel();
    clip.video.pause();
    clip.layer.hidden = true;
    clip.layer.remove();
    stateClips.delete(clip.name);
    // 在给它让路的那一层（它还没画出第一帧就出错了）：照常淡出
    for (const other of stateClips.values()) {
      if (other.heldFor === clip.name) releaseHeld(other);
    }
    // 层是当场撤掉的、不是淡走的：常驻角色要在同一帧里回来，不然会闪一帧没有角色
    syncResidentOpacity();
    if (activeClip !== clip) return;
    activeClip = null;
    // 一次性状态的片子中途失败：按「没有素材」处理，从进入状态算起 2200ms 回待机。
    // 思考是持续状态，片子没了只留代码层反馈，等外部改状态
    if (!isOnce(clip.name)) return;
    clearTimeout(fuseTimer);
    scheduleReturn(Math.max(0, 2200 - (performance.now() - stateStartedAt)));
  }

  let fadeBatch = 0; // 同一个任务里建立的一组淡化共用一个批次号：只有同一批（同时起、同样的时长和缓动）的淡化，常驻角色的份额才是一条缓动

  function fadeClip(clip, target, duration, done, batch = ++fadeBatch) {
    const from = Number(getComputedStyle(clip.layer).opacity) || 0;
    if (clip.fade) clip.fade.cancel();
    clip.fade = null;
    // 没有东西可淡（起点就是终点）：不建动画，直接收尾。空动画会被算进「正在淡化的层」，把别的层刚配好的份额动画挤掉
    if (Math.abs(target - from) < 0.001) {
      if (done) done();
      syncResidentOpacity();
      return;
    }
    const anim = clip.layer.animate(
      [{ opacity: String(from) }, { opacity: String(target) }],
      { duration, easing: "ease-out", fill: "forwards" },
    );
    clip.fade = anim;
    clip.fadeTarget = target; // 这一条的终点：1 是淡入，0 是淡出
    clip.fadeFrom = from;     // 这一条的起点（取消旧动画之前读到的）：建份额动画时用它，不再读一次计算样式
    clip.fadeDone = done || null; // 把这条淡化并进新的一批重起时还要用
    clip.fadeBatch = batch;
    pairResident(clip, duration);
    trackResidentOpacity();
    anim.onfinish = () => {
      if (done) done();
    };
  }

  // 状态片的画布只在片子有东西的地方不透明：人物轮廓外沿一圈细边、片子里没画的道具（代码方块、笔尖的光）都是透明的。
  // 常驻角色照常显示在底下时，待机片的这些地方会从状态片里透出来——思考状态下看到的是两套代码方块、两个笔尖光，
  // 还跟着待机片自己的节奏在动。所以状态层是「加」在常驻角色上的（样式里的 mix-blend-mode），常驻角色的份额逐帧写成
  // 1 − 各层不透明度之和：单层淡入时是 1 − 层的不透明度，正是两条片子的交叉淡化——人物内部两条的和不大于 1，
  // 不会透出背景；待机片独有的那些东西按 1 − 层的不透明度 退掉。两条状态片直接切换时两条同时起淡、不透明度之和一直是 1
  // （见 hideClip），待机片不插进来。
  // 不能用「盖上去」的叠法再让常驻角色按 1 − 层的不透明度 退：盖上去的层会按自己的不透明度把底下压暗一份，
  // 人物内部不透明的像素在淡化中点只剩 a + (1 − a)² = 75%，看得到变暗。
  // 还没画出这一回第一帧的层不算它：那时画布是空的，它的淡入也还没开始
  // 份额按「1 − 各层不透明度之和」给出：层都稳着时逐帧写；有层在淡化时改由一条同步动画带着走（见 pairResident）
  // 状态片显示着的时候，视频和静态图只显示着一个（视频淡入完成才藏静态图，视频出错才换回静态图；视频淡入那 240ms 里
  // 状态片不会显示）：显示着的那个跟着让
  function residentElements() {
    const video = document.getElementById("figureVideo");
    const still = figure.querySelector("img");
    return [video, still].filter((el) => el && !el.hidden);
  }

  const residentShare = (cover) => Math.max(0, 1 - cover);
  // 这一条淡化还没走完（在跑，或被暂停——验证脚本会把层和份额动画一起暂停、拨到各进度截图）：它的终点按目标算
  const fadeOpen = (clip) => Boolean(clip.fade) && (clip.fade.playState === "running" || clip.fade.playState === "paused");
  const shareText = (value) => value >= 0.999 ? "1" : value <= 0.001 ? "0" : value.toFixed(4);

  function syncResidentOpacity() {
    let cover = 0, coverEnd = 0;
    for (const clip of stateClips.values()) {
      if (clip.layer.hidden || !clip.painted) continue;
      const opacity = Number(getComputedStyle(clip.layer).opacity) || 0;
      cover += opacity;
      coverEnd += fadeOpen(clip) ? clip.fadeTarget : opacity;
    }
    const free = residentShare(cover), text = shareText(free);
    // 份额正由同步动画带着走：此刻的值和走完时的值都和这里算出来的一致才不插手（内联样式也盖不过正在走的动画）。
    // 只比此刻的值不够：淡入刚起步时层被撤掉，份额动画此刻读作 1、终点却还是 0，留着它会带着常驻角色退到看不见再弹回来
    const paired = residentPair.length && Math.abs(residentTarget - residentShare(coverEnd)) <= 0.001;
    for (const el of residentElements()) {
      if (paired && Math.abs((Number(getComputedStyle(el).opacity) || 0) - free) <= 0.001) continue;
      // 别处变了（另一层起淡、撤层、出错、换常驻媒体）：这条动画补不上了，撤掉、退回逐帧写
      if (residentPair.length) unpairResident();
      el.style.opacity = text;
    }
  }

  // 层的淡化是合成器动画。常驻角色的份额靠主线程逐帧写：主线程不忙时两边对得上；主线程来不及的帧上（一帧超过一个
  // 刷新周期）合成器照常走层的动画，主线程写进去的份额还停在上一帧的值——实测份额偏差到一成多、人物内部残差二十来级，
  // 淡入时人物亮一截、淡出时暗一截。所以有层在淡化时，份额也用一条动画带着走：和层的那一条在同一个任务里
  // 建立、同样的时长和缓动，从当下的份额走到这一段淡化走完时的份额；合成器在同一个时刻算两条，画出来的份额精确互补，
  // 主线程卡住时也不走散。
  // 两条层同时在淡化时：同时起淡的直接切换份额本来就不动（起点和终点都是 0，不建动画）；起点不同的由 fadeInWithOthers
  // 并进同一批重起，份额仍是一条缓动
  function pairResident(clip, duration) {
    // 只认看得见的层（没藏、这一回画过东西）：空层上的一条淡出没有任何画面，却会占掉「同一批」的名额
    const running = [...stateClips.values()].filter((c) => !c.layer.hidden && c.painted && fadeOpen(c));
    let coverNow = 0, coverEnd = 0;
    for (const other of stateClips.values()) {
      if (other.layer.hidden || !other.painted) continue;
      const opacity = Number(getComputedStyle(other.layer).opacity) || 0;
      coverNow += other === clip ? clip.fadeFrom : opacity;
      coverEnd += fadeOpen(other) ? other.fadeTarget : opacity;
    }
    const from = residentShare(coverNow), to = residentShare(coverEnd);
    unpairResident();
    // 撤掉旧的份额动画之后先把此刻的份额写回内联样式：不写的话落回的是上一条动画建立时的值，到下一个帧回调之前的那一帧
    // 常驻角色就停在旧值上（淡出途中点回去、而另一条层还在淡化时，它会整整一帧是 0）
    for (const el of residentElements()) el.style.opacity = shareText(from);
    if (!running.includes(clip) || !running.every((c) => c.fadeBatch === clip.fadeBatch) || Math.abs(to - from) < 0.001) return;
    for (const el of residentElements()) {
      residentPair.push(el.animate(
        [{ opacity: String(from) }, { opacity: String(to) }],
        { duration, easing: "ease-out", fill: "forwards" },
      ));
    }
    if (!residentPair.length) return;
    residentTarget = to;
    // 走完就撤掉动画、把终值写回内联样式（同一个任务里，不闪）；留着的动画会压住以后写进去的份额
    residentPair[0].onfinish = () => {
      unpairResident();
      syncResidentOpacity();
    };
  }

  function unpairResident() {
    for (const anim of residentPair) anim.cancel();
    residentPair = [];
    residentTarget = 0;
  }

  // 新的一层要淡入了，别的层却还在淡出（各淡各的、起点不同）：把那些淡出并进同一批里重起——同一个任务、同样的时长和缓动、
  // 从它们此刻的不透明度出发——常驻角色的份额又是一条缓动，pairResident 配得平。不并的话退回逐帧写，主线程一忙人物就亮 / 暗一截。
  // 正在淡入的层（不该有第二条）不碰：它和这一层不同批，pairResident 会退回逐帧写
  function fadeInWithOthers(clip, duration = 350) {
    const batch = ++fadeBatch;
    for (const other of stateClips.values()) {
      if (other === clip || other.layer.hidden || !other.painted || !fadeOpen(other) || other.fadeTarget !== 0) continue;
      fadeClip(other, 0, duration, other.fadeDone, batch);
    }
    fadeClip(clip, 1, duration, null, batch);
    for (const other of stateClips.values()) {
      if (other.heldFor === clip.name) releaseHeld(other, batch);
    }
  }

  // 层的淡入淡出走的是动画，常驻角色逐帧跟着算；层全都藏起来之后停
  function trackResidentOpacity() {
    cancelAnimationFrame(residentRaf);
    const tick = () => {
      syncResidentOpacity();
      const open = [...stateClips.values()].some((clip) => !clip.layer.hidden);
      residentRaf = open ? requestAnimationFrame(tick) : 0;
    };
    residentRaf = requestAnimationFrame(tick);
  }

  function revealClip(clip) {
    if (clip.shown || clip.failed || activeClip !== clip || state !== clip.name
      || clip.video.readyState < 2 || !residentVisible()) return;
    clip.shown = true;
    clip.ending = false;
    clip.fadePending = false;
    clip.draws = 0;
    clip.ticks = 0;
    clip.video.currentTime = 0;
    clip.video.loop = clip.name === "think" && !clip.meta.loop;
    if (clip.layer.hidden) {
      // 藏着的层重新显示：上一次显示结束时画布停在最后一帧上，显示之前先清空。seek 回开头的那几帧里 drawClip 不画，
      // 不清空的话上一回的最后一帧会跟着这一回一起淡入
      clip.painted = false;
      clip.ctx.clearRect(0, 0, clip.canvas.width, clip.canvas.height);
    }
    // 淡出途中又被点回来的层不清画布：上面还是它自己的画面（seek 期间照常显示），清了会空几帧
    clip.layer.hidden = false;
    syncResidentOpacity();
    if (clip.painted) {
      fadeInWithOthers(clip);
    } else {
      // 画出这一回的第一帧再淡入（见 drawClip）：画布空着的时候层是不透明的也看不见东西
      clip.fadePending = true;
    }
    clip.video.play().catch(() => {});
    // 起播了就按起播时刻重排保险丝：片子加载得慢，也不会在播完前被切走
    if (isOnce(clip.name)) armFuse(clip, true);
    monitorClip(clip);
  }

  function activateClip(clip) {
    if (!clip || clip.failed) return;
    activeClip = clip;
    clip.video.pause();
    clip.shown = false;
    clip.ending = false;
    clip.fadePending = false;
    clip.video.loop = clip.name === "think" && !clip.meta.loop;
    if (clip.video.readyState >= 2 && residentVisible()) revealClip(clip);
    else clip.layer.hidden = true;
    syncResidentOpacity();
  }

  function hideClip(clip, duration = 350, next = "idle") {
    cancelAnimationFrame(clip.raf);
    clip.video.pause();
    clip.shown = false;
    clip.ending = false;
    clip.fadePending = false;
    if (clip.layer.hidden) return;
    // 还没画出这一回第一帧的层（画布是空的）没有东西可淡：当场藏起来，不建淡出
    if (!clip.painted) { clip.layer.hidden = true; syncResidentOpacity(); return; }
    // 直接切到另一条状态片、那一条马上就能显示、这一层正稳稳地显示着：这一层先留在原处不淡，等那一条画出第一帧，
    // 两条在同一个任务里同时起淡（见 drawClip）——同一条缓动、同一个起点，不透明度之和一直是 1，待机片不插进来。
    // 各淡各的不行：那一条总要晚几帧才有画面，这几帧里两条的和不到了 1，待机片会插进来一下。
    // 那一条迟迟画不出第一帧（HOLD_MS）或者中途出错，这一层再照常淡出
    const incoming = next === "idle" ? null : stateClips.get(next);
    // 「稳稳地显示着」还要求此刻没有淡出在跑（淡入还在跑的不碍事，它马上走到 1）：一次性片最后 200ms 的淡出
    // 刚起步时读到的也是 1，这时让它让路，它那条淡出会照常走完，新的一层还没画出第一帧，待机片就插进来了
    if (incoming && !incoming.failed && incoming.video.readyState >= 2 && residentVisible()
        && (!clip.fade || clip.fade.playState === "finished" || clip.fadeTarget === 1)
        && Number(getComputedStyle(clip.layer).opacity) >= 0.999) {
      clip.heldFor = next;
      clearTimeout(clip.holdTimer);
      clip.holdTimer = setTimeout(() => {
        if (clip.heldFor === next) releaseHeld(clip);
      }, HOLD_MS);
      return;
    }
    fadeClip(clip, 0, duration, () => { clip.layer.hidden = true; });
  }

  // 不再等了：照常淡出
  function releaseHeld(clip, batch) {
    clip.heldFor = null;
    clearTimeout(clip.holdTimer);
    clip.holdTimer = 0;
    if (clip.layer.hidden) return;
    // 还没画出这一回第一帧的层（画布是空的）没有东西可淡：当场藏起来，不建淡出
    if (!clip.painted) { clip.layer.hidden = true; syncResidentOpacity(); return; }
    fadeClip(clip, 0, 350, () => { clip.layer.hidden = true; }, batch);
  }

  // 把视频当前这一帧画到画布上：先清空再画。不清空是往上叠——半透明的边缘像素每画一次就更实一点，一秒多就叠成
  // 一圈全不透明的硬边；这一帧透明、以前某几帧画过东西的地方，还一直留着那几帧的残影。片源一帧接一帧地解码，
  // 每一帧都画（不靠 requestVideoFrameCallback——视频元素不显示，它不会派发）。层藏起来之后画布停在最后一帧上，
  // 淡出期间照常显示。seek 期间（显示前回到开头、循环回跳）视频呈现的还是 seek 之前的那一帧：这时不画，
  // 画布保持上一帧——显示前清空过，是透明的；循环回跳时是相邻的那一帧，不闪
  function drawClip(clip) {
    if (clip.video.readyState < 2 || clip.video.seeking) return;
    clip.ctx.clearRect(0, 0, clip.canvas.width, clip.canvas.height);
    clip.ctx.drawImage(clip.video, 0, 0, clip.canvas.width, clip.canvas.height);
    clip.draws += 1;
    // 画出这一回的第一帧了：等着淡入的层从这一帧起淡入；在给它让路的那一层和它同时起淡（同一个任务里建的两条动画，
    // 同一个起点）。常驻角色的份额在同一帧里跟着改，人物内部看到的还是同一幅画
    if (!clip.painted) {
      clip.painted = true;
      if (clip.fadePending) {
        clip.fadePending = false;
        fadeInWithOthers(clip);
      }
      syncResidentOpacity();
    }
  }

  function monitorClip(clip) {
    cancelAnimationFrame(clip.raf);
    const tick = () => {
      if (activeClip !== clip || state !== clip.name || clip.failed) return;
      const video = clip.video;
      drawClip(clip);
      // 迟迟画不出画面的保险：按帧回调数算，标签页在后台时帧回调不走、不会误判。没有它，思考片 seek 卡住时会一直停在
      // 「等着淡入」（思考是持续状态，没有一次性片那道回待机的保险丝）；淡出途中点回来的那一支更糟——画布上是它上一回的
      // 画面，层正淡回全显，会停在那旧画面上不动
      if (clip.draws === 0 && ++clip.ticks >= FIRST_FRAME_TICKS) {
        // 画布上还留着上一回的旧画面（淡出途中被点回来）、层正看得见：淡出去再撤，不一帧硬切。淡出期间没有帧回调
        // 再驱动这一层，画布停在旧画面上，常驻角色的份额由 trackResidentOpacity 跟着层的不透明度走。
        // 画布空着的层看不见东西，照旧当场撤
        if (clip.painted && Number(getComputedStyle(clip.layer).opacity) > 0.001) {
          fadeClip(clip, 0, 350, () => failClip(clip));
          return;
        }
        failClip(clip);
        return;
      }
      if (video.readyState >= 2 && !video.paused) {
        if (clip.name === "think" && clip.meta.loop) {
          if (video.currentTime >= clip.meta.loop.end) {
            video.currentTime = clip.meta.loop.start;
            video.play().catch(() => {});
          }
        } else if (isOnce(clip.name) && !clip.ending && Number.isFinite(video.duration)
          && video.duration - video.currentTime <= 0.2) {
          clip.ending = true;
          fadeClip(clip, 0, 200, () => finishOnce(clip));
        }
      }
      clip.raf = requestAnimationFrame(tick);
    };
    clip.raf = requestAnimationFrame(tick);
  }

  function finishOnce(clip) {
    if (activeClip !== clip || state !== clip.name) return;
    activeClip = null;
    cancelAnimationFrame(clip.raf);
    if (clip.fade) clip.fade.cancel();
    clip.video.pause();
    clip.layer.hidden = true;
    clip.shown = false;
    syncResidentOpacity();
    transition("idle");
  }

  function clearStateTimers() {
    clearTimeout(returnTimer);
    clearTimeout(fuseTimer);
    returnTimer = 0;
    fuseTimer = 0;
  }

  function scheduleReturn(delay) {
    clearTimeout(returnTimer);
    const name = state;
    returnTimer = setTimeout(() => {
      if (state === name) transition("idle");
    }, Math.max(0, delay));
  }

  // 保险丝兜住「一次性状态既没播完也没回待机」：fromNow 为假时从进入状态起算（片子迟迟不起播的情形），
  // 为真时从起播时刻起算（片长 + 1500ms）
  function armFuse(clip, fromNow = false) {
    clearTimeout(fuseTimer);
    if (!isOnce(state)) return;
    const name = state;
    const duration = clip && Number.isFinite(clip.video.duration) && clip.video.duration > 0
      ? clip.video.duration * 1000 : 2200;
    const elapsed = fromNow ? 0 : performance.now() - stateStartedAt;
    fuseTimer = setTimeout(() => {
      if (state === name) transition("idle");
    }, Math.max(0, duration + 1500 - elapsed));
  }

  function triggerFlash(name) {
    if (reduced) return;
    flash.hidden = false;
    if (flashAnim) flashAnim.cancel();
    flashAnim = flash.animate([
      { opacity: "0", transform: "translate(-50%, -50%) scale(0.2)" },
      { opacity: "0.85", offset: 0.18, transform: "translate(-50%, -50%) scale(0.55)" },
      { opacity: "0", transform: "translate(-50%, -50%) scale(14)" },
    ], { duration: 1200, easing: "cubic-bezier(.16,.7,.3,1)", fill: "forwards" });
    flashAnim.onfinish = () => {
      if (flashAnim) flashAnim.cancel();
      flashAnim = null;
      flash.hidden = true;
    };
  }

  function cancelFlash() {
    if (flashAnim) flashAnim.cancel();
    flashAnim = null;
    flash.hidden = true;
  }

  // 改 animation-duration 会重算相位；先记住旧相位，再用新周期写回，避免亮度突跳
  function stairPhases() {
    return [...svg.querySelectorAll(".stair")].map((el) => {
      const anim = el.getAnimations().find((a) => a.animationName === "stair-pulse");
      if (!anim) return null;
      const timing = anim.effect.getTiming();
      const duration = Number(timing.duration) || 0;
      const delay = Number(timing.delay) || 0;
      const active = Math.max(0, (Number(anim.currentTime) || 0) - delay);
      return { el, phase: duration ? (active % duration) / duration : 0 };
    }).filter(Boolean);
  }

  function restoreStairPhases(phases) {
    if (!phases.length) return;
    void getComputedStyle(svg.querySelector(".stair")).animationDuration;
    for (const { el, phase } of phases) {
      const anim = el.getAnimations().find((a) => a.animationName === "stair-pulse");
      if (!anim) continue;
      const timing = anim.effect.getTiming();
      anim.currentTime = (Number(timing.delay) || 0) + phase * (Number(timing.duration) || 0);
    }
  }

  function updateUI() {
    const phases = stateRoot.dataset.state === state ? [] : stairPhases();
    stateRoot.dataset.state = state;
    if (statusText) statusText.textContent = STATUS_TEXT[state];
    const holoState = document.querySelector(".holo__state-value");
    if (holoState) holoState.textContent = STATUS_TEXT[state];
    for (const button of stateButtons) button.setAttribute("aria-pressed", String(button.dataset.state === state));
    restoreStairPhases(phases);
  }

  function transition(next) {
    if (next === state) return;
    clearStateTimers();
    cancelFlash();
    const previous = activeClip;
    activeClip = null;
    // 在给某一条让路的层：这次换的不是那一条（或者换回待机），它照常淡出
    for (const clip of stateClips.values()) {
      if (clip.heldFor && clip.heldFor !== next) releaseHeld(clip);
    }
    if (previous) hideClip(previous, 350, next);
    state = next;
    updateUI();
    if (next === "done" || next === "error") {
      // 状态片是否可用与配音无关；状态真正被接受就在这里尝试播放。
      if (window.stepVoice) window.stepVoice.play(next);
    } else if (window.stepVoice && (window.stepVoice.current === "done" || window.stepVoice.current === "error")) {
      window.stepVoice.stop();
    }
    if (next === "idle") return;
    stateStartedAt = performance.now();
    if (next === "think") {
      // 思考是持续状态：有片子就整条循环，没有片子（缺素材、加载失败、减少动态效果）只留代码层反馈，
      // 两种情况都保持到外部改状态为止，不自己回待机——回待机会让状态灯在任务还没结束时显示「待命」
      activateClip(stateClips.get("think"));
      return;
    }
    triggerFlash(next);
    const clip = stateClips.get(next);
    if (clip && !clip.failed) {
      activateClip(clip);
      // 片子已经就绪时，这一句会盖掉 revealClip 刚按起播时刻排的那条保险丝：起播和进入状态只差几毫秒，
      // 两个到点时刻相同，没有差别；片子没就绪时，这一句是「元数据迟迟不到」唯一的保险丝，不能省
      armFuse(clip);
    } else {
      scheduleReturn(2200);
      armFuse(null);
    }
  }

  function resetForStartup() {
    pendingState = null;
    clearStateTimers();
    cancelFlash();
    for (const clip of stateClips.values()) {
      if (clip.heldFor) releaseHeld(clip);
      else if (clip.fadePending) { clip.layer.hidden = true; clip.fadePending = false; }
    }
    const clip = activeClip;
    activeClip = null;
    if (clip) {
      cancelAnimationFrame(clip.raf);
      if (clip.fade) clip.fade.cancel();
      clip.video.pause();
      clip.layer.hidden = true;
      clip.shown = false;
    }
    syncResidentOpacity();
    state = "idle";
    updateUI();
  }

  function setState(name) {
    if (!STATE_NAMES.includes(name)) return null;
    if (root.classList.contains("is-starting")) {
      if (isOnce(name)) return null;
      pendingState = name;
      return null;
    }
    if (name === state) return state;
    transition(name);
    return name;
  }

  function ready() {
    starting = false;
    const next = pendingState;
    pendingState = null;
    if (next && next !== state) transition(next);
  }

  const startObserver = new MutationObserver(() => {
    const next = root.classList.contains("is-starting");
    if (next && !starting) {
      starting = true;
      resetForStartup();
    } else if (!next && starting) ready();
  });
  startObserver.observe(root, { attributes: true, attributeFilter: ["class"] });

  addEventListener("stepcode:state", (event) => setState(event.detail && event.detail.state), { signal: events.signal });
  for (const button of stateButtons) button.addEventListener("click", () => setState(button.dataset.state));

  const mix = (a, b, t) => a.map((v, i) => Math.round(v + (b[i] - v) * t));
  const el = (name, attrs = {}) => {
    const node = document.createElementNS(NS, name);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    return node;
  };
  const points = (list) => list.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");

  /* ── 阶梯 ─────────────────────────────────────────── */

  function buildStairs() {
    const defs = el("defs");
    defs.append(el("filter", { id: "stairs-blur", x: "-50%", y: "-50%", width: "200%", height: "200%" })
      .appendChild(el("feGaussianBlur", { stdDeviation: 7 })).parentNode);

    // 脚下的落光
    const feetGlow = el("radialGradient", { id: "feet-glow" });
    feetGlow.append(el("stop", { offset: "0", "stop-color": "#dff1ff", "stop-opacity": 0.55 }));
    feetGlow.append(el("stop", { offset: "0.55", "stop-color": "#9fd0ff", "stop-opacity": 0.16 }));
    feetGlow.append(el("stop", { offset: "1", "stop-color": "#9fd0ff", "stop-opacity": 0 }));
    defs.append(feetGlow);

    const anchor = { x: SKEW[0] * 0.5, y: SKEW[1] * 0.5 };
    const groups = [];
    let p = { x: 0, y: 0 };

    for (let i = 0; i < STEPS; i++) {
      const s = Math.pow(SHRINK, i);
      const w = WIDTH * s;
      const sk = { x: SKEW[0] * s, y: SKEW[1] * s };
      const r = RISER * s;
      const rgb = mix(ICE, VIOLET, i / (STEPS - 1));
      const t = i / (STEPS - 1);
      const base = 1 - 0.84 * Math.pow(t, 1.15);

      const fl = { x: p.x - w / 2 - anchor.x, y: p.y - anchor.y };
      const fr = { x: p.x + w / 2 - anchor.x, y: p.y - anchor.y };
      const bl = { x: fl.x + sk.x, y: fl.y + sk.y };
      const br = { x: fr.x + sk.x, y: fr.y + sk.y };
      const flLow = { x: fl.x, y: fl.y + r };
      const frLow = { x: fr.x, y: fr.y + r };

      const grad = el("linearGradient", { id: `tread-${i}`, x1: "1", y1: "1", x2: "0", y2: "0" });
      grad.append(el("stop", { offset: "0", "stop-color": `rgb(${rgb})`, "stop-opacity": 0.52 }));
      grad.append(el("stop", { offset: "1", "stop-color": `rgb(${rgb})`, "stop-opacity": 0.12 }));
      defs.append(grad);

      const g = el("g", { class: "stair", style: `--i:${i};--base:${base.toFixed(3)};--rgb:${rgb}` });
      g.append(el("polygon", { class: "stair__riser", points: points([fl, fr, frLow, flLow]) }));
      g.append(el("polygon", { class: "stair__tread", points: points([fl, fr, br, bl]), fill: `url(#tread-${i})` }));
      g.append(el("polyline", { class: "stair__glow", points: points([bl, fl, fr]) }));
      g.append(el("polyline", { class: "stair__edge", points: points([bl, fl, fr]) }));
      groups.push(g);

      p = { x: p.x + sk.x, y: p.y + sk.y - r };
    }

    svg.replaceChildren(defs, ...groups.reverse());
    svg.append(el("ellipse", { cx: 0, cy: 6, rx: 250, ry: 44, fill: "url(#feet-glow)" }));
  }

  function layout() {
    const r = figure.getBoundingClientRect();
    // 阶梯单位以人物高度为基准（人物高度 = 1000 单位），不是画面框高度
    view.u = (r.height * (META.figure.y1 - META.figure.y0) / META.frame.h) / 1000;
    view.ax = r.left + r.width * META.feet.x;
    view.ay = r.top + r.height * META.feet.y;
    stage.style.setProperty("--flash-x", `${view.ax}px`);
    stage.style.setProperty("--flash-y", `${view.ay}px`);
    svg.setAttribute("viewBox", `${BOX.l} ${BOX.t} ${BOX.w} ${BOX.h}`);
    svg.style.left = `${view.ax + BOX.l * view.u}px`;
    svg.style.top = `${view.ay + BOX.t * view.u}px`;
    svg.style.width = `${BOX.w * view.u}px`;
    svg.style.height = `${BOX.h * view.u}px`;
  }

  /* ── 星点与粒子 ───────────────────────────────────── */

  const stars = [];
  const motes = [];
  let lastFrame = 0;
  let moteRate = 1;

  function seed() {
    stars.length = 0;
    for (let i = 0; i < 90; i++) {
      const x = Math.random();
      const y = Math.random();
      if (x > 0.52 && y > 0.5) continue; // 右下是星云，留给阶梯
      stars.push({
        x, y,
        r: 0.5 + Math.random() * 1.1,
        phase: Math.random() * 6.28,
        speed: 0.4 + Math.random() * 1.2,
        base: 0.25 + Math.random() * 0.5,
        order: Math.random(), // 启动时按这个顺序依次点亮
      });
    }
    motes.length = 0;
    for (let i = 0; i < 42; i++) {
      motes.push({ t: Math.random(), speed: 0.018 + Math.random() * 0.03, off: (Math.random() - 0.5) * 300, size: 0.9 + Math.random() * 1.5 });
    }
  }

  function resize() {
    view.dpr = Math.min(window.devicePixelRatio || 1, 2);
    // 舞台的「视口」：独立原型里就是窗口；嵌进别的界面时舞台只是界面里的一块，星点和阶梯按那一块的大小画
    const viewport = (host && host.viewport) ? host.viewport() : { w: window.innerWidth, h: window.innerHeight };
    view.w = viewport.w;
    view.h = viewport.h;
    canvas.width = Math.round(view.w * view.dpr);
    canvas.height = Math.round(view.h * view.dpr);
    layout();
  }

  function frame(now) {
    if (disposed) return;
    const { dpr, w, h, u, ax, ay } = view;
    const time = now / 1000;
    const dt = lastFrame ? Math.min((now - lastFrame) / 1000, 0.1) : 0;
    lastFrame = now;
    const targetRate = state === "think" ? 2 : 1;
    moteRate += (targetRate - moteRate) * Math.min(1, dt * 6);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    for (const s of stars) {
      const lit = Math.min(1, Math.max(0, (view.reveal - s.order) / 0.08));
      if (lit <= 0) continue;
      const alpha = s.base * (0.55 + 0.45 * Math.sin(time * s.speed + s.phase)) * lit;
      ctx.globalAlpha = alpha;
      ctx.fillStyle = "#dbe9ff";
      ctx.beginPath();
      ctx.arc(s.x * w, s.y * h, s.r, 0, 6.283);
      ctx.fill();
    }

    // 沿阶梯方向缓缓上升的光点；思考时速度加倍、数量变多，速度用增量推进避免跳位
    const count = state === "think" ? motes.length : 26;
    for (let i = 0; i < count; i++) {
      const m = motes[i];
      m.t = (m.t + dt * m.speed * moteRate) % 1;
      const t = m.t;
      const x = ax + (-640 * t + m.off * (1 - 0.5 * t)) * u;
      const y = ay + (-490 * t - 30 * Math.sin(t * 3.1)) * u;
      const alpha = Math.sin(Math.PI * t) * 0.75 * Math.max(0, view.reveal - 0.5) * 2;
      if (alpha <= 0) continue;
      const rgb = mix(ICE, VIOLET, t);
      ctx.globalAlpha = alpha;
      ctx.fillStyle = `rgb(${rgb})`;
      ctx.beginPath();
      ctx.arc(x, y, m.size, 0, 6.283);
      ctx.fill();
    }
    ctx.globalAlpha = 1;
    requestAnimationFrame(frame);
  }

  buildStateClips();
  applyMeta();
  useVideo();
  buildStairs();
  seed();
  resize();
  updateUI();
  window.addEventListener("resize", resize, { signal: events.signal });
  if (reduced) frame(0);
  else requestAnimationFrame(frame);

  // 启动动画与外部状态接口（meta 每次现取，回落静态图后会变）
  window.stepStage = {
    setReveal: (value) => {
      view.reveal = value;
      if (value === 0 && state !== "idle") resetForStartup();
    },
    ignite: () => stage.classList.remove("stage--unlit"),
    relayout: () => resize(),
    figure,
    setState,
    ready,
    get state() { return state; },
    get meta() { return META; },
    get displayMeta() { return displayedMeta(); },
    get displayRect() { return displayedRect(); },
    get residentReady() { return residentReady; },
    get residentStable() { return residentStable; },
    dispose: () => {
      disposed = true;
      if (window.stepVoice) window.stepVoice.dispose();
      events.abort();
      startObserver.disconnect();
      clearTimeout(returnTimer);
      clearTimeout(fuseTimer);
      cancelAnimationFrame(residentRaf);
      for (const clip of stateClips.values()) {
        cancelAnimationFrame(clip.raf);
        clearTimeout(clip.holdTimer);
        clip.video.pause();
      }
      const resident = document.getElementById("figureVideo");
      if (resident) resident.pause();
      if (flashAnim) flashAnim.cancel();
    },
  };
})();
