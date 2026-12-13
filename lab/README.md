# transE Lab — 屏幕理解层实验场

本目录是「从零重设计」的独立实验区：**不修改 `app/` 任何文件，不提交 git，不影响现有用户路径。**
实验目标与结论见 [`VISION.md`](VISION.md)；能力核实、测量与来源见 [`RESEARCH.md`](RESEARCH.md)。

> **第二轮重设计（2026-12-11）见 [`v2/`](v2/README.md)**：事件驱动桌面通道、按住即译"翻译膜"+样式原生渲染、语境监督环、PaddleOCR-VL 精读车道。愿景 [`v2/VISION.md`](v2/VISION.md)，实测 [`v2/RESEARCH.md`](v2/RESEARCH.md)。第一轮（本目录）确立 UIA 主通道/悬停/Lens；第二轮在其上反转时钟、时机与呈现。

```
lab/
├─ hoverling.py     悬停理解原型（UIA 主通道 + OCR 兜底 + 本地翻译/解释）
├─ lens.py          框选理解原型（翻译 / 提取表格 / 解释 三模式）
├─ bench.py         可复现测量脚本（UIA / 双 OCR / 网格准确率 / MT / Qwen / 显存）
├─ labkit.py        实验工具箱（UIA 读取、Windows OCR、LocalMt、QwenServer）
├─ vendor/          uiautomation、comtypes、winrt-*（实验专用，不进入产品依赖）
├─ models/          qwen2.5-1.5b-instruct-q4_k_m.gguf（1.1 GB，已下载）
├─ probes/          早期 PowerShell 探针（UIA、Windows OCR）
├─ evidence/        全部证据（截图、日志、bench.json）
├─ *_demo.html      测试画面（canvas 文字 / 表格）
└─ notepad_sample.txt
```

## 运行前提

- Windows 11 x64，项目根目录已有 `.venv`（PySide6 6.9.2、rapidocr-onnxruntime、onnxruntime 均在其中）。
- **Hy-MT3**：使用 app 既有模型目录（默认 `%LOCALAPPDATA%\transE\models`，可在 app 模型页下载 `Hy-MT3-1.8B-Q4_K_M.gguf`）；llama-server 位于 `tools/llama/llama-server.exe`（可用环境变量 `TRANSE_LLAMA_DIR` 覆盖）。
- **Qwen2.5-1.5B**：`lab/models/qwen2.5-1.5b-instruct-q4_k_m.gguf`（已就位）。`labkit.QwenServer` 会自动拉起 18082 端口的 llama-server（CUDA）。
- WinRT 的 OCR 在专用 MTA 线程中工作，`labkit.WindowsOcr` 已封装；不要在 Qt 主线程直接 `.get()`。

所有命令在项目根目录执行（Git Bash）：

```bash
export PYTHONPATH=lab/vendor
.venv/Scripts/python.exe lab/hoverling.py      # Ctrl+Alt+H 开关悬停；托盘可退出
.venv/Scripts/python.exe lab/lens.py           # Ctrl+Alt+K 开始框选；Esc 取消
.venv/Scripts/python.exe lab/bench.py          # 复跑全部测量，约 1–2 分钟
```

PowerShell（cmd 风格）：

```
set PYTHONPATH=lab\vendor
.venv\Scripts\python.exe lab\hoverling.py
```

## 演示脚本

### 1. 悬停理解（hoverling.py）

1. 打开 `lab/demo_page.html`（双语段落）或任意 Edge/Word/记事本窗口；
2. Ctrl+Alt+H 开启悬停，鼠标在某段文字上停留 250 ms；
3. 光标旁出现卡片：原文 + 译文 + 来源角标（`UIA` / `OCR`）；
4. 打开 `lab/canvas_demo.html` 重复——角标变为 `OCR`，证明像素兜底通道工作；
5. 托盘菜单可关闭悬停或退出。证据：`evidence/hover_*.png`。

### 2. 框选理解（lens.py）

1. Ctrl+Alt+K，拖框选中 `lab/table_demo.html` 里的表格；
2. 面板出现后点「提取表格」→ RapidOCR 密车道 + 确定性网格 → Markdown 表格（可复制）；证据：`evidence/lens_table_grid.png`；
3. 对任意段落点「翻译」；对表格/图表点「解释」（本地 Qwen，抽取式回答）。

### 3. 测量（bench.py）

```bash
export PYTHONPATH=lab/vendor
.venv/Scripts/python.exe lab/bench.py
# 读取 results：
python -m json.tool lab/evidence/bench.json
```

bench 会自行打开/关闭记事本、加载两个本地模型并输出 `evidence/bench.json`。

## 证据索引

| 文件 | 内容 |
|---|---|
| `evidence/bench.json` | 中央测量：UIA 0.3 ms、WinOCR 23 ms、RapidOCR 0.96 s、网格 100% vs 8.3%、MT 145 ms、Qwen 75 ms、显存 6205/8151 MiB |
| `evidence/hover_paragraph_edge.png` | Edge 段落悬停：UIA 4.7 ms + 译文 |
| `evidence/hover_ocr_canvas.png` | canvas 悬停：OCR 兜底 39.7 ms |
| `evidence/lens_translate_canvas.png` | Lens 翻译：OCR 44 ms + MT 364 ms |
| `evidence/lens_table_grid.png` | 确定性表格：5×6 完整网格 |
| `evidence/lens_table_qwen.png` | 对照：Qwen 直接还原表格失败（3 列） |
| `evidence/lens_explain_grid.png` | 重建网格 + Qwen 解释：419 ms |
| `evidence/ocr_table_dump.txt` | Windows OCR 丢表头的原始证据 |
| `evidence/hk_test.log` | 热键注册成功 / 合成输入不触发的环境限制记录 |

## 已知限制

- 本远程会话的**合成输入不会触发 RegisterHotKey 热键**（注册已验证、最小复现同样失败）——真实桌面可用；会话内演示请走托盘菜单。
- 本机 Windows AI OCR 需要 NPU（Copilot+），不可用；WGC 必须走系统选择器（黄边框），不适合静默常驻捕获。
- 解释能力来自 Qwen2.5-1.5B：能说出结构与单位，但会漏/错配具体数值，仅到「概念验证」质量。
- 表格算法假设左对齐列簇与单行文字；合并单元格、无线框表未验证。
- RapidOCR 冷启动 ~2.1 s、热 ~0.96 s，只在表格/精读时启用。
- `bench.json` 中 `rss_mb` 为 0.0 是 labkit 统计口径问题，未采信。

## 清理

实验进程均为独立 python 进程：托盘退出 hoverling/lens 即可；llama-server 由实验拉起，随应用退出（QwenServer.close）或手动结束 `llama-server.exe`。截图与日志均在 `lab/evidence/`，可整体删除。
