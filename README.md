# StepCode 娘 · 深色技术档案与全息角色舱

给 StepCode 做一套「五步访问协议开机仪式 + 常驻全息角色背景板」的个人项目。全部当前资产在 `step-chan-v2/`；`step-chan-concept/` 是封存目录，不引用其中设定或素材。

## 运行原型

```bash
cd "/Users/lirenjian/Desktop/step code/开发/背景BGM"
python3 -m http.server 8765 --bind 127.0.0.1
```

打开 <http://127.0.0.1:8765/step-chan-v2/panel/index.html>。启动按 BOOT / SCAN → 需要访问许可 → 身份确认 → 会话初始化 → 工作区就绪 → 欢迎访问 / 角色揭幕 / 交棒推进；授权可点击或按 Enter / Space，2.2 秒自动授予。

## 接进 StepCode

先退出 StepCode，再运行：

```bash
"/Users/lirenjian/Desktop/step code/开发/背景BGM/step-chan-v2/integration/bin/stepchan"
```

或双击 `step-chan-v2/dist/StepCode 娘.app`。启动器会守到 StepCode 退出；带注入启动时，启动器先退出会让 StepCode 跟着退出。任何注入失败都退回普通模式，StepCode 照常可用。

项目搬家后重新生成 App：

```bash
/usr/bin/python3 -B "/Users/lirenjian/Desktop/step code/开发/背景BGM/step-chan-v2/integration/tools/make_app.py"
```

## 视觉与声音

- 视觉：深色技术档案、近黑档案底板、冰蓝遥测、橙色授权强调，角色常驻全息舱；Vidu 水印保持可见，装饰不压水印。
- 声音：外部 `stepVoice` 契约仍是 `startup` / `done` / `error`；内部开机按顺序播放 `startup-sequence/startup-1/2/3` 三句，对外读数统一映射为 `startup`，`done` / `error` 不变，无 BGM。
- `audio/manifest.json` 记录 `startup`、`startup-1`、`startup-2`、`startup-3`、`done`、`error` 六条 Audio 的台词与生成参数；浏览器拒绝自动播放时静默跳过，不影响协议、动画和状态反馈。

## 验证

在 `step-chan-v2/panel/` 下运行 `python3 verify.py`，默认执行九组：`preflight`、`assets`、`protocol`、`motion`、`holo_pod_layout`、`states`、`audio`、`resilience_a11y`、`integration_contract`。分组与 `--startup` / `--audio` / `--late` / `--preflight` / `--list` 的实际范围见 `AGENTS.md`。

## 目录

| 路径 | 内容 |
|---|---|
| `AGENTS.md` | 项目规则、目录契约、红线、验证与完成定义 |
| `step-chan-v2/panel/` | 独立原型、角色资产与拆分验证（`verify.py` + `verify_assets.py` / `verify_protocol.py` / `verify_state.py` / `verify_audio.py` / `verify_integration.py` / `verify_core.py`） |
| `step-chan-v2/audio/` | 六条 Audio、`manifest.json` 与盲听样本 |
| `step-chan-v2/integration/` | 外置启动器、注入脚本、宿主替身与验收脚本 |
| `step-chan-v2/reference/`、`character/` | 角色原图、定稿立绘、改图上游与参考图 |
| `step-chan-v2/video/` | Vidu 提示词包、原始片、抠像与状态片体检工具 |
| `step-chan-v2/direction/` | 视觉方向板与生成脚本，只作参考 |
| `step-chan-v2/compare/` | 对照录屏与证据静帧，只作查看 |
| `step-chan-v2/compare/技术档案/` | 深色技术档案版完整启动与状态切换录屏 |
| `step-chan-v2/dist/StepCode 娘.app` | 可双击的启动入口 |
| `step-chan-concept/` | 封存目录，不引用其中设定或素材 |

## 边界

- 个人非商业概念，不修改 StepCode 本体，不代表官方功能。
- 角色素材权利见 `step-chan-v2/reference/ATTRIBUTION.md`。
- Vidu 水印是 AI 生成内容标识，不去除、不遮盖、不裁出画面。
