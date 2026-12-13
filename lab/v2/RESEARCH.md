# transE 第二轮重设计 · 调研与实测报告

> 所有数字来自本机实跑（Win11 x64 / i7-14650HX / 32GB / RTX 5060 Laptop 8GB / DPR 1.5）。
> 脚本与证据均在 `lab/v2/`，未改动 `app/` 任何文件。复跑命令见 `README.md`。

---

## 1. 新增原生/前沿能力核实

| 能力 | 结论 | 实测/依据 | 角色 |
|---|---|---|---|
| **UIA 事件订阅**（AddAutomationEventHandler / StructureChanged / FocusChanged） | ✅ 可用，免轮询 | TextChanged 6.4ms；WM_CHAR 11/11 中位 6.1ms；MenuOpened 24.8ms；空闲 4s CPU 0.000% | 桌面主通道时钟 |
| **PaddleOCR-VL-1.5 GGUF + llama.cpp** | ✅ 可用，CUDA | 0.9B OCR 专用 VLM；llama-server build 12913 支持 mtmd；boot 2456ms | 精读/难例车道 |
| **WH_KEYBOARD_LL 全局按住钩子** | ✅ 合成按键可触发 | 右 Ctrl 按住→淡入、松开→淡出，hook_fired=true | 翻译膜触发 |
| **WDA_EXCLUDEFROMCAPTURE 自排除** | ✅ | 膜可见时抓屏不含膜；淡出后与原始残差 0.0 | 膜不污染捕获 |
| **样式提取（字色/字号/字重/背景）** | ✅ | 深底浅字、蓝色链接、粗体标题均正确继承 | 原生感渲染 |

UIA 事件官方依据：Microsoft Learn《UI Automation Events for Clients》明确"订阅事件可消除持续轮询所有 UI 元素的需要"，且事件回调在非 UI 线程、需 MTA。本实现用 comtypes COMObject 实现三个 handler 接口，主线程 MTA 初始化（`sys.coinit_flags=0`）。

PaddleOCR-VL 依据：PaddleOCR 官方文档列出 llama.cpp 推理路径（GGUF）；社区记录 0.9B Q4 语言模型约 300MB、2026-02 合入 llama.cpp。本实验用官方 `PaddlePaddle/PaddleOCR-VL-1.5-GGUF`（语言 892MB + mmproj 841MB），hf-mirror 下载约 50MB/s。

---

## 2. 实测数据汇总

### E1 事件推送（events.json）

```
WM_SETTEXT → TextChanged      : 6.41 ms
WM_CHAR ×11 → TextChanged     : 11 个事件，中位 6.07 ms
Alt+F → MenuOpened            : 24.77 ms
新窗口 → WindowOpened         : 310 ms（含进程启动；事件本身即时）
焦点切换 → FocusChanged       : ~17 ms（首次运行；二次运行因前台锁未触发）
订阅空闲 4s                   : CPU 0.000%，杂散事件 0
pull 基线 FindAll             : 47.4 ms（58 元素）
pull 基线 TextRange.GetText   : 0.1 ms
```

### E2 翻译膜（peek_metrics.json）

```
DPR                           : 1.5（修复后）
冷启动整屏（含模型加载）       : capture 36 + OCR 143 + translate 2042 + style 22 ≈ 2243 ms
缓存命中整屏                   : capture 28 + OCR 113 + translate 0.01 + style 7 ≈ 70 ms（20/20 命中）
LL 钩子触发                   : true
淡入帧时                      : 均 6.67 ms / 峰 31.4 ms
不抢焦点                      : true
点击穿透（WindowFromPoint）   : true（返回底层窗口，非膜）
淡出后残差                    : 0.0
```

### E3 语境监督（supervisor.json）

```
监督者（Qwen1.5B）每屏        : 215–452 ms（异步）
快环 MT 延迟 基线/注入语境     : hotel 42 / 48.9 ms；editor 34.3 / 45.1 ms（基本不变）
整短语跨域错译修对            : 4/5（开放日期→可选入住日期；每晚充电量→每晚收费；领唱嘉宾→领队；应用滤镜→应用筛选）
术语一致性 Workspace→工作区   : 5/5
```

### E4 VLM 精读车道（vl_ocr.json）

```
VLM boot                      : 2456 ms（一次性）
表格  PaddleOCR-VL "Table:"   : 821 ms，36/36 召回，输出 6×6 结构化网格
表格  PaddleOCR-VL "OCR:"     : 819 ms，36/36
表格  RapidOCR                : 2092 ms，36/36，无结构
表格  Windows OCR             : 66 ms，32/36（丢 Q1/Q2/Q3/Q4）
游戏  PaddleOCR-VL "OCR:"     : 68.7 ms，3/3
游戏  RapidOCR                : 1664 ms，2/3（漏 PRESS ESC TO RESUME）
游戏  Windows OCR             : 11.8 ms，3/3
```

---

## 3. 失败与边界记录

| 实验/现象 | 结果 | 结论 |
|---|---|---|
| 进程未声明 DPI 感知 | Qt 报 DPR 1.0，覆盖层错位 1.5× | QApplication 前必须 set_dpi_awareness()；DPR 在 QApplication 后取 |
| extract_style 渐变分支切片 | reshape 维度错误崩溃 | 边框切片应为 box[:, :3, :]（保留通道维） |
| 自动演示用 time.sleep 等待 | 淡入动画/钩子不触发 | Qt 主线程等待必须泵送 processEvents |
| SendInput unicode 键入记事本 | 0 个 TextChanged（前台锁/焦点问题） | 改用 WM_CHAR 直达编辑控件，11/11 命中 |
| 1.5B 监督者 editor 语境 | 仅产出 1 条术语 | 监督者质量上限受模型规模限制；生产需 7B+ |
| 单词级歧义对照 | 短语术语表套单词导致口径失真 | 以整短语对照为准 |
| mmproj 首次下载 | 627MB 处连接重置 | curl -C - 断点续传补齐至 841MB |
| VLM 逐行 bbox | 不返回坐标 | 定位精读/难例车道；全屏逐行仍需 det/UIA |

---

## 4. 来源

- [UI Automation Events for Clients（Microsoft Learn）](https://learn.microsoft.com/en-us/dotnet/framework/UI-automation/ui-automation-events-for-clients)
- [IUIAutomation::AddAutomationEventHandler（Microsoft Learn）](https://learn.microsoft.com/zh-cn/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomation-addautomationeventhandler)
- [UI Automation 线程模型（Microsoft Learn）](https://learn.microsoft.com/en-gb/windows/win32/winauto/uiauto-threading)
- [PaddleOCR-VL 使用教程（llama.cpp/GGUF 路径）](https://www.paddleocr.ai/v3.4.1/version3.x/pipeline_usage/PaddleOCR-VL.html)
- [PaddleOCR-VL 简介（0.9B 架构与能力）](https://www.paddleocr.ai/latest/version3.x/algorithm/PaddleOCR-VL/PaddleOCR-VL.html)
- [PaddleOCR-VL-1.5-GGUF（hf-mirror）](https://hf-mirror.com/PaddlePaddle/PaddleOCR-VL-1.5-GGUF)
- 第一轮基线：`lab/RESEARCH.md`、`lab/VISION.md`、`lab/evidence/bench.json`

---

## 5. 与现有仓库的关系

复用资产：`app/win32.py`（DPI/抓屏）、`app/models`（Hy-MT3 装载）、`lab/labkit.py`（WindowsOcr/LocalMt/QwenServer）、`lab/evidence/table_crop.png`（表格难例）。
新增模型：`lab/v2/models/PaddleOCR-VL-1.5*.gguf`（约 1.7GB，实验专用）。
其余全部在 `lab/v2/` 内独立实现，**未改动 app/ 任何文件**。实验进程均已退出，llama-server 已清理。