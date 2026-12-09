# StepCode 娘 · 深色技术档案与全息角色舱 项目规则

## 项目定位

- 目标：给 StepCode 做一套「访问协议开机仪式 + 常驻全息角色背景板」，个人非商业使用，不代表官方功能。
- 视觉方向：深色技术档案。近黑档案底板、冰蓝遥测、橙色授权强调，角色常驻全息舱；启动时按五步访问协议逐步揭开档案与角色。
- 接入方式：不改 StepCode 本体。`step-chan-v2/integration/` 的外置启动器带调试管道起 StepCode，把同一份背景板注进主页面；对话列左靠并变窄，角色占据右侧空带。启动器或注入脚本出错都退回普通模式，StepCode 必须照常可用。
- 角色：社区 @甶丶 版 StepFun娘科技侧大形态，CC BY-NC-SA 4.0，仅限个人非商业使用，权利说明见 `step-chan-v2/reference/ATTRIBUTION.md`。
- 声音：外部 `stepVoice` 契约仍只暴露 `startup` / `done` / `error`；内部开机按顺序播放 `startup-sequence/startup-1/2/3` 三句，`startup-1/2/3` 的对外读数统一映射为 `startup`，`done` / `error` 不变，无 BGM。`audio/manifest.json` 记录六条 Audio 的台词与生成参数。

## 目录与数据契约

- `step-chan-v2/`：全部当前资产。
  - `reference/original.png`：@甶丶 原图（1344×1792），角色事实源。
  - `character/front.png`：定稿立绘，在原图上只改两处（手机 → 触控笔、删掉像素鸭），其余像素未动；`character/edits/` 保存两处局部改图，`edit_character.py compose` 用它们重新合成。
  - `character/refs/`：Vidu 绿幕参考图（全身 2:3、半身 1:1、面部睁眼 / 闭眼 1:1）；`character/face-closeup.png`、`face-closed.png` 是静态兜底素材来源。
  - `video/PROMPT-PACK.md`：Vidu 提示词包（idle / wake / pushin / think / done / error）；`video/prompts.py` 把它抽成 `video/prompts/*.txt`，改提示词只改 PROMPT-PACK 再重跑。
  - `video/clips/`：Vidu 成片原件（带水印的 HEVC），只读留存；废片改名归档，毛病记在 PROMPT-PACK 的约束里。
  - `video/make_alpha.py`：绿幕抠像，输出带透明通道的 WebM 与元数据；支持 `--reverse`、`--bbox-frame -1`、`--closeup-face`、`--loop-pingpong`、`--loop-cut`、`--loop-blend`，循环做法只能给一种。
  - `video/check_clip.py`：状态片接入前体检，查硬切、人物配准与镜头漂移；截取片段用 `--start` / `--duration`。配准结果也是写 `--face` 的依据。
  - `panel/`：独立原型（`index.html` + `panel.css/js` + `startup.css/js` + `assets/`）与验证入口。验证拆为 `verify.py` + `verify_core.py` / `verify_assets.py` / `verify_protocol.py` / `verify_state.py` / `verify_audio.py` / `verify_integration.py`。
  - `audio/`：六条 Audio 的正式文件与参数。`manifest.json` 记录 `startup`、`startup-1`、`startup-2`、`startup-3`、`done`、`error`；内部开机使用 `startup-sequence/` 三句，`done.wav` / `error.wav` 不变；`samples/` 是盲听样本。原型从 `../audio/` 读，注入时由 `board.py` 转成素材服务的绝对地址。
  - `panel/assets/{idle,wake,pull,think,done,error}.{webm,json,meta.js}`：角色视频与元数据。`idle` / `think` 是正反放循环，`wake` 是面部特写，`pull` 是角色揭幕媒体，`think` / `done` / `error` 是状态片；面板只引用当前启用的视频与元数据，其余素材不进入页面。
  - `direction/`：视觉方向板与生成脚本，只作参考，不进面板。
  - `compare/`：对照录屏与证据静帧，只作查看，不进面板、不被验证读取。
  - `integration/`：接入 StepCode 的部分。
    - `stepchan/launcher.py`：启动器入口（`/usr/bin/python3 -B -m integration.stepchan.launcher`，或 `integration/bin/stepchan`）。
    - `stepchan/cdp.py`：调试管道客户端 `PipeBrowser`（子进程 fd 3 读、fd 4 写，按 NUL 分帧并跨读取拼帧）。
    - `stepchan/board.py`：把 `panel/` 源码、`embed/` 和配置拼成注入脚本；`embed/board.js` 里 `__STEPCHAN_CONF__` 必须恰好出现一次，注释里也不能写。
    - `stepchan/assets.py`：只绑 127.0.0.1 的素材服务，带 CORS 和单段 Range，视频必须可寻址。
    - `stepchan/state_watcher.py`：轮询会话日志目录，只认 `step.turn` 的 start / end，向外只报状态名。
    - `embed/board.js`、`embed/board.css`、`embed/layout.js`：页面引导脚本、接入样式与布局公式；布局公式是纯函数，Node 里也能跑。
    - `bin/stepchan`：命令行入口；`tools/make_app.py`：生成可双击的 `dist/StepCode 娘.app`，里面写死项目绝对路径，搬家后重新生成。
    - `tests/`：单元测试（`test_*.py`）与宿主替身、真机端到端验收脚本。
- `step-chan-concept/`：封存目录，不引用其中任何设定或素材。
- 角色改动只改 `character/front.png` 的上游（`edit_character.py`），其余素材都由它派生。
- 注入脚本和宿主之间的契约：
  - 页面侧 `window.__stepChan`：`ready`、`error`（挂载失败原因以 `mount:` 开头）、`health()`、`shutdown(reason)`。宿主适配 `window.stepHost`：`stateRoot`、`workbench` / `workbenchChildren` / `workbenchRect`、`focusReplay`、`onWorkbenchIn`。没有 `stepHost` 时原型独立运行；`stepStage.dispose()` / `stepStartup.dispose()` 必须停掉帧回调、监听、定时器和媒体。
  - 页面侧 `window.stepVoice`：`play(name)` / `stop()` / `dispose()`；公开状态 `current` / `lastPlayed` / `lastResult` 是只读 getter。内部可播放六条 Audio，但对外名称统一为 `startup` / `done` / `error`。注入配置 `window.StepChanVoice` 给出绝对 `base`，拆背景板时删除；自动播放被拒或素材失败时静默，不产生未处理拒绝，跳过、重播、终态和拆除都停声。
  - 压在宿主身上的只有四样，拆背景板时每样都要还回去：黑幕（`html[data-stepchan-cover]`）、`#root` 的 `inert` 与 `is-starting`、强制的深色主题、布局变量和内联边距。
- 面板靠 `index.html` 里的 `<script src="assets/*.meta.js">` 进入视频模式：`idle` / `wake` / `pull` 管常驻角色与启动揭幕，`think` / `done` / `error` 管状态片。删掉某条状态片元数据后，该状态只保留代码层反馈；视频加载失败时页面自动走对应回落。

## 当前架构与技术栈

- 静态 HTML/CSS/JS，无构建、无依赖，可直接双击 `panel/index.html` 打开；元数据因此用 `<script>` 引入而不是 fetch。
- 视觉层：近黑档案底板、细网格、冰蓝遥测、橙色授权强调、全息角色舱；角色媒体、全息标签、侧轨、扫描线与水印分区布局，任何装饰不得压住 Vidu 水印。
- 生图：MiniMax H3 Image，经本机 gpt-load 的 `minimax-image` 组，固定 `http://127.0.0.1:3001`；请求显式关闭系统代理（`proxies={"http": None, "https": None}`）。凭据只写路径，不写值。
- 视频：Vidu Q4 预览版图生视频（5 秒 / 24fps / HEVC），图生视频页是 `https://www.vidu.cn/create/img2video`。状态片只能用 Q4；Q3 不保留绿幕并会烧字幕、带音轨。提示词稳定性、免费额度与审核约束见 `video/PROMPT-PACK.md`，不要凭页面初始按钮文字判断是否免费。
- 抠像：`video/make_alpha.py` 按「绿度 = G − max(R, B)」判键，阈值按每条片子自动定；整帧保留不裁切，水印留在画面里。包围盒按连通块取，水印区不能算进人物。
- 状态层（`panel/panel.js`）：
  - 对外接口是 `window.stepStage.setState(name)`（`idle` / `think` / `done` / `error`）和 `stepcode:state` 事件；状态写在 `<html data-state>`，状态灯、演示按钮 `aria-pressed`、全息舱遥测与脚底闪光同步。
  - 状态片按面部锚点对位，画面走画布：视频元素只解码、不直接显示；每个帧回调先清空再画，seek 期间不画，显示前清空旧帧，淡出途中点回来不清画布。
  - 状态层是「加」在常驻角色上的，不是盖上去：常驻角色不透明度 = 1 − 已画出画面且未隐藏的各层不透明度之和。淡化时份额由同批、同时长、同缓动的合成器动画带动，主线程卡住也不能亮暗跳变。
  - 淡入从画出这一回第一帧才开始；首帧迟迟不来按帧回调数超时处理。两条状态片直接切换时，旧层等新层第一帧后同批交叉淡化，待机片不插入；空层不建淡出。
  - `think` 是持续状态，有片子则按 `meta.loop` 循环，无片子只留代码层反馈，保持到外部改状态；`done` / `error` 是一次性反应，播完前 0.2 秒开始收尾，淡出走完才回待机，无素材或中途失败时从进入状态起 2200ms 回待机。
  - 常驻视频晚到时在静态立绘上 240ms 淡入，淡完才换几何并派发 `stepcode:meta`；常驻视频失败时静态立绘接替并换回静态几何，状态片按新几何重新对位。减少动态效果下不建状态片、不闪光。
- 五步访问协议（`panel/startup.js`）：
  - BOOT / SCAN 之后依次进入：需要访问许可 → 身份确认 → 会话初始化 → 工作区就绪 → 欢迎访问 StepCode / 角色揭幕 / 交棒。
  - 授权可点击按钮或按 Enter / Space，2.2 秒自动授予；重复输入只记录一次。未授权时停在第 1 步，不提前推进。
  - 语音是步骤门控：`startup-1` / `startup-2` 结束才进入下一步，`startup-3` 可与角色揭幕并行，但交棒必须等第三句结束。
  - `wake` 缺失或加载失败时回静态睁眼图；重播复位授权、里程碑与运行世代；失败后的媒体在重播时重新加载。
  - 交棒柔光随动画完整淡出，不在半路隐藏；揭幕媒体缺失或中途失败时安全揭幕并自然结束。
  - 系统「减少动态效果」下 `start()` 直接保持终态，重播按钮也一样。
- 启动层可访问性：`aria-hidden` 只加在装饰层；跳过按钮可聚焦，协议日志是 live region；启动期间工作台 `inert`。Escape 跳过，回车 / 空格在授权步授予权限；输入框内按键不跳过。重播把焦点移到跳过按钮，跳过后焦点回到重播按钮。
- 浏览器自动化：ZCode browser-use 的 Chrome 扩展后端；需要用户自己的 Chrome 运行并安装 ZCode Browser Bridge 扩展。下载导航会废掉标签页，下载单独开一次性页；签名地址只留内存，不写文件。不得刷新或重置用户正在使用的 Vidu 标签页。
- 验证：Playwright 驱动本机 Chrome（`channel="chrome"`），入口在 `panel/verify.py`，公共探针、静态预检与补丁工具在 `panel/verify_core.py`。
- 接入 StepCode（外置启动器 + 管道调试 + 注入；不改应用包）：
  - 带注入启动时，启动器一退出 StepCode 就跟着退出；注入异常只记日志并守到 StepCode 自己退出。Ctrl+C / 终止信号要 5 秒内连发两次才让启动器退出，SIGHUP 不算。
  - 退出码：0 正常、1 出错、2 找不到 StepCode、3 StepCode 已在运行；普通启动（`--no-inject`）不带管道并立刻返回。
  - 不重载宿主页面；新文档脚本只对注册后开始的文档生效，当前文档缺脚本时补执行一次并按节拍重试。放弃注入时先让页面脚本收摊，再撤回注册，最后停素材服务。
  - 两道看门狗都按墙钟计时：黑幕 20 秒不撤、开机动画 45 秒不结束，由页面自检和启动器分别拆掉背景板；窗口不可见也算。
  - 日志在 `~/Library/Logs/StepChan/launcher.log`；页面地址和令牌脱敏后才写，不记 targetInfo。启动时设 `STEPCODE_DESKTOP_SHELL_ENV=1`。
  - 这台机器上的 StepCode 主区是 `div.app` → `aside.sidebar` + `main.main` → `header.session-header` + `#stream` + `.composer-zone`，挂载点 `#root`，窗口名「Step Code」。接入样式把宿主底色改透明，对话列后垫纱保证可读性；宿主内边距只量不写进我们的边距。

## 允许与禁止

- 允许：在 `step-chan-v2/` 内新增或修改素材与脚本；项目文档按任务范围修改。
- 禁止：直接 `rm`（一律 `trash`）；把密钥写进文件、日志或文档；去除、遮盖或裁掉 Vidu 免费档成片上的「Vidu AI 生成」标识；把角色素材用于商业或官方发布；改动 `step-chan-concept/`。
- 标识是合规限制。《人工智能生成合成内容标识办法》禁止恶意删除、隐匿 AI 生成内容标识；Vidu 标识也区分免费与付费档。现阶段个人自用先带着标识，不主动推去标识方案，也不为此花钱。拿到不带标识的素材后，不再为标识做布局迁就。
- 素材带标识期间：抠像阈值不得把它抠没；角色画面右下角始终是水印位置，页面元素不要放到那里，署名在左下角，跳过按钮在右上角。
- 禁止刷新或重置用户正在使用的浏览器标签页；只读自己提交任务的 DOM，不碰用户自己的任务。
- 需要先问：覆盖或删除已有素材；改 gpt-load 配置；安装或升级依赖；花积分生成视频；把 `dist/StepCode 娘.app` 装进 `/Applications` 或程序坞；改动 StepCode 应用包。
- StepCode 是用户正在用的真实工具：运行时不要用启动器再起它；端到端脚本开跑前先查单实例，起之前告诉用户它会弹到前面。不往用户会话发消息，状态只用合成日志驱动；不读 `~/.stepcode/` 下的凭据文件。真机截图只留在 `panel/work/`，汇报只描述版面，不复述会话内容。

## 验证与完成定义

- 面板验证：在项目根目录起 `python3 -m http.server 8765`，再在 `panel/` 下跑 `python3 verify.py`。默认不带参数是九组并集；新增检查组必须注册进默认分支。任一项失败或脚本异常都以非零状态退出，截图与取证只落 `panel/work/`。
- 九组范围：
  - `preflight`：默认组注册、Python / JavaScript 语法、悬空名字、反面对照补丁锚点、board 构建与 DOM / API / 五步文案契约。
  - `assets`：六条视频、元数据、静态角色与背景齐全；画幅、帧数、时长一致；每帧保留水印；alpha 与人物包围盒有效；循环接缝整幅 + 12×8 分区、`loopMode`、pingpong 镜像结构与折返稳定性。
  - `protocol`：五步顺序、授权窗口、重复授权、语音门控、欢迎与交棒里程碑、终态、黑幕 / inert 生命周期、跳过 / 重播 / 世代复位、键盘与焦点，以及协议反面对照。
  - `motion`：启动运动单调、合成器出帧无黑屏或透明间隙、无意外硬切、字标与协议文案像素、工作台七个子块显影、故障揭幕、真实出帧交叉淡化与量具自检。
  - `holo_pod_layout`：三档视口（1440×900 / 1024×768 / 390×844）无溢出，角色舱与真实媒体内容完整在视口内，不压工作台，水印与署名不互相遮挡，全息装饰不遮水印，常驻视频在播，舞台指针穿透；390px 下角色舱退让到工作台下方并隐藏侧轨。
  - `states`：默认 idle、无效状态名、think 循环、done / error 播到 ended 才收尾、连续切换无残留、常驻让位份额互补、直接切换旧层让路、首帧守卫、首帧前失败、交叉淡化中点像素与反面对照。
  - `audio`：六条 Audio 在 `file://` 与 http(s) 下正确预加载；内部开机按 `startup-1/2/3` 顺序触发且对外映射为 `startup`；done / error 状态触发、自然 ended、自动播放拒绝、快速切换停声、跳过 / 重播 / 拆除停声、缺视觉素材仍尝试配音。
  - `resilience_a11y`：`file://` 直接打开、减少动态效果静态终态、常驻视频缺失、wake / pull 缺失、揭幕媒体中途错误、键盘与焦点、隐藏看门狗源码契约、控制台 0 错误、失败后可交互、跳过按钮与协议日志可访问性，以及对应反面对照。
  - `integration_contract`：board 构建、注入切片、六份元数据 schema、无相对素材地址、CSS 作用域、`__STEPCHAN_CONF__` 恰好一次、`stepStage` / `stepStartup` / `stepVoice` / `__stepChan` API 齐全、teardown 归还黑幕 / inert / 主题 / 布局并停帧停监听停媒体。
- 命令行实际范围：
  - `python3 verify.py`：`preflight` + 其余八组，共九组。
  - `python3 verify.py --startup`：先跑 `preflight`，再跑 `protocol` + `motion` + `resilience_a11y` 的启动子集；不含 `assets`、`holo_pod_layout`、`states`、`audio`、完整 `resilience_a11y` 和 `integration_contract`。
  - `python3 verify.py --audio`：先跑 `preflight`，再只跑 `audio`。
  - `python3 verify.py --late`：先跑 `preflight`，再只跑授权与晚到事件的最小子集。
  - `python3 verify.py --preflight`：只跑静态预检与 board 构建。
  - `python3 verify.py --list`：先跑 `preflight`，再列九组与静态断言点 / 反面对照数量。
- 接入部分验证：`/usr/bin/python3 -B -m unittest discover -s integration/tests -t .`；加 `STEPCHAN_TEST_CHROME=1` 才多跑真 Chrome 管道用例。宿主替身用 `host_snapshot.py` / `hostshot.py` / `hostcheck.py`，真机端到端用 `e2e_stepcode.py main|failopen|first`；临时产物只放 `integration/tests/.work/` 或 `panel/work/`，清理走 `trash`。
- 反面对照：补丁必须命中真实源码，静态预检先查目标出现次数与正则锚点；锚点要带目标函数独有上下文，避免落到同名代码。每条对照必须证明只有它声称的判据失败，其余子条件仍成立；不能顺带改坏返回值、后续动画或终态。断言名字必须和实际量法一致，只读 `currentTime` 不叫像素证据。
- 画面类改动必须有像素证据：每条画面断言都要有不依赖 DOM 的依据，并配反面对照。和素材比对时分别看不透明区、半透明边缘、全透明处；只比不透明区会放过边缘叠实和透明处残影。交付前自己录一遍屏逐帧看，子 agent 的「已看图」不能当证据。
- 写验证脚本的时序要求：过渡态按事件等待，不按固定时刻取样；同一时间窗的两次取样之间不夹截图，每次取样前先等两帧。用 rAF 回调时间戳、动画解析后的 `startTime` / `currentTime`，不用注入时刻或回调里的 `performance.now()` 冒充帧时刻。读产品帧末写入的值时用 `MessageChannel` 续排；量合成器出帧用 CDP `Page.startScreencast`，按时间戳排序并核对出帧尺寸。要造主线程来不及，在页面自己的帧回调前每帧忙等 22ms。暂停状态层淡化时，常驻份额动画必须在同一任务里一起暂停、一起拨。短效果要定住页面再拨动画截图，不按帧追。录屏先量页面缩放与偏移，按真实 PTS 对齐，关键帧尖峰先用无损截图复核。
- 改到视频接入时手动确认三件事：`file://` 直接打开能播；系统「减少动态效果」下退回静态图；视频加载失败时静态图恢复。
- 素材验证：生成后必须看图或连续帧，抠完放到深色底上看边缘、发梢、水印。状态片接入前跑 `python3 video/check_clip.py clips/<片子>-raw.mp4`；不合格就归档，不抠像、不靠后期反向缩放救。循环素材接入前量整幅与分区接缝，pingpong 另外量镜像结构与折返；顺不顺眼由人看。
- 设计审计：改 HTML 原型要加载 `design` 技能并跑审计脚本；本页是常驻背景板，`deckPaging` / `deckPrint` 不适用，字号和对比度问题要修。
- 完成前清理：临时截图、测试服务、`/tmp` 中间文件一律走 `trash`，不留后台占用。
- 交付必须说明：改了什么、为什么、风险。
