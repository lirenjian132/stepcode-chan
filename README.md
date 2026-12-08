# StepCode 娘 · 启动动画与背景板

给 StepCode 做一套「开机仪式 + 常驻角色背景」的个人项目。全部当前资产在 `step-chan-v2/`；`step-chan-concept/` 是已废弃的旧方向，只留档，不使用。

## 运行原型

```bash
cd "/Users/lirenjian/Desktop/step code/开发/背景BGM"
python3 -m http.server 8765 --bind 127.0.0.1
```

然后打开 <http://127.0.0.1:8765/step-chan-v2/panel/index.html>。开机、完成、出错各有一条短配音；浏览器拒绝自动播放时静默跳过，不影响动画和状态反馈。

## 接进 StepCode

先退出 StepCode，再运行：

```bash
"/Users/lirenjian/Desktop/step code/开发/背景BGM/step-chan-v2/integration/bin/stepchan"
```

或双击 `step-chan-v2/dist/StepCode 娘.app`。启动器会一直守到 StepCode 退出；带注入启动时，启动器先退出会让 StepCode 跟着退出。任何注入失败都退回普通模式，StepCode 照常可用。

项目搬家后，重新生成 App（里面的入口是绝对路径）：

```bash
/usr/bin/python3 -B "/Users/lirenjian/Desktop/step code/开发/背景BGM/step-chan-v2/integration/tools/make_app.py"
```

## 目录

| 路径 | 内容 |
|---|---|
| `AGENTS.md` | 项目规则、目录契约、红线、完成定义 |
| `step-chan-v2/panel/` | 独立原型与整套验证 |
| `step-chan-v2/audio/` | 开机、完成、出错三条正式配音与盲听样本 |
| `step-chan-v2/integration/` | 启动器、注入脚本、宿主替身与验收脚本 |
| `step-chan-v2/dist/StepCode 娘.app` | 可双击的启动入口 |
| `step-chan-v2/compare/` | 给人看的对照录屏与证据静帧 |
| `step-chan-concept/` | 已废弃的旧方向，只留档 |

## 边界

- 个人非商业概念，不修改 StepCode 本体，不代表官方功能。
- 角色素材权利见 `step-chan-v2/reference/ATTRIBUTION.md`。
