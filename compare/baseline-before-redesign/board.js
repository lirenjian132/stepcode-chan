/* StepCode 娘 · 注入到 StepCode 页面里的引导脚本（文档开始时执行）。
   stepchan/board.py 把下面那处配置占位换成一份配置：素材地址、拼好的样式和页面片段、原型的两个脚本、元数据、布局公式。
   做的事：文档一开始先铺一层黑幕（宿主自己的首帧、加载卡片不露出来）→ 等宿主的 #root 出现 → 置深色主题、挂样式和背景板、
   按布局公式摆好角色 → 依次跑 panel.js、startup.js → 守住主题、维护布局。
   任何一步出错都把背景板连同黑幕一起拆掉，让 StepCode 保持原样——页面这边失败也必须是「退回普通模式」。 */
(() => {
  "use strict";
  const CONF = __STEPCHAN_CONF__;

  const doc = document;
  // 只挂主框架、只挂 StepCode 自己的页面（预览网页、内嵌框架不碰）
  if (window.top !== window) return;
  if (location.hostname !== CONF.host) return;
  if (window.__stepChan) return;

  let html = doc.documentElement;

  const state = (window.__stepChan = {
    version: CONF.version,
    ready: false,
    error: null,
    mountedAt: 0,
    layout: null,
    themeResets: 0,
    runtimeErrors: [],
    shutdown: (reason) => teardown(reason),
    // 启动器的看门狗定期读它：动画层迟迟不放、或者黑幕一直没撤，由启动器从外面拆背景板
    health: () => {
      const startup = window.stepStartup;
      return {
        cover: Boolean(html && html.hasAttribute("data-stepchan-cover")),
        ready: state.ready,
        starting: Boolean(html && html.classList.contains("is-starting")),
        running: Boolean(startup && startup.running),
        since: (startup && startup.startedAt) || 0,
        visible: doc.visibilityState === "visible",
      };
    },
  });

  // 人物脚底离窗口底边再多留的高度（像素）：脚下最低一级台阶的前缘落在脚底那条线上、踢面在它下面，
  // 脚贴着底边的话整块台面都在窗口外面
  const STEP_ROOM = 8;

  let coverStyle = null;
  let guardTimer = 0; // 页面里的看门狗（文件后段）
  let holder = null;
  let scrim = null;
  let styleEl = null;
  let htmlObserver = null;
  let pollTimer = 0;
  let frame = 0;
  let resizeObserver = null;
  let watched = null;
  let mounting = false;
  // 挂载时宿主的主题，和宿主自己最近一次写上的主题：拆背景板时按后者还回去（挂载之后宿主可能又改过，只是被按了回去）
  let themeBefore;
  let themeWanted;
  let wasStarting = false;
  let settled = true; // 这一轮开机动画的工作台已经入场：此后阶梯不再铺满，让出对话列那一块

  // 经典脚本抛出的异常不会传到 appendChild 的调用方，只派发 error 事件：挂载期间记下来，挂完再判。
  // 这是全窗口的监听，宿主自己的错误也会进来；只留最近 30 条，够诊断用
  function recordError(text) {
    state.runtimeErrors.push(String(text).slice(0, 300));
    if (state.runtimeErrors.length > 30) state.runtimeErrors.splice(0, state.runtimeErrors.length - 30);
  }
  const pageEvents = new AbortController(); // 挂在 window 上的监听都归它管，拆背景板时一次摘干净
  window.addEventListener("error", (event) => {
    const text = (event && (event.message || (event.error && event.error.message))) || "error";
    recordError(text);
    if (mounting) state.error = "runtime error while mounting: " + text;
  }, { capture: true, signal: pageEvents.signal });
  // 没接住的 Promise 拒绝只记录：分不清是不是原型脚本的，不拿它判挂载失败
  window.addEventListener("unhandledrejection", (event) => {
    const reason = event && event.reason;
    recordError("unhandled rejection: " + ((reason && (reason.message || reason)) || "?"));
  }, { capture: true, signal: pageEvents.signal });

  /* ---------- 黑幕：文档一开始就铺上；挂上背景板（舞台自带黑幕）或任何一条失败路径都当场撤掉 ---------- */

  function layCover() {
    if (!html || coverStyle) return;
    html.dataset.stepchanCover = "";
    coverStyle = doc.createElement("style");
    coverStyle.id = "stepchan-cover-style";
    coverStyle.textContent = "html[data-stepchan-cover],html[data-stepchan-cover] body{background:#04050a !important}";
    (doc.head || html).appendChild(coverStyle);
  }

  function dropCover() {
    if (html && html.hasAttribute("data-stepchan-cover")) delete html.dataset.stepchanCover;
    if (coverStyle) coverStyle.remove();
    coverStyle = null;
  }

  if (html) layCover();
  else {
    // 文档元素还没建出来：等它出现的第一刻再铺，不会晚于宿主自己的任何内容
    const wait = new MutationObserver(() => {
      html = doc.documentElement;
      if (!html) return;
      wait.disconnect();
      layCover();
    });
    wait.observe(doc, { childList: true });
  }

  function teardown(reason) {
    state.ready = false;
    state.error = reason || state.error || "teardown";
    try {
      clearInterval(guardTimer);
      if (htmlObserver) htmlObserver.disconnect();
      clearInterval(pollTimer);
      cancelAnimationFrame(frame);
      if (resizeObserver) resizeObserver.disconnect();
      resizeObserver = null;
      pageEvents.abort();
      // 原型脚本自己收摊（帧循环、定时器、窗口级监听、视频）；没收到的这里兜底：视频与配音一律暂停
      if (window.stepVoice && typeof window.stepVoice.stop === "function") window.stepVoice.stop();
      for (const audio of doc.querySelectorAll("audio")) audio.pause();
      for (const api of [window.stepStartup, window.stepStage]) {
        try {
          if (api && typeof api.dispose === "function") api.dispose();
        } catch (error) {
          state.error += " / dispose: " + (error && error.message);
        }
      }
      if (holder) {
        for (const video of holder.querySelectorAll("video")) video.pause();
        if (holder.parentNode) holder.parentNode.removeChild(holder);
      }
      if (styleEl && styleEl.parentNode) styleEl.parentNode.removeChild(styleEl);
      dropCover();
      const ui = doc.getElementById("root");
      if (ui) ui.inert = false;
      if (html) {
        delete html.dataset.stepchan;
        delete html.dataset.stepchanLayout;
        html.style.removeProperty("--stepchan-chat-w");
        html.style.removeProperty("--stepchan-gap-left");
        html.classList.remove("is-starting");
        const theme = themeWanted === undefined ? themeBefore : themeWanted;
        if (theme === undefined || theme === null) delete html.dataset.theme;
        else html.dataset.theme = theme;
      }
      delete window.stepHost;
      delete window.stepStage;
      delete window.stepStartup;
      delete window.stepVoice;
      delete window.StepChanVoice;
      // 元数据和布局公式也是我们挂到宿主页面上的全局名：拆的时候一并清掉（window.__stepChan 留着，
      // 启动器靠它读到出错原因）
      for (const name of Object.keys(CONF.metas)) delete window[name];
      delete window.StepChanLayout;
    } catch (error) {
      state.error += " / teardown: " + (error && error.message);
    }
    mounting = false;
  }

  function runScript(source, name) {
    // 和独立原型一样：经典脚本按顺序同步执行
    const script = doc.createElement("script");
    script.dataset.stepchan = name;
    script.textContent = source;
    doc.body.appendChild(script);
    script.remove();
  }

  // 布局公式是纯函数、不碰 DOM，现在就能求值（间接 eval：在全局作用域里定义 window.StepChanLayout）
  try {
    (0, eval)(CONF.layoutJs);
  } catch (error) {
    teardown("layout: " + (error && error.message));
    return;
  }
  const Layout = window.StepChanLayout;

  /* ---------- 布局：角色站在主区卡片右边的空带里，对话列左靠让位 ---------- */

  function measure() {
    const app = doc.querySelector(".app");
    const main = app ? app.querySelector("main.main") : null;
    if (main) {
      const r = main.getBoundingClientRect();
      return { built: true, chat: true, main, rect: r };
    }
    // 宿主界面还没建出来：先按默认卡片的位置摆（左侧栏 240 + 间距 6，卡片四周留 6），界面建出来时位置一样
    if (!app) {
      const w = window.innerWidth;
      const h = window.innerHeight;
      return { built: false, chat: true, main: null, rect: { left: 246, top: 6, right: w - 6, bottom: h - 6, width: w - 252, height: h - 12 } };
    }
    // 别的视图（设置页等）：主区不是这张卡片
    return { built: true, chat: false, main: null, rect: null };
  }

  // 对话列真实的左缘离卡片左缘多远（StepCode 自己在这一列外面还有内边距）：量出来的才算数；界面上还没有这一列时是 null
  function chatInset(cardLeft) {
    let left = Infinity;
    for (const selector of ["#composer", "#streamInner"]) {
      const node = doc.querySelector(selector);
      if (node) left = Math.min(left, node.getBoundingClientRect().left);
    }
    return Number.isFinite(left) ? left - cardLeft : null;
  }

  function applyLayout(force) {
    frame = 0;
    if (!holder) return;
    const found = measure();
    if (found.main !== watched) {
      if (resizeObserver) resizeObserver.disconnect();
      resizeObserver = null;
      watched = found.main;
      if (found.main) {
        resizeObserver = new ResizeObserver(() => scheduleLayout());
        resizeObserver.observe(found.main);
      }
    }
    let next;
    if (!found.chat) {
      next = { chat: false };
    } else {
      const meta = window.stepFigureMeta;
      const frame = meta && meta.frame ? meta.frame : null;
      const box = meta && meta.figure ? meta.figure : null;
      const aspect = frame ? frame.w / frame.h : 0.667;
      // 公式给出的是画面框的大小；--fig-h 是人物的高度：画面框比人物大一圈，按素材元数据里人物的包围盒反推
      const personRatio = frame && box ? (box.y1 - box.y0) / frame.h : 0.94;
      const chatMax = parseFloat(getComputedStyle(html).getPropertyValue("--composer-width")) || Layout.CHAT_MAX;
      const card = found.rect;
      // 对话列左缘离卡片左缘的总距离 = 我们写的左边距 + 宿主自己在这一列外面的内边距。后者只能量：先把布局写进去，
      // 再量对话列实际落在哪（两次都在同一次任务里，中间不出帧）。量到的内边距留作下一次的初值
      const hostPad = () => {
        const inset = chatInset(card.left);
        return inset == null ? null : Math.max(0, inset - Layout.GAP_LEFT);
      };
      const totalLeft = (pad) => Layout.GAP_LEFT + pad;
      const compute = (pad) => Layout.compute(card.width, window.innerHeight, aspect, { chatMax, gapLeft: totalLeft(pad) });
      const snapshot = (plan, pad) => {
        const rightGap = Math.max(0, window.innerWidth - card.right) + Layout.GAP_RIGHT;
        const bottomGap = Math.max(0, window.innerHeight - card.bottom);
        return {
          chat: true, built: found.build, show: plan.show, figH: plan.figH, figW: plan.figW, chatW: plan.chatW,
          personH: Math.round(plan.figH * personRatio), hostPad: Math.round(pad * 10) / 10,
          card: { left: Math.round(card.left), top: Math.round(card.top), width: Math.round(card.width), height: Math.round(card.height) },
          rightGap: Math.round(rightGap), bottomGap: Math.round(bottomGap),
          // 常驻时阶梯只从这个 x 往右画：对话列右缘再让 10，正好是纱的实心段尽头——裁掉的那条竖线藏在纱下面。
          // 放不下角色、或主区不是对话视图时铺满（那时没有对话列要避）
          stairsLeft: plan.show ? Math.round(card.left + totalLeft(pad) + plan.chatW + 10) : 0,
        };
      };
      const write = (plan, pad) => {
        delete holder.dataset.stepchanNoframe;
        const rightGap = Math.max(0, window.innerWidth - card.right) + Layout.GAP_RIGHT;
        const bottomGap = Math.max(0, window.innerHeight - card.bottom);
        holder.style.setProperty("--sc-card-left", Math.round(card.left) + "px");
        holder.style.setProperty("--sc-card-top", Math.round(card.top) + "px");
        holder.style.setProperty("--sc-card-bottom-gap", Math.round(bottomGap) + "px");
        // 纱盖到对话列右缘再多 36（渐隐带是它的最后 26）
        holder.style.setProperty("--sc-scrim-w", Math.round(totalLeft(pad) + plan.chatW + 36) + "px");
        holder.style.setProperty("--fig-h", Math.round(plan.figH * personRatio) + "px");
        holder.style.setProperty("--fig-right", Math.round(rightGap) + "px");
        // 脚底离窗口底边留出一级台阶的高度：台阶的前缘落在脚底那条线上，脚贴着底边时整块台面都在窗口外面，
        // 人物就像浮在星空上（独立原型里脚下那块发光的台面在这里看不到）
        holder.style.setProperty("--fig-bottom", Math.round(bottomGap + STEP_ROOM) + "px");
        html.style.setProperty("--stepchan-chat-w", plan.chatW + "px");
        html.style.setProperty("--stepchan-gap-left", Layout.GAP_LEFT + "px");
        html.dataset.stepchanLayout = "strip";
      };
      // 上一回量到的内边距可能量自界面还没摆完的时候：按它算到「放不下」就当没量过，重来
      let pad = state.hostPad || 0;
      let plan = compute(pad);
      if (!plan.show && pad > 0) {
        pad = 0;
        plan = compute(pad);
      }
      next = snapshot(plan, pad);
      const key = JSON.stringify(next);
      if (!force && state.layout && state.layout.key === key) {
        // 几何没变也核一下对话列实际落在哪：宿主自己改了内边距、或界面刚建出来，就按量到的重排一遍
        const measured = plan.show ? hostPad() : null;
        if (measured != null && Math.abs(measured - pad) > 0.5) {
          state.hostPad = measured;
          applyLayout(true);
        }
        return;
      }
      if (plan.show) {
        write(plan, pad);
        const measured = hostPad();
        if (measured != null && Math.abs(measured - pad) > 0.5) {
          pad = measured;
          plan = compute(pad);
          write(plan, pad);
          next = snapshot(plan, pad);
        }
        state.hostPad = pad;
      }
      next.key = JSON.stringify(next);
    }
    if (!next.chat) next.key = JSON.stringify(next);
    state.layout = next;
    const stairsLeft = next.chat ? next.stairsLeft : 0;
    holder.style.setProperty("--sc-stairs-left", stairsLeft + "px");
    if (!next.chat || !next.show) {
      // 主区不是对话视图，或窄到放不下角色：角色和署名让开，只留背景；对话列照它原来的样子
      holder.dataset.stepchanNoframe = "";
      delete html.dataset.stepchanLayout;
    }
  }

  function scheduleLayout() {
    if (frame) return;
    frame = requestAnimationFrame(() => applyLayout(false));
  }

  /* ---------- 主题：深空底图只配深色；宿主自己改回浅色就当场改回来 ---------- */

  // 观察器分不清「我们写的」和「宿主写的」：自己写的记一笔，回调里按顺序对掉，剩下的才是宿主写的。
  // 宿主在设置里把主题改成了深色时，拆背景板要还回深色，不能还挂载时的旧值。
  let ownThemeWrites = 0;
  let themeYielded = false;
  const themeForces = []; // 最近几次强制改回的时刻，用来判断宿主是不是在跟我们对着写

  function enforceTheme() {
    const now = html.dataset.theme;
    if (now === "dark" || themeYielded) return;
    themeWanted = now;
    // 宿主要是一直写回浅色（它自己也在观察 data-theme 并同步回去），两边会没完没了地互相改写、主线程被打满。
    // 5 秒内被改回 8 次以上就认输：背景板不再争，宿主的主题说了算，页面照常可用
    const at = performance.now();
    while (themeForces.length && at - themeForces[0] > 5000) themeForces.shift();
    themeForces.push(at);
    if (themeForces.length > 8) {
      themeYielded = true;
      recordError("theme: 宿主持续改回 " + now + "，背景板不再强制深色");
      return;
    }
    html.dataset.theme = "dark";
    if (htmlObserver) ownThemeWrites += 1;
    state.themeResets += 1;
  }

  /* ---------- 开机动画期间阶梯铺满；工作台入场那一刻起让出对话列那一块 ---------- */

  function syncBoot() {
    const starting = html.classList.contains("is-starting");
    if (starting && !wasStarting) settled = false;
    wasStarting = starting;
    const opening = starting && !settled;
    if (!holder || holder.hasAttribute("data-stepchan-opening") === opening) return;
    if (opening) holder.dataset.stepchanOpening = "";
    else delete holder.dataset.stepchanOpening;
  }

  /* ---------- 挂载 ---------- */

  function whenRoot(callback) {
    let el = doc.getElementById("root");
    if (el) { callback(el); return; }
    let timer = 0;
    const observer = new MutationObserver(() => {
      el = doc.getElementById("root");
      if (!el) return;
      observer.disconnect();
      clearTimeout(timer);
      callback(el);
    });
    timer = setTimeout(() => {
      observer.disconnect();
      state.error = "timeout waiting for #root";
      // 等不到宿主的界面也不能一直盖着黑幕
      dropCover();
    }, 15000);
    observer.observe(doc, { childList: true, subtree: true });
  }

  function mount(ui) {
    const body = doc.body;
    if (!body || !ui.parentNode || !html) {
      // 挂不了（宿主的界面还没完整）：不能把黑幕留在那儿让用户对着黑屏
      state.error = "mount: 宿主界面还不完整（body=" + !!body + "）";
      dropCover();
      return;
    }
    mounting = true;
    const errorsBefore = state.runtimeErrors.length;
    try {
      themeBefore = html.dataset.theme;
      themeWanted = themeBefore;
      html.dataset.stepchan = "on";
      // 宿主界面的首帧就是深色（它此刻藏在动画层后面）
      enforceTheme();
      html.classList.add("is-starting");

      styleEl = doc.createElement("style");
      styleEl.id = "stepchan-style";
      styleEl.textContent = CONF.css;
      (doc.head || html).appendChild(styleEl);

      holder = doc.createElement("div");
      holder.id = "stepchan-root";
      holder.innerHTML = CONF.html;
      // 对话列后面那层纱（接进宿主才有）：紧跟在舞台后面，和它同一层、排在它上面
      scrim = doc.createElement("div");
      scrim.className = "stepchan-scrim";
      holder.firstElementChild.after(scrim);
      body.appendChild(holder);

      for (const [name, value] of Object.entries(CONF.metas)) window[name] = value;
      applyLayout(true);

      window.stepHost = {
        stateRoot: holder,
        workbench: ui,
        workbenchChildren: () => [...doc.querySelectorAll(".app > .sidebar, .main > .session-header, .main > #stream, .main > .composer-zone")],
        workbenchRect: () => {
          const main = doc.querySelector(".app > main.main");
          return main ? main.getBoundingClientRect() : { left: 0, top: 0, right: window.innerWidth, bottom: window.innerHeight };
        },
        // 焦点留给 StepCode 自己：开机动画结束后不把焦点抢到重播按钮上
        focusReplay: () => {},
        onWorkbenchIn: () => {
          settled = true;
          syncBoot();
        },
      };

      // 黑幕交给舞台自己那一张（同一次任务里换，中间不会露出宿主的界面）
      dropCover();
      window.StepChanVoice = { base: CONF.voiceBase, enabled: Boolean(CONF.voiceBase) };
      runScript(CONF.panelJs, "panel");
      runScript(CONF.startupJs, "startup");
      if (!window.stepStage || !window.stepStartup) throw new Error("原型脚本没有暴露 stepStage / stepStartup");
      if (state.runtimeErrors.length > errorsBefore) throw new Error(state.runtimeErrors[state.runtimeErrors.length - 1]);

      // 观察器的回调是微任务，赶在下一帧绘制之前，不会闪一帧浅色
      htmlObserver = new MutationObserver((records) => {
        let hostWrote = false;
        for (const record of records) {
          if (record.attributeName !== "data-theme") continue;
          if (ownThemeWrites > 0) ownThemeWrites -= 1;
          else hostWrote = true;
        }
        if (hostWrote) themeWanted = html.dataset.theme;
        enforceTheme();
        syncBoot();
      });
      htmlObserver.observe(html, { attributes: true, attributeFilter: ["data-theme", "class"] });
      syncBoot();
      window.addEventListener("resize", scheduleLayout, { signal: pageEvents.signal });
      // 视图切换（对话 ↔ 设置页、右侧面板开合）时主区元素会被换掉：每 600ms 找一次；只改尺寸由 ResizeObserver 报
      pollTimer = setInterval(scheduleLayout, 600);

      state.mountedAt = Math.round(performance.now());
      state.ready = true;
      state.error = null;
    } catch (error) {
      teardown("mount: " + (error && (error.message || error)));
    }
    mounting = false;
  }

  /* ---------- 看门狗：不用原型的任何代码，只看文档上的事实。
     有两件事绝不能发生——黑幕一直盖着、动画层一直压着宿主的界面。
     按墙钟计时，不看窗口可不可见：动画在窗口不可见时靠保险丝照常走完；真卡住了的话，
     用户切回来面对的是黑屏，不能让他再从头空等一遍时限 ---------- */

  let coverSince = 0;
  let stuckSince = 0;
  let lastSince = -1;
  function guard() {
    if (!html) return;
    const now = performance.now();
    if (html.hasAttribute("data-stepchan-cover")) {
      // 黑幕只在挂载之前存在；「等不到宿主界面」那条路自己 15 秒放行，这里只兜它没走到的情形
      if (!coverSince) coverSince = now;
      if (now - coverSince >= 20000) teardown("watchdog: cover stuck");
      return;
    }
    coverSince = 0;
    if (!state.ready || !html.classList.contains("is-starting")) {
      stuckSince = 0;
      return;
    }
    const startup = window.stepStartup;
    const since = startup ? startup.startedAt : 0;
    if (since !== lastSince || !stuckSince) {
      lastSince = since;
      stuckSince = now;
      return;
    }
    // 正常一遍 16 秒上下，各种保险丝都算上也到不了 30 秒
    if (now - stuckSince >= 45000) teardown("watchdog: startup stuck");
  }
  guardTimer = setInterval(guard, 1000);

  whenRoot(mount);
})();
