/* 五步访问协议 → 扫描过曝 → 色散故障揭幕 → 全息角色舱
   语音是步骤门控：startup-1 / 2 / 3 不结束就不进入下一步；最终揭幕可与第三句并行，但交棒必须等两者都完成。 */

(() => {
  const RATE = 2;
  const CROSSFADE = 160;
  const HANDOFF = 160;
  const HANDOFF_GLOW = 220;
  const WAKE_FPS = (window.stepFaceMeta && window.stepFaceMeta.frame && window.stepFaceMeta.frame.fps) || 24;
  const WAKE_FACE = (window.stepFaceMeta && window.stepFaceMeta.face) || { x: 0.416, y: 0.526, eyeChin: 0.32 };
  const STILL_FACE = { x: 0.47, y: 0.58, eyeChin: 0.161 };
  const PULL = (window.stepPullMeta && window.stepPullMeta.closeup) ? window.stepPullMeta : null;
  const PULL_MS = PULL ? Math.round(PULL.frame.frames / PULL.frame.fps / RATE * 1000) : 0;

  const T = {
    boot: 760,
    scan: 680,
    authorize: 2200,
    identity: 680,
    session: 760,
    workspaceLead: 420,
    welcomeLead: 400,
    handoff: HANDOFF,
    welcomeHold: 600,
    workbench: 540,
    settle: 180,
    voice: [1696.5, 2109.25, 3112.083],
    pullMs: PULL_MS,
    pullAt: 0,
    welcomeIn: [0, 820],
    workbenchIn: [0, 620],
    end: 0,
  };

  const STEPS = [
    {
      title: "需要访问许可",
      en: "ACCESS PERMISSION REQUIRED",
      code: "AUTHORIZATION",
      desc: "确认本地操作者身份，授予 StepCode 档案访问权限。",
      logs: ["ACCESS_REQUIRED", "AWAITING_OPERATOR_CONSENT"],
    },
    {
      title: "身份确认",
      en: "IDENTITY CONFIRMED",
      code: "IDENTITY",
      desc: "操作者 ID 0087 已匹配。本地密钥未离开本机，会话通道保持封闭。",
      logs: ["OPERATOR_ID / 0087", "LOCAL_KEY / VERIFIED", "IDENTITY_CONFIRMED"],
    },
    {
      title: "会话初始化",
      en: "SESSION INITIALIZATION",
      code: "SESSION",
      desc: "正在装载对话档案、角色遥测与工作区布局，恢复上一次的安全断点。",
      logs: ["MOUNT_ARCHIVE / OK", "SYNC_CHARACTER / OK", "SESSION_READY"],
    },
    {
      title: "工作区就绪",
      en: "WORKSPACE READY",
      code: "WORKSPACE",
      desc: "对话列、全息角色舱与状态层已对位。可访问工作区，等待最终确认。",
      logs: ["LAYOUT_STRIP / LOCKED", "HOLO_BERTH / STABLE", "WORKSPACE_READY"],
    },
    {
      title: "欢迎访问 StepCode",
      en: "WELCOME, OPERATOR",
      code: "WELCOME",
      desc: "访问协议完成。StepCode 娘已接入，接下来把想法写成代码。",
      logs: ["ACCESS_GRANTED", "WELCOME / STEPCODE", "HANDOFF_PENDING"],
    },
  ];

  const stage = window.stepStage;
  if (!stage) return;

  const root = document.documentElement;
  const startup = document.getElementById("startup");
  const boot = document.getElementById("startupBoot");
  const protocol = document.getElementById("startupProtocol");
  const protocolMain = protocol.querySelector(".protocol__main");
  const stepItems = [...protocol.querySelectorAll(".protocol__index li")];
  const protocolNumber = document.getElementById("protocolNumber");
  const protocolCode = document.getElementById("protocolCode");
  const protocolTitle = document.getElementById("protocolTitle");
  const protocolSubtitle = document.getElementById("protocolSubtitle");
  const protocolDescription = document.getElementById("protocolDescription");
  const protocolProgress = document.getElementById("protocolProgress");
  const protocolLog = document.getElementById("protocolLog");
  const protocolHint = document.getElementById("protocolHint");
  const grantButton = document.getElementById("startupGrant");
  const telemetryValue = document.getElementById("telemetryValue");
  const telemetryVoice = document.getElementById("telemetryVoice");
  const footerPhase = document.getElementById("startupPhase");
  const footerProgress = document.getElementById("startupFooterProgress");
  const clock = document.getElementById("startupClock");

  const face = document.getElementById("startupFace");
  const faceVideo = document.getElementById("startupFaceVideo");
  const faceClosed = document.getElementById("startupFaceClosed");
  const faceOpen = document.getElementById("startupFaceOpen");
  const pull = document.getElementById("startupPull");
  const pullVideo = document.getElementById("startupPullVideo");
  const bridge = document.getElementById("startupBridge");
  const settle = document.getElementById("startupSettle");
  const welcome = document.getElementById("startupWelcome");
  const welcomeChars = [...welcome.querySelectorAll(".welcome__char")];
  const skip = document.getElementById("startupSkip");
  const replay = document.getElementById("startupReplay");
  const figure = document.getElementById("figure");
  const idleVideo = document.getElementById("figureVideo");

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
  const events = new AbortController();

  let running = false;
  let runId = 0;
  let startedAt = 0;
  let usePull = Boolean(PULL) && !reduced;
  let handoffStarted = false;
  let handoffAt = 0;
  let finishedAt = 0;
  let postShift = 0;
  let postWelcomeAt = 0;
  let currentStep = -1;
  let granted = false;
  let milestones = [];
  let voiceAt = {};
  let grantResolver = null;
  let pullFailResolver = null;
  let pullFailure = null;
  let pullMoveAnim = null;
  let revealRaf = 0;
  let resizeTimer = 0;
  let clockTimer = 0;
  let disposed = false;
  const timers = new Set();
  const intervals = new Set();
  const waiters = new Set();
  const animations = new Set();

  function currentRun(id) {
    return running && !disposed && id === runId;
  }

  function delay(ms) {
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        timers.delete(timer);
        waiters.delete(cancel);
        resolve();
      }, Math.max(0, ms));
      const cancel = () => {
        clearTimeout(timer);
        timers.delete(timer);
        waiters.delete(cancel);
        resolve();
      };
      timers.add(timer);
      waiters.add(cancel);
    });
  }

  function cancelWaits() {
    for (const cancel of [...waiters]) cancel();
  }

  function animate(el, frames, options = {}) {
    const anim = el.animate(frames, { fill: "forwards", easing: "ease-in-out", ...options });
    animations.add(anim);
    anim.onfinish = () => animations.delete(anim);
    anim.oncancel = () => animations.delete(anim);
    return anim;
  }

  function cancelAnimations() {
    for (const anim of [...animations]) anim.cancel();
    animations.clear();
    pullMoveAnim = null;
  }

  function clearTimers() {
    for (const timer of timers) clearTimeout(timer);
    for (const timer of intervals) clearInterval(timer);
    timers.clear();
    intervals.clear();
    cancelWaits();
    clearTimeout(resizeTimer);
    clearInterval(clockTimer);
    resizeTimer = 0;
    clockTimer = 0;
  }

  function elapsed() {
    return performance.now() - startedAt;
  }

  function mark(name, detail = {}) {
    milestones.push({ name, at: Math.round(elapsed()), step: currentStep, ...detail });
  }

  function stamp(ms = elapsed()) {
    const seconds = Math.max(0, ms) / 1000;
    const mm = String(Math.floor(seconds / 60)).padStart(2, "0");
    const ss = String(Math.floor(seconds % 60)).padStart(2, "0");
    const xxx = String(Math.floor((seconds % 1) * 1000)).padStart(3, "0");
    return `${mm}:${ss}.${xxx}`;
  }

  function setPhase(phase, label) {
    startup.dataset.phase = phase;
    if (label) footerPhase.textContent = label;
  }

  function setFooter(percent) {
    footerProgress.style.width = `${Math.max(0, Math.min(100, percent))}%`;
  }

  function appendLog(text) {
    const row = document.createElement("span");
    const time = document.createElement("time");
    time.textContent = stamp();
    row.append(time, document.createTextNode(` ${text}`));
    protocolLog.append(row);
    while (protocolLog.children.length > 3) protocolLog.firstElementChild.remove();
  }

  function replaceLogs(lines) {
    protocolLog.replaceChildren();
    for (const line of lines) {
      const row = document.createElement("span");
      const time = document.createElement("time");
      time.textContent = stamp();
      row.append(time, document.createTextNode(` ${line}`));
      protocolLog.append(row);
    }
  }

  function setStep(index) {
    currentStep = index;
    mark("step", { index });
    const step = STEPS[index];
    startup.classList.remove("is-scanning", "is-glitching");
    setPhase("protocol", `[ ${String(index + 1).padStart(2, "0")} / 05 ] ${step.code}`);

    stepItems.forEach((item, i) => {
      item.classList.toggle("is-active", i === index);
      item.classList.toggle("is-done", i < index);
    });

    protocolNumber.textContent = `${String(index + 1).padStart(2, "0")} / 05`;
    protocolCode.textContent = step.code;
    protocolTitle.textContent = step.title;
    protocolSubtitle.textContent = step.en;
    protocolDescription.textContent = step.desc;
    replaceLogs(step.logs);
    grantButton.hidden = index !== 0;
    grantButton.classList.toggle("is-granted", index === 0 && granted);
    protocolHint.hidden = index !== 0;
    telemetryValue.textContent = String([0, 28, 54, 82, 100][index]).padStart(2, "0");
    setFooter(index * 20);

    protocolMain.classList.remove("is-changing");
    void protocolMain.offsetWidth;
    protocolMain.classList.add("is-changing");
    Sfx.tick(index);
  }

  function animateProtocolProgress(index, duration) {
    const from = index * 20;
    const to = (index + 1) * 20;
    animate(protocolProgress, [{ width: `${from}%` }, { width: `${to}%` }], {
      duration: Math.max(1, duration),
      easing: "linear",
    });
  }

  function grantAccess() {
    if (!running || currentStep !== 0 || granted) return;
    granted = true;
    mark("authorized");
    grantButton.classList.add("is-granted");
    grantButton.querySelector("span").textContent = "权限已授予";
    grantButton.querySelector("small").textContent = "ACCESS GRANTED";
    appendLog("PERMISSION_GRANTED");
    Sfx.unlock();
    if (grantResolver) grantResolver();
  }

  function speak(name, fallbackMs = 0) {
    voiceAt[name] = Math.round(elapsed());
    mark("voice", { file: name });
    return new Promise((resolve) => {
      const voice = window.stepVoice;
      if (!voice || typeof voice.play !== "function") {
        delay(fallbackMs).then(() => resolve(false));
        return;
      }
      let done = false;
      let failing = false;
      let poll = 0;
      const started = performance.now();
      const finish = (ok) => {
        if (done) return;
        done = true;
        clearInterval(poll);
        intervals.delete(poll);
        if (telemetryVoice) telemetryVoice.textContent = ok ? "READY" : "SILENT";
        resolve(ok);
      };
      const silence = () => {
        if (done || failing) return;
        failing = true;
        clearInterval(poll);
        intervals.delete(poll);
        delay(Math.max(0, fallbackMs - (performance.now() - started))).then(() => finish(false));
      };
      telemetryVoice.textContent = "ACTIVE";
      try {
        const result = voice.play(name);
        if (result && typeof result.then === "function") result.then((ok) => { if (!ok) silence(); });
      } catch {
        silence();
        return;
      }
      poll = setInterval(() => {
        if (done) return;
        const state = voice.lastResult;
        if (state === "ended") finish(true);
        else if (state === "blocked" || state === "error" || state === "stopped") silence();
        else if (!voice.current) finish(true);
        else if (performance.now() - started > 6500) finish(false);
      }, 40);
      if (done) {
        clearInterval(poll);
        intervals.delete(poll);
      } else {
        intervals.add(poll);
      }
    });
  }

  /* WebAudio 只合成短 tick / scan / glitch，不新增音效文件；自动播放被拒时保持静音。 */
  const Sfx = {
    ctx: null,
    ensure() {
      if (reduced) return null;
      try {
        if (!this.ctx) this.ctx = new (window.AudioContext || window.webkitAudioContext)();
        if (this.ctx.state === "suspended") this.ctx.resume().catch(() => {});
        return this.ctx;
      } catch {
        return null;
      }
    },
    tone(freq, duration, type = "sine", gain = 0.025, offset = 0) {
      const ctx = this.ensure();
      if (!ctx) return;
      const osc = ctx.createOscillator();
      const amp = ctx.createGain();
      const at = ctx.currentTime + offset;
      osc.type = type;
      osc.frequency.setValueAtTime(freq, at);
      amp.gain.setValueAtTime(0.0001, at);
      amp.gain.exponentialRampToValueAtTime(gain, at + 0.008);
      amp.gain.exponentialRampToValueAtTime(0.0001, at + duration);
      osc.connect(amp).connect(ctx.destination);
      osc.start(at);
      osc.stop(at + duration + 0.02);
    },
    noise(duration, gain = 0.035, highpass = 900) {
      const ctx = this.ensure();
      if (!ctx) return;
      const length = Math.max(1, Math.floor(ctx.sampleRate * duration));
      const buffer = ctx.createBuffer(1, length, ctx.sampleRate);
      const data = buffer.getChannelData(0);
      for (let i = 0; i < length; i++) data[i] = Math.random() * 2 - 1;
      const source = ctx.createBufferSource();
      const filter = ctx.createBiquadFilter();
      const amp = ctx.createGain();
      filter.type = "highpass";
      filter.frequency.value = highpass;
      amp.gain.setValueAtTime(gain, ctx.currentTime);
      amp.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + duration);
      source.buffer = buffer;
      source.connect(filter).connect(amp).connect(ctx.destination);
      source.start();
    },
    tick(index) {
      this.tone(520 + index * 110, 0.045, "square", 0.012);
    },
    unlock() {
      this.tone(660, 0.08, "sine", 0.03);
      this.tone(990, 0.12, "sine", 0.022, 0.06);
    },
    scan() {
      this.noise(0.62, 0.045, 1200);
      this.tone(180, 0.5, "sawtooth", 0.012);
    },
    glitch() {
      this.noise(0.34, 0.05, 1800);
      this.tone(92, 0.18, "square", 0.02);
      this.tone(146, 0.12, "sawtooth", 0.014, 0.08);
    },
    dispose() {
      if (this.ctx) this.ctx.close().catch(() => {});
      this.ctx = null;
    },
  };

  function faceBase() {
    const size = face.offsetWidth || Math.min(window.innerHeight * 0.46, window.innerWidth * 0.38);
    const x = window.innerWidth * (window.innerWidth <= 760 ? 0.68 : 0.74) - size / 2;
    const y = window.innerHeight * 0.5 - size / 2;
    return `translate(${x}px, ${y}px)`;
  }

  function showFacePreview() {
    face.hidden = false;
    const base = faceBase();
    face.style.transform = base;
    const hasVideo = Boolean(window.stepFaceMeta) && !faceVideo.error && faceVideo.readyState >= 2;
    faceVideo.hidden = !hasVideo;
    faceClosed.hidden = true;
    faceOpen.hidden = hasVideo;
    if (hasVideo) {
      faceVideo.loop = true;
      faceVideo.playbackRate = 1;
      try { faceVideo.currentTime = 0; } catch {}
      faceVideo.play().catch(() => {
        faceVideo.hidden = true;
        faceOpen.hidden = false;
      });
    }
    animate(face, [
      { opacity: 0, transform: `${base} scale(0.92)`, filter: "blur(8px)" },
      { opacity: 0.94, transform: `${base} scale(1)`, filter: "blur(0px)" },
    ], { duration: 520, easing: "cubic-bezier(.2,.7,.2,1)" });
  }

  function mediaReady(video, timeout = 650) {
    if (video.readyState >= 2 && !video.error) return Promise.resolve(true);
    return new Promise((resolve) => {
      let settled = false;
      const finish = (ok) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        video.removeEventListener("loadeddata", ready);
        video.removeEventListener("canplay", ready);
        video.removeEventListener("error", failed);
        resolve(ok);
      };
      const ready = () => finish(true);
      const failed = () => finish(false);
      const timer = setTimeout(() => finish(false), timeout);
      video.addEventListener("loadeddata", ready);
      video.addEventListener("canplay", ready);
      video.addEventListener("error", failed);
    });
  }

  function pullHome() {
    const rect = stage.displayRect;
    const box = PULL.figure;
    const width = rect.width * PULL.frame.w / (box.x1 - box.x0);
    const height = rect.height * PULL.frame.h / (box.y1 - box.y0);
    return {
      width,
      height,
      left: rect.left - box.x0 / PULL.frame.w * width,
      top: rect.top - box.y0 / PULL.frame.h * height,
    };
  }

  function pullFrom(home) {
    const faceRect = face.getBoundingClientRect();
    const eye = WAKE_FACE.eyeChin * faceRect.height;
    const scale = eye / (PULL.closeup.eyeChin * home.height);
    const width = home.width * scale;
    const height = home.height * scale;
    const x = faceRect.left + WAKE_FACE.x * faceRect.width - PULL.closeup.x * width;
    const y = faceRect.top + WAKE_FACE.y * faceRect.height - PULL.closeup.y * height;
    return { x, y, scale };
  }

  function placeGlow(el, rect) {
    el.style.left = `${rect.left}px`;
    el.style.top = `${rect.top}px`;
    el.style.width = `${rect.width}px`;
    el.style.height = `${rect.height}px`;
  }

  function animateReveal(duration = 1000) {
    cancelAnimationFrame(revealRaf);
    const from = 0.35;
    const to = 1;
    const t0 = performance.now();
    const id = runId;
    const tick = (now) => {
      if (!currentRun(id)) return;
      const p = Math.min(1, (now - t0) / duration);
      stage.setReveal(from + (to - from) * p);
      if (p < 1) revealRaf = requestAnimationFrame(tick);
    };
    revealRaf = requestAnimationFrame(tick);
  }

  function fallbackReveal() {
    if (!currentRun(runId)) return;
    usePull = false;
    pull.hidden = true;
    pullVideo.pause();
    stage.ignite();
    stage.setReveal(1);
    animate(figure, [
      { opacity: 0, filter: "blur(10px)" },
      { opacity: 1, filter: "blur(0px)" },
    ], { duration: 720, easing: "cubic-bezier(.2,.7,.2,1)" });
    animate(face, [
      { opacity: Number(getComputedStyle(face).opacity), filter: "blur(0px)" },
      { opacity: 0, filter: "blur(9px)" },
    ], { duration: 360 });
  }

  async function revealToPod() {
    mark("reveal");
    setPhase("reveal", "[ 05 / 05 ] HANDOFF");
    startup.classList.add("is-glitching");
    Sfx.glitch();
    setFooter(92);
    stage.ignite();
    animateReveal(1100);

    const ready = PULL && await mediaReady(pullVideo);
    if (!ready || !currentRun(runId)) {
      fallbackReveal();
      return;
    }

    usePull = true;
    const home = pullHome();
    const from = pullFrom(home);
    pull.style.width = `${home.width}px`;
    pull.style.height = `${home.height}px`;
    pull.style.transform = `translate(${from.x}px, ${from.y}px) scale(${from.scale})`;
    pull.hidden = false;

    animate(pull, [{ opacity: 0 }, { opacity: 1 }], { duration: CROSSFADE, easing: "linear" });
    animate(face, [
      { opacity: Number(getComputedStyle(face).opacity), filter: "blur(0px)" },
      { opacity: 0, filter: "blur(8px)" },
    ], { duration: CROSSFADE, easing: "linear" });

    pullMoveAnim = animate(pull, [
      { transform: `translate(${from.x}px, ${from.y}px) scale(${from.scale})` },
      { transform: `translate(${home.left}px, ${home.top}px) scale(1)` },
    ], { duration: PULL_MS, easing: "linear" });

    try {
      pullVideo.playbackRate = RATE;
      pullVideo.currentTime = 0;
      await pullVideo.play();
    } catch {
      fallbackReveal();
      return;
    }

    await Promise.race([pullMoveAnim.finished, pullFailure, delay(PULL_MS + 650)]);
    if (!currentRun(runId)) return;
    if (!usePull) {
      fallbackReveal();
      return;
    }
    await delay(280);
    pullVideo.pause();
  }

  function showWelcome() {
    mark("welcome");
    const now = performance.now();
    postWelcomeAt = now;
    postShift = Math.max(0, now - (startedAt + T.welcomeIn[0]));
    setPhase("welcome", "[ 05 / 05 ] WELCOME");
    setFooter(100);
    welcome.style.opacity = "1";
    welcomeChars.forEach((char, index) => {
      const isLine = Boolean(char.closest(".welcome__line"));
      const localIndex = isLine
        ? [...welcome.querySelectorAll(".welcome__line .welcome__char")].indexOf(char)
        : [...welcome.querySelectorAll(".welcome__brand .welcome__char")].indexOf(char);
      animate(char, [
        { opacity: 0, transform: "translateY(115%)", filter: "blur(6px)" },
        { opacity: 1, transform: "translateY(0)", filter: "blur(0px)" },
      ], {
        duration: 520,
        delay: (isLine ? 220 : 0) + localIndex * (isLine ? 38 : 48),
        easing: "cubic-bezier(.2,.7,.2,1)",
      });
    });
    animate(welcome, [{ opacity: 1 }, { opacity: 0 }], { duration: 520, delay: T.welcomeHold });
  }

  function enterWorkbench() {
    mark("workbench");
    workbench.inert = false;
    if (host && host.onWorkbenchIn) host.onWorkbenchIn();
    const rect = workbenchRect();
    settle.hidden = false;
    placeGlow(settle, { left: rect.left - 16, top: rect.top - 16, width: rect.width + 32, height: rect.height + 32 });
    const glow = animate(settle, [
      { opacity: 0 },
      { opacity: 0.42, offset: 0.35 },
      { opacity: 0 },
    ], { duration: 120, easing: "ease-out" });
    glow.onfinish = () => { if (currentRun(runId)) settle.hidden = true; };

    animate(workbench, [
      { opacity: 0, transform: "translateX(-24px)" },
      { opacity: 1, transform: "translateX(0)" },
    ], { duration: T.workbench, easing: "cubic-bezier(.2,.7,.2,1)" });

    (host ? host.workbenchChildren() : workbenchChildren).filter(Boolean).forEach((child, index) => {
      animate(child, [
        { opacity: 0, transform: "translateY(8px)" },
        { opacity: 1, transform: "translateY(0)" },
      ], { duration: 420, delay: index * 60, easing: "cubic-bezier(.2,.7,.2,1)" });
    });
  }

  async function handoff() {
    if (!currentRun(runId)) return;
    mark("handoff");
    handoffStarted = true;
    handoffAt = performance.now();
    setPhase("handoff", "[ 05 / 05 ] HANDOFF");
    faceVideo.pause();
    pullVideo.pause();
    stage.setReveal(1);
    stage.ignite();
    if (idleVideo) idleVideo.play().catch(() => {});

    const rect = stage.displayRect;
    bridge.hidden = false;
    placeGlow(bridge, { left: rect.left - rect.width * 0.08, top: rect.top - rect.height * 0.04, width: rect.width * 1.16, height: rect.height * 1.08 });
    const bridgeGlow = animate(bridge, [
      { opacity: 0 },
      { opacity: 0.68, offset: 0.34 },
      { opacity: 0 },
    ], { duration: HANDOFF_GLOW, easing: "ease-out" });

    animate(figure, [
      { opacity: Number(getComputedStyle(figure).opacity), filter: "blur(0px)" },
      { opacity: 1, filter: "blur(0px)" },
    ], { duration: HANDOFF, easing: "linear" });

    if (!pull.hidden) {
      animate(pull, [{ opacity: Number(getComputedStyle(pull).opacity) }, { opacity: 0 }], { duration: HANDOFF, easing: "linear" });
    }
    animate(face, [{ opacity: Number(getComputedStyle(face).opacity) }, { opacity: 0 }], { duration: HANDOFF, easing: "linear" });

    await delay(HANDOFF);
    if (!currentRun(runId)) return;
    pull.hidden = true;
    face.hidden = true;
    // 交棒本体仍按 HANDOFF 收尾，柔光走完整段再交给欢迎语。
    await bridgeGlow.finished.catch(() => {});
    if (!currentRun(runId)) return;
    bridge.hidden = true;
    showWelcome();
    await delay(T.welcomeHold + 520);
    if (!currentRun(runId)) return;
    enterWorkbench();
    await delay(T.workbench);
    if (!currentRun(runId)) return;
    animate(startup, [{ opacity: 1 }, { opacity: 0 }], { duration: 520, easing: "linear" });
    await delay(520);
    finalState();
  }

  async function run(id) {
    try {
      setPhase("boot", "[ 00 / 00 ] BOOT");
      setFooter(4);
      stage.setReveal(0.12);
      await delay(T.boot);
      if (!currentRun(id)) return;

      setPhase("scan", "[ 00 / 00 ] SCAN");
      startup.classList.add("is-scanning");
      Sfx.scan();
      await delay(T.scan);
      if (!currentRun(id)) return;
      startup.classList.remove("is-scanning");

      setStep(0);
      animateProtocolProgress(0, T.authorize);
      await Promise.race([new Promise((resolve) => { grantResolver = resolve; }), delay(T.authorize)]);
      if (!currentRun(id)) return;
      grantAccess();
      await speak("startup-1", T.voice[0]);
      if (!currentRun(id)) return;

      setStep(1);
      animateProtocolProgress(1, T.identity);
      await delay(T.identity);
      if (!currentRun(id)) return;

      setStep(2);
      animateProtocolProgress(2, T.session);
      await delay(Math.round(T.session * 0.48));
      if (!currentRun(id)) return;
      appendLog("STATE_LAYER / OK");
      await delay(T.session - Math.round(T.session * 0.48));
      if (!currentRun(id)) return;

      setStep(3);
      animateProtocolProgress(3, T.workspaceLead + T.voice[1]);
      await delay(T.workspaceLead);
      if (!currentRun(id)) return;
      await speak("startup-2", T.voice[1]);
      if (!currentRun(id)) return;

      setStep(4);
      animateProtocolProgress(4, T.welcomeLead + Math.max(T.voice[2], PULL_MS));
      showFacePreview();
      const voice = speak("startup-3", T.voice[2]);
      await delay(T.welcomeLead);
      if (!currentRun(id)) return;
      await revealToPod();
      await voice;
      if (!currentRun(id)) return;
      await delay(120);
      await handoff();
    } catch {
      if (currentRun(id)) finalState();
    }
  }

  function resetMedia() {
    faceVideo.pause();
    pullVideo.pause();
    // 只在失败后重试加载；正常视频重播时继续复用当前资源。
    if (!disposed && faceVideo.error) faceVideo.load();
    if (!disposed && pullVideo.error) pullVideo.load();
    faceVideo.loop = false;
    try { faceVideo.currentTime = 0; } catch {}
    try { pullVideo.currentTime = 0; } catch {}
    face.hidden = true;
    pull.hidden = true;
    bridge.hidden = true;
    settle.hidden = true;
    face.style.cssText = "opacity:0";
    pull.style.cssText = "opacity:0";
    welcome.style.opacity = "0";
    startup.style.opacity = "1";
    figure.style.opacity = "";
    figure.style.filter = "";
  }

  function start() {
    if (disposed) return;
    if (window.stepVoice) window.stepVoice.stop();
    runId += 1;
    clearTimers();
    cancelAnimations();
    cancelAnimationFrame(revealRaf);
    running = false;
    startedAt = performance.now();
    finishedAt = 0;
    handoffStarted = false;
    handoffAt = 0;
    postShift = 0;
    postWelcomeAt = 0;
    currentStep = -1;
    granted = false;
    grantButton.classList.remove("is-granted");
    grantButton.querySelector("span").textContent = "授予访问权限";
    grantButton.querySelector("small").textContent = "GRANT ACCESS";
    milestones = [];
    voiceAt = {};
    grantResolver = null;
    usePull = Boolean(PULL) && !reduced;
    pullFailure = new Promise((resolve) => { pullFailResolver = resolve; });
    resetMedia();

    const beforeFinal = T.boot + T.scan + T.authorize + T.voice[0] + T.identity + T.session + T.workspaceLead + T.voice[1];
    T.pullAt = beforeFinal + T.welcomeLead;
    T.welcomeIn[0] = T.pullAt + Math.max(T.voice[2], PULL_MS) + HANDOFF_GLOW;
    T.workbenchIn[0] = T.welcomeIn[0] + T.welcomeHold + 520;
    T.end = T.workbenchIn[0] + T.workbench + 520;

    root.classList.add("is-starting");
    workbench.inert = true;
    startup.hidden = false;
    startup.dataset.phase = "boot";
    startup.classList.remove("is-scanning", "is-glitching");
    for (const animation of startup.getAnimations({ subtree: true })) {
      if (["draw-sigil", "sigil-dot", "mark-rule"].includes(animation.animationName)) animation.currentTime = 0;
    }
    document.getElementById("stage").classList.add("stage--unlit");
    stage.setReveal(0);

    if (reduced) {
      finalState();
      return;
    }

    running = true;
    clockTimer = setInterval(() => { if (running) clock.textContent = stamp(); }, 250);
    void run(runId);
  }

  function finalState(restoreFocus = false) {
    if (disposed && !running) return;
    const focusInside = startup.contains(document.activeElement) || document.activeElement === document.body;
    const firstFinish = !finishedAt;
    running = false;
    runId += 1;
    finishedAt = performance.now();
    if (firstFinish) mark("finished");
    clearTimers();
    cancelAnimations();
    cancelAnimationFrame(revealRaf);
    if (pullFailResolver) pullFailResolver();
    if (window.stepVoice) window.stepVoice.stop();
    Sfx.dispose();
    faceVideo.pause();
    pullVideo.pause();
    startup.hidden = true;
    root.classList.remove("is-starting");
    workbench.inert = false;
    stage.setReveal(1);
    stage.ignite();
    stage.ready();
    if (restoreFocus && focusInside) {
      if (host && host.focusReplay) host.focusReplay();
      else if (replay) replay.focus({ preventScroll: true });
    }
  }

  function dispose() {
    if (disposed) return;
    finalState(false);
    disposed = true;
    events.abort();
    resetMedia();
    Sfx.dispose();
  }

  skip.addEventListener("click", () => finalState(true), { signal: events.signal });
  grantButton.addEventListener("click", grantAccess, { signal: events.signal });
  replay.addEventListener("click", () => {
    start();
    if (running) skip.focus({ preventScroll: true });
  }, { signal: events.signal });

  faceVideo.addEventListener("loadeddata", () => {
    if (!running || currentStep !== 4) return;
    faceVideo.hidden = false;
    faceOpen.hidden = true;
    faceClosed.hidden = true;
    faceVideo.loop = true;
    faceVideo.play().catch(() => {});
  }, { signal: events.signal });

  faceVideo.addEventListener("error", () => {
    if (!running) return;
    faceVideo.hidden = true;
    faceOpen.hidden = false;
    faceClosed.hidden = true;
  }, { signal: events.signal });

  pullVideo.addEventListener("error", () => {
    if (pullFailResolver) pullFailResolver();
    if (running && usePull && !handoffStarted) usePull = false;
  }, { signal: events.signal });

  addEventListener("keydown", (event) => {
    if (!running) return;
    if (event.key === "Escape") {
      event.preventDefault();
      finalState(true);
      return;
    }
    if (currentStep !== 0 || (event.key !== "Enter" && event.key !== " ")) return;
    if (event.target instanceof Element && event.target.closest("input, textarea")) return;
    event.preventDefault();
    Sfx.ensure();
    grantAccess();
  }, { signal: events.signal });

  addEventListener("stepcode:meta", () => {
    if (!running || !usePull || pull.hidden || !pullMoveAnim || !PULL) return;
    const home = pullHome();
    const matrix = new DOMMatrixReadOnly(getComputedStyle(pull).transform);
    const current = `translate(${matrix.m41}px, ${matrix.m42}px) scale(${matrix.m11}, ${matrix.m22})`;
    const remaining = Math.max(60, PULL_MS - (elapsed() - T.pullAt));
    pullMoveAnim.cancel();
    pullMoveAnim = animate(pull, [
      { transform: current },
      { transform: `translate(${home.left}px, ${home.top}px) scale(1)` },
    ], { duration: remaining, easing: "linear" });
  }, { signal: events.signal });

  addEventListener("resize", () => {
    if (!running) return;
    const id = runId;
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { if (currentRun(id)) start(); }, 250);
  }, { signal: events.signal });

  if (PULL) {
    pullVideo.src = `assets/${PULL.name}.webm`;
    pullVideo.playbackRate = RATE;
  }

  window.stepStartup = {
    start,
    finalState,
    T,
    STILL_FACE,
    CROSSFADE,
    FADE: CROSSFADE,
    FACE_TAIL: 60,
    HANDOFF,
    WAKE_HOLD_FRAME: 42,
    WAKE_FPS,
    WAKE_HOLD_TIME: 42 / WAKE_FPS,
    CLOSED_FRAME: 48,
    CLOSED_TIME: 48 / WAKE_FPS,
    get startedAt() { return startedAt; },
    get running() { return running; },
    get runId() { return runId; },
    get usePull() { return usePull; },
    get handoffStarted() { return handoffStarted; },
    get handoffAt() { return handoffAt; },
    get finishedAt() { return finishedAt; },
    get postShift() { return postShift; },
    get welcomeAt() { return postWelcomeAt; },
    get wakeFailedMid() { return false; },
    get protocolStep() { return currentStep; },
    get authorized() { return granted; },
    get committed() { return handoffStarted; },
    get milestones() { return milestones; },
    get voiceAt() { return voiceAt; },
    dispose,
  };

  start();
})();
