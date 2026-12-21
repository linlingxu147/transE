# 游戏文件预翻译（离线模式）实现方案

面向纯单机游戏：把游戏自带的文本资源抽出来批量翻译，再回写成补丁。
与实时 OCR 链路共用同一批本地模型，区别是输入是文件、产出可回写、错了会崩游戏，
所以多了一道「守门」层。

代码位置：`tools/gametrans/`。不依赖 PySide6，可单独当命令行工具跑。

## 一、整体分层

```
游戏目录 ──extract──► units.jsonl ──translate──► translations.jsonl ──validate──► report.md
                                                                    └──build──► patch.zip ──apply──► 游戏目录
                                                                                            └──restore──► 备份还原
```

五层各管一件事，互不耦合：

| 层 | 文件 | 职责 | 换掉它的代价 |
| --- | --- | --- | --- |
| 适配器 | `adapters/*.py` | 一种格式一个类，抽取 + 回写 | 几十行，翻译层不动 |
| 单元 | `units.py` | 统一 `(file, path, source, context, max_len)` | 基本不用动 |
| 翻译 | `translator.py` | 批量推理，接本地模型 / OpenAI 兼容接口 | 换模型只改一行 |
| 守门 | `guard.py` | 占位符、退化、长度、换行、语种 | 规则可独立迭代 |
| 工程 | `project.py` | 流程编排、清单、备份、回滚 | 不动 |

关键设计：**适配器只做格式，不做翻译；翻译层不知道文件长什么样**。
新增一个游戏格式只需要写 `extract` 和 `repack` 两个方法，其余全部复用。

当前已实现的适配器：

| 适配器 | 扩展名 | 覆盖 |
| --- | --- | --- |
| json | `.json` | RPG Maker MV/MZ、各类语言包 |
| csv | `.csv` `.tsv` | Godot / Unity 本地化表 |
| text | `.txt` `.strings` `.lang` | 按行存放的脚本 |
| marshal | `.rxdata` `.rvdata` `.rvdata2` | RPG Maker XP / VX / VX Ace（纯 Python Marshal 子集） |
| locres | `.locres` | Unreal Engine 编译本地化资源（v0–v3） |
| renpy_tl | `.rpy` | Ren'Py 译文文件（`translate` 块 / `old`-`new`） |
| texture | `.png` `.jpg` `.jpeg` `.bmp` `.webp` | 贴图里画死的字（OCR → 擦除 → 回写） |
| **po** | `.po` `.pot` | gettext 语言包（含 msgctxt / 复数 / 多行，跳过 fuzzy） |
| **xml** | `.xml` `.resx` | Android `strings.xml`、.NET `.resx`、通用 `<string>`/`<value>` 节点 |
| **yaml** | `.yaml` `.yml` | YAML 语言表（`key: value` 标量，保留注释/缩进） |
| **ini** | `.ini` `.cfg` `.conf` | INI 配置里的 UI 文本（section 作上下文） |
| **lua** | `.lua` | Lua 表里的字符串赋值（`key = "..."`） |
| **apple_strings** | `.strings` | Apple `"key" = "value";`，与逐行 text 靠内容嗅探区分 |

两个二进制适配器都带**写后自检**：序列化完立刻重新解析、逐字段比对，
不一致就拒绝落盘。`python -m tools.gametrans selftest` 用合成文件验证
恒等往返（读→写字节不变）、翻译往返、编码保留与 `.strings` 嗅探消歧，
不需要任何真实游戏资源。

**格式识别准确性**：`pick()` 先按扩展名筛候选；同一扩展名有多个适配器时
（目前仅 `.strings` = 逐行 text / Apple 赋值），按各适配器 `sniff()` 的内容
置信度选择。Apple 适配器见到成行的 `"k" = "v";` 就胜出，否则保持老的逐行
行为——老文件判定不变。

**编码兼容性**：文本适配器统一经 `encoding.py` 探测——有 BOM 认 BOM（含
UTF-16 字节序），无 BOM 先试 UTF-8 严格解码，再在 cp932 / GB18030 / Big5 /
cp1252 / latin-1 间按「自然语言词形 + 控制字符占比」打分选最优。探测结果
（编码 + BOM + 换行风格）随句柄带到回写，**原样保留**：补丁文件与原文件只在
译文处不同。老游戏常见的 Shift-JIS 日文、GBK 中文不再整文件跳过。

**编码降级边界**：日译中时目标汉字可能超出原编码（cp932 表示不了「译」字）。
这种情况下回写自动升级到 UTF-8 + BOM，保证补丁能产出、不中途抛异常；但游戏
引擎若按 cp932 读取会乱码——要让这类游戏真正显示中文，得改引擎字库读取逻辑，
超出本工具范围。补丁的 `extract-report.md` 会记下原编码，便于定位这类文件。

## 二、数据契约

`units.jsonl` 每行一个文本单元：

```json
{"uid":"a1b2c3d4e5f6a7b8","file":"data/items.json","path":"[0].description",
 "source":"A sturdy blade. Deals {0} damage.","context":"items","max_len":null,"tags":[]}
```

`path` 是文件内定位表达式（`a.b[2].c`），回写时按它精确落位；`uid` 由
`file + path` 哈希而来，保证同一份工程多次运行结果稳定，可断点续跑。

`translations.jsonl` 每行一条结果，带上判定：

```json
{"uid":"...","src":"...","dst":"...","engine":"model|glossary|verbatim",
 "severity":"ok|review|reject","issues":["缺失占位符 '{0}'×1"],"repairs":[]}
```

三个约定：

- `severity=reject` 的条目**不进入补丁**，该条目在游戏里保持原文——宁可少翻，不可改坏。
- `glossary.json`（`{原文: 译文}`）命中即权威，不送模型。短 UI 标签上小模型错得离谱，术语表是最便宜的修复手段。
- `overrides.json`（`{uid: 译文}`）用于同文不同义的单条覆盖，例如 `Cast` 在菜单里是「施法」、在演职员表里是「演员」。

## 三、守门规则（预翻译的关键）

实时模式下译文错了只是难看；文件模式下错了会让游戏崩在加载阶段。当前规则：

1. **占位符多重集合比对**：`{0}` `%s` `<color=#f00>` `[name]` `\n` `&amp;` 必须一一对应，缺一个或改一个直接 reject。
2. **退化检测**：小模型会输出「打打打打打打」「项目项目项目」，先剥掉占位符再查周期性重复，避免把 `#ff0000` 里的四个 0 误判。
3. **长度约束**：`max_len` 存在时（定长缓冲区）超长直接 reject。
4. **换行数 / 首尾空白**：结构变化降级为 review，不阻断打包。
5. **语种合理性**：英文原文配回一份纯英文，判定为未翻译。

**自动修复只做一件事**：补回被吞掉的结束标签（`<color=#f00>x` → 补 `</color>`）。
这类修复不改变语义、结果唯一，值得自动做；占位符绝不自动补，补在哪都没有依据。

## 四、命令

所有命令都在 transE 仓库根目录执行（`tools` 是包，换个目录就 import 不到）。
`--work` 建议写绝对路径。

```powershell
# 0. 没有目标游戏时，先用合成目录验证流程
python -m tools.gametrans demo --dir "%TEMP%\gt_demo"

# 0b. 二进制适配器自检（Marshal 恒等往返 / locres v0-v3）
python -m tools.gametrans selftest

# 1. 抽取（默认扫全部已登记格式，二进制靠扩展名自动识别）
#    文本：json/csv/tsv/txt/strings/lang/po/pot/xml/resx/yaml/yml/ini/cfg/conf/lua/rpy
#    二进制：json/rxdata/rvdata/rvdata2/locres + 贴图 png/jpg/jpeg/bmp/webp
#    抽取后在 work 目录生成 extract-report.md：每个文件的适配器/编码/单元数 +
#    全部解析失败与无适配器的文件，乱码或漏抽时先看它。
python -m tools.gametrans extract "D:\Games\SomeGame" --work work\somegame

# 2. 翻译（stub 用于验证流程，不出网不加载模型）
#    源语言不是英文时必须显式给 --source，日文游戏传 ja
python -m tools.gametrans translate --work work\somegame --backend local --model hymt3-1.8b-q4
python -m tools.gametrans translate --work work\somegame --backend local --model nllb-200-600m-int8 --source ja

# 3. 质检，reject 非 0 时退出码为 1；会顺带检查字体覆盖
python -m tools.gametrans validate --work work\somegame

# 3b. 字体坏了：css 加 fallback，或直接用系统中文字体替换子集
python -m tools.gametrans fonts --work work\somegame --fix css
python -m tools.gametrans fonts --work work\somegame --fix replace

# 4. 打包 / 回写 / 还原
python -m tools.gametrans build  --work work\somegame
python -m tools.gametrans apply  --work work\somegame patch-20261205-2335.zip
python -m tools.gametrans restore --work work\somegame
```

## 五、实测结果

**合成演示（28 条文本）**

| 模型 | 吞吐 | reject | 备注 |
| --- | --- | --- | --- |
| opus-mt-en-zh-int8 | 12.9 条/秒 | 6 / 28 | `Fight`→「打打打…」、`Quit`→「报到」 |
| hymt3-1.8b-q4 | 17–22 条/秒 | 1 / 28 | 句子质量明显更好，仍会丢 `</color>` |

按 3 万条文本估算，1.8B 模型端到端约 30 分钟，瓶颈在抽取与回写而不是推理。
真正的瓶颈是**术语一致性**：`Cast` 在菜单和演职员表里是两个词，模型无法自己区分。

扩展演示（6 文件 38 条，含 `.rvdata2` 与 `.locres`）用 hymt3-1.8b-q4 实跑：
地图名 `Ashen Vale→灰谷`、对话 `The gate is sealed.→闸门已密封。`、
选项 `Fight/Flee→战斗/逃`、locres `Gold: {0}→金币：{0}`（占位符保留），
脚本行 `$game_party.add_item(1,1)` 原样未动，`restore` 后 6 个文件全部还原。

**真实格式文件（从公开仓库下载，非自造）**

| 样本 | 来源 | 结果 |
| --- | --- | --- |
| `ver_0..3.locres`（285/269/333/333 B） | `stas96111/pylocres` tests | 四个版本号全部解析正确，序列化后与原文件**字节恒等** |
| 16 个 `.rvdata2`（Actors…Weapons） | `dazedanon/DazedTL` tests/fixtures/ace | 全部解析 + 恒等往返；其中 12 个含文本，41 条单元回写后重新解析通过 |
| 13 文件 / 50 条（41 rvdata2 + 9 locres） | 上两者拼成「真实游戏目录」 | nllb-200-600m-int8 ja→zh：3.9 条/秒，通过 49 / 复核 1 / **拒绝 0**，`gate_ok=true` |

真实日文文本暴露的问题，比合成数据多得多：

- `HPを500回復する。` → `恢复500个HP.`，`いい天気ですね。` → `现在天气很好.`，句子层面可用。
- 带 RM 控制码的 `\C[2]アリス\C[0]：「ようこそ、旅人さん。」` 被 NLLB 译成空串 → 守门按 reject 处理并保留原文；加术语表或 overrides 后可正常出译文。
- 含裸控制字符（`\x01`、NEL `\x85`、`\u2028`）的字符串：模型会把它吃成 `,,,,,,`。现在这类字符串**直接不送模型、保持原文**，因为它们是引擎内部标记，改了反而可能崩。
- `translations.jsonl` 曾因 `str.splitlines()` 在 `\x85 / \u2028` 上把一条记录劈成两行而读崩。改为按 `\n` 逐行读，并对中断写坏的末行只告警跳过。

## 六、字体（阶段三，已完成）

译完出方块是预翻译最常见的翻车点，所以单独一层 `fonts.py`，不混进适配器：

- `scan(root)`：先从 `@font-face` CSS 里取 webfont 的 family，再扫全目录 `ttf/otf/ttc/woff/woff2`。
- `analyze(root, texts)`：用 fontTools 读 cmap，统计译文用字里有多少字形缺失；再用约 300 个常用字探针判断「这套字体到底能不能显示中文」。
- `fix_css`：**只给使用了该 family 的普通样式规则追加 fallback**，绝不改 `@font-face` 里的 `font-family`（那是命名描述符，写成列表会让整条 `@font-face` 失效）。
- `replace_font`：从系统中文（`msyh.ttc` 优先）子集化，保留原文件名与容器格式（woff/woff2 flavor），原文件写 `.orig` 备份。

实测：造一个 `www/fonts/GameFont.woff`（仅 ASCII，95 字形，5624 B），检查直接报「无法显示中文 / 缺 1 字（译）」；
`--fix replace` 后替换为 19148 B 的中文子集，复检「所有字体都能覆盖译文」；`--fix css` 只改使用规则：
`body, .window { font-family: GameFont, 'Microsoft YaHei', sans-serif; }`，`@font-face` 内保持 `font-family: GameFont;` 不变。

## 七、界面（阶段四，已完成）

`app/ui_game.py` 的 `GamePage` 已挂到 transE 主窗口第 4 个页签「游戏汉化」：

- 游戏目录 / 工程目录（留空则 `<游戏父目录>/_transE/<游戏名>`）、源语言、后端三行参数。
- 抽译质包写还一条动作链：抽取 / 翻译 / 质检 / 字体 / 打包 / 回写 / 还原 / 打开工程目录。
- 进度条 + 运行日志（接管 `Project` 的 `sink`）+ 质检结果表（文件/位置/原文/译文/状态，双击改译文写 `overrides.json`）。
- 重活全在 `GameWorker(QThread)` 里跑，UI 不卡；字体修复的模态框在 offscreen 平台自动跳过，避免无头测试卡死。

实测：offscreen 与真实 Windows 都跑通「抽取→翻译→质检」，表格 38 行，改一条译文后 `overrides.json` 正确落盘。

## 八、分阶段推进

- **阶段一（已完成）**：文本型格式闭环。覆盖 RPG Maker MV/MZ 的 `data/*.json`、
  Godot 的 CSV 翻译表、Unity 的 CSV 本地化、以及各种 `strings/*.txt`。
- **阶段二（已完成，两个二进制适配器）**：
  - ✅ RPG Maker XP/VX/VX Ace 的 Marshal（`.rxdata/.rvdata/.rvdata2`）：纯 Python
    子集读写，事件文本按命令码白名单抽取（401/405/102，XP 另含 101），脚本命令
    355/655 与资源名天然排除；真实文件恒等往返通过。
  - ✅ Unreal `.locres`（v0–v3）：布局对照 CUE4Parse 的 `FTextLocalizationResource`
    核对，只改译文、命名空间/键/源串哈希原样保留，不重算 CRC；真实文件四版本字节恒等。
  - ⏳ Unity AssetBundle / TextAsset：需要 UnityPy 与真实 bundle 才能验证，待目标游戏。
  - ⏳ Godot `.pck` / `.translation`：需要 godotpcktool 或二进制翻译表解析，待目标游戏。
- **阶段三（已完成）**：字体覆盖检查 + CSS fallback + 中文子集替换，见第六节。
- **阶段四（已完成）**：接入 transE「游戏汉化」页签，见第七节。

## 九、风险与回滚

- **不原地改**：`build` 产出镜像目录 + `manifest.json`（含前后 sha256），`apply` 才落盘。
- **哈希守卫**：游戏更新后源文件哈希变了，`apply` 直接跳过该文件，不会把旧译文盖到新资源上。
- **一次备份**：`backup/` 只写第一次，避免第二次 apply 把「已翻译版本」当成原始备份。
- **合规边界**：只做纯单机、无联网校验、无反作弊的本地资源。带校验或联网下发的游戏一律不碰。

## 十、验收标准

1. `validate` 的 `reject` 为 0 才能打包，`gate_ok=true`。
2. 打包后游戏能正常启动、进入菜单、触发一段对话、打开物品栏，四项全过才算可用。
3. 任意时刻 `restore` 能回到原始文件，且原始文件 sha256 与备份一致。
   （真实样本实测：13 个文件回写后还原，13 个 sha256 全部与 `manifest.json` 的 `sha256_before` 一致。）
4. 内容更新后重跑，未变动的条目复用旧译文（`resume`），只有新增条目走模型。