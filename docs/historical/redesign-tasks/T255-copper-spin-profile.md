# T255　铜催化专项 · 混合基组、开壳层证据与跨自旋态剖面

**正式工单 · 2026-12-14 · 负责人及独立监督方审定**

用一组合成含铜小分子走通严格输入、分段解析、热化学和能量剖面。验收时应能回答两个问题。输入为每个中心指定了什么基组和赝势，结果证据能否与之对应？不同自旋态的相对自由能是否使用了同一参考态和可比的方法？

## 分支与目标

- 基线为 Auto-Gaussian `a0cc6c9a53b34a95077fa3237af021aa55b4b17e`。分支 `codex/t255-copper-spin-profile`。使用独立工作树，一张工单、一个草稿 PR。不得复用 Slurm 验收工作树。
- 本单采用纯离线实现和同一 HEAD 的 CI。以 Cu 为首个过渡金属回归对象，解析按元素和中心处理。其他金属的可用范围按真实覆盖记录，不由一个 Cu 例子外推。
- 防止仅凭相同的 `GenECP` 字样合并不同方法，防止把不同多重度混成一组构象布居，或把跨自旋态能量差报成反应能垒。

### 基线证据

| 链路 | 已核实的行为 | 本单需要填补的缺口 |
|---|---|---|
| Gaussian 输入 | `gaussian_input.py` 已识别 Cu 并核对电子数奇偶。合成中性 Cu/H 的多重度 1、3 通过该层，2 被拒绝 | 元素可读和奇偶相容只能证明输入层行为 |
| 通用基组 | 同一组带附加段的 `Gen`、`GenECP` 样例在严格路径被拒绝。放宽路径接受语法，保留 `method_verified=false` 和跳过项 | 可复核的中心覆盖、基组及 ECP 定义 |
| 开壳层 | `_parse_outputs.py` 已提取末次 SCF 的 `s2`、湮灭后值、行号及波函数稳定性证据 | 把证据绑定到实际供能的计算段与电子态，明确缺失和冲突 |
| 剖面 | `_profile_sources.py` 的 `protocol()` 明确拒绝自定义基组。`profile.py` 要求有序极小点与 TS 交替并比较物种方法 | 支持完整来源，保留同面计算，另列跨态比较 |
| 文档 | `profile.md` 为 283 行，现行测试上限为 285 行。`docs/ag-nci-1.md` 第 14 行仍写“仅 default PBS” | 合并重复内容并对齐 T252 的非默认 PBS 行为 |

以上输入观察来自内存中的合成解析样例。未调用 Gaussian，未生成 Attempt，未验证任何具体铜催化计算方案。

## 允许改动的路径

以下为本单范围，按实际需要修改。花括号内逐个列出文件名。

- `ag/src/ag/{gaussian_input,attempt}.py`，以及新增的 `ag/src/ag/_gaussian_basis.py`。严格输入、冻结与复核共用同一解析逻辑。
- `ag/src/ag/{_parse_outputs,facts,thermo,_profile_sources,profile}.py`。分段来源、热化学一致性、跨态比较及 JSON、Markdown 输出。
- `ag/tests/test_t255_copper_spin.py`（新增）及 `ag/tests/test_{gaussian_input,gaussian_relaxed,method_protocol,facts_semantics,gaussian_sections,thermo,profile,profile_consistency}.py`。仅补充覆盖，不放宽已有断言。
- `skills-next/auto-g16-recipes/cards/{profile,thermo}.md`、`skills-next/auto-g16-recipes/SKILL.md`、`skills-next/auto-g16-study/SKILL.md`。写明离线分析入口与人工判读边界。
- `ag/README.md`、`docs/{DEVELOPING,ag-facts-1,ag-nci-1}.md`、`docs/redesign-tasks/T255-copper-spin-profile.md`。用实际实现对齐说明与工单。

- `ag/tests/test_counterpoise.py` 仅补齐原 CP 拒绝用例的普通 Gaussian 合成 Gen 输入，保留原断言。
- `skills-next/tests/test_card_consistency.py`、`ag/tests/test_thermo_sections.py` 仅新增覆盖。仅当必须调整 profile 参数时允许修改 `ag/src/ag/cli.py` 的对应接线。采用 spec 文件实现则不改 CLI。

## 要做的

### 1. 让基组定义可以从冻结字节重建

1. 先支持显式笛卡尔坐标与可完整解析的内联 `Gen`、`GenECP`。逐个解析元素或中心选择器、基组块、终止符、ECP 对应中心和定义。区分全电子中心与使用 ECP 的中心。列出支持的命名和显式数据形式，未知语法给出所处段与原因。
2. 对缺失、冲突、重复定义、越界中心、残缺块及无法绑定的 ECP 拒绝严格输入。不得静默回退放宽路径。历史放宽输入保留原有标记和跳过项，不自动升级。
3. 同时保留原始字节哈希和可比较的定义。不同物种可含不同元素，按同一计算层中实际共有的元素和已映射中心检查一致性。指定同元素不同中心方案时，必须有明确对应关系。不能用整个输入文件哈希是否一致判断物种间方法是否相同。
4. `protocol(route, multiplicity)` 缺少冻结来源时继续拒绝通用基组。只有能核对输入、manifest、计算段与实际方法的调用方进入新路径。避免无意改变自主策略、取消改投、IRC、ASM 和 CP 对该共用函数的依赖。

5. 严格路径将 `Gen Pseudo=Read` 与 `GenECP` 作为等价输入，明确拒绝外部 `@filename`、可选中心如 `-Cu 0`、冲突或不一致的 `5D/6D`、`7F/10F`。测试自动补齐两个资源行后完整保留尾段，`verified_files()` 复核冻结字节与声明，既有主族包不变。缺少来源时 `backlog.py` 的基组标签回退为 `None`。

### 2. 让电子态和能量来源对应

- 分开核对 Opt、Freq 与单点修正的原子映射、电荷、多重度、R/U/RO、基组、ECP、基函数形式、色散与溶剂。网格沿用现有提示规则。保留分段行号和原始 route。
- 展示末次有效 SCF 的湮灭前后自旋期望值及稳定性来源。缺失保留未知，禁止借其他 Link1 段的数值补齐。电荷、多重度、目标态或方法来源冲突时，指出具体物种、Attempt、计算段与冲突字段。
- 沿用频率收敛、模式完整性、单点几何配对及 TS 振动方向审阅。氧化态、配位方式、目标自旋、破缺对称解和方法适用性由人审阅。不得用“正常终止”或一个自旋阈值自动签字。

### 3. 按自旋面分别计算，用共同参考态比较

- 在 `ag profile` 中显式指定多面比较，JSON 与 Markdown 同时列出各面结果和配对差值。给每条自旋面显式标识，分别列出本面物种、总多重度、参考态和来源。对多组分状态，禁止将片段多重度直接相加。无法确定耦合关系时保留待审阅。
- 同面路径沿用原有极小点、TS、元素与总电荷守恒、能垒和审阅要求。同一物种的构象集合不得混入其他多重度。自旋多重度不写入构象简并度或通道数。
- 跨态比较以明确配对的状态和共同参考态为基础。核对组成、总电荷、方法层级、温度、标准态与热化学设置。显式披露 R/U/RO 差异及比较依据。可比时输出带符号的 `ΔG(B−A) = G(B) − G(A)`、单位和两侧来源。缺乏共同参考时允许分面展示，不输出跨面差值。
- 不跨面生成普通 TS 步骤、Eyring 速率、选择性或循环能量跨度。不以相对能量交错声称已定位交叉点、验证跨面路径或证明自旋跃迁。直接 Attempt 与缓存 thermo 两条通路必须得出一致结论。

### 4. 同步精简卡片和修订旧入口

- 先合并 `profile.md` 中重复的共同参考态、简并度和动力学说明，通用速率解释链接现有 `kinetics.md`。保留八节、最小操作样例、结果判据、常见坑及历史卡片快照。交付净减行数，不抬高 285 行或 10 条常见坑的测试上限。
- `docs/ag-nci-1.md` 第 14 行改为“Multiwfn 仅支持 PBS 入口。入口须配置可用的 `programs.multiwfn`，如设置了 `allowed_templates`，其中须包含 `multiwfn`。”保留原安装路径说明、父 chk 绑定和科学核验，Slurm 继续拒绝。
- 当前方法表尚未开放金属和开壳层研究。文档区分离线工具能处理的证据与已获批准的研究方案。如需新增默认方法或修改方法表，列出依据和待负责人确认项，不代填决定或确认日期。

## 不允许

不调整调度、远程模板、授权、取消、自主规则或 SSH 配置。不改历史 Attempt、facts、review、签字或冻结数据。不导入归档模块，不自动读取外部基组文件，不把活动研究数据放入样例。保持现有主族闭壳层结果、同面入口和未支持输入的安全拒绝行为。

刻意暂缓开放 `autonomy_policy.py`、`asm.py`、IRC、`gaussian-cp` 及其他未列卡片。保留 `opt-freq.md`、`ts.md`、`acceptance-methods.md` 原科学范围，待铜体系真机验证与负责人签字后另行审议。零真实 SSH/SCP，不改日常虚拟环境与 SSH 配置。

## 测试

| 合成场景 | 应观察到的结果 |
|---|---|
| 含铜小分子，合法 Gen 与混合 GenECP | 严格解析和冻结复核一致，能定位每个中心的定义。改变一个 ECP 参数或交换中心后识别差异 |
| 电子数与多重度矛盾、缺中心、额外读文件、块未闭合 | 指出具体错误，严格 prepare 在分配序号前拒绝。放宽路径仍明确记录跳过项 |
| 同一 route 字样、不同 ECP 或不同基函数形式 | 直接和缓存两路均拒绝错误合并。相同有效定义仅有格式差异时按约定一致处理 |
| 两个 SCF、末段自旋证据缺失、稳定性标签干扰 | 不借前段证据，不将缺失记零，不误报稳定 |
| 合成的同组成、同电荷两态，相对同一参考分别为 2 和 5 kcal/mol | B−A 输出 +3，交换顺序为 −3。缺参考、不同电荷或标准态冲突时不报差值。跨面速率和能垒均不得生成 |
| 双重态、三重态的电子熵 | `test_t255_copper_spin.py` 证明热化学输出中的 R ln(2S+1) 仅计一次，不在构象布居、简并度、路径数或跨态差值中重复计入 |
| 旧单面样例、SPC 配对和 TS 审阅 | 原结果与已有拒绝断言保持。无方向审阅、混合自旋构象、把跨面点伪装成普通 TS 均拒绝 |
| 文档、Skills 与 Multiwfn | 卡片一致、链接有效、行数净减。已配置的非默认 PBS 通过，Slurm、缺程序或模板受限入口拒绝 |

本地使用仓库测试 HOME 隔离和合成数据。按改动选跑下列定向测试，新增文件实现后再执行对应命令。

```sh
PYTHONPATH=ag/src python -m pytest -q ag/tests/test_t255_copper_spin.py ag/tests/test_gaussian_input.py ag/tests/test_gaussian_relaxed.py ag/tests/test_method_protocol.py
PYTHONPATH=ag/src python -m pytest -q ag/tests/test_facts_semantics.py ag/tests/test_gaussian_sections.py ag/tests/test_thermo.py ag/tests/test_thermo_sections.py ag/tests/test_profile.py ag/tests/test_profile_consistency.py
PYTHONPATH=ag/src python -m pytest -q skills-next/tests/test_skill_format.py skills-next/tests/test_card_consistency.py
PYTHONPATH=ag/src python -m pytest -q ag/tests/test_resource_flexibility.py -k multiwfn
PYTHONPATH=ag/src python -m pytest -q ag/tests/test_autonomy_policy.py ag/tests/test_cancel.py ag/tests/test_cancel_authorization.py ag/tests/test_irc.py ag/tests/test_irc_review.py ag/tests/test_irc_compare.py ag/tests/test_asm.py ag/tests/test_counterpoise.py ag/tests/test_t254_workflow.py
```

涉及共用方法解析时补跑受影响的自主策略、取消、IRC、ASM 和 CP 用例。核对解释器、导入来源、HEAD、用时、退出码与跳过原因。精确暂存后运行 `python scripts/scan_public.py --staged --terms-file "$HOME/.config/auto-gaussian/sensitive-terms.txt"` 和 `git diff --cached --check`。全量回归交同一 HEAD 的 CI，整批收尾或发版前再做本地全量。

## 真实环境验证

本单目标为纯离线开发。零集群连接、零真实作业、零研究目录访问。合成样例和 CI 只能证明软件处理及拒绝行为。真实 Gaussian 运行、铜体系科学方法选择与研究验收均单独记录，当前没有相应授权。现有 Slurm 取消补测独立进行。

## 停止条件

需要越界修改、同一问题修复两次仍未解决、无法解释检查所防的事故，或发现原有授权与来源核验会被削弱时，停下报告。不得通过删除旧断言、放宽校验或更改真实配置解决。

## 合并前审阅与交付

PR 首行使用 `Task: T255`。附支持与拒绝范围、合成样例结果、旧结果兼容性、卡片净减行数、同 HEAD 的 CI 结果和仍待确认的科学问题。需独立监督方审阅并逐条回应。无 AGENTS.md 改动。向 main 开草稿 PR，等同一 HEAD 全部 CI 通过后停步，不合并。审阅包在仓库外提供脱敏 summary.md、该 HEAD 的全部 Check Run 原始记录、原始 t255.diff、导出字节敏感扫描结果和 SHA-256。
