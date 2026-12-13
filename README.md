# transE

桌面端实时屏幕翻译。**全程本地推理**，选中一个窗口，把里面的外文原地替换成中文，覆盖层鼠标穿透、不影响正常操作。也可以用 `Ctrl+Alt+Q` 框选任意区域（翻译 / 提取表格），或开启悬停取词，在标准控件上停留 250 ms 即译。

设计文档见 [`DESIGN.md`](DESIGN.md)，技术方案见 [`docs/proposal.md`](docs/proposal.md)。

---

## 跑起来

**第一次**双击 `setup.bat`（建虚拟环境 + 装依赖），完成后双击 `run.bat`。

```bat
setup.bat     :: 一次性，幂等，可重复跑
run.bat       :: 日常启动
```

依赖装在项目自带的 `.venv` 里，**不动系统 Python**。机器上没有 Python 也没关系：`setup.bat` 会先自动下载官方 Python 3.13.9，静默装到 `%LOCALAPPDATA%\Programs\Python\Python313`（仅当前用户，不需要管理员权限），再建环境和装依赖。

探测顺序是环境变量 `BASEPY` → `py -3.13` → PATH 里的 `python`；找到但不可用时同样走自动安装。要用已有解释器就先设：
```bat
set BASEPY=C:\path\to\python.exe
```
再双击 `setup.bat`。

六个页签：**实时翻译**（选窗口 → 开始）、**声音翻译**（说一句 → 译成另一种语言）、**文本翻译**（手动输入）、**文件翻译**（文档 / PDF / 图片批量拖入）、**游戏汉化**（游戏资源预翻译）、**模型**（下载 / 切换 / 删除本地模型）。

首次使用到「模型」页下载一个翻译模型（推荐 OPUS-MT int8，123 MB）。不下载也能用，只是仅有术语词表覆盖。

### 环境上有三个必须锁死的坑

1. **`run.bat` 必须是 CRLF 行尾**。之前是 LF，cmd.exe 会把 `cd /d "%~dp0"` 撕成 `p`、`/d`、`o` 三个碎片，报"'p' 不是内部或外部命令"。
2. **`rapidocr-onnxruntime` 只能 1.2.3**。1.3.x 的 `Requires-Python` 上限是 `<3.13`，在 3.13 上根本装不上。
3. **`PySide6` 只能 6.9.2**。6.12.0 的 abi3 扩展在 conda 版 Python 3.13 上 `DLL load failed`（WinError 127）。而且**不要装 `PySide6-Pdf` / `PySide6-WebEngine`**——用不到，卸载它们还会连带删掉主包文件，把本来能用的 QtCore 弄坏。

另外从 conda 建 venv 时不会复制 `python3.dll` / `python313.dll`，`setup.bat` 会补上。

---

## 源码包安装（Windows）

从 `transE-src-*.zip` 解压后，目录里应当有 `setup.bat`、`requirements.txt`、`settings.example.json`、`app/`、`tools/check_env.py`，以及 `tools/llama/bin/`（llama.cpp 的 CPU 后端，约 65 MB）。**不要把 `setup.bat` 单独拷到别处运行**，它按自身所在目录找项目和 `.venv`。

`tools/llama/bin/` 必须随包存在：默认模型 Hy-MT3 1.8B 走 `llama-server.exe`，缺了这个目录程序起不来。`tools/llama/bin-cuda/`（约 808 MB）**不在源码包里**——只有想用显卡加速才需要，按下面「显卡加速」一节自行放置，缺了会自动退回 CPU。

`setup.bat` 以 GBK（cp936）+ CRLF 保存，适配中文 Windows 控制台；如需修改，请保持该编码和行尾，不要另存为 UTF-8。

### 前提

- Windows 10/11 x64；自动安装 Python 时用到 PowerShell 或 `curl`（两者系统通常都有）。
- 磁盘约 2 GB（依赖 + `.venv`）；首次安装需要联网下载 Python（约 28 MB）和 PyPI 包。
- 不需要管理员权限；不会动系统 Python，也不会把自动安装的 Python 写进 PATH（安装参数 `PrependPath=0`）。

### 双击流程

1. 双击 `setup.bat`。也可以带 `--run`，环境建好后直接启动：

   ```bat
   setup.bat --run
   ```

2. 脚本依次执行：
   - 探测 Python 3.13 x64：`BASEPY` → `py -3.13` → PATH 里的 `python`；没有、版本不对或不可用时，自动下载安装官方 3.13.9 到 `%LOCALAPPDATA%\Programs\Python\Python313`。
   - 已有 `.venv` 且是 3.13 x64 则复用；**不是则报错停下，不自动删除**（先关程序，把旧 `.venv` 改名或删除后再重跑）。
   - 升级 pip，按 `requirements.txt` 安装依赖；清华源失败会自动改走官方 PyPI。
   - 补齐 conda 建 venv 时缺的 `python3.dll` / `python313.dll`。
   - 创建 `data/`、`models/`；`settings.json` 不存在时从 `settings.example.json` 复制一份，**已存在绝不覆盖**。
   - 运行 `tools/check_env.py`，校验 Python 版本与位数、PySide6、numpy / OpenCV / ONNXRuntime / RapidOCR / CTranslate2、winrt、uiautomation、comtypes，以及 `app.win_ocr` / `app.hover` / `app.lens` 三个入口。
3. 看到「环境就绪」后，双击 `run.bat` 启动；或直接用 `setup.bat --run`。

重复运行 `setup.bat` 是安全的：已存在的 `.venv`、已满足的依赖、已有 `settings.json` 和目录都会保留。要彻底重来，先关掉程序，再把 `.venv` 改名或删除后重跑。

### 模型放在哪

模型不随源码包下载，也不会自动下载。两种方式：

- **推荐**：启动后到「模型」页下载（如 OPUS-MT int8，约 123 MB），落盘到源码目录下的 `models\<类型>\<模型 ID>\`。
- 手动放置：按模型页/下载清单的目录结构放到 `models\` 下；或者设置环境变量 `TRANSE_MODELS_DIR` 指向自定义目录（多机共享、把权重放大盘都行）：

  ```bat
  set TRANSE_MODELS_DIR=D:\transE-models
  run.bat
  ```

  默认位置就是解压目录里的 `models\`，跟项目一起拷走即可复现整套环境；不设 `TRANSE_MODELS_DIR` 时以它为准。源码包里的 `models/` 是空占位目录，下载的权重会直接写进去。

### 安装失败时

- 脚本会打印具体阶段和错误，最后停住等按键；修正后重跑即可，不会破坏已有环境。
- Python 下载失败：手动安装 [Python 3.13 x64](https://www.python.org/downloads/release/python-3139/)，然后 `set BASEPY=C:\path\to\python.exe` 再运行 `setup.bat`。
- 依赖下载慢或失败：检查网络/代理；脚本先走清华镜像，失败会自动重试官方源。两个源都不通时需要先配置可用的 pip 源。
- 校验报某个 `import` 失败：错误里会给出模块名和异常；优先检查 `.venv` 是否完整（改名后重跑）以及 Python 是否为 64 位。

---

## 场景：游戏为主

实时页有「场景」选项，**默认游戏档**。

游戏画面里粒子、光照、镜头晃动让大量像素持续微变，桌面档的逐帧响应会导致几乎每帧都判脏、白跑 OCR。游戏档启用**两帧确认**：差分基线只在确认过的块上推进，一闪而过的变化被滤掉，文字真的换了才提交。

实测（合成 UI + 每帧 6 个随机亮斑 + 全局亮度抖动，120 帧）：

| 场景档 | 判脏帧 | 空跑 OCR |
|---|---|---|
| 桌面（逐帧） | 119 / 120 | 基准 |
| **游戏（两帧确认）** | **26 / 120** | **减少 78%** |

代价是首次检出晚约一帧（12fps 下 ~83ms）。实测稳态运行后改文字，游戏档在第 2 帧检出、之后不再重复触发；暂停恢复后首帧仍全量。

**游戏场景最大的实际坑是独占全屏**：覆盖层是独立顶层窗口，独占全屏游戏看不到它。目标窗口铺满显示器时会给出提示，需要把游戏画面模式改成「无边框窗口」或「窗口化全屏」。程序无法可靠区分独占全屏和无边框，所以只提示条件与后果，不断言当前是哪种。

---

## 框选翻译（Lens）：`Ctrl+Alt+Q`，翻译 / 提取表格

游戏对话、弹窗、报错、图片里的字，不用先切到主面板：

- **四个入口**：全局热键 `Ctrl+Alt+Q`（任何程序前台时都有效）、「文本翻译」页的「框选翻译」、功能条上的裁剪图标、托盘菜单的「框选翻译」。
- **截前先藏自己**：按下后主面板 / 功能条会先隐藏，再冻结桌面底图，所以截出来的画面里不会有 transE 自己的窗口；取消框选会恢复原来的形态，结果面板关闭后主面板才回来。
- **双通道 OCR**：翻译默认走 Windows.Media.Ocr 快车道（20 ms 级）；快车道没读到文字时自动升级到 RapidOCR 密车道。小号粗体表头会被 Windows OCR 吞掉，所以**提取表格固定走密车道**。
- **翻译模式**：和实时链路同一套引擎、缓存与后处理（拼行、合段落、过滤代码 / 纯数字 / 已是目标语言的文本）。结果面板可复制译文或原文，先出 OCR 原文、再按行补译文。
- **提取表格**：确定性几何重建（行按 y 中心聚类、列按左缘聚类），不调用任何模型、不编造内容；预览 Markdown，一键复制 TSV / CSV，粘进 Excel 就是网格。6×6 基准 36/36 单元格正确。框选要贴着表格：选区里混进来的其它文字也会被如实重建成网格。
- **解释 β**：概念验证入口，只在设置里配置了 OpenAI 兼容端点时可用；端点不可用时明确提示降级，不影响翻译与表格提取。

---

## 悬停取词翻译（默认关闭）

在「实时翻译」页或托盘菜单里显式开启后，鼠标在**同一位置停留 250 ms** 就会读取光标下的文本并翻译，浮卡贴在光标旁：

- 只读 UI Automation 暴露文本的标准控件（记事本、Edge、Word 等），**不做 OCR 兜底**：纯像素画面请用 `Ctrl+Alt+Q` 框选，否则鼠标停在任意位置都会弹卡。
- 浮卡是 `Qt.Tool` + `WS_EX_NOACTIVATE`，不抢焦点、不进任务栏；Esc、点击浮卡外或移开光标即收起。
- 忽略 transE 自己的窗口；与实时覆盖、文本页共用同一套缓存、词表与引擎。
- 首次开启才初始化 UIA（约 0.2 s），关闭状态完全不读 UIA。

---

## 文件翻译：拖进来，按原格式另存

「文件翻译」页只有一个投放区，**文档（`.docx` / `.txt` / `.md`）、PDF（`.pdf`）和图片（`.png` / `.jpg` / `.webp` / `.bmp` / `.tif`）可以混着拖入**，按扩展名自动识别类型、走各自的回写逻辑。可以一次拖入多个文件，也可以点击投放框手动选择；队列共用实时翻译的引擎与缓存，译完按原格式写到 `data/translated`（页面上可改输出目录，双击列表项打开结果）。

- **Word**：按段落与表格单元翻译，保留标题层级、表格和页眉页脚；段内以首个文本片段的字体样式为准。
- **TXT / Markdown**：按行翻译，保留空行与原换行风格。
- **PDF**：先读文字层（零识别误差、保留字号与原文字色），按左缘与行距重组成段再翻译，最后原位遮盖重写，页面图片保留。表格区域单独识别，单元格逐个翻译后重写，矢量框线保留；整页几乎没有文字时自动按 2× 渲染走 OCR，所以扫描版 PDF 也能直接拖进来，不必先自己转文字。
- **图片**：OCR 取字后按段落翻译，再把译文画回原图，输出 `<原名>_<语言>.png`。底衬取文字框外圈的中位色，深色底、彩色按钮上也不会出现白块；译文字号按框高自适应，塞不下时逐档缩小。带框线的表格会还原成 2×2 以上的网格，文字按中心点归入单元格，译完整块铺底再重画网格。
- 长段落按句切块分批翻译，点「停止」在当前批次结束后退出；再次开始只处理未完成的文件，把同一文件重新拖进去即可重译。

---

## 语音：说中文，打出英文；听队友，出中文字幕

「声音翻译」页解决两个方向相反的场景，靠**音源**切换：

- **麦克风（我说的）**：说中文 → 识别 → 翻成英文 → 可选直接打进聊天框。
- **系统声音（队友说的）**：录电脑正在放的声音 → 识别 → 翻成中文，只上字幕。
- **两者同时**：一边说一边听，各走各的语向。

```
麦克风 16kHz ──┐
               ├─→ 能量 VAD 断句 ─→ Whisper (int8) ─→ 中→英 / 英→中 NMT ─→ 字幕 + 键盘输出（只打我自己的话）
系统回环 16kHz ─┘        ↓
                    音效粗筛（枪声/爆炸丢弃）→ CAM++ 声纹 → 说话人 1/2/3 → 锁定对话人
```

- **为什么这样分**：游戏把队友语音和自己的麦克风混不到一起，物理上就是两路。麦克风一路天然只属于你；队友那一路只能从系统回环里取，所以「语音分离」在这里是**按音源分**，不是模型分离。
- **回环里有什么**：整个输出混音——队友语音、枪声、脚步、BGM 都在。断句之后先过 `speech_like`（200–3400 Hz 能量占比 + 过零率），枪声、爆炸、脚步这类宽带瞬态会被丢掉；带人声的 BGM 挡不住，这点必须说明。
- **对话人确认**：装 `CAM++ 说话人识别`（28 MB）后，每句回环语音算一个 192 维声纹，在线聚类成「说话人 1/2/3」。点一下某个说话人即可锁定，再点取消；勾上「只翻译锁定的对话人」后，其他人只提示「旁听」，不做识别也不翻译（省时间）。
- 断句靠「比最近 2 秒的最安静点高 10 dB」，静音 0.65 秒收句；回环要求至少 0.45 秒才算一句。勾上「按住 F8 说话」后，不按 F8 的音频根本不进链路，松手立刻收句（只作用于麦克风）。
- 识别模型在「模型」页下载：base 145 MB / **small 484 MB（推荐）** / medium 1.5 GB。
- 中→英要另外下 `OPUS-MT 中→英 int8`（123 MB，60–300 ms/句）；没装就自动退到 NLLB-200 600M 或 Hy-MT3。语言方向选「自动判断」时按识别出的语种决定译向；听队友时语向自动反过来。
- 开麦前会先把识别模型和翻译引擎装好，第一句不用等加载；之后都常驻内存。
- 热键：`Ctrl+Alt+Space` 开始/停止收音，`Ctrl+Alt+S` 开关字幕条。字幕条置顶、鼠标穿透，并且对抓屏 API 隐身（否则屏幕翻译会把自己的字幕当原文再翻一遍）。
- 设备打不开时，页面会直接给原因：Windows 隐私设置里「允许桌面应用访问你的麦克风」关着的话，任何桌面程序都拿不到麦克风。设备默认采样率不是 16k 也没关系，程序按设备能开的采样率采集再降到 16k。如果「两者同时」里麦克风坏了，回环那一路会继续跑。

**键盘输出**是可选开关，两种通道：

| 通道 | 原理 | 适用 |
|---|---|---|
| 模拟键入 | `SendInput` + `KEYEVENTF_UNICODE`，逐字符注入 | 大多数聊天框、输入框 |
| 剪贴板粘贴 | 写剪贴板 + `Ctrl+V` | 长句快，但部分游戏屏蔽粘贴 |

打字前会把目标窗口切到前台（选「当前前台窗口」则不切）。**只打麦克风那一路的译文**：队友的话打进聊天框等于替对面发言。局限要说清楚：用 Raw Input 读键盘的游戏、独占全屏、以及带反作弊注入检测的客户端可能收不到；这种情况改无边框窗口、换另一种通道，或干脆看字幕。**不做进程注入、不做全局键盘钩子**——这两样正是反作弊最先盯上的行为。

延迟（CPU，8 线程，small 模型）：麦克风一路说完停 0.65 s 收句，再等识别 0.7–1.5 s + 翻译 0.1–0.3 s；回环多一次声纹判定（约 30 ms）。实测 5.6 s 中文 = 识别 1.4 s + 翻译 0.25 s；一句 2–3 s 的英文 = 识别 1.4 s + 翻译 0.15 s。

**这套方案的边界，先说清楚：**

- 混在同一个输出里的**同时说话**分不开。游戏把语音混成一路，声纹只能做「按句分人」，两个人抢话时那一句会被归到较像的那个人。真正分离重叠语音要盲源分离模型，本项目不做。
- 能分的是**音源**：如果语音软件（Discord / KOOK / 游戏本体）能单独走一个输出设备，在「系统声音」里选中那个设备，就只剩队友的语音，枪声和 BGM 完全不进链路。这是最干净的做法。
- 开音箱时，队友的声音会从麦克风再进一遍，被当成「我」翻出去。戴耳机就没这个问题。
- 回环是 WASAPI 共享模式录制，独占模式（部分游戏把音频切成独占）时会录不到声音。

---

## 翻译是怎么决策的

```
缓存命中 ──→ 直接返回（1–3ms）
   ↓ 未命中
术语词表精确命中 ──→ 直接返回（0ms，权威）
   ↓ 未命中
本地 NMT 模型 ──→ 返回（单句 60–120ms）
   ↓ 模型缺失或加载失败
云端 LLM（可选，默认关闭）
   ↓ 也没配
逐词词表兜底 ──→ 保持原文
```

**术语词表优先不是偷懒，是实测结论。** 通用 NMT 在孤立 UI 标签上属于域外输入，实测错译：

| 原文 | OPUS-MT int8 | OPUS-MT fp32 | NLLB-200 int8 | 词表 |
|---|---|---|---|---|
| Texture Quality | 质质质量 | 质质质量 | 质量质量 | 纹理质量 |
| Master Volume | 主卷本 | 主卷本 | 主题卷 | 主音量 |
| Anti-Aliasing | 反敲诈活动 | 反敲诈活动 | 抗化 | 抗锯齿 |
| Save and Exit | 保存和退出 | 保存和退出 | 拯救和退出 | 保存并退出 |
| Language | 语言语言语言 | 语言语言语言 | 语言 | 语言 |

而自由句子 NMT 表现正常：

- `The ancient gate will only open at midnight.` → 古城门午夜才能开
- `Nobody has returned from the northern pass in years.` → 多年来没有人从北方回来。
- `Your companion is wounded and cannot continue.` → 你的同伴受伤了，不能再继续下去了

所以分工是：**固定术语交给词表，自由文本交给模型**。词表 334 条，覆盖图形 / 音频 / 控制 / 无障碍 / 联机等常见设置项。

---

## 现在能做什么

| 能力 | 状态 |
|---|---|
| 指定窗口捕获（BitBlt + DIB，不注入进程） | ✅ |
| 16×9 分块差分，只对变化区域做 OCR | ✅ |
| PP-OCRv3 中英识别（随包安装，无需下载） | ✅ |
| 行合并 / 段落重组 / 文本过滤 | ✅ |
| 跨帧区域文档（ScreenDoc）+ rev 过期丢弃 | ✅ |
| SQLite 翻译缓存 | ✅ |
| **本地 NMT 推理（Marian / NLLB，ONNX + KV cache）** | ✅ |
| **模型管理界面：下载 / 断点续传 / 切换 / 删除** | ✅ |
| 术语词表优先层（334 条） | ✅ |
| **场景预设：游戏（两帧确认）/ 通用桌面** | ✅ |
| **独占全屏提示** | ✅ |
| 文本翻译页 | ✅ |
| **文件翻译页：文档 / PDF / 图片拖拽批量翻译** | ✅ |
| OpenAI 兼容 LLM（可选补充，默认关闭） | ✅ |
| 置顶透明覆盖层、鼠标穿透、抓屏排除 | ✅ |
| L1.5 边缘插值底衬 + 字号自适应 | ✅ |
| **浏览器扩展：网页翻译（复用本地引擎，免 OCR）** | ✅ |
| **语音翻译：本地 ASR + 中英互译 + 浮动字幕** | ✅ |
| **语音译文键盘输出（打进游戏聊天框，只打自己说的）** | ✅ |
| **音源分离：麦克风 / 系统回环 / 两者同时** | ✅ |
| **队友语音：音效粗筛 + 声纹分人 + 锁定对话人** | ✅ |
| 多显示器 / 不同 DPI | ⚠️ 单屏可靠，跨屏未验证 |
| 真正的盲源分离（人声/音乐同频重叠）、AI inpaint | ❌ 未实现 |
| 扫描版 PDF / 图片的 OCR 后翻译（内置版面解析） | ✅ |
| 表格区域识别、单元格重建与原位回写 | ✅ 带框线表格 |

---

## 可下载的模型

全部走 `hf-mirror.com` 镜像（`huggingface.co` 直连不通），支持断点续传。
落盘在 `%LOCALAPPDATA%\transE\models\`，可用环境变量 `TRANSE_MODELS_DIR` 改位置。
「模型」页按用途分成四类：**翻译模型 / 语音识别 / 说话人识别 / 文字识别**，每类单独计数。

| 类别 | 模型 | 体积 | 实测 | 说明 |
|---|---|---|---|---|
| 翻译 | OPUS-MT 英→中 int8 | 123 MB | 60–120 ms | **默认**，速度质量平衡 |
| 翻译 | OPUS-MT 英→中 fp32 | 455 MB | 约 40 ms | 未量化，译文与 int8 基本一致 |
| 翻译 | OPUS-MT 中→英 int8 | 123 MB | 60–300 ms | 反向，语音说中文时用 |
| 翻译 | NLLB-200 600M int8 | 917 MB | 440–1800 ms | 200 语向，int8 后语义损伤明显，**不推荐实时用** |
| 翻译 | **Hy-MT3 1.8B Q4（混元）** | 1349 MB | 30–70 ms（CUDA）/ 90–340 ms（CPU） | **质量最好**，102 语种，见下 |
| 语音识别 | Whisper base / **small** / medium | 145 / 484 / 1530 MB | 5.6 s 音频 1.2–2.5 s | small 推荐 |
| 说话人 | **CAM++ 说话人识别（中英）** | 28 MB | 30 ms/句 | 192 维声纹，回环里分人用 |
| 文字识别 | PP-OCRv3 | 内置 | 30–60 ms | 随 rapidocr 安装 |

实测 int8 与 fp32 的 OPUS-MT 译文逐条一致，说明量化不是质量瓶颈，**模型本身的域外短板才是**。

### Hy-MT3（混元）怎么跑

OPUS-MT 这类专用 NMT 对孤立界面词是域外输入，`Master Volume` 会翻成「主卷本」、
`Anti-Aliasing` 会翻成「反敲诈活动」。混元 1.8B 是生成式模型，同一组词全对：

| 原文 | Hy-MT3 1.8B | OPUS-MT |
|---|---|---|
| Master Volume | 主音量 | 主卷本 |
| Anti-Aliasing | 抗锯齿 | 反敲诈活动 |
| Texture Quality | 纹理质量 | 质质质质量 |
| The ancient gate will only open at midnight. | 古门仅在午夜开启。 | 古城门午夜才能开 |

它不是进程内推理，而是把 GGUF 交给 `llama-server.exe` 常驻进程，Python 走 HTTP
（OpenAI 兼容接口）。所以有两个额外前提：

- `tools\llama\bin\llama-server.exe` 必须在位（llama.cpp b12913，CPU 后端整套约 65 MB，随源码包附带）
- 运行时**常驻约 1.5 GB**：有 NVIDIA 卡走显存，否则走内存

后端按优先级自动挑，不用手动配：

| 后端 | 目录 | 前提 | 一屏 11 行 |
|---|---|---|---|
| `cuda` | `tools\llama\bin-cuda\` | 有 NVIDIA 卡 + 4 个 CUDA 运行库 | **0.16 s** |
| `cpu` | `tools\llama\bin\` | 无 | 1.1 s |

`bin-cuda` 里除 `ggml-cuda.dll` 外还要 `cudart64_13.dll`、`cublas64_13.dll`、
`cublasLt64_13.dll`（来自同名 cudart 包）；缺一个就自动退回 CPU。CUDA 起不来
（驱动不匹配、显存被占）也会自动回退，不会卡在错误上。

**显卡加速是可选的，且不在源码包里**：`tools\llama\bin-cuda\` 约 808 MB，
需要的人把这套 DLL 放到该目录（或用环境变量 `TRANSE_LLAMA_DIR` 指向别处的 llama 根目录）。
没放就一律走 CPU，功能完整，只是一屏 1.1 s 而不是 0.16 s。

**Vulkan 后端实测没有收益**，所以没接：同样 11 行批量，CPU 1113 ms，Vulkan 1236 ms。
batch=1 的短请求上，Vulkan 的调度与显存往返开销盖过了算力优势。CUDA 的 kernel
启动开销低一个数量级，才是能吃到 GPU 的那条路。

加载约 1.2–1.6 s，退出时子进程会被收掉。切到别的模型会先关旧进程再起新的，
避免两份同时驻留。想换位置可用环境变量 `TRANSE_LLAMA_DIR` 指定 llama 根目录。

延迟上：CUDA 单句 30–70 ms、一屏 11 行 0.16 s；CPU 单句 90–340 ms、一屏 1.1 s。
即便如此仍**推荐保留术语词表在前**——常见界面词 0 ms 命中，模型只处理词表外的句子，
省下的不只是时间，还有显存里的 KV 缓存增长。

---

## 实测数字（本机，2560×1600 / 125% 缩放，24 逻辑核）

| 环节 | 耗时 |
|---|---|
| 抓帧（1444×887 窗口） | 20 ms |
| 分块差分（16×9） | 1.0–2.6 ms |
| OCR（整窗首帧，13 个文本块） | 317–450 ms |
| OCR（单条文字带） | 30–60 ms |
| 翻译（缓存命中） | 1–3 ms |
| 翻译（术语词表，11 条） | 74 ms |
| 翻译（本地 NMT，单句） | 60–120 ms |
| 翻译（Hy-MT3 混元，单句） | 90–340 ms（CPU）/ 30–70 ms（CUDA） |
| 翻译（Hy-MT3 混元，一屏 11 行批量） | 1.1 s（CPU）/ 0.16 s（CUDA） |
| 本地模型加载（int8 / fp32 / NLLB） | 2.6 s / 3 s / 4.4 s |
| 混元加载（含 llama-server 启动与预热） | 1.2–1.6 s |
| **稳态（画面不变）** | **≈ 25 ms/帧** |

画面不变时只有抓帧 + 差分开销，OCR 和翻译完全不跑。这是整个设计的关键——实时性来自"少做无用功"。

模型加载放在后台线程，界面不阻塞；同一时刻只常驻一个引擎。

---

## 浏览器扩展（网页翻译）

`extension/` 是 MV3 扩展（Chrome / Edge 通用）。浏览器里直接拿 DOM，**不需要 OCR**，
翻译决策链与桌面版是同一条——扩展把文本交给本地桥接，桥接调 `TranslateService`：

```
网页 DOM ─ 内容脚本（提取 / 过滤 / 视口优先 / 批量）
   ↓ chrome 消息 → 后台 fetch（host_permissions，不受页面 CORS 约束）
http://127.0.0.1:18765 ─ app/bridge.py
   ↓
缓存 → 术语词表 → 本地 NMT / Hy-MT3 → 云端（可选）→ 逐词兜底
```

桥接有两种形态，**同一时刻只跑一份**（端口互斥，绝不允许两份 Hy-MT3 同时常驻）：

| 形态 | 启动方式 | 说明 |
|---|---|---|
| 嵌入 | `run.bat` 启动桌面版即可 | 与界面共享同一引擎和缓存；界面切模型扩展立即跟着变 |
| 独立 | 双击 `run_bridge.bat` | 不开桌面界面，按 settings.json 自己加载引擎；端口被桌面版占用时自动退出 |

### 加载扩展

1. 先启动桌面版（`run.bat`）或 `run_bridge.bat`；
2. 打开 `chrome://extensions`（Edge 是 `edge://extensions`），右上角开启「开发者模式」；
3. 「加载已解压的扩展程序」→ 选项目下的 `extension/` 目录；
4. 打开任意网页，点扩展图标 →「翻译本页」。

自带测试页 `extension/test-page.html`（覆盖双语/替换、词表命中、中日英、代码跳过、
动态内容、划词）。file:// 页注不了脚本，用本地 HTTP 打开：

```bat
.venv\Scripts\python.exe -m http.server 8000 --directory extension
:: 浏览器访问 http://127.0.0.1:8000/test-page.html
```

### 功能与快捷键

- **双语对照（默认）**：按"叶子块"整段翻译，译文插在原文块末尾，原文零改动；
- **原位替换**：逐文本节点替换，链接 / 事件全保留，悬停显示原文。段内混排链接会被拆成
  碎片分别翻译，是该模式的已知取舍（与桌面版"行内间隔过大就拆区域"同理）；
- **划词翻译**：选中文字点旁边朱砂色「译」按钮，气泡显示原文 + 译文；
- **Alt+T** 翻译 / 恢复当前页；站点开关会被记住，下次打开同站自动翻译；
- 视口优先、24 条/批、会话内去重；MutationObserver 防抖重扫动态内容，SPA 换页检测；
- 中文 / 代码 / 标识符 / URL / 纯数字自动跳过（过滤规则移植自 `vision.should_translate`）；
- 图标由 `tools\make_extension_icons.py` 生成（Qt 离屏纯几何，不依赖 CJK 字体）。

### 安全边界

- 桥接只绑 `127.0.0.1`，局域网不可达；**不回任何 CORS 头**，只有扩展后台读得到响应；
- `/translate` 只认固定扩展 Origin：`chrome-extension://pofjhkjcbbglkkjkkakcpjlhnpcmbaml`。
  该 ID 由 `extension/manifest.json` 的 `key`（公钥）算出，改 key 必须同步改
  `app/bridge.py` 里的 `PINNED_EXTENSION_ID`（测试里有断言）。其他扩展、普通网页、
  无 Origin / `null` 一律 403；
- Firefox 的 `moz-extension://<uuid>` 是**每配置文件随机**的，无法固定。要用 Firefox 时，
  在 `about:debugging` →「This Firefox」里找到本扩展的 `moz-extension://` URL，
  把 UUID 追加到 `settings.json`：
  `"bridge_extension_origins": "moz-extension://这里填你的UUID"`
  （或环境变量 `TRANSE_BRIDGE_EXTENSION_ORIGINS`，多个用逗号分隔）。只接受完整
  扩展协议 Origin，`http(s)://` 永不放行；
- 请求体 1MB、单批 48 条、单条 2000 字符封顶；扩展弹窗只允许回环地址，
  不接受任意远端端点（与模型来源白名单同一思路）。

### 端口的坑

默认端口 **18765**。最初用 8765，落在本机 Hyper-V/WSL2 的保留端口段（8732–8831 等）里，
绑定直接被拒（`netsh interface ipv4 show excludedportrange protocol=tcp` 可查）。
再遇到就换：改 `settings.json` 的 `bridge_port`（或环境变量 `TRANSE_BRIDGE_PORT`），
扩展弹窗「高级」里填同一地址。

---

## 目录

```
app/
├── win32.py            DPI 感知、BitBlt 抓帧、窗口枚举、抓屏排除
├── vision.py           分块差分、行列重组、文本过滤、底衬取样
├── ocr.py              RapidOCR 封装（参数调优 + 固定画布）
├── translate.py        缓存 / 术语层 / 本地 NMT / LLM 分级
├── bridge.py           浏览器扩展本地桥接（127.0.0.1 HTTP，嵌入/独立两形态）
├── dict_zh.py          术语词表 334 条
├── store.py            ScreenDoc 区域文档
├── overlay.py          透明覆盖层 + 绘制
├── pipeline.py         感知 / 理解 / 表达 三环
├── main.py             主窗口（六页签）
├── ui_kit.py           界面令牌、样式表与基础控件
├── ui_models.py        模型管理页
├── ui_text.py          文本翻译页
├── ui_files.py         文件翻译页（文档 / PDF / 图片拖拽队列）
├── filetranslate.py    文件翻译后端（docx 段落 / PDF 与图片原位回写）
├── docparse.py         文档理解：文字层优先、扫描页 OCR、段落重组
├── models/
│   ├── registry.py     模型清单与来源白名单
│   ├── download.py     断点续传下载器
│   ├── nmt_onnx.py     Marian / NLLB ONNX 自回归解码
│   ├── llama_server.py GGUF 引擎（常驻 llama-server 子进程 + HTTP）
│   ├── sp_tokenizer.py 分词（tokenizers 优先，sentencepiece 回退）
│   └── engine_manager.py  后台加载 / 单实例常驻 / 换模型先收旧进程
├── selftest.py         逐段自测（无界面）
├── e2e_test.py         合成图端到端（--model=<id> 指定引擎）
├── live_test.py        真实窗口端到端
├── smoke_gui.py        覆盖层实拍
└── smoke_ui.py         三页签界面冒烟
```

---

## 自测

```bat
setup.bat                                       :: 一次性建环境（幂等）
run.bat                                         :: 启动
run_bridge.bat                                  :: 只开浏览器桥接（不开桌面界面）

.venv\Scripts\python.exe -m app.selftest        :: 逐段验证，不弹窗
.venv\Scripts\python.exe -m app.e2e_test --model=opus-mt-en-zh-int8
.venv\Scripts\python.exe -m app.live_test       :: 真实窗口
.venv\Scripts\python.exe -m app.smoke_gui       :: 覆盖层实拍（闪窗 6 秒）
.venv\Scripts\python.exe -m app.smoke_ui        :: 六页签截图
```

排查 DLL 加载问题时有个 PE 导入表工具：

```bat
.venv\Scripts\python.exe tools\pe_check.py .venv\Lib\site-packages\PySide6\QtCore.pyd
```

---

## 踩过的坑（都在代码注释里）

**OCR / 渲染**

1. **RapidOCR 默认 `limit_type: min`**：会把小图放大到最小边 736，一张 240px 高的截图变成 2764×736，单次 1.3 秒。改 `max` 后 160ms。
2. **onnxruntime 线程数**：默认按物理核数开线程，24 核机器上小张量推理被调度拖垮（800ms）。固定 4 线程后 240ms。
3. **onnxruntime 动态形状**：每遇到新的输入尺寸就要重做内存规划，约 700ms。所有 ROI 归一化到 960×{128,320,640} 三种固定画布后才稳定。
4. **覆盖层被自己抓到**：必须 `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`，否则会 OCR 自己渲染的译文，无限套娃。
5. **同一行两个按钮不能合并**：合并后底衬会把另一侧的按钮盖住，所以行内间隔超过 2 倍行高就拆成独立区域。
6. **字色取样不能取最暗像素**：橙底白字的按钮上最暗的是橙色，取出来字就隐形了。要先认主色当背景，再取偏离主色的像素。

**本地 NMT（本轮新增）**

7. **merged 解码器的 encoder KV 只在首步有效**：`use_cache_branch=True` 时返回的 `present.*.encoder.*` 是无效占位张量，形状塌成 `(0, heads, 1, head_dim)`，回灌进去第二步必崩。只能首步取一次，之后一直复用。
8. **Xenova 的 `tokenizer.json` 带坏 normalizer**：`{"type":"Precompiled","precompiled_charsmap":null}` 会让新版 tokenizers 的 Rust 侧直接 panic。加载前把该字段置 `null` 即可。
9. **不能自己再补 eos**：`post_processor` 已经补过 `</s>`，再追加会变双 eos。
10. **分词必须逐词切分**：导出用的是 `WhitespaceSplit + Metaspace + Unigram`，对整句做 sentencepiece 全局 Viterbi 切分结果不同。
11. **下载必须带 User-Agent**：hf-mirror 的 `resolve/main/...` 缺 UA 直接 403（API 路径不需要）。
12. **深色主题下卡片白底白字**：卡片固定浅色底时，所有子控件必须显式指定前景色，否则标题和按钮全部隐形。

**环境与启动（本轮新增）**

13. **`.bat` 必须 CRLF**：LF 行尾会让 cmd.exe 把 `cd /d "%~dp0"` 拆成单字符命令。写 bat 时显式用 `` "`r`n" `` 拼接，且不要带 BOM。
14. **工具会话里的 `python` 不等于用户的 `python`**：依赖装在注入的解释器里，用户双击 bat 用的是另一个，必然 `ModuleNotFoundError`。解法是项目自带 venv，bat 里写死 `.venv\Scripts\python.exe`。
15. **卸载 PySide6 子包会连带删主包文件**：`pip uninstall PySide6-WebEngine` 之后 QtCore 报 WinError 126（找不到模块）。修法是 `--force-reinstall --no-deps` 重装全套。
16. **调差分阈值不是游戏降噪的正解**：签名是相对块均值的二值哈希，本来就不怕全局亮度抖动；真正被粒子触发的是均值项，但抬高阈值会连真文字变化一起漏掉。正解是两帧确认 + 基线只在确认块上推进。

---

## 构建分发包

只发源码包，不出 exe 安装包或便携包。构建（仓库根目录执行）：

```
.venv\Scripts\python.exe tools/make_source_zip.py
```

产物 `transE-src-YYYYMMDD.zip`，约 35 MB（解压后约 81 MB）。脚本自带三项校验，任一不过即失败退出：

- 关键文件齐全：`setup.bat`、`settings.example.json`、`app/` 入口、`tools/llama/bin/llama-server.exe` 等；
- 排除项不混入：`models/`、`.venv/`、`data/`、`tools/llama/bin-cuda/`、任何 `.gguf` 与真实 `settings.json`；
- 脚本本身合规：`setup.bat` 必须是 CRLF + GBK、`settings.example.json` 里 `api_key` 必须为空。

包内 `tools/llama/bin/`（CPU 后端 65 MB）是必须的，默认模型走 `llama-server.exe`；`bin-cuda/`（808 MB）不进包，用户自行放置。模型权重一律不进包，由用户启动后在「模型」页下载。

---

## 已知限制

- 只做了窗口级捕获，**独占全屏游戏看不到覆盖层**，必须切无边框窗口。
- **运行中截不到译文**是故意的：覆盖层设了 `WDA_EXCLUDEFROMCAPTURE`，否则 OCR 会抓到自己渲染的中文，与原文不符就会反复重译（自我循环）。想看效果先点「暂停」，此时捕获已停，覆盖层会解除排除，系统截图和录屏就能拍到；点「恢复」会重新隐藏。
- 游戏档首次检出比桌面档晚约一帧（~83ms）。
- 本地 NMT 对孤立 UI 标签质量差，靠术语词表兜住；词表未覆盖的生僻术语仍可能错译。
- NLLB int8 量化后语义损伤明显（Save→拯救），体积也大，不建议实时场景使用。
- 全局热键被其他程序占用时会在界面里提示；框选翻译仍可从「文本翻译」页、功能条或托盘菜单进入。
- 跨显示器不同缩放未验证。
- 悬停取词只覆盖 UI Automation 曝露文本的标准控件；纯像素画面需框选。Windows OCR 对小号粗体表头召回有洞，表格提取已固定走 RapidOCR 密车道，不受影响。
- 「解释 β」需要可用的 OpenAI 兼容端点；未配置时只提示降级，不阻塞翻译与表格提取。
- 滚动复用、inpaint 都还没实现，接口留在文档里。
- 模型来源是代码里的白名单，不支持填任意 URL——ONNX 可携带自定义 op，等价于可执行内容。
- `setup.bat` 在没有 Python 时会自动安装官方 3.13.9；指定已有解释器用环境变量 `BASEPY`。
- 浏览器扩展：原位替换模式对段内混排链接按碎片翻译；`chrome://` 等内部页与 file:// 页不支持；
  桥接端口若落在 Windows 保留段需手动换（见「浏览器扩展」一节）。

