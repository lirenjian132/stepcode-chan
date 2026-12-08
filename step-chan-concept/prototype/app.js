const app = document.querySelector("#app");
const startup = document.querySelector("#startup");
const startupClips = [...document.querySelectorAll(".startup-clip")];
const progressBar = document.querySelector("#startupProgress");
const startupCaption = document.querySelector("#startupCaption");
const statusText = document.querySelector("#statusText");
const stateBubble = document.querySelector("#stateBubble");
const soundButton = document.querySelector("#soundButton");
const replayButton = document.querySelector("#replayButton");
const skipButton = document.querySelector("#skipButton");
const stateButtons = [...document.querySelectorAll(".state-switcher button")];
const characterZone = document.querySelector(".character-zone");
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
const coarsePointer = window.matchMedia("(pointer: coarse)");

const stateInfo = {
  idle: { label: "空闲", bubble: "阶跃，开始创造。" },
  thinking: { label: "思考中", bubble: "让我想想…" },
  working: { label: "执行中", bubble: "正在构建…" },
  waiting: { label: "等你确认", bubble: "可以继续吗？" },
  done: { label: "完成", bubble: "完成啦。" },
  error: { label: "报错", bubble: "出了点问题。" },
  night: { label: "休息中", bubble: "晚安。" },
  listening: { label: "正在聆听", bubble: "我在听。" }
};

// 时间轴对齐四条镜头的实际长度：01=4.58s 02=5.08s 03=5.08s 04=3.33s
const stages = [
  { at: 0, className: "stage-0", caption: "她正在醒来…" },
  { at: 2200, className: "stage-1", caption: "阶跃核心，上线。" },
  { at: 4580, className: "stage-2", caption: "执笔，准备创造。" },
  { at: 6200, className: "stage-3", caption: "代码阶梯正在生成…" },
  { at: 9660, className: "stage-4", caption: "正在点亮工坊…" },
  { at: 11600, className: "stage-5", caption: "工作台装配中…" },
  { at: 14740, className: "stage-6", caption: "StepCode 已连接。" },
  { at: 16400, className: "stage-7", caption: "阶跃，开始创造。" }
];

let currentState = "idle";
let soundEnabled = false;
let audioContext = null;
let startupActive = false;
let startupPaused = false;
let startupElapsed = 0;
let startupStage = -1;
let lastFrame = 0;
let frameId = 0;

function setState(nextState) {
  if (!stateInfo[nextState]) return;
  currentState = nextState;
  app.dataset.state = nextState;
  statusText.textContent = stateInfo[nextState].label;
  stateBubble.textContent = stateInfo[nextState].bubble;
  stateButtons.forEach((button) => {
    const active = button.dataset.state === nextState;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  });
  if (nextState === "done" || nextState === "error" || nextState === "waiting") {
    playStateTone(nextState);
  }
}

function ensureAudio() {
  if (!audioContext) {
    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    if (AudioContextClass) audioContext = new AudioContextClass();
  }
  if (audioContext && audioContext.state === "suspended") audioContext.resume();
  return audioContext;
}

function tone(frequency, duration = 0.12, type = "sine", volume = 0.035, delay = 0) {
  if (!soundEnabled) return;
  const context = ensureAudio();
  if (!context) return;
  const start = context.currentTime + delay;
  const oscillator = context.createOscillator();
  const gain = context.createGain();
  oscillator.type = type;
  oscillator.frequency.setValueAtTime(frequency, start);
  gain.gain.setValueAtTime(0.0001, start);
  gain.gain.exponentialRampToValueAtTime(volume, start + 0.012);
  gain.gain.exponentialRampToValueAtTime(0.0001, start + duration);
  oscillator.connect(gain).connect(context.destination);
  oscillator.start(start);
  oscillator.stop(start + duration + 0.03);
}

function whoosh() {
  if (!soundEnabled) return;
  const context = ensureAudio();
  if (!context) return;
  const start = context.currentTime;
  const oscillator = context.createOscillator();
  const gain = context.createGain();
  oscillator.type = "sawtooth";
  oscillator.frequency.setValueAtTime(120, start);
  oscillator.frequency.exponentialRampToValueAtTime(760, start + 0.55);
  gain.gain.setValueAtTime(0.0001, start);
  gain.gain.exponentialRampToValueAtTime(0.018, start + 0.08);
  gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.6);
  oscillator.connect(gain).connect(context.destination);
  oscillator.start(start);
  oscillator.stop(start + 0.65);
}

function playStageSound(stage) {
  if (!soundEnabled) return;
  if (stage === 0) {
    tone(110, 0.5, "sine", 0.03);
    tone(220, 0.12, "triangle", 0.02, 0.35);
  }
  if (stage === 1) {
    whoosh();
    [330, 440, 550, 660, 770].forEach((frequency, index) => tone(frequency, 0.08, "triangle", 0.024, index * 0.1));
  }
  if (stage === 2) {
    whoosh();
    tone(880, 0.06, "square", 0.014, 0.35);
  }
  if (stage === 3) {
    [520, 620, 720, 820, 920].forEach((frequency, index) => tone(frequency, 0.08, "square", 0.016, index * 0.12));
    tone(130, 0.35, "sine", 0.03, 0.55);
  }
  if (stage === 4) {
    whoosh();
    tone(98, 0.5, "sine", 0.04);
  }
  if (stage === 5) {
    [392, 494, 587, 784].forEach((frequency, index) => tone(frequency, 0.07, "triangle", 0.02, index * 0.18));
  }
  if (stage === 6) {
    [523.25, 659.25, 783.99].forEach((frequency, index) => tone(frequency, 0.28, "sine", 0.04, index * 0.12));
  }
  if (stage === 7) {
    [523.25, 659.25, 783.99, 1046.5].forEach((frequency, index) => tone(frequency, 0.34, "sine", 0.035, index * 0.14));
  }
}

function playStateTone(state) {
  if (state === "done") [523.25, 659.25, 783.99].forEach((frequency, index) => tone(frequency, 0.16, "sine", 0.03, index * 0.1));
  if (state === "error") tone(146.83, 0.24, "sawtooth", 0.025);
  if (state === "waiting") tone(659.25, 0.12, "sine", 0.025);
}

function updateStage(stage) {
  if (stage === startupStage) return;
  startupStage = stage;
  startup.classList.remove(...stages.map((item) => item.className));
  startup.classList.add(stages[stage].className);
  startupCaption.textContent = stages[stage].caption;
  playStageSound(stage);
}

function seekStartup(milliseconds) {
  cancelAnimationFrame(frameId);
  startup.classList.remove("hidden", "leaving");
  startupElapsed = Math.max(0, Math.min(18000, milliseconds));
  startupActive = true;
  startupPaused = true;
  progressBar.style.width = `${(startupElapsed / 18000) * 100}%`;
  let nextStage = 0;
  for (let index = 0; index < stages.length; index += 1) {
    if (startupElapsed >= stages[index].at) nextStage = index;
  }
  updateStage(nextStage);
}

function finishStartup(immediate = false) {
  if (!startupActive && startup.classList.contains("hidden")) return;
  startupActive = false;
  cancelAnimationFrame(frameId);
  progressBar.style.width = "100%";
  startup.classList.add("leaving");
  setState("idle");
  const delay = immediate || reducedMotion.matches ? 0 : 220;
  window.setTimeout(() => {
    startup.classList.add("hidden");
    startup.classList.remove("leaving");
  }, delay);
}

function startStartup() {
  cancelAnimationFrame(frameId);
  startup.classList.remove("hidden", "leaving");
  startup.classList.remove(...stages.map((item) => item.className));
  startupElapsed = 0;
  startupStage = -1;
  startupPaused = document.hidden;
  startupActive = true;
  progressBar.style.width = "0%";
  if (reducedMotion.matches) {
    finishStartup(true);
    return;
  }
  // 动画 WebP 无法定位，重播时换 src 强制从头播放
  const stamp = Math.floor(performance.now());
  startupClips.forEach((clip) => {
    const base = clip.dataset.src || clip.getAttribute("src").split("?")[0];
    clip.dataset.src = base;
    clip.setAttribute("src", `${base}?t=${stamp}`);
  });
  updateStage(0);
  lastFrame = performance.now();
  frameId = requestAnimationFrame(tickStartup);
}

function tickStartup(timestamp) {
  if (!startupActive || startupPaused) return;
  startupElapsed += Math.min(64, timestamp - lastFrame);
  lastFrame = timestamp;
  progressBar.style.width = `${Math.min(100, (startupElapsed / 18000) * 100)}%`;
  let nextStage = 0;
  for (let index = 0; index < stages.length; index += 1) {
    if (startupElapsed >= stages[index].at) nextStage = index;
  }
  updateStage(nextStage);
  if (startupElapsed >= 18000) {
    finishStartup();
    return;
  }
  frameId = requestAnimationFrame(tickStartup);
}

function buildParticles() {
  const container = document.querySelector("#particles");
  const startupContainer = document.querySelector("#startupParticles");
  for (let index = 0; index < 26; index += 1) {
    const particle = document.createElement("span");
    particle.style.left = `${(index * 37 + 11) % 100}%`;
    particle.style.top = `${(index * 53 + 7) % 100}%`;
    particle.style.setProperty("--duration", `${6 + (index % 5)}s`);
    particle.style.setProperty("--delay", `${-(index % 7)}s`);
    container.appendChild(particle);
  }
  for (let index = 0; index < 30; index += 1) {
    const particle = document.createElement("span");
    particle.style.left = `${(index * 29 + 7) % 100}%`;
    particle.style.top = `${(index * 41 + 13) % 100}%`;
    particle.style.setProperty("--duration", `${3.5 + (index % 6) * 0.6}s`);
    particle.style.setProperty("--delay", `${-(index % 9) * 0.45}s`);
    particle.style.setProperty("--drift", `${(index % 2 ? 1 : -1) * (12 + index % 20)}px`);
    startupContainer.appendChild(particle);
  }
}

stateButtons.forEach((button) => {
  button.addEventListener("click", () => setState(button.dataset.state));
});

characterZone.addEventListener("pointermove", (event) => {
  if (reducedMotion.matches || coarsePointer.matches || startupActive) return;
  const rect = characterZone.getBoundingClientRect();
  const x = (event.clientX - rect.left) / rect.width - 0.5;
  const y = (event.clientY - rect.top) / rect.height - 0.5;
  characterZone.style.setProperty("--look-x", `${x * 7}px`);
  characterZone.style.setProperty("--look-y", `${y * 5}px`);
});

characterZone.addEventListener("pointerleave", () => {
  characterZone.style.setProperty("--look-x", "0px");
  characterZone.style.setProperty("--look-y", "0px");
});

characterZone.addEventListener("click", () => {
  if (startupActive || currentState !== "idle" || reducedMotion.matches) return;
  characterZone.classList.remove("greeting");
  void characterZone.offsetWidth;
  characterZone.classList.add("greeting");
  window.setTimeout(() => characterZone.classList.remove("greeting"), 950);
});

soundButton.addEventListener("click", () => {
  soundEnabled = !soundEnabled;
  soundButton.textContent = `声音：${soundEnabled ? "开" : "关"}`;
  soundButton.setAttribute("aria-pressed", String(soundEnabled));
  if (soundEnabled) tone(659.25, 0.1, "sine", 0.03);
});

replayButton.addEventListener("click", startStartup);
skipButton.addEventListener("click", () => finishStartup());

document.addEventListener("keydown", (event) => {
  if (!startupActive) return;
  if (event.key === "Escape" || event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    finishStartup();
  }
});

document.addEventListener("visibilitychange", () => {
  startupPaused = document.hidden;
  app.classList.toggle("paused", document.hidden);
  if (document.hidden) {
    cancelAnimationFrame(frameId);
  } else if (startupActive) {
    lastFrame = performance.now();
    frameId = requestAnimationFrame(tickStartup);
  }
});

reducedMotion.addEventListener("change", () => {
  if (reducedMotion.matches && startupActive) finishStartup(true);
});

window.addEventListener("beforeunload", () => {
  cancelAnimationFrame(frameId);
  if (audioContext) audioContext.close();
});

window.__stepchanPrototype = {
  setState,
  startStartup,
  seekStartup,
  finishStartup,
  getState: () => currentState,
  isStartupActive: () => startupActive
};

buildParticles();
setState("idle");
startStartup();
