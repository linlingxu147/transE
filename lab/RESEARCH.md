# transE 重设计 · 调研与实测报告

> 本文记录「从零重设计」所依据的原生能力核实、前沿产品调研、本机实测数据与失败实验。
> 所有数字来自本机实跑（Windows 11 x64 / i7-14650HX / 32 GB / RTX 5060 Laptop 8 GB / DPR 1.5）。
> 中央证据：`evidence/bench.json`（复跑命令见 `lab/README.md`）。

---

## 1. Windows 原生能力矩阵（全部本机核实）

| 能力 | 结论 | 实测/依据 | 在我们产品中的角色 |
|---|---|---|---|
| **UI Automation `TextPattern.RangeFromPoint`** | ✅ 可用，极快 | 记事本段落 0.26–0.56 ms；Edge 段落 4.7 ms；Word 段落 5.5 ms。`ExpandToEnclosingUnit(unit, 0)` 必须 waitTime=0，否则每次多 500 ms | 读取平面主通道（悬停取词、实时文本面） |
| **UIA 控件模型**（Qt 按钮暴露为 CheckBox/Button） | ✅ 可控 | QPushButton 在 UIA 里是 CheckBoxControl；TogglePattern.Toggle() 不触发 clicked，必须真点击 | 测试自动化；未来"操作助手"的寻址基础 |
| **Windows.Media.Ocr（WinRT）** | ✅ 可用，快但召回有洞 | 1480×515 表格：中位 21.5–23 ms（34 行/38 词）；悬停窄带 6–40 ms。**但表格里的 Q2/Q3/Q4 小号粗体表头完全丢失（Q1 误识 QI）**，网格准确率 8.3% | 像素通道「快车道」：悬停兜底、实时字幕 |
| **Windows AI 文本识别（Windows App SDK）** | ❌ 本机不可用 | 官方文档：由 NPU 硬件加速独占支持（Copilot+ PC）；本机无 NPU | 不依赖；未来换机时可插拔升级 |
| **Windows.Graphics.Capture** | ⚠️ 可用但不适合常驻静默捕获 | 官方文档：必须走系统选择器（`GraphicsCapturePicker`），活动捕获项被画黄色边框；仅桌面/混合现实设备支持 | 录屏/演示类场景备选；像素通道继续用 BitBlt |
| **BitBlt 抓屏（现有 win32.ScreenCapturer）** | ✅ 稳定 | 现有产品一直在用；本次实验 canvas 窗口抓取正常 | 像素通道底座 |
| **DirectML / ONNX Runtime** | ⚠️ CPU 可用，DML 未装 | onnxruntime 1.32.0 CPU；RapidOCR 密车道 0.96 s（CPU 实测）。DirectML provider 本机不存在 | 现在不引入；需要提速时再评估 |
| **llama-server CUDA（本地 LLM/MT）** | ✅ 可用 | Hy-MT3 1.8B Q4：加载 1230 ms，短句翻译 145 ms；Qwen2.5-1.5B Q4_K_M：短答 75 ms。双模型共存显存 6205/8151 MiB | 本地理解平面的引擎底座 |
| **全局热键 RegisterHotKey** | ✅ 注册成功 / ⚠️ 本会话无法验证触发 | Ctrl+Alt+K 注册返回 1 且 probe 证实被本进程持有；但远程会话的合成输入不产生 WM_HOTKEY（最小 Qt 复现同样收不到）→ 环境限制，非代码缺陷 | 触发入口；真实桌面可用，托盘菜单为已验证替代 |
| **QLocalServer 单实例** | ✅ | 上一轮已交付并测试 | 维持 |
| **WinRT 线程约束** | ⚠️ 必须专用 MTA 线程 | WinRT 的 `.get()` 阻塞不能发生在 Qt 主线程；本次实现 MTA 工作线程 + 队列 | 像素快车道的工程前提 |

---

## 2. 前沿产品调研（能借鉴什么）

| 产品 | 做法 | 我们借鉴 | 我们不同 |
|---|---|---|---|
| **沉浸式翻译**（[官网文档](https://immersivetranslate.com/zh-HK/docs/)） | 浏览器内双语对照；**"段落是最小单位"**；鼠标悬停段落即出译文；PDF 保留排版 | 悬停即译的心智模型；段落级取词而非行级；双语对照而非覆盖 | 我们做全系统（不限浏览器），且优先走 UIA 原生文本而非注入 DOM；对照层可做成原位覆盖 |
| **Translumo**（[GitHub](https://github.com/Danily07/Translumo)） | 实时屏幕翻译：多种捕获（BitBlt/DX）、可插拔 OCR（Windows OCR/Tesseract/EasyOCR）、ML "文本有效性"预测过滤动画噪声、多翻译后端、覆盖窗 | 双引擎 OCR 思路；"有效性过滤"；覆盖显示 | 我们进一步区分快/密车道，并把 UIA 作为主通道；表格走确定性重建而非纯翻译 |
| **Windows Live Captions**（[Microsoft](https://www.microsoft.com/en-us/windows/tips/live-captions)） | 系统级实时字幕；本地处理；Copilot+ 上支持 40+ 语言实时翻译（含到简体中文） | 系统级"常驻理解层"的产品形态证明；本地处理的隐私叙事 | 我们覆盖任意屏幕内容（文本/表格/图像），不只音频字幕 |
| **PowerToys Text Extractor**（[Microsoft Learn](https://learn.microsoft.com/zh-cn/windows/powertoys/text-extractor/)） | Win+Shift+T 框选 → 系统 OCR → 进剪贴板；本地处理 | 框选交互的基准体验；"结果直接可用"（剪贴板） | 我们多了翻译/表格/解释三种动作，且表格是结构化输出而非纯文本 |
| **Windows 11 截图工具** | 截图 + 文本操作（复制所有文本） | 系统级交互基准 | 同上：动作更丰富、可原位呈现 |

---

## 3. 本机实测数据（bench.json 摘要）

```
屏幕：logical 1707×1067, dpr 1.5
UIA 段落读取（记事本）     : 中位 0.28 ms（5 次：0.37/0.28/0.28/0.26/0.23）
Windows OCR（1480×515 表） : 中位 21.5 ms（40.4/21.5/21.3；更早一次复跑 23.0）；34 行 / 38 词
RapidOCR 同一张图          : 冷 2116.7 ms；热中位 959.8 ms；36 个文本框
  格子重建准确率           : RapidOCR 100%（36/36）；Windows OCR 8.3%（3/36）
Hy-MT3 1.8B Q4 CUDA        : 加载 1230 ms；短句 145 ms（界面内实测 364–569 ms 含排队）
Qwen2.5-1.5B Q4_K_M        : 服务器就绪 20 ms；短答 75–1090 ms
显存（双模型同时加载）      : 6205 / 8151 MiB
进程 RSS                   : 0.0（labkit 统计口径缺陷，未采信）
```

### 3.1 双引擎 OCR 的分工（核心发现）

- **快车道（Windows.Media.Ocr）**：单次 20 ms 级，适合"光标周围一条窄带"。但它会把 22 px 表格里的小号粗体表头整体吞掉——`ocr_table_dump.txt` 里 Q2/Q3/Q4 三个 token 根本不存在，Q1 被读成 QI。2×/3× 放大重试无效。
- **密车道（RapidOCR PP-OCRv3 ONNX）**：0.96 s/帧，但 36 个单元格全部召回。表格识别里这 0.96 s 是"一次性成本"，用户框选表格的频率远低于悬停，值得付。
- **策略**：默认快车道；表格模式、显式"精读"、快车道结果为空但画面明显有文字时才升密车道。功能条标注当前车道。

### 3.2 确定性表格重建（零模型、零幻觉）

RapidOCR 返回的文本框本身就是布局信息。算法（`lens.py`）：

1. 按 y 中心聚类成行（容差 `med_h*0.6`）；
2. 把所有单元格左边缘聚类成列（阈值 `max(18, med_h*1.8)`）；
3. 每行单元格按最近列心落格，同格文字拼接；
4. 输出 Markdown（含 `---` 分隔行，避免 setMarkdown 合并成一段）。

对 6×6 虚构营收表：**36/36 单元格正确**，且对同一张图可重复。对照实验：把同样 OCR 文本交给 Qwen1.5B 还原，输出 3 列错表（`lens_table_qwen.png`）——小模型不适合"结构还原"这种精确任务，交给几何算法才对。

### 3.3 悬停浮卡（UIA 主通道）

- 触发：光标停留 250 ms、位移 < 4 px；
- 取词：`ControlFromPoint` → 找 TextPattern → `RangeFromPoint` → `ExpandToEnclosingUnit(Paragraph, 0)` → `GetText`；
- 失败依次回退：ValuePattern / Name 属性 / 窄带 OCR（快车道）；
- 呈现：`Qt.Tool + Frameless + StaysOnTop + WindowDoesNotAcceptFocus + WS_EX_NOACTIVATE` 的圆角卡片，避让屏幕边缘；
- 实测：Edge 段落 UIA 4.7 ms + Hy-MT3 569 ms 出译（含首次请求）；记事本 5.5 ms；canvas 场景 OCR 39.7 ms。

### 3.4 表格/解释（Lens）

- 热键 Ctrl+Alt+K（注册成功）→ 框选 → 面板三按钮：翻译 / 提取表格 / 解释；
- 表格：RapidOCR 2.5 s（含冷启动）→ 确定性网格 → 5×6 完整 Markdown（`lens_table_grid.png`）；
- 解释：把重建网格 + OCR 文本交给 Qwen（严格抽取式提示），419 ms 出"金额单位为 USD、合计列用途"级别的回答（`lens_explain_grid.png`）——**内容有据但覆盖不全**，1.5B 的能力边界明确。

---

## 4. 失败与边界记录（同样重要）

| 实验 | 结果 | 结论 |
|---|---|---|
| 合成输入触发 RegisterHotKey | 收不到 WM_HOTKEY（最小 Qt 程序也如此） | 远程会话环境限制；注册本身已验证，真实桌面路径不受影响 |
| Ctrl+Alt+L 注册 | 返回 0（被占用） | 换 Ctrl+Alt+K；产品化时应做冲突检测与引导 |
| Windows OCR 识别表格表头 | Q2/Q3/Q4 丢失，放大无效 | 快车道不能承担表格；必须密车道 |
| Qwen1.5B 直接还原表格 | 3 列错表 | 结构任务交给确定性算法，模型只做"解释" |
| Qwen1.5B 解释表格（宽提示） | 编造"移动设备用户数量""2020 年" | 提示必须严格抽取式 + 喂入重建网格；即使如此仍会漏数 |
| WGC 静默捕获 | 文档要求系统选择器 + 黄边框 | 不作常驻捕获底座 |
| Windows AI OCR | 需要 NPU（Copilot+） | 本机不可用；保留升级接口 |
| UIA 点击 Lens 按钮 | TogglePattern 改了状态但不触发 clicked | 测试自动化必须发真实鼠标事件（UIA rect → mouse_event） |

---

## 5. 与现有仓库的关系

实验中复用了现有产品的两样资产：`app/win32.py`（DPI/抓屏/窗口枚举）与 `app/models`（本地模型装载）。其余全部在 `lab/` 内独立实现，**未改动 app/ 任何文件，未提交 git**。上一轮完成的 mini-bar 改造未触碰。

现有架构的复杂度来源分析见 `VISION.md` §4；迁移路线见 §4 末尾。

---

## 6. 来源

- [Windows.Graphics.Capture（屏幕捕获文档）](https://learn.microsoft.com/en-us/windows/apps/develop/media-authoring-processing/screen-capture)
- [UI Automation TextPattern 概述](https://learn.microsoft.com/zh-cn/dotnet/framework/ui-automation/ui-automation-textpattern-overview)
- [TextPattern.RangeFromPoint](https://learn.microsoft.com/zh-cn/dotnet/api/system.windows.automation.textpattern.rangefrompoint?view=windowsdesktop-3.1)
- [Windows.Media.Ocr 命名空间](https://learn.microsoft.com/zh-cn/uwp/api/windows.media.ocr?view=winrt-22621)
- [Windows App SDK 文本识别（NPU 独占）](https://learn.microsoft.com/zh-cn/windows/ai/apis/text-recognition)
- [PowerToys Text Extractor](https://learn.microsoft.com/zh-cn/windows/powertoys/text-extractor/)
- [沉浸式翻译 文档](https://immersivetranslate.com/zh-HK/docs/)
- [Translumo（GitHub）](https://github.com/Danily07/Translumo)
- [Windows Live Captions](https://www.microsoft.com/en-us/windows/tips/live-captions)
