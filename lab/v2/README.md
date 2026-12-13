# transE Lab v2 — 第二轮重设计实验场

独立实验区：**不修改 `app/` 任何文件**。愿景见 [`VISION.md`](VISION.md)，测量与来源见 [`RESEARCH.md`](RESEARCH.md)。

```
lab/v2/
├─ event_push.py    E1 UIA 事件推送（TextChanged/菜单/窗口/焦点 + 空闲CPU + pull基线）
├─ peek.py          E2 按住即译翻译膜（样式原生覆盖 + ruby 行间注；--auto 自动取证）
├─ supervisor.py    E3 语境监督环（Qwen 监督者 + Hy-MT3 快环；整短语/一致性对照）
├─ vl_ocr.py        E4 PaddleOCR-VL 精读车道（对照 RapidOCR / Windows OCR）
├─ demo_text.txt    记事本演示文本
├─ models/          PaddleOCR-VL-1.5.gguf + mmproj + chat_template（约1.7GB）
└─ evidence/        全部证据（json / png / 缓存 / 服务日志）
```

## 运行（项目根目录，PowerShell）

```powershell
$py = ".venv\Scripts\python.exe"
& $py lab\v2\event_push.py        # E1：自动开关记事本，约15s
& $py lab\v2\peek.py              # E2 交互：按住右Ctrl=译当前屏幕，松开还原；F8 覆盖/行间注；F9 切换；F5 刷新；F12 退出
& $py lab\v2\peek.py --demo       # E2 交互 + 自带外语演示窗
& $py lab\v2\peek.py --auto       # E2 自动演示+取证后退出（首次加载 Hy-MT3）
& $py lab\v2\supervisor.py        # E3：加载 Qwen + Hy-MT3，约30s
& $py lab\v2\vl_ocr.py            # E4：加载 PaddleOCR-VL，约30s
```

依赖：项目 `.venv`（PySide6 / numpy / PIL / cv2 / rapidocr）；`app/vendor`（comtypes+UIA）；`tools/llama/bin-cuda/llama-server.exe`；Hy-MT3 与 Qwen1.5B 模型（沿用第一轮位置）。

## 证据索引

| 文件 | 内容 |
|---|---|
| `evidence/events.json` | E1 事件延迟 / 空闲0% / pull基线 |
| `evidence/peek_metrics.json` | E2 穿透/焦点/自排除/帧时/缓存整屏70ms |
| `evidence/peek_original.png` | E2 原始外语面板 |
| `evidence/peek_native.png` | E2 样式原生覆盖（像原生中文应用） |
| `evidence/peek_ruby.png` | E2 行间注（原文保留+中文小注） |
| `evidence/supervisor.json` | E3 整短语错译修对 / 一致性5/5 / 延迟 |
| `evidence/vl_ocr.json` | E4 三引擎召回与延迟 |
| `evidence/game_text.png` | E4 风格化游戏文字测试图 |

## 已知限制

- 监督者 1.5B 质量有限（术语表偏短语级）；架构收益已验证，可用质量需 7B+。
- PaddleOCR-VL 不返回逐行 bbox；定位精读/难例车道。
- 事件通道依赖应用暴露 UIA；自绘/游戏落像素通道。
- 投机预取/阅读顺序预取本轮未实测。
- DPI：务必在 QApplication 前 set_dpi_awareness()，否则覆盖层错位。

## 清理

实验进程独立；E1 自动关闭记事本，E2/E3/E4 退出时关闭模型服务。残留 llama-server 可手动结束。`evidence/` 与 `models/` 可整体删除。