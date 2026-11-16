# T6 准备阶段：复现与运行说明

2026-10-29更新：第36—39轮离线实验流程已通过[独立验收](../T6-离线实验流程验收.md)，可使用 `formal-selfcheck --limit 6` 与 `--resume <批次目录>`。完整任务、输入、种子、参数和提示均按本批冻结值运行；正式实验仍未启动。本文第四至七节主要描述旧200次合成演练的 `freeze/run/verify/index`，其中摘要校验与尾部恢复保证不应直接套用到新自检入口。

> 本目录属于 **T6 准备阶段**：只做**离线合成演练**与交付材料。
> 演练结果一律标注「合成演练，非正式论文实证」；**不冒充正式实验**。

## 一、这一轮交付了什么

| 交付物 | 路径 |
| --- | --- |
| 离线实验模块（命令行） | `experiments/`（`python -m experiments ...`） |
| 冻结清单（源码哈希 / 参数 / 种子 / 任务 / 夹具 / 环境） | `docs/实施/证据/T6-准备阶段/冻结清单.json` |
| 200 次逐条记录（JSONL / CSV） | `docs/实施/证据/T6-准备阶段/逐条运行.jsonl`、`逐条运行.csv` |
| 汇总与报告 | `docs/实施/证据/T6-准备阶段/汇总.json`、`合成演练报告.md` |
| 证据索引（引用已有成果） | `docs/实施/证据/T6-准备阶段/证据索引.json`、`证据索引.md` |
| **正式实验方案 v1（规则定稿，数据待冻结）** | `docs/实施/T6-准备阶段/正式实验方案-v1.md` |
| **正式实验空模板（结果字段全 null）** | `docs/实施/T6-准备阶段/正式实验模板.json` |
| **正式流程的离线实现（第 36—39 轮）** | `experiments/formal.py` + 自检入口 `python -m experiments formal-selfcheck`（支持 `--resume`；任务定义、请求侧配置、提示、计划与 GA 参数全部取自本批冻结） |
| **自检产出（独立目录，标注「离线流程自检」）** | `docs/实施/证据/T6-正式流程自检/<批次ID>/`（含 `候选批次.json`、两步冻结、逐条运行、CSV、汇总、报告） |
| **真实景点资料核实清单（候选资料包）** | `docs/实施/T6-准备阶段/真实景点资料核实清单.md`、`.json` |
| 五张可编辑 Mermaid 源图 + 渲染成品 | `docs/实施/T6-准备阶段/图/01..05*.mmd`、`.svg`、`.png` |
| 资料与许可清单 / 正式实验待办 / 答辩演示脚本 | 同目录 |
| 历史尝试留痕（工具自身缺陷期的记录） | `docs/实施/证据/T6-准备阶段/历史尝试/` |

## 二、边界（代码里也强制）

- **只跑合成数据**：`data/synthetic/SYN-DS-T0-v1.json`；真实名录 `data/real/...PENDING-1.json` 仍为「待核实、不可规划」。
- **不访问数据库**：演练只读合成样例与源码文件；测试用 `CaptureQueriesContext` 断言**零查询**。
- **不访问网络**：测试把 `socket.socket` 打成抛错，演练照常完成。
- **不调用真实模型**：模型耗时 / token / 费用一律 `null`（不适用），**不用 0 冒充实测**。
- **不改生产算法与核算**：只调用 `routesearch`（ga-1.1.0）与 `tripcalc`，冻结清单里记录二者源码 SHA256。
- **正式模式未就绪即拒绝**：`python -m experiments formal` 会明确报错，不允许靠改标签把演练变正式。

## 三、命令一览

在项目根目录执行（用项目自带虚拟环境）。**「写入」列标明该命令是否会改文件**：

| 命令 | 工作目录 | 是否写入 |
| --- | --- | --- |
| `.venv\Scripts\python.exe -m experiments freeze` | 项目根 | **写入**冻结清单（先校验旧证据，漂移则拒绝） |
| `.venv\Scripts\python.exe -m experiments plan` | 项目根 | 只读（只打印计划） |
| `.venv\Scripts\python.exe -m experiments run` | 项目根 | **写入**逐条记录/CSV/汇总/报告（幂等续跑） |
| `.venv\Scripts\python.exe -m experiments run --limit 4` | 项目根 | 同上（本次最多 4 次实际尝试） |
| `.venv\Scripts\python.exe -m experiments verify` | 项目根 | **只读**（不修复、不留存） |
| `.venv\Scripts\python.exe -m experiments index` | 项目根 | **写入**证据索引 JSON/MD |
| `.venv\Scripts\python.exe -m experiments formal` | 项目根 | 只读（**明确拒绝启动正式实验**，exit=2） |
| `.venv\Scripts\python.exe -m experiments formal-selfcheck` | 项目根 | **写入** `docs/实施/证据/T6-正式流程自检/<批次ID>/`（JSON/CSV/Markdown） |
| `.venv\Scripts\python.exe -m experiments formal-selfcheck --limit 6` | 项目根 | 同上（小批：本次最多 6 次实际尝试） |
| `.venv\Scripts\python.exe -m experiments formal-selfcheck --interrupt-after 2` | 项目根 | 同上（模拟中断，留 `start` 记录并计入分母） |
| `.venv\Scripts\python.exe -m experiments formal-selfcheck --resume <批次目录>` | 项目根 | **写入**同一批次（复用已持久化候选；终态跳过、异常/中断重试并递增 attempt） |
| `.venv\Scripts\python.exe -m experiments formal-selfcheck --provider real` | 项目根 | 同上，但用**真实模型适配**（`--provider real` 即明确选择；使用既有共享 AI 预算，配置不全时在发送前阻断）。默认仍是 `scripted`（本地替身） |
| `.venv\Scripts\python.exe manage.py test --noinput experiments.tests_formal_real` | 项目根 | 使用测试库（真实适配的定向测试；MockTransport，不发真实请求） |
| `.venv\Scripts\python.exe manage.py test --noinput experiments` | 项目根 | 使用测试库（不改主库） |
| `.venv\Scripts\python.exe docs\实施\验证\T6-图渲染.py` | 项目根 | **写入** `图/*.svg`（补边距，幂等）与 `图/*.png`（仅校验通过时替换），另写 `T6-第35轮-图渲染.json` |
| `.venv\Scripts\python.exe docs\实施\验证\T6-恢复边界核验.py` | 项目根 | 临时目录内读写，跑完清理 |

## 四、写入顺序、幂等与去重口径

**旧合成演练的写入顺序**：`freeze` / `run` / `all` 都**先只读校验旧清单与旧逐条记录**，
通过后才允许写入。校验不通过（清单自身不一致、冻结漂移、混合批次、记录身份或引用不符、
文件损坏）时**不写任何文件**，旧证据字节完全不变。清单写入用**同目录临时文件 + 原子替换**。

- 逻辑 run 键：`任务|组别|种子`；JSONL 逐行追加，`kind` 为 `start` / `complete` / `failed`，
  每条都带 `record_schema`。
- **行数 ≠ 逻辑 run 数**：一个逻辑 run 正常会产生 `start` + `complete` 两行（失败则 `start` + `failed`），
  重跑还会继续追加。汇总里 `record_lines` 报实际行数，`denominator` 报去重后的逻辑 run 数。
- 续跑时：`complete` 且 schema/摘要/自校验/身份/参数/输入引用/候选来源全部通过 → 跳过；
  `start` 无后续（中断）与 `failed` → **保留原记录**并重跑，旧记录不删不覆盖。
- **同一逻辑 run 只计一次分母**：汇总按逻辑 run 取最后一条记录；中断、失败、异常都进分母。
- 任一记录属于**其它冻结摘要 / 缺摘要 / schema 不符 / 非法 `kind` / `run_key` 与身份不符** →
  **受控拒绝**（不覆盖旧证据）。注意：记录里的 SHA256 只用于发现**意外损坏**，
  它不承诺防住「故意重算摘要」，因此不引入 HMAC。
- `--limit N` 限制**所有实际尝试**（含抛异常的尝试），异常也计入。
- **解析与恢复分离**（第 31 轮修正）：
  - `read_records` **只读**解析，返回「完整记录 + 待恢复尾部信息」，**不写任何文件**；
  - 只有**清单校验 + 全部完整记录的身份/批次/引用校验都通过**之后，才调用 `repair_tail`：
    先原子留存**原始尾部字节**，再用原子替换把日志修复到最后一个完整行；
  - **尾部半行**：原始字节另存为 `逐条运行.jsonl.tail-<时间>-<随机>.bak`（名称**唯一**，同秒多次不覆盖），
    主文件恢复到最后一个完整行，未完成的 run 会被重跑；
  - **中间坏行**：受控拒绝，且**不修改原文件**；
  - 因此「异批 + 半行」这类组合边界也满足：**拒绝时目录内所有文件字节不变、且不新增任何文件**；
  - CLI `freeze` 与 `verify` 在检查路径上**真正只读**（`verify` 只报告尾部半行，不恢复、不留存）。

## 五、冻结内容改变时怎么办

1. 改动会影响结果的冻结内容（schema、任务定义、夹具、参数、种子、数据集、`routesearch`/`tripcalc` 源码）后，
   `content_digest` 会变化；
2. 此时**不要**在原文件上续跑：把整批证据（清单 + 逐条 + 汇总 + 报告）移到 `历史尝试/<批次名>/`；
3. 重新 `freeze` → `run` → `index`，得到新批次证据（例如第 29 轮整批已归档为
   `历史尝试/第29轮-571e3fb6/`，第 30 轮用 schema 2 重跑为新批次）。

## 六、本轮实际结果（详见生成报告）

- 当前批次 `7cd76b33…`（清单 schema **2**；内容摘要见 `冻结清单.json`）；算法版本 `ga-1.1.0`（未改动、未调参）。
- 200 次演练（**400 行** JSONL = 200 `start` + 200 `complete`）：**核算通过 140**、
  **预算内未发现可行解且有约束冲突 20**、**资料缺失（缺路段/未知票价）40**。
  > 口径说明：20 次是「**预算内未发现可行解**」并列出具体核算冲突，**不是**宣称全局无解
  > （有限预算搜索不能推出全局无解；只有独立穷举证明才谈证明范围）。
- 续跑证明：再次 `run` → `attempts 0 / skipped_complete 200`，分母仍为 200（不重复计数）。
- 四段计时（本机实测，p50）：构建 0.6 ms、**搜索 71.6 ms**（p95 85.1 / max 95.5）、
  序列化 0.03 ms、端到端 72.1 ms；GA 内部自测 p50 71 ms（≤ 搜索段）。
- 工具自身的缺陷与失败留痕见 `docs/实施/T6-第30轮回执.md` 与 `docs/实施/T6-准备阶段回执.md`。

## 七、证据索引口径

`证据索引.md` 把三类东西**分开**，并且**不把断言数说成独立场景数**：

- **核算断言（已索引 293 条）**：直接取自 `tests/test_timeline.py`、`test_remaining.py`、`test_corrections.py`、
  `test_validation.py`、`test_sample.py` 里**已有的手写断言**——每条登记情景 ID、人工独立预期值 /
  具体违规结果、测试函数、**断言行号**与**可运行定位**（`python -m unittest 模块.类.方法`）；
  期望值只解析断言里的字面量与 `tests/fixtures.py` / `tripcalc/codes.py` 的人工常量，
  **不调用 `calculate`**、不新建镜像测试；
- **准确计数**（第 32 轮校正）：
  - 已索引断言 **293** 条（落在 **75** 个测试函数里）；
  - 其中**核算用例 71 个**（函数体或其测试类 `setUp` 调用统一核算）、
    **夹具/适配器辅助测试 4 个**（都在 `tests/test_sample.py::AdapterTests`）；
  - 这 5 个模块测试函数里的**全部**断言是 **417** 条，其中 **124 条未被索引**
    （期望值不是字面量/人工常量）——**本索引不是全部断言的完整提取**；
- **其它独立预期（36 条）**：T0 独立手算 HC-1～HC-5、A01—A14 可观察预期、
  四基线小案例与仅返程扩展、测试函数 docstring 写明预期的情景；
- **测试函数级情景（439 条）**：只作**定位索引**；测试名称本身**不算**独立预期。

> 索引里的合计（329）是「独立预期**条目**」，**不是独立场景数**：
> 其中 293 条按**断言**登记，同一个测试函数可能贡献多条。

## 八、图表渲染说明（第 35 轮：交付 SVG 也带边距）

`图/` 下每张图有**三个**文件，关系如下：

| 文件 | 角色 | 谁生成 |
| --- | --- | --- |
| `<name>.mmd` | **源图**（Mermaid 源；业务语义与内容，本阶段不改） | 手写维护 |
| `<name>.svg` | **带边距的交付 SVG**：根标签已补画布边距，**直接打开/导入也完整不裁切** | mermaid-cli 生成后由 `T6-图渲染.py` **就地**补边距 |
| `<name>.png` | 位图成品，**由最终 SVG 导出**（本机 Chrome，2 倍设备像素比） | `T6-图渲染.py` |

补边距的做法与幂等保证：

- 交付 SVG 的根标签写入两个标记属性：`data-t6-source-viewbox`（**mermaid 原始 viewBox**）与
  `data-t6-padding-margin`（本次边距）；
- 每次运行都**先按原始 viewBox 归一化、再加边距**，所以**反复生成不会无限叠加边距**
  （实测：连续两次运行，5 个 SVG 的 SHA-256 **完全不变**，`svg_rewritten=false`）；
- mermaid 重新生成 SVG（没有标记）时视为首次，只补一次边距。

### 渲染环境与依赖（**临时依赖，不属于项目**）

| 项 | 值 |
| --- | --- |
| Mermaid CLI | `@mermaid-js/mermaid-cli` **12.0.0**，装在**项目外**临时目录（如 `%TEMP%\t6-mermaid`）——**项目依赖锁未改**，该目录可随时删除重建 |
| 浏览器 | 本机 Chrome：`C:\Program Files\Google\Chrome\Application\chrome.exe` |
| 浏览器配置 | puppeteer 配置文件需 `{"executablePath": "<Chrome 路径>", "args": ["--no-sandbox","--disable-gpu","--disable-dev-shm-usage","--hide-scrollbars"]}`；**必须无 BOM 的 UTF-8**（带 BOM 会让 mermaid-cli 的 `JSON.parse` 直接失败） |
| 离线条件 | 依赖准备步骤 0 需要联网或已有本地缓存；完成后两个渲染步骤均**离线**（本机渲染）；**不上传**任何图或代码到在线渲染网站，**不安装**常驻服务 |
| 成品尺度 | 详图为 2 倍设备像素比的高分辨率图（画布宽 1278–3394 CSS px）。**缩放查看没问题，但不承诺每张都能直接塞进 A4 正文**——正文里建议按需拆分、放大或横排 |
| 临时目录 | 脚本只清理**本次 `mkdtemp` 返回的确切路径**（并校验解析后的绝对路径位于预期临时目录内）；**不扫描、不按前缀或年龄清理任何旧目录** |

### 复现命令（**Windows PowerShell，可照抄**）

`mmdc.cmd` 是 **Windows 批处理**，**不能用 `node` 执行**（`node mmdc.cmd` 会报错）；要用 `&` 调用或 `.cmd` 全路径。
**两个步骤都会写入文件**（第 1 步写 `图/*.svg`，第 2 步**改写 `图/*.svg` 补边距**并写 `图/*.png` 与渲染证据 JSON）：

```powershell
# 工作目录 = 项目根；$MM 为项目外临时依赖目录
$MM = "$env:TEMP\t6-mermaid"
# 0) 首次准备（仅一次）：装临时依赖 + 写无 BOM 的浏览器配置
& "C:\Program Files\nodejs\node.exe" "C:\Program Files\nodejs\node_modules\npm\bin\npm-cli.js" `
    install @mermaid-js/mermaid-cli@12.0.0 --prefix $MM
$json = '{"executablePath":"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe","args":["--no-sandbox","--disable-gpu","--disable-dev-shm-usage","--hide-scrollbars"]}'
[System.IO.File]::WriteAllText("$MM\pptr.json", $json, (New-Object System.Text.UTF8Encoding($false)))

# 1) 渲染 SVG（逐张；会写入 图\<name>.svg，此时是 mermaid 原始输出、尚无边距）
& "$MM\node_modules\.bin\mmdc.cmd" -i "docs\实施\T6-准备阶段\图\01-模块与架构.mmd" `
    -o "docs\实施\T6-准备阶段\图\01-模块与架构.svg" -p "$MM\pptr.json" -b white

# 2) 给交付 SVG 补边距（幂等）并由最终 SVG 导出 PNG（校验后原子替换；会写入 图\*.svg 与 图\*.png）
& "C:\Users\JG\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe" `
    -B -X utf8 "docs\实施\验证\T6-图渲染.py"
```

> 第 2 步用**带 Pillow 的运行时 Python** 才能跑像素级边界检查；用项目 `.venv` 的 Python 也能渲染，
> 但会如实标注「未安装 Pillow，跳过像素边界检查」。

### 边界（裁切）问题的处理与证据

- 第 33 轮图 05 的**左侧状态边与标签被裁切**；第 34 轮先在 PNG 侧修好；**第 35 轮把边距写进交付 SVG 本身**，
  因此**直接打开或导入 SVG 也完整**；
- 交付 SVG 画布四周各扩 **36 px**（`viewBox` 由 `4 4 W H` 变为 `-32 -32 W+72 H+72`）；
- PNG 由**最终 SVG** 导出，并做**像素级边界检查**（量非白内容外接框到画布四边的距离）：
  当前五张图四边最小留白 **76 px**（2 倍尺度≈38 CSS px）；
- 证据：`docs/实施/证据/T6-第35轮-图渲染.json`（含每张的原始/交付 viewBox、是否改写 SVG、浏览器退出码、
  PNG 签名/尺寸、四边距离、临时目录清理结果）；任一张失败时**保留原成品**并记失败原因，不把失败说成成功。

## 九、口径提醒（答辩时也要说清）

- **「合成演练里的核算通过」≠「正式论文实验完成」**：演练用的是**合成数据 + 人工夹具**，
  只能说明流程可复现、口径可核查；正式实验的规则见
  [正式实验方案-v1.md](正式实验方案-v1.md)（**规则定稿、数据待冻结**），
  机器可读空模板见 [正式实验模板.json](正式实验模板.json)（`results` 区块叶子全 `null`）。
- **不宣称无解**：演练里那 20 次只写「**预算内未发现可行解**」并列出具体核算冲突，
  不从有限预算搜索推出全局无解；故障注入的 40 次（缺路段/未知票价）是**人工注入**，
  与真实资料缺失分开标注。
- 两组实验只差「固定位置的候选替换」：准备阶段演练的 B 组=**人工手写夹具**（`fixture/manual`）；
  正式实验的 B 组才是**模型候选**。演练**不能**据此写「AI 优于纯 GA」。
- 质量比较只对**双边都正式通过**的配对进行，且用**词典序**：
  **兴趣分取最大 → 计划景点数取最大 → 交通耗时取最小**；单边成功与双方失败单独报告；
  **不得**偷换成加权总分。
- 未知不当零：未知金额、未发现可行解、中断分别统计；模型耗时/token/费用为 `null`（不适用），
  **不用 0 冒充实测**；费用口径分「服务 usage / 本地保守占用 / 按冻结价格估算 / 可核实实际扣费」四类。
