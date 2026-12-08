/* 启动动画时间线（有拉远元数据约 15.6 秒，无拉远元数据约 14.7 秒）
   0.0s  黑幕，星点依次点亮
   0.06s 人像卡从暗处浮现，0.5s 已能看出面部轮廓
   0.45s wake 视频起播：睁眼 → 逐帧监视在第 42 帧暂停，停留期间人像卡缓慢推近
   0.62s 开场字标细线从中间向两侧画出
   0.82s 字标字母逐字升起，约 1.55s 整词到位；字距同步收拢
   停帧后按实际帧和时间排继续播：让第 48 帧（第一个完全闭眼帧）恰好在拉远开始时到达
   5.0s 人像卡开始虚焦，5.2s 达到峰值并停在闭眼帧
   5.2s  拉远卡叠上来；160ms 交叉淡化，人像卡只在最后 60ms 退场
         两层权重同时 ≥25% 的窗口里两张卡都保持虚焦；拉远卡约 5.5s 恢复清晰
   5.296s 拉远卡不透明度约 91% 后视频才从首帧起播，避免淡入时脸部继续漂移
         两镜交叠的 450ms 里卡片不动，交叠完才滑向常驻角色的位置；黑幕同时淡出露出深空底图
   5.6s  阶梯逐级点亮
   9.016s 常驻视频从第 0 帧起播，在卡片下面淡入
   9.096s 拉远确认 ended 后交棒，160ms 冰白光晕遮住换姿势的瞬间
   9.496s 欢迎语逐字显影、字距收拢并扫过一次光
   10.596s 欢迎语完全显影，静态停留 2.6s
   13.196s 欢迎语淡出
   14.096s 工作台入场，脚下补一次 120ms 柔光收束
   15.596s 结束，进入常驻背景板

   没有拉远元数据时，5.2s 起改成人像卡缩到立绘头部位置，7.0s 全身淡入，约 14.7s 结束。
   有元数据但视频没准备好或加载失败时也走假拉远，全身仍固定淡入 1400ms，后续时间线不变。 */

(() => {
  const RATE = 1.25;          // 拉远镜头的播放倍速
  const EDGE = 8;             // 拉远卡起手时距视口四边至少留出的像素
  const FADE = 450;           // 拉远卡叠上来的时间，这段时间里卡片不动
  const CROSSFADE = 160;      // wake 与 pull 的交叉淡化时长
  const FACE_TAIL = 60;       // 交叉淡化最后 60ms 才淡出人像卡，避免双重衰减
  const WAKE_HOLD_FRAME = 42; // 睁眼且已稳定；47 帧起开始闭眼
  const WAKE_HOLD_FUSE = 150; // 定时器只做保险丝，比目标帧晚 150ms 触发
  const CLOSED_FRAME = 48;    // 素材第 48 帧起完全闭眼；换镜期间停在这一帧
  const CLOSED_FUSE = 150;    // 闭眼停帧的保险丝；正常路径由逐帧回调精准停住
  const FACE_DEFOCUS_RAMP = 200; // 闭眼同期：人像卡用 ease-in-out 从清晰虚化到峰值
  const FACE_DEFOCUS_CLEAR = 200; // 人像卡从虚焦退回清晰的时长（假拉远、拉远卡还没显示就失败）
  const DISSOLVE_DEFOCUS_RAMP = 100; // 失败溶接：退场层加深到峰值虚焦的时长，两层权重都到 25% 之前要到位
  const PULL_DEFOCUS_DURATION = 300; // 拉远卡从峰值回到清晰；淡入结束后 150ms 内必须归零
  const PULL_DEFOCUS_HOLD = 150;    // 两层权重同时 ≥25% 的整个窗口保持峰值
  const PULL_PLAY_DELAY = 96;       // 淡入 160ms 里理论上的 91% 处；动画要到下一帧才起步，实测到点时约 0.86
  const PULL_PLAY_OPACITY = 0.85;   // 起播时拉远卡至少要不透明到这个程度；到点还没到就逐帧等
  const PULL_PLAY_FUSE = 200;       // 等的保险丝，只管标签页在后台（帧回调不走、淡入也停着）：再过这么久就起播
  const WAKE_FPS = (window.stepFaceMeta && window.stepFaceMeta.frame && window.stepFaceMeta.frame.fps) || 24;
  const WAKE_HOLD_TIME = WAKE_HOLD_FRAME / WAKE_FPS;
  const CLOSED_TIME = CLOSED_FRAME / WAKE_FPS;
  const WAKE_PUSH_SCALE = 1.02; // 停帧期间极缓慢推近的终值
  const HANDOFF = 160;         // 拉远卡与常驻角色的交棒时长
  const HANDOFF_FUSE = 400;    // 等 ended 的保险丝；超时按失败处理，不交出不末帧（到点时已播完、事件还没派发的照常交棒）
  const BRIDGE = 200;          // 交棒柔光时长
  const CHAR_DURATION = 520;   // 单个字符的遮罩显影时长
  const CHAR_STAGGER = 55;     // 品牌字错峰
  const LINE_DELAY = 260;      // 副标题比品牌字晚起
  const LINE_STAGGER = 42;     // 副标题逐字错峰
  const MARK_FADE = 220;       // 开场字标容器淡入
  const MARK_RULE_AT = 620;    // 细线比字母先动
  const MARK_RULE_DURATION = 460; // 细线从中间向两侧画出
  const MARK_CHAR_AT = 820;    // 首个字母起升，末字约 1.55s 到位
  const MARK_CHAR_DURATION = 440; // 单个字母从遮罩里升起
  const MARK_CHAR_STAGGER = 42;   // 字母错峰
  const MARK_TRACK_AT = 900;   // 字距开始收拢
  const MARK_TRACK_DURATION = 900; // 从 0.22em 收到 0.12em
  const MARK_OUT_DURATION = 700;  // 拉远开始时整体淡出、上移并轻微模糊
  const WELCOME_HOLD = 2600;   // 完全显影后的静态停留
  const WB_CHILD_DURATION = 420; // 工作台子块单个落位时长
  const WB_CHILD_STAGGER = 70;   // 工作台子块错峰
  // 假拉远（没有拉远视频时）：从黑幕淡出算起的相对时刻；全身淡入时长不随 hasPull 改变
  const SHRINK = { pull: 3300, figureIn: 1800, figureInDuration: 1400, faceOut: 2500 };

  // 面部对位基准：眼睛中点位置 + 眼到下巴的距离（都占各自画面的比例）
  const WAKE_FACE = (window.stepFaceMeta && window.stepFaceMeta.face) || { x: 0.41, y: 0.53, eyeChin: 0.27 };
  const STILL_FACE = { x: 0.47, y: 0.58, eyeChin: 0.161 }; // 静态特写兜底
  // 拉远素材的元数据：帧数、末帧全身的包围盒、首帧特写的面部位置
  const PULL = (window.stepPullMeta && window.stepPullMeta.closeup) ? window.stepPullMeta : null;

  const stage = window.stepStage;
  const root = document.documentElement;
  const startup = document.getElementById("startup");
  const face = document.getElementById("startupFace");
  const faceVideo = document.getElementById("startupFaceVideo");
  const faceClosed = document.getElementById("startupFaceClosed");
  const faceOpen = document.getElementById("startupFaceOpen");
  const mark = document.getElementById("startupMark");
  const markWord = mark.querySelector(".mark__word");
  const markRule = mark.querySelector(".mark__rule");
  const markChars = [...mark.querySelectorAll(".mark__char")];
  const pull = document.getElementById("startupPull");
  const pullVideo = document.getElementById("startupPullVideo");
  const bridge = document.getElementById("startupBridge");
  const settle = document.getElementById("startupSettle");
  const welcome = document.getElementById("startupWelcome");
  const brand = welcome.querySelector(".welcome__brand");
  const line = welcome.querySelector(".welcome__line");
  const sweep = welcome.querySelector(".welcome__sweep");
  const chars = [...welcome.querySelectorAll(".welcome__char")];
  const skip = document.getElementById("startupSkip");
  const replay = document.getElementById("startupReplay");
  const voidEl = document.getElementById("stageVoid");
  const figure = document.getElementById("figure");
  const idleVideo = stage.figure.querySelector("video");
  // 宿主适配（嵌进别的界面时由宿主提供；独立原型里没有 window.stepHost，工作台就是页面里的 #workbench）。
  // workbench：启动期间 inert、入场时整体滑入的那一块；workbenchChildren：错峰落位的子块，入场那一刻才取（宿主的界面可能还没建好）；
  // workbenchRect：入场柔光盖的矩形（默认就是 workbench 的）；focusReplay：结束后焦点落到哪
  const host = window.stepHost || null;
  const workbench = host ? host.workbench : document.getElementById("workbench");
  const workbenchChildren = host ? null : [
    workbench.querySelector(".wb__head"),
    workbench.querySelector(".wb__states"),
    ...workbench.querySelectorAll(".wb__log .msg"),
    workbench.querySelector(".wb__input"),
  ].filter(Boolean);
  const workbenchRect = () => (host && host.workbenchRect ? host.workbenchRect() : workbench.getBoundingClientRect());
  const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const params = new URLSearchParams(location.search);
  // 窗口级监听都挂在这个信号上：宿主拆背景板时调用 stepStartup.dispose()（独立原型里不会调）一次拆干净
  const events = new AbortController();

  let runs = [];
  let timers = [];
  let postPullAnimations = [];
  let postPullTimers = [];
  let revealRaf = 0;
  let resizeTimer = 0;
  let running = false;
  let runId = 0;
  let hasWake = Boolean(window.stepFaceMeta) && !reduced;
  const hasPull = Boolean(PULL) && !reduced;
  let usePull = hasPull;
  let handoffStarted = false;
  let handoffAt = 0;
  let finishedAt = 0;
  let postShift = 0;
  let postWelcomeAt = 0;
  let shrinkStarted = false;
  let figureAnim = null;
  let pullMoveAnim = null;
  let faceShrinkAnim = null;
  let pullLayout = null;
  let wakeResumed = false;
  let wakeHeld = false;
  let wakeClosed = false;
  let wakeFailedMid = false;
  let wakeFrameId = 0;
  let wakeRafId = 0;
  let faceBlurAnim = null;
  let faceOutAnim = null;
  let pullBlurAnim = null;
  let pullFadeAnim = null;
  let pullFadeDone = false;
  let pullDissolveFade = null;  // 拉远失败后溶接的淡出动画：溶接里来了 META，按它剩下的时间收到新落点
  let pullDissolveMove = null;  // 溶接期间「收到落位」的那条移动动画（卡片已经落位时没有）
  let pullPlayStarted = false;
  let bridgeCrossAnim = null;
  let bridgeHandoffAnim = null;
  let bridgeCrossTimer = 0;
  let bridgeHandoffTimer = 0;
  let pullEndedHandler = null;
  let handoffFuseTimer = 0;
  let handoffDone = null;      // 交棒重规划期间继续携带的提交回调，避免第二次 META 变化吞掉交棒
  let handoffRetargetUntil = 0;  // 交棒重规划那条移动动画走完的时刻：期间再来 META，按它剩下的时间接着走

  function makeTimeline() {
    const t = {
      stars: [0, 1200],
      faceIn: [60, 1200],
      wakePlay: 450,
      wakeHoldAt: 450 + WAKE_HOLD_TIME * 1000,
      eyesOpen: [2300, 600],
      pullAt: 5200,
      voidOut: [5200, 2000],
      igniteAt: 5600,
      faceOut: [5200 + SHRINK.faceOut, 800],
    };
    if (hasPull) {
      t.pullMs = Math.round(PULL.frame.frames / PULL.frame.fps / RATE * 1000);
      // 视频晚起播的等待计入同一条时间线，交棒、欢迎语、工作台和结束都从这里顺延。
      const pullEnd = t.pullAt + PULL_PLAY_DELAY + t.pullMs;
      // 常驻角色只在交棒前 80ms 淡入，拉远卡随后 160ms 退场；两层都 >0.2 的窗口约 190ms
      t.figureIn = [pullEnd - 80, HANDOFF];
      t.pullOut = [pullEnd, HANDOFF];
      t.welcomeIn = [pullEnd + 400, 1100];
    } else {
      t.figureIn = [t.pullAt + SHRINK.figureIn, SHRINK.figureInDuration];
      t.welcomeIn = [8600, 1100];
    }
    t.welcomeRevealEnd = t.welcomeIn[0] + t.welcomeIn[1];
    t.welcomeOut = [t.welcomeRevealEnd + WELCOME_HOLD, 700];
    t.workbenchIn = [t.welcomeIn[0] + 4600, 1300];
    t.end = t.welcomeIn[0] + 6100;
    return t;
  }
  const T = makeTimeline();

  const at = (ms, fn) => {
    const id = runId;
    const timer = setTimeout(() => { if (currentRun(id)) fn(); }, ms);
    timers.push(timer);
    return timer;
  };
  const atPost = (ms, fn) => {
    const id = runId;
    const timer = setTimeout(() => { if (currentRun(id)) fn(); }, ms);
    postPullTimers.push(timer);
    return timer;
  };
  const play = (el, frames, options) => {
    const anim = el.animate(frames, { fill: "forwards", easing: "ease-in-out", ...options });
    runs.push(anim);
    return anim;
  };
  const playPost = (el, frames, options) => {
    const anim = play(el, frames, options);
    postPullAnimations.push(anim);
    return anim;
  };
  const currentRun = (id) => running && id === runId;
  const elapsed = () => performance.now() - window.stepStartup.startedAt;

  function clearTimers() {
    timers.forEach(clearTimeout);
    postPullTimers.forEach(clearTimeout);
    timers = [];
    postPullTimers = [];
    bridgeCrossTimer = 0;
    bridgeHandoffTimer = 0;
    // 保险丝不在 timers 里，要在这里真正清掉；只置零的话后面的 cancelPullWatch 就找不到句柄了
    if (handoffFuseTimer) clearTimeout(handoffFuseTimer);
    handoffFuseTimer = 0;
    handoffDone = null;
    handoffRetargetUntil = 0;
  }

  function cancelWakeWatch() {
    if (wakeFrameId && faceVideo.cancelVideoFrameCallback) faceVideo.cancelVideoFrameCallback(wakeFrameId);
    if (wakeRafId) cancelAnimationFrame(wakeRafId);
    wakeFrameId = 0;
    wakeRafId = 0;
  }

  function cancelPullWatch() {
    if (pullEndedHandler) pullVideo.removeEventListener("ended", pullEndedHandler);
    pullEndedHandler = null;
    if (handoffFuseTimer) clearTimeout(handoffFuseTimer);
    handoffFuseTimer = 0;
  }

  function cancelHandoffBridge() {
    if (bridgeHandoffAnim) bridgeHandoffAnim.cancel();
    bridgeHandoffAnim = null;
    if (bridgeHandoffTimer) clearTimeout(bridgeHandoffTimer);
    bridgeHandoffTimer = 0;
  }

  function cancelBridge() {
    if (bridgeCrossAnim) bridgeCrossAnim.cancel();
    bridgeCrossAnim = null;
    if (bridgeCrossTimer) clearTimeout(bridgeCrossTimer);
    bridgeCrossTimer = 0;
    cancelHandoffBridge();
    bridge.hidden = true;
  }

  function scheduleHandoffBridge() {
    const id = runId;
    cancelHandoffBridge();
    // placeGlow 读的是 l / t / r / b，DOMRect 的字段名对不上，直接传进去四个值都是 NaN、样式写不进去
    const r = figure.getBoundingClientRect();
    placeGlow(bridge, { l: r.left, t: r.top, r: r.right, b: r.bottom });
    bridge.hidden = false;
    // 实际 ended 到达时才开始柔光。峰值那一帧写的是 offset 0.25，缓动在时序层上、作用于整段进度：ease-in-out 走到
    // 25% 的进度时时间已经过了约 34.6%，峰值在起播后约 69ms，不是 50ms
    bridgeHandoffAnim = play(bridge, [
      { opacity: 0 },
      { opacity: 0.5, offset: 0.25 },
      { opacity: 0 },
    ], { duration: BRIDGE, delay: 0, easing: "ease-in-out" });
    bridgeHandoffAnim.onfinish = () => {
      if (currentRun(id) && usePull) bridge.hidden = true;
    };
  }

  function cancelAllAnimations() {
    runs.forEach((anim) => anim.cancel());
    runs = [];
    postPullAnimations = [];
    figureAnim = null;
    pullMoveAnim = null;
    faceShrinkAnim = null;
    faceBlurAnim = null;
    faceOutAnim = null;
    pullBlurAnim = null;
    pullFadeAnim = null;
    pullFadeDone = false;
    pullPlayStarted = false;
    pullDissolveFade = null;
    pullDissolveMove = null;
  }

  function cancelPostPull() {
    postPullAnimations.forEach((anim) => anim.cancel());
    postPullTimers.forEach(clearTimeout);
    postPullAnimations = [];
    postPullTimers = [];
  }

  /* 人像卡的落点：缩到角色立绘头部的位置，实现"拉远" */
  function faceBase() {
    const w = face.offsetWidth;
    const h = face.offsetHeight;
    return `translate(${(innerWidth - w) / 2}px, ${(innerHeight - h) / 2}px)`;
  }

  function faceTarget() {
    // 常驻角色的脸现取：它的视频加载失败、画面框换成静态立绘之后，脸的位置和大小都不一样
    const own = stage.displayMeta.face;
    const fig = stage.displayRect;
    const src = hasWake ? WAKE_FACE : STILL_FACE;
    const w = face.offsetWidth;
    const h = face.offsetHeight;
    const k = (fig.height * own.eyeChin) / (h * src.eyeChin);
    const dx = fig.left + fig.width * own.x - (innerWidth / 2 + (src.x - 0.5) * w * k);
    const dy = fig.top + fig.height * own.y - (innerHeight / 2 + (src.y - 0.5) * h * k);
    return { k, dx, dy };
  }

  /* 拉远卡的归宿：末帧全身包围盒与常驻角色的包围盒在宽、高和左右上下都重合。
     源片画幅不同，末态用轻微非等比缩放吸收透明边距差；起手仍保持源片原比例。 */
  function pullHome() {
    const r = stage.displayRect;
    const { frame: mf, figure: box } = stage.displayMeta;
    const { frame: pf, figure: last } = PULL;
    const idleW = r.width * (box.x1 - box.x0) / mf.w;
    const idleH = r.height * (box.y1 - box.y0) / mf.h;
    const h = idleH / ((last.y1 - last.y0) / pf.h);
    const w = idleW / ((last.x1 - last.x0) / pf.w);
    return {
      w, h,
      l: r.left + r.width * box.x0 / mf.w - last.x0 / pf.w * w,
      t: r.top + r.height * box.y0 / mf.h - last.y0 / pf.h * h,
    };
  }

  /* 拉远卡的起手：首帧特写的脸落在上一镜（wake 视频或静态特写）的脸上，大小也一致；
     再按视口四边收一收，整幅画面连同右下角的水印都留在视口里 */
  function pullFrom(home) {
    const r = face.getBoundingClientRect();
    const src = hasWake ? WAKE_FACE : STILL_FACE;
    const fx = r.left + src.x * r.width;
    const fy = r.top + src.y * r.height;
    const c = PULL.closeup;
    const fig = stage.displayRect;
    const { frame: mf, figure: box } = stage.displayMeta;
    const uniformH = (fig.height * (box.y1 - box.y0) / mf.h) / ((PULL.figure.y1 - PULL.figure.y0) / PULL.frame.h);
    const uniformW = uniformH * PULL.frame.w / PULL.frame.h;
    const alignedK = (src.eyeChin * r.height) / (c.eyeChin * uniformH);
    // 对位优先：只有按真实锚点算出的整幅画面真的越界时才收边；收边只缩到刚好留在视口内。
    // 底部 7% 是水印带，因此上下边界按整幅画面卡死，水印自然也完整在视口内。
    const maxK = Math.min(
      (fx - EDGE) / (c.x * uniformW), (innerWidth - fx - EDGE) / ((1 - c.x) * uniformW),
      (fy - EDGE) / (c.y * uniformH), (innerHeight - fy - EDGE) / ((1 - c.y) * uniformH),
    );
    const k = Math.min(alignedK, maxK);
    // home 的宽高已按静态/常驻包围盒锁定；起手用 kx/ky 抵消这点非等比差，保持源片原比例。
    const kx = k * uniformW / home.w;
    const ky = k * uniformH / home.h;
    pull.dataset.alignmentClamped = String(k < alignedK - 1e-6);
    return { kx, ky, x: fx - home.l - kx * c.x * home.w, y: fy - home.t - ky * c.y * home.h };
  }

  // 常驻视频停在首帧，等拉远末帧到位的那一刻再从第 0 帧起播
  function resetIdle() {
    if (!usePull || !idleVideo || idleVideo.hidden) return;
    idleVideo.pause();
    try { idleVideo.currentTime = 0; } catch {}
  }

  function playIdle() {
    if (!idleVideo || idleVideo.hidden) return;
    idleVideo.play().catch(() => {});
  }

  function placeGlow(el, rect) {
    const l = Math.max(0, rect.l);
    const t = Math.max(0, rect.t);
    const r = Math.min(innerWidth, rect.r);
    const b = Math.min(innerHeight, rect.b);
    Object.assign(el.style, {
      left: `${l}px`, top: `${t}px`,
      width: `${Math.max(0, r - l)}px`, height: `${Math.max(0, b - t)}px`,
    });
  }

  function showStills() {
    if (!running || !hasWake) return;
    // 已经播起来后出错：保留当前帧当停帧，不能换成另一张静态图。
    if (hasWake && faceVideo.currentTime > 0) {
      holdFailedWake();
      return;
    }
    hasWake = false;
    wakeResumed = true;
    cancelWakeWatch();
    faceVideo.pause();
    faceVideo.hidden = true;
    faceVideo.style.opacity = "0";
    faceClosed.hidden = false;
    faceOpen.hidden = false;
    // 还没到睁眼那一刻：剩下的时间用静态图把"睁眼"补上
    const delay = Math.max(0, T.eyesOpen[0] - elapsed());
    play(faceOpen, [{ opacity: 0 }, { opacity: 1 }], { duration: T.eyesOpen[1], delay });
  }

  /* 停帧后开始极缓慢推近；基础居中平移必须带在关键帧里，pullFrom() 再读真实矩形时才会自动跟上。 */
  function pushWake() {
    if (!running || !hasWake || faceVideo.hidden) return;
    const base = faceBase();
    const duration = Math.max(0, T.pullAt - elapsed());
    play(face, [
      { transform: `${base} scale(1)` },
      { transform: `${base} scale(${WAKE_PUSH_SCALE})` },
    ], { duration, easing: "ease-in-out" });
  }

  function blurPx(el) {
    const match = getComputedStyle(el).filter.match(/blur\(([\d.]+)px\)/);
    return match ? Number(match[1]) : 0;
  }

  function defocusPeak() {
    // 峰值跟随人像卡宽度：1440×900 约 16px，小屏按比例缩小。
    return face.offsetWidth * 0.031;
  }

  function startFaceDefocus() {
    if (!currentRun(runId) || !usePull || faceBlurAnim || pullVideo.error) return;
    const now = elapsed();
    const start = T.pullAt - FACE_DEFOCUS_RAMP;
    const delay = Math.max(0, start - now);
    const duration = Math.max(1, T.pullAt - Math.max(now, start));
    faceBlurAnim = play(face, [
      { filter: `blur(${blurPx(face)}px)` },
      { filter: `blur(${defocusPeak()}px)` },
    ], { duration, delay, easing: "ease-in-out" });
  }

  /* 失败溶接：退场的那一层加深到峰值虚焦并保持——和常驻角色交叉淡化时不会叠成两张清晰的画
     （和换镜的「闭眼 + 虚焦」是同一个办法）。 */
  function deepenDefocus(el, anim) {
    const frames = [
      { filter: `blur(${blurPx(el)}px)` },
      { filter: `blur(${defocusPeak()}px)` },
    ];
    const timing = { duration: DISSOLVE_DEFOCUS_RAMP, easing: "ease-out" };
    return anim ? retarget(anim, el, frames, timing) : play(el, frames, timing);
  }

  /* 就地把一条已经在播的动画换成新的关键帧、从头播。在帧回调里「取消旧的、再新建一条」会留一帧没有动画的底色
     （新动画要到下一帧才生效）：虚焦会闪一帧清晰，不透明度会闪一帧底色。 */
  function retarget(anim, el, frames, options) {
    anim.effect = new KeyframeEffect(el, frames, { fill: "forwards", easing: "ease-in-out", ...options });
    anim.currentTime = 0;
    return anim;
  }

  function clearFaceDefocus(duration = FACE_DEFOCUS_CLEAR) {
    if (!currentRun(runId) || !faceBlurAnim) return;
    const current = blurPx(face);
    if (current <= 0.01) {
      faceBlurAnim.cancel();
      faceBlurAnim = null;
      return;
    }
    // 就地换（见 retarget）：取消再新建会露一帧没有虚焦的底色
    faceBlurAnim = retarget(faceBlurAnim, face, [
      { filter: `blur(${current}px)` },
      { filter: "blur(0px)" },
    ], { duration, easing: "ease-out" });
  }

  function holdFailedWake() {
    if (!running || !hasWake || wakeFailedMid) return;
    const alreadyHeld = wakeHeld;
    wakeHeld = true;
    wakeFailedMid = true;
    wakeResumed = true;
    cancelWakeWatch();
    faceVideo.pause();
    if (!alreadyHeld) pushWake();
  }

  function settleWake() {
    if (!running || !hasWake || faceVideo.hidden || wakeHeld) return;
    wakeHeld = true;
    cancelWakeWatch();
    faceVideo.pause();
    pushWake();
    if (wakeFailedMid) {
      wakeResumed = true;
      return;
    }
    // 继续播的时刻由真实停帧位置倒推：让第一个完全闭眼帧恰好在拉远开始时到达。
    const remainingToClosed = Math.max(0, CLOSED_TIME - faceVideo.currentTime);
    const resumeAt = T.pullAt - remainingToClosed * 1000;
    at(Math.max(0, resumeAt - elapsed()), resumeWake);
  }

  function maybeHoldWake(mediaTime) {
    if (!currentRun(runId) || !hasWake || faceVideo.hidden || wakeHeld) return;
    if (faceVideo.readyState < 2) return; // 未就绪只等；2.3s 的请求挂起保险丝另走 showStills()
    if (faceVideo.error) {
      showStills();
      return;
    }
    const time = Number.isFinite(mediaTime) ? mediaTime : faceVideo.currentTime;
    if (time >= WAKE_HOLD_TIME - 1e-6) settleWake();
  }

  /* 起播那一刻就逐帧监视；requestVideoFrameCallback 不存在时退回 rAF 轮询 currentTime。 */
  function startWake() {
    if (!currentRun(runId) || !hasWake || faceVideo.hidden || wakeHeld) return;
    const id = runId;
    cancelWakeWatch();
    faceVideo.playbackRate = 1;
    const started = faceVideo.play();
    if (typeof faceVideo.requestVideoFrameCallback === "function") {
      const watch = (_now, metadata) => {
        wakeFrameId = 0;
        if (!currentRun(id) || wakeHeld || !hasWake || faceVideo.hidden) return;
        maybeHoldWake(metadata && metadata.mediaTime);
        if (!wakeHeld && hasWake && !faceVideo.hidden) wakeFrameId = faceVideo.requestVideoFrameCallback(watch);
      };
      wakeFrameId = faceVideo.requestVideoFrameCallback(watch);
    } else {
      const poll = () => {
        wakeRafId = 0;
        if (!currentRun(id) || wakeHeld || !hasWake || faceVideo.hidden) return;
        maybeHoldWake(faceVideo.currentTime);
        if (!wakeHeld && hasWake && !faceVideo.hidden) wakeRafId = requestAnimationFrame(poll);
      };
      wakeRafId = requestAnimationFrame(poll);
    }
    started.catch(() => {
      if (!currentRun(id) || wakeHeld) return;
      if (faceVideo.currentTime > 0) holdFailedWake();
      else showStills();
    });
  }

  /* 继续播到第一个完全闭眼帧；正常路径由逐帧回调停住，定时器只做保险丝。 */
  function pauseClosedWake(mediaTime) {
    if (!currentRun(runId) || !hasWake || faceVideo.hidden || !wakeHeld || !wakeResumed || wakeClosed || wakeFailedMid) return;
    if (faceVideo.error) {
      holdFailedWake();
      return;
    }
    const time = Number.isFinite(mediaTime) ? mediaTime : faceVideo.currentTime;
    if (time < CLOSED_TIME - 1e-6) return;
    faceVideo.pause();
    wakeClosed = true;
    cancelWakeWatch();
  }

  function startClosedWakeWatch() {
    if (!currentRun(runId) || !hasWake || faceVideo.hidden || wakeClosed || wakeFailedMid) return;
    const id = runId;
    cancelWakeWatch();
    if (typeof faceVideo.requestVideoFrameCallback === "function") {
      const watch = (_now, metadata) => {
        wakeFrameId = 0;
        if (!currentRun(id) || wakeClosed || wakeFailedMid || !hasWake || faceVideo.hidden) return;
        pauseClosedWake(metadata && metadata.mediaTime);
        if (!wakeClosed && !wakeFailedMid && hasWake && !faceVideo.hidden) {
          wakeFrameId = faceVideo.requestVideoFrameCallback(watch);
        }
      };
      wakeFrameId = faceVideo.requestVideoFrameCallback(watch);
    } else {
      const poll = () => {
        wakeRafId = 0;
        if (!currentRun(id) || wakeClosed || wakeFailedMid || !hasWake || faceVideo.hidden) return;
        pauseClosedWake(faceVideo.currentTime);
        if (!wakeClosed && !wakeFailedMid && hasWake && !faceVideo.hidden) wakeRafId = requestAnimationFrame(poll);
      };
      wakeRafId = requestAnimationFrame(poll);
    }
  }

  /* 只在拉远开始前继续播一次，让素材自己完成眨眼；跳过、重播由 start() 重置。 */
  function resumeWake() {
    if (wakeResumed || !currentRun(runId) || !hasWake || faceVideo.hidden || !wakeHeld) return;
    if (faceVideo.error) {
      holdFailedWake();
      return;
    }
    const id = runId;
    wakeResumed = true;
    faceVideo.play().catch(() => {
      if (!currentRun(id) || wakeFailedMid) return;
      wakeFailedMid = true;
      cancelWakeWatch();
      faceVideo.pause();
    });
    startClosedWakeWatch();
  }

  function finalState(restoreFocus = false) {
    if (window.stepVoice) window.stepVoice.stop();
    const focusInStartup = startup.contains(document.activeElement);
    finishedAt = performance.now();
    // 世代号先失效，旧运行的帧回调、ended 监听和定时器都不能再改终态。
    runId += 1;
    clearTimers();
    cancelWakeWatch();
    cancelPullWatch();
    cancelBridge();
    cancelAllAnimations();
    cancelAnimationFrame(revealRaf);
    clearTimeout(resizeTimer);
    running = false;
    handoffStarted = true;
    shrinkStarted = false;
    faceVideo.pause();
    pullVideo.pause();
    playIdle();
    pull.hidden = true;
    settle.hidden = true;
    workbench.inert = false;
    root.classList.remove("is-starting");
    face.style.transform = "";
    startup.hidden = true;
    stage.setReveal(1);
    stage.ignite();
    stage.ready();
    if (restoreFocus || focusInStartup) {
      if (host && host.focusReplay) host.focusReplay(restoreFocus);
      else replay.focus({ preventScroll: true });
    }
  }

  function samePullHome(home) {
    return pullLayout && ["l", "t", "w", "h"].every((key) => nearValue(pullLayout[key], home[key], 0.01));
  }

  function nearValue(a, b, tol) {
    return Math.abs(a - b) <= tol;
  }

  /* 拉远卡的布局盒换成 home 之后，把它钉在此刻屏幕位置上所用的 transform。要在取消旧的移动动画之前读：
     移动动画取消后计算样式会落回内联的位置。 */
  function pinPullAt(home) {
    const rect = pull.getBoundingClientRect();
    const matrix = new DOMMatrixReadOnly(getComputedStyle(pull).transform);
    const sx = (rect.width / home.w) || Math.abs(matrix.a) || 1;
    const sy = (rect.height / home.h) || Math.abs(matrix.d) || 1;
    const x = rect.left - home.l;
    const y = rect.top - home.t;
    return { x, y, sx, sy, transform: `translate(${x}px, ${y}px) scale(${sx}, ${sy})` };
  }

  /* META 变更时按卡片当前屏幕位置换一套 home，再动画到新落点；屏幕上不跳。 */
  function retargetPull(duration, done) {
    if (!currentRun(runId) || !usePull || pull.hidden) return;
    if (done) handoffDone = done;
    const id = runId;
    const home = pullHome();
    const pinned = pinPullAt(home).transform;
    // 取消之前先给它的 finished 承诺挂一个拒绝处理：没有处理的拒绝会被浏览器记成未处理的 Promise 拒绝
    if (pullMoveAnim) { pullMoveAnim.finished.catch(() => {}); pullMoveAnim.cancel(); }
    Object.assign(pull.style, {
      left: `${home.l}px`, top: `${home.t}px`, width: `${home.w}px`, height: `${home.h}px`,
      transform: pinned,
    });
    pullLayout = home;
    // META 在起手 450ms 停顿期内变化时，重规划只能消费剩余停顿，不能提前开始滑动。
    let delay = 0;
    let ms;
    if (duration === undefined) {
      const moveStart = T.pullAt + FADE;
      delay = Math.max(0, moveStart - elapsed());
      ms = Math.max(0, T.pullOut[0] - Math.max(elapsed(), moveStart));
    } else {
      ms = duration;
    }
    if (ms <= 0) {
      pull.style.transform = "translate(0, 0) scale(1)";
      if (done) {
        if (handoffDone === done) handoffDone = null;
        done();
      }
      return;
    }
    pullMoveAnim = play(pull, [
      { transform: pull.style.transform },
      { transform: "translate(0, 0) scale(1)" },
    ], { duration: ms, delay, easing: "ease-in-out" });
    if (done) handoffRetargetUntil = elapsed() + delay + ms;
    pullMoveAnim.onfinish = () => {
      if (!currentRun(id) || !usePull) return;
      if (done) {
        if (handoffDone === done) handoffDone = null;
        done();
      } else if (pullVideo.ended && !handoffStarted) {
        // 没有交棒回调、片子却已经播完：交棒在等这条移动动画走完（见 beginHandoff），或还没人提交——提交前 commitHandoff 会复核落点
        commitHandoff();
      }
    };
  }

  /* 拉远失败后的溶接还在走时来了 META（常驻角色换了几何：静态立绘换成了视频）：按剩余的溶接时间平滑收到新的落点——
     不跳位，也不带着旧的几何溶完。已经在落位上的卡片只换布局盒，不另起动画 */
  function retargetDissolveMove() {
    if (!currentRun(runId) || pull.hidden || !pullDissolveFade) return;
    const fade = pullDissolveFade;
    const reached = Number(fade.currentTime) || 0;
    const realLeft = Math.max(0, Number(fade.effect.getTiming().duration) - reached);
    const left = Math.max(60, realLeft);
    const home = pullHome();
    const pinned = pinPullAt(home);
    // 取消之前先给它的 finished 承诺挂一个拒绝处理：fade.onfinish 里等的就是「卡上那条」的 finished
    if (pullDissolveMove) { pullDissolveMove.finished.catch(() => {}); pullDissolveMove.cancel(); }
    Object.assign(pull.style, {
      left: `${home.l}px`, top: `${home.t}px`, width: `${home.w}px`, height: `${home.h}px`,
      transform: pinned.transform,
    });
    pullLayout = home;
    pullDissolveMove = null;
    const settled = Math.abs(pinned.x) <= 0.5 && Math.abs(pinned.y) <= 0.5
      && Math.abs(pinned.sx - 1) <= 0.001 && Math.abs(pinned.sy - 1) <= 0.001;
    if (settled) return;
    pullDissolveMove = play(pull, [
      { transform: pinned.transform },
      { transform: "translate(0, 0) scale(1)" },
    ], { duration: left, easing: "ease-in-out" });
    // 和淡出共用一个时钟，从淡出走到的这一刻起算：淡出走完时它正好走完。新建的动画要到下一帧才起步，
    // 不对齐的话淡出已经把它藏起来了、它还差一截
    // 淡出自己还没起步时（同一个任务里就来 META，startTime 还是 null）不对齐：null + 0 = 0 会把起点设成时间线的 0、
    // 动画当场走完，卡片一步跳到新落位。眼下走不到（leave() 就地改的是已经在播的淡入，起点是数），留着防以后改走新建
    // 淡出已经走完（realLeft 为 0）时不对齐：起点设成淡出的终点等于「早就开始了」，新建的移动一上来就走到半路——卡片此刻不透明度
    // 是 0、看不见，但几何上是一步跳位（最终验证里量到 5.7px）
    if (typeof fade.startTime === "number" && realLeft > 0) pullDissolveMove.startTime = fade.startTime + reached;
    // 淡出剩下的时间不到 60ms：移动会晚于淡出走完（卡片已经几乎透明）——等它走完再藏，藏起来那一刻才在落位上
    if (left > realLeft + 1 && !fade.waitsForMove) {
      fade.waitsForMove = true;
      const hide = fade.onfinish;
      fade.onfinish = () => {
        const hideNow = () => { if (currentRun(runId)) hide(); };
        // 等「此刻卡上那条」移动动画走完再藏；等的时候又来 META 换了一条新的（旧的被取消）就接着等新的那条
        const wait = () => {
          const move = pullDissolveMove;
          if (move && move.playState === "running") move.finished.then(wait, wait);
          else hideNow();
        };
        wait();
      };
    }
  }

  function failPull() {
    if (!currentRun(runId) || !usePull) return;
    const id = runId;
    usePull = false;
    shrinkStarted = false;
    handoffDone = null;
    cancelPullWatch();
    cancelBridge();
    // 拉远卡还没显示就失败：人像卡退回清晰，后面照旧。
    if (pull.hidden) clearFaceDefocus();
    // 播到一半失败：拉远卡让位给常驻角色。原定的交棒动画不能再把它从透明重播一遍。
    if (!pull.hidden) {
      const currentOpacity = Number(getComputedStyle(figure).opacity);
      const currentPullOpacity = Number(getComputedStyle(pull).opacity);
      // 移动动画是用 Web Animations 从内联的起手变换播到落位的，取消后计算样式会落回内联的起手位置。
      // 当前几何以这一刻的读数为准：写回内联（没有移动可收时卡片就停在原地），也是收到落位那条动画的起点。
      const pullTransform = getComputedStyle(pull).transform;
      const moveStarted = Boolean(pullMoveAnim && Number.isFinite(pullMoveAnim.currentTime)
        && pullMoveAnim.currentTime >= Number(pullMoveAnim.effect.getTiming().delay));
      if (pullMoveAnim) pullMoveAnim.cancel();
      pull.style.transform = pullTransform;
      // 已经落位（和自己的布局盒重合）时，溶接就是普通交叉淡化，不需要虚焦。
      const shown = pull.getBoundingClientRect();
      const pullSettled = Math.max(Math.abs(shown.left - pull.offsetLeft), Math.abs(shown.top - pull.offsetTop),
        Math.abs(shown.width - pull.offsetWidth), Math.abs(shown.height - pull.offsetHeight)) <= 2;
      // 剩余淡入时长以淡入动画自己的时钟为准：记录下来的排期时刻可能比它真正开始的时间早。
      const fadeDuration = pullFadeAnim ? Number(pullFadeAnim.effect.getTiming().duration) : CROSSFADE;
      const fadeProgress = pullFadeAnim && Number.isFinite(pullFadeAnim.currentTime) ? Number(pullFadeAnim.currentTime) : 0;
      // 淡入动画刚建、还没起跑时卡片等于没露面（计算样式已是首帧的 0）：直接撤掉，不为一张看不见的卡
      // 把救援推迟整个淡入时长。
      const pullInvisible = !pullFadeDone && currentPullOpacity < 0.01;
      // 人像卡已经开始退场（60ms 淡出进行中或已淡完）：屏上的近景只剩拉远卡这一层。
      const faceLeaving = Boolean(faceOutAnim && Number.isFinite(faceOutAnim.currentTime)
        && faceOutAnim.currentTime >= CROSSFADE - FACE_TAIL);
      pullVideo.pause();
      // 拉远卡的淡入动画就地改成退场 / 溶接，不取消再新建（见 retarget）
      const leave = (duration, easing = "linear") => {
        const frames = [{ opacity: currentPullOpacity }, { opacity: 0 }];
        if (!pullFadeAnim) return play(pull, frames, { duration, easing });
        const out = retarget(pullFadeAnim, pull, frames, { duration, easing });
        pullFadeAnim = null;
        return out;
      };
      const fadeResident = () => {
        if (!currentRun(id)) return;
        handoffStarted = true;
        playIdle();
        // 原定的淡入（还排在延迟里，或者已经淡到一半）就地改成从当前不透明度淡入 400ms：常驻角色的基础样式
        // 是全透明，取消再新建会露一帧空的（见 retarget）。
        const frames = [{ opacity: currentOpacity }, { opacity: 1 }];
        figureAnim = figureAnim
          ? retarget(figureAnim, figure, frames, { duration: 400 })
          : play(figure, frames, { duration: 400 });
      };
      if (faceLeaving) {
        // 拉远卡自己用 400ms 溶接到常驻角色；人像卡的淡出走完它自己的 60ms，不碰它。
        const dissolve = leave(400);
        pullDissolveFade = dissolve;
        dissolve.onfinish = () => { if (currentRun(id)) pull.hidden = true; };
        // 落点以常驻角色此刻的几何为准：失败前一刻才换了几何（过了计划交棒才来 META、却不够时间平滑收到）时，
        // 布局盒还是旧的——溶到旧落点会和常驻角色错位 400ms
        const home = pullHome();
        const staleHome = !samePullHome(home);
        // 已经走在半路的卡片一边溶接一边收到落位：和常驻角色对齐了再消失，不是两个位置、两个尺度叠在一起。
        if (moveStarted || staleHome) {
          const pinned = pinPullAt(home);
          if (staleHome) {
            Object.assign(pull.style, {
              left: `${home.l}px`, top: `${home.t}px`, width: `${home.w}px`, height: `${home.h}px`,
              transform: pinned.transform,
            });
            pullLayout = home;
          }
          pullDissolveMove = play(pull, [{ transform: pinned.transform }, { transform: "translate(0, 0) scale(1)" }], { duration: 400 });
        }
        // 还没落位的拉远卡和常驻角色不是一个位置：溶接期间加深到峰值虚焦，不叠成两张清晰的画。
        if (!pullSettled || staleHome) {
          pullBlurAnim = deepenDefocus(pull, pullBlurAnim);
        }
        fadeResident();
      } else {
        // 人像卡还完整地垫在下面：它的 60ms 淡出还在延迟里，取消不影响画面，换成之后 400ms 的溶接。
        // 溶接期间它保持峰值虚焦（不退回清晰），不和常驻角色叠成两张清晰的画。
        faceBlurAnim = deepenDefocus(face, faceBlurAnim);
        if (faceOutAnim) faceOutAnim.cancel();
        const finishPullExit = () => {
          if (!currentRun(id)) return;
          pull.hidden = true;
          // wake 只是停在闭眼帧、并没有出错时让她继续播，避免溶接的 400ms 里一直定格在闭眼。
          if (hasWake && !faceVideo.hidden && !faceVideo.error && wakeClosed && !wakeFailedMid) {
            faceVideo.play().catch(() => {});
          }
          faceOutAnim = play(face, [{ opacity: 1 }, { opacity: 0 }], { duration: 400, easing: "linear" });
          fadeResident();
        };
        if (!pullInvisible) {
          // 淡入还没走完：按剩余时长退场，垫在下面的人像卡是 1，不会露底。
          const out = leave(Math.max(16, fadeDuration - Math.max(0, fadeProgress)));
          out.onfinish = finishPullExit;
        } else {
          if (pullFadeAnim) pullFadeAnim.cancel();
          pullFadeAnim = null;
          finishPullExit();
        }
      }
    }
  }

  function commitHandoff() {
    if (!currentRun(runId) || !usePull || pull.hidden || !pullVideo.ended || handoffStarted) return;
    // 提交前最后复核一次落点：等移动走完的那一小段里（片子已经播完，META 监听算出来不够时间平滑收到、什么都不做）如果又来了
    // META，布局盒已经是旧的了——按旧落点交棒会和常驻角色错位。按交棒淡出的时长再收一次，收到了再提交
    if (!samePullHome(pullHome())) {
      retargetPull(HANDOFF, commitHandoff);
      return;
    }
    // 落点一致、但「收到落位」的移动动画还在途（刚复核出来的重规划；或起手时建的那条被长帧拖晚了，片子播完时还没走完）：
    // 等它走完再提交——直接提交会把它取消、卡片停在半路。同一刻两个入口都调到这里（移动自己的 onfinish 和等它的那个监听）
    // 也不会抢着提交：后到的那个看到新换的移动还在走，接着等。它走完的那一刻由它自己的 onfinish 提交；起手时建的那条没有
    // 回调，在这里补一个一次性的监听；再留一道保险丝
    if (pullMoveAnim && pullMoveAnim.playState === "running") {
      const id = runId, move = pullMoveAnim;
      move.addEventListener("finish", () => {
        if (currentRun(id) && usePull && !handoffStarted && pullVideo.ended) commitHandoff();
      }, { once: true });
      handoffFuseTimer = setTimeout(() => {
        if (currentRun(id) && usePull && !handoffStarted) commitHandoff();
      }, HANDOFF_FUSE);
      return;
    }
    const id = runId;
    cancelPullWatch();
    handoffStarted = true;
    handoffAt = elapsed();
    if (pullMoveAnim) pullMoveAnim.cancel();
    pull.style.transform = "translate(0, 0) scale(1)";
    playIdle();
    // 柔光只按真实交棒排期，不能按原计划先闪一遍再等迟到的 ended。
    scheduleHandoffBridge();
    const lateness = handoffAt - T.pullOut[0];
    if (lateness > 40) schedulePostPull(lateness);
    const out = play(pull, [{ opacity: 1 }, { opacity: 0 }], { duration: HANDOFF });
    // 交棒淡出接替淡入，成为「拉远卡的淡变动画」：同一属性上后建的动画压在先建的上面，给先建的那条换效果
    // 也不改变叠放次序，所以之后万一失败，溶接要改的就是屏上跟着走的这一条（改已经播完的淡入是看不见的）。
    pullFadeAnim = out;
    out.onfinish = () => {
      if (currentRun(id) && usePull) pull.hidden = true;
    };
  }

  function beginHandoff() {
    if (!currentRun(runId) || !usePull || pull.hidden || handoffStarted) return;
    if (!pullVideo.ended) {
      failPull();
      return;
    }
    // 落点不对（复核后重规划）、移动还在途（等它走完）、可以直接提交，都由 commitHandoff 入口判
    commitHandoff();
  }

  function waitForPullEnd() {
    if (!currentRun(runId) || !usePull || pull.hidden) return;
    if (pullVideo.ended) {
      beginHandoff();
      return;
    }
    cancelPullWatch();
    pullEndedHandler = () => {
      cancelPullWatch();
      beginHandoff();
    };
    pullVideo.addEventListener("ended", pullEndedHandler, { once: true });
    const id = runId;
    handoffFuseTimer = setTimeout(() => {
      if (!currentRun(id)) return;
      cancelPullWatch();
      // 保险丝到点时视频刚好播完、ended 事件还没派发：照常交棒，不把一条播完了的片子判成失败
      if (pullVideo.ended) {
        beginHandoff();
        return;
      }
      failPull();
    }, HANDOFF_FUSE);
  }

  function playPullVideo() {
    if (!currentRun(runId) || !usePull || pullPlayStarted || pullVideo.error) return;
    const id = runId;
    pullPlayStarted = true;
    // 重新加载过的视频倍速会被重置回 1，时间线是按 RATE 算的，起播前再设一遍。
    pullVideo.playbackRate = RATE;
    pullVideo.play().catch(() => { if (currentRun(id)) failPull(); });
  }

  // 排定的起播时刻，淡入动画不一定已经走到够实的地方：它要到下一帧才起步，主线程一忙就差出一帧
  //（实测掉到 0.76）。没到阈值就等下一帧再看；正常情况下到点时约 0.86，直接起播，时间线不变。
  function playPullVideoWhenOpaque() {
    if (!currentRun(runId) || pullPlayStarted || pullVideo.error) return;
    if (!usePull || pull.hidden || Number(getComputedStyle(pull).opacity) >= PULL_PLAY_OPACITY) {
      playPullVideo();
      return;
    }
    const id = runId;
    requestAnimationFrame(() => { if (currentRun(id)) playPullVideoWhenOpaque(); });
  }

  // 保险丝只在标签页在后台时起播：那里帧回调不走、淡入也停着，等到够实会让整条时间线卡住，反正也看不见。
  // 前台主线程卡多久都等到够实为止；卡到该交棒还没播完，由交棒的保险丝按拉远失败处理。
  function forcePlayPullVideo() {
    if (document.hidden) playPullVideo();
  }

  /* 真拉远：拉远卡叠到人像卡上，两镜交叠期间不动，之后一边播一边滑到归宿 */
  function startPull() {
    if (!currentRun(runId) || !usePull) return;
    const id = runId;
    shrinkStarted = false;
    pullFadeDone = false;
    pullPlayStarted = false;
    startFaceDefocus();
    const home = pullHome();
    const from = pullFrom(home);
    pullLayout = home;
    Object.assign(pull.style, {
      left: `${home.l}px`,
      top: `${home.t}px`,
      width: `${home.w}px`,
      height: `${home.h}px`,
      transform: `translate(${from.x}px, ${from.y}px) scale(${from.kx}, ${from.ky})`,
    });
    pull.hidden = false;
    // 淡入期间停在首帧，等卡片不透明度过 0.85 再起播，避免两张脸错位时下面那张还在漂移。
    pullVideo.pause();
    pullVideo.currentTime = 0;
    pullVideo.playbackRate = RATE;

    // 换镜柔光只活 160ms；播完自行隐藏，不再用定时器提前掐掉。
    bridge.hidden = false;
    placeGlow(bridge, (() => {
      const r = face.getBoundingClientRect();
      // 光晕只落在脸部，不覆盖卡片右下角的生成水印
      return { l: r.left, t: r.top, r: r.left + r.width * 0.82, b: r.top + r.height * 0.82 };
    })());
    bridgeCrossAnim = play(bridge, [
      { opacity: 0 },
      { opacity: 0.32, offset: 0.45 },
      { opacity: 0 },
    ], { duration: CROSSFADE, easing: "cubic-bezier(.2,.7,.2,1)" });
    bridgeCrossAnim.onfinish = () => {
      if (currentRun(id) && usePull && !pull.hidden && !bridgeHandoffAnim) bridge.hidden = true;
    };

    resetIdle();
    pullFadeAnim = play(pull, [{ opacity: 0 }, { opacity: 1 }], {
      duration: CROSSFADE, easing: "cubic-bezier(.3,.6,.4,1)",
    });
    pullFadeAnim.onfinish = () => { if (currentRun(id) && usePull) pullFadeDone = true; };
    // 两层权重同时 ≥25% 时都保持峰值；人像卡退场后拉远卡再平滑恢复清晰。
    pullBlurAnim = play(pull, [
      { filter: `blur(${defocusPeak()}px)` },
      { filter: `blur(${defocusPeak()}px)`, offset: PULL_DEFOCUS_HOLD / PULL_DEFOCUS_DURATION },
      { filter: "blur(0px)" },
    ], { duration: PULL_DEFOCUS_DURATION, easing: "ease-out" });
    pullMoveAnim = play(pull, [
      { transform: pull.style.transform },
      { transform: "translate(0, 0) scale(1)" },
    ], { duration: T.pullOut[0] - T.pullAt - FADE, delay: FADE });
    // 底色跟着黑幕一起退，深空从卡片里露出来（自定义属性的关键帧值必须是字符串，数字不生效）
    play(pull, [{ "--fill": "1" }, { "--fill": "0" }], { duration: T.voidOut[1] });
    // pull 先快后慢地盖到 face 上，主交叠段不会出现 25% 黑底。
    // 只在最后 60ms 淡出人像卡，让卡片描边和框外头发渐隐；fill:forwards 会自己走完。
    faceOutAnim = play(face, [{ opacity: 1 }, { opacity: 0 }], {
      duration: FACE_TAIL, delay: CROSSFADE - FACE_TAIL, easing: "linear",
    });
    // 常驻角色只在交棒前 80ms 淡入；拉远末帧到位时再从第 0 帧起播
    figureAnim = play(figure, [{ opacity: 0 }, { opacity: 1 }], {
      duration: T.figureIn[1], delay: T.figureIn[0] - T.pullAt,
    });

    at(PULL_PLAY_DELAY, playPullVideoWhenOpaque);
    at(PULL_PLAY_DELAY + PULL_PLAY_FUSE, forcePlayPullVideo);
    at(T.pullOut[0] - T.pullAt, waitForPullEnd);
  }

  function replanShrink() {
    if (!currentRun(runId) || usePull || !shrinkStarted || pull.hidden === false) return;
    const matrix = new DOMMatrixReadOnly(getComputedStyle(face).transform);
    const { k, dx, dy } = faceTarget();
    const base = faceBase();
    if (faceShrinkAnim) faceShrinkAnim.cancel();
    const remaining = Math.max(0, SHRINK.pull - (elapsed() - T.pullAt));
    faceShrinkAnim = play(face, [
      { transform: matrix.toString() },
      { transform: `${base} translate(${dx}px, ${dy}px) scale(${k})` },
    ], { duration: remaining, easing: "ease-in-out" });
  }

  /* 假拉远：人像卡缩到立绘头部的位置，全身淡入后卡片淡出 */
  function shrinkPull() {
    if (!currentRun(runId)) return;
    usePull = false;
    shrinkStarted = true;
    cancelPullWatch();
    cancelBridge();
    clearFaceDefocus();
    pull.hidden = true;
    // 拉远请求挂起时，常驻视频可能在 5.2s 前已被 resetIdle() 压回首帧；进入假拉远后要恢复播放。
    playIdle();
    const matrix = new DOMMatrixReadOnly(getComputedStyle(face).transform);
    const { k, dx, dy } = faceTarget();
    const base = faceBase();
    // 静态特写没有做过 1.02 推近，起始关键帧必须取此刻的真实变换。
    faceShrinkAnim = play(face, [
      { transform: matrix.toString() },
      { transform: `${base} translate(${dx}px, ${dy}px) scale(${k})` },
    ], { duration: SHRINK.pull });
    play(face, [{ opacity: 1 }, { opacity: 0 }], { duration: T.faceOut[1], delay: T.faceOut[0] - T.pullAt });
    figureAnim = play(figure, [{ opacity: 0 }, { opacity: 1 }], {
      duration: SHRINK.figureInDuration, delay: SHRINK.figureIn,
    });
  }

  /* 拉远之后的一整组动作：欢迎语、工作台入场和结束。正常按 T 排期；
     真拉远迟到时由 commitHandoff 取消并按实际迟到毫秒数整体重建。 */
  function schedulePostPull(shift = 0) {
    cancelPostPull();
    postShift = shift;
    const welcomeAt = T.welcomeIn[0] + shift;
    postWelcomeAt = welcomeAt;
    // 这个函数既可能在 start() 调用，也可能在真实交棒时重建；delay 始终相对“现在”。
    const rel = (ms) => Math.max(0, ms - elapsed());

    // 欢迎语真正起手时同步触发开机配音；定时器归 postPullTimers，重排会先撤掉旧的那一次。
    atPost(rel(welcomeAt), () => {
      if (window.stepVoice) window.stepVoice.play("startup");
    });

    // 欢迎语：容器轻淡入，字符从遮版里逐字升起，字距收拢，光只扫一次
    playPost(welcome, [{ opacity: 0 }, { opacity: 1 }], { duration: 220, delay: rel(welcomeAt) });
    chars.forEach((char) => {
      const isLine = Boolean(char.closest(".welcome__line"));
      const index = isLine ? [...line.querySelectorAll(".welcome__char")].indexOf(char)
        : [...brand.querySelectorAll(".welcome__char")].indexOf(char);
      const stagger = isLine ? LINE_STAGGER : CHAR_STAGGER;
      const delay = welcomeAt + (isLine ? LINE_DELAY : 0) + index * stagger;
      playPost(char, [
        { opacity: 0, transform: "translateY(115%)", filter: "blur(6px)" },
        { opacity: 1, transform: "translateY(0)", filter: "blur(0px)" },
      ], { duration: CHAR_DURATION, delay: rel(delay), easing: "cubic-bezier(.2,.7,.2,1)" });
    });
    playPost(brand, [{ letterSpacing: "0.08em" }, { letterSpacing: "-0.01em" }], {
      duration: 900, delay: rel(welcomeAt), easing: "cubic-bezier(.2,.7,.2,1)",
    });
    playPost(line, [{ letterSpacing: "0.24em" }, { letterSpacing: "0.14em" }], {
      duration: 900, delay: rel(welcomeAt + LINE_DELAY), easing: "cubic-bezier(.2,.7,.2,1)",
    });
    playPost(sweep, [
      { opacity: 0, transform: "translateX(-120%)" },
      { opacity: 0.7, offset: 0.45, transform: "translateX(20%)" },
      { opacity: 0, transform: "translateX(220%)" },
    ], { duration: 900, delay: rel(welcomeAt + 180), easing: "cubic-bezier(.2,.7,.2,1)" });
    playPost(welcome, [{ opacity: 1 }, { opacity: 0 }], { duration: T.welcomeOut[1], delay: rel(T.welcomeOut[0] + shift) });

    // 工作台容器照旧滑入，子块错峰淡入并上浮 10px；背后仍只落一次 120ms 柔光。
    atPost(rel(T.workbenchIn[0] + shift), () => {
      const id = runId;
      settle.hidden = false;
      // 宿主的界面从这一刻起淡入：宿主借这个时机收掉只该在动画期间铺满的东西（嵌进别的界面时才有）
      if (host && host.onWorkbenchIn) host.onWorkbenchIn();
      // offsetLeft 不含位移（工作台滑入时带着位移）：按它此刻的真实矩形摆放
      const wb = workbenchRect();
      placeGlow(settle, { l: wb.left - 18, t: wb.top - 18, r: wb.right + 18, b: wb.bottom + 18 });
      const settleGlowAnim = playPost(settle, [
        { opacity: 0 },
        { opacity: 0.42, offset: 0.35 },
        { opacity: 0 },
      ], { duration: 120, easing: "ease-out" });
      // 和换镜柔光一样播完自行隐藏：按定时器藏的话，动画起得晚（这一刻常有长帧）就被掐在淡出的半路
      settleGlowAnim.onfinish = () => { if (currentRun(id)) settle.hidden = true; };
    });
    playPost(workbench, [
      { opacity: 0, transform: "translateX(-28px)" },
      { opacity: 1, transform: "translateX(0)" },
    ], { duration: T.workbenchIn[1], delay: rel(T.workbenchIn[0] + shift), easing: "cubic-bezier(.2,.7,.2,1)" });
    (host ? host.workbenchChildren() : workbenchChildren).filter(Boolean).forEach((child, index) => {
      playPost(child, [
        { opacity: 0, transform: "translateY(10px)" },
        { opacity: 1, transform: "translateY(0)" },
      ], { duration: WB_CHILD_DURATION, delay: rel(T.workbenchIn[0] + shift + index * WB_CHILD_STAGGER),
        easing: "cubic-bezier(.2,.7,.2,1)" });
    });

    atPost(rel(T.end + shift), () => finalState());
  }

  function start() {
    if (window.stepVoice) window.stepVoice.stop();
    runId += 1;
    clearTimers();
    cancelWakeWatch();
    cancelPullWatch();
    cancelBridge();
    cancelAllAnimations();
    cancelAnimationFrame(revealRaf);
    clearTimeout(resizeTimer);
    running = false;
    window.stepStartup.startedAt = performance.now();
    if (reduced) {
      finalState();
      return;
    }
    running = true;
    handoffStarted = false;
    handoffAt = 0;
    finishedAt = 0;
    postShift = 0;
    postWelcomeAt = 0;
    shrinkStarted = false;
    pullLayout = null;
    wakeResumed = false;
    wakeHeld = false;
    wakeClosed = false;
    wakeFailedMid = false;
    hasWake = Boolean(window.stepFaceMeta);
    usePull = hasPull;

    root.classList.add("is-starting");
    workbench.inert = true;
    startup.hidden = false;
    pull.hidden = true;
    settle.hidden = true;
    mark.hidden = false;
    pullVideo.pause();
    // 上次加载失败过的，重播时重新加载一次；到点还没准备好就走假拉远
    if (hasPull && pullVideo.error) pullVideo.load();
    pullVideo.currentTime = 0;
    stage.setReveal(0);
    document.getElementById("stage").classList.add("stage--unlit");

    // 星点依次点亮
    const id = runId;
    const t0 = performance.now();
    const reveal = (now) => {
      revealRaf = 0;
      if (!currentRun(id)) return;
      const p = Math.min(1, (now - t0) / T.stars[1]);
      stage.setReveal(p);
      if (p < 1) revealRaf = requestAnimationFrame(reveal);
    };
    revealRaf = requestAnimationFrame(reveal);

    // 人像卡：暗处浮现 → 睁眼 → 保持；0.5s 时已有清晰轮廓，但仍保留暗 → 亮的呼吸
    const base = faceBase();
    face.style.transform = base;
    play(face, [
      { opacity: 0, transform: `${base} scale(1.06)`, filter: "brightness(0.12)", offset: 0 },
      { opacity: 0.62, transform: `${base} scale(1.025)`, filter: "brightness(0.52)", offset: 0.42 },
      { opacity: 1, transform: `${base} scale(1)`, filter: "brightness(1)", offset: 1 },
    ], { duration: T.faceIn[1], delay: T.faceIn[0], easing: "cubic-bezier(.16,.84,.34,1)" });

    // 每次重播都重新判定；失败过的视频先 load()，静态图只替它撑到首帧。
    if (hasWake && faceVideo.error) faceVideo.load();
    const wakeReady = hasWake && faceVideo.readyState >= 2 && !faceVideo.error;
    faceVideo.hidden = !hasWake;
    faceVideo.style.opacity = wakeReady ? "1" : "0";
    faceClosed.hidden = wakeReady;
    faceOpen.hidden = true;
    if (hasWake) {
      faceVideo.pause();
      faceVideo.playbackRate = 1;
      faceVideo.currentTime = 0;
      at(T.wakePlay, startWake);
      at(T.wakeHoldAt + WAKE_HOLD_FUSE, () => maybeHoldWake(faceVideo.currentTime));
      at(T.pullAt + CLOSED_FUSE, () => {
        if (!currentRun(runId) || !hasWake || faceVideo.hidden || wakeFailedMid || !wakeResumed) return;
        if (faceVideo.error) {
          holdFailedWake();
          return;
        }
        if (wakeClosed) return;
        cancelWakeWatch();
        faceVideo.pause();
        try { faceVideo.currentTime = CLOSED_TIME; } catch {}
        wakeClosed = true;
      });
      // 请求挂住、加载慢且没有 error 时，不能一直静态闭眼到拉远。
      at(T.eyesOpen[0], () => {
        if (hasWake && faceVideo.currentTime < 0.05) showStills();
      });
    } else {
      faceVideo.hidden = true;
      faceVideo.style.opacity = "0";
      faceClosed.hidden = false;
      faceOpen.hidden = false;
      play(faceOpen, [{ opacity: 0 }, { opacity: 1 }], { duration: T.eyesOpen[1], delay: T.eyesOpen[0] });
    }

    // 黑幕淡出、阶梯点亮；全身什么时候淡入取决于走哪种拉远，见 startPull / shrinkPull
    play(voidEl, [{ opacity: 1 }, { opacity: 0 }], { duration: T.voidOut[1], delay: T.voidOut[0] });
    at(T.igniteAt, () => stage.ignite());
    at(T.pullAt - FACE_DEFOCUS_RAMP, startFaceDefocus);

    at(T.pullAt, () => {
      if (!currentRun(runId)) return;
      if (usePull && pullVideo.readyState >= 2) startPull();
      else shrinkPull();
    });

    // 开场字标：细线先画，字母逐字升起；拉远开始时整体退到卡片外
    play(mark, [{ opacity: 0 }, { opacity: 1 }], { duration: MARK_FADE, delay: MARK_RULE_AT });
    play(markRule, [{ transform: "scaleX(0)" }, { transform: "scaleX(1)" }], {
      duration: MARK_RULE_DURATION, delay: MARK_RULE_AT, easing: "cubic-bezier(.2,.7,.2,1)",
    });
    markChars.forEach((char, index) => {
      play(char, [
        { opacity: 0, transform: "translateY(115%)", filter: "blur(6px)" },
        { opacity: 1, transform: "translateY(0)", filter: "blur(0)" },
      ], { duration: MARK_CHAR_DURATION, delay: MARK_CHAR_AT + index * MARK_CHAR_STAGGER,
        easing: "cubic-bezier(.2,.7,.2,1)" });
    });
    play(markWord, [{ letterSpacing: "0.22em" }, { letterSpacing: "0.12em" }], {
      duration: MARK_TRACK_DURATION, delay: MARK_TRACK_AT, easing: "cubic-bezier(.2,.7,.2,1)",
    });
    play(mark, [
      { opacity: 1, transform: "translate(-50%, 0)", filter: "blur(0px)" },
      { opacity: 0, transform: "translate(-50%, -8px)", filter: "blur(4px)" },
    ], { duration: MARK_OUT_DURATION, delay: T.pullAt, easing: "cubic-bezier(.4,0,.2,1)" });
    at(T.pullAt + MARK_OUT_DURATION, () => { mark.hidden = true; });

    schedulePostPull(0);
  }

  skip.addEventListener("click", () => finalState(true));
  replay.addEventListener("click", () => {
    start();
    if (running) skip.focus({ preventScroll: true });
  });
  faceVideo.addEventListener("loadeddata", () => {
    if (!running || !hasWake) return;
    faceVideo.hidden = false;
    faceVideo.style.opacity = "1";
    faceClosed.hidden = true;
    faceOpen.hidden = true;
  });
  faceVideo.addEventListener("error", showStills);
  idleVideo.addEventListener("loadeddata", () => {
    // 只有真拉远在等交棒时才压回首帧；假拉远路径要让晚加载的常驻视频正常播放。
    if (running && usePull && !handoffStarted) resetIdle();
  });
  pullVideo.addEventListener("error", failPull);
  addEventListener("stepcode:meta", () => {
    if (!running) return;
    if (usePull && !pull.hidden) {
      // 交棒之后拉远卡只是在淡出：按剩余的淡出时间平滑收到新的落点——不跳位，也不带着旧的几何淡完。
      // 交棒的重规划（换一套落点、走完再提交）还在走时同理，按它剩下的时间走：这时按「离计划交棒还剩多久」算是 0，
      // 会把那条平滑动画丢掉、一步跳到落位并提前提交
      let ms;
      if (handoffStarted) ms = Math.max(60, handoffAt + HANDOFF - elapsed());
      else if (handoffDone) ms = Math.max(60, handoffRetargetUntil - elapsed());
      else if (elapsed() >= T.pullOut[0]) {
        // 过了计划交棒、拉远片还在播（起播晚了）：按「离计划交棒还剩多久」算就是 0，会一步跳到落位。赶在片子播完之前
        // 平滑收到新落点，交棒那一刻卡片已经在落位上（留 60ms：新建的动画要到下一帧才起步）。不够走一段（片子马上播完，
        // 或交棒的保险丝马上到点）就先不动，留给播完那一刻的交棒重规划
        const left = (pullVideo.duration - pullVideo.currentTime) / RATE * 1000;
        const room = Math.min(left - 60, T.pullOut[0] + HANDOFF_FUSE - elapsed());
        ms = Number.isFinite(left) && left >= 150 && room >= 60 ? room : null;
      } else ms = undefined;
      if (ms !== null) retargetPull(ms, handoffDone);
    } else if (!usePull && pullDissolveFade && !pull.hidden) retargetDissolveMove();
    else if (!usePull && shrinkStarted) replanShrink();
  }, { signal: events.signal });
  if (hasPull) {
    pullVideo.src = `assets/${PULL.name}.webm`;
    pullVideo.playbackRate = RATE;
  }
  addEventListener("keydown", (event) => {
    // 输入控件里的按键都留给编辑；按钮上的回车/空格是正常操作，但 Escape 仍可跳过启动。
    if (event.target instanceof Element && event.target.closest("input, textarea")) return;
    if (event.target instanceof Element && event.target.closest("button")
      && (event.key === "Enter" || event.key === " ")) return;
    if (running && (event.key === "Escape" || event.key === "Enter" || event.key === " ")) finalState(true);
  }, { signal: events.signal });
  // 启动期间改窗口尺寸：动画的几何全是按开始那一刻的视口算的，补不回来，
  // 等尺寸稳定后从头重播一遍最稳（填充中的动画会压过内联样式，单改 transform 不生效）
  addEventListener("resize", () => {
    if (!running) return;
    const id = runId;
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (currentRun(id)) start();
    }, 250);
  }, { signal: events.signal });

  // 调试与验证用：startedAt 是本次启动的起点（页面时钟，毫秒），T 是当前用到的时间线，
  // STILL_FACE 是静态特写的面部基准（验证脚本按同一份数据算对位）
  window.stepStartup = {
    start, finalState, T, STILL_FACE, CROSSFADE, FACE_TAIL, FADE,
    WAKE_HOLD_FRAME, WAKE_FPS, WAKE_HOLD_TIME, WAKE_HOLD_FUSE, CLOSED_FRAME, CLOSED_TIME, CLOSED_FUSE, WAKE_PUSH_SCALE,
    FACE_DEFOCUS_RAMP, FACE_DEFOCUS_CLEAR, DISSOLVE_DEFOCUS_RAMP, PULL_DEFOCUS_DURATION, PULL_DEFOCUS_HOLD, PULL_PLAY_DELAY,
    WB_CHILD_DURATION, WB_CHILD_STAGGER, startedAt: 0,
    get running() { return running; },
    get runId() { return runId; },
    get usePull() { return usePull; },
    get handoffStarted() { return handoffStarted; },
    get handoffAt() { return handoffAt; },
    get finishedAt() { return finishedAt; },
    get postShift() { return postShift; },
    get welcomeAt() { return postWelcomeAt; },
    get wakeHeld() { return wakeHeld; },
    get wakeResumed() { return wakeResumed; },
    get wakeClosed() { return wakeClosed; },
    get wakeFailedMid() { return wakeFailedMid; },
    get wakeRafId() { return wakeRafId; },
    MARK_RULE_AT, MARK_CHAR_AT, MARK_CHAR_DURATION, MARK_CHAR_STAGGER, MARK_OUT_DURATION,
    dispose: () => {
      running = false;
      if (window.stepVoice) window.stepVoice.stop();
      clearTimers();
      cancelWakeWatch();
      cancelPullWatch();
      cancelBridge();
      cancelAllAnimations();
      cancelPostPull();
      cancelAnimationFrame(revealRaf);
      clearTimeout(resizeTimer);
      events.abort();
      faceVideo.pause();
      pullVideo.pause();
    },
  };

  if (reduced || params.get("startup") === "0") finalState();
  else start();
})();
