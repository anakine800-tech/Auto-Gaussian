# 反应能量曲线：ag profile

## 要点

- 纯本地汇总已审阅路径的有限构象系综 G；计算前由人审阅物种、路径、平衡及循环闭合假设，工具不推断机理或证明覆盖完整。（[见第 1 节](#1-适用范围)）
- “已验证剖面”须有合格极小点、TS 方向审核及双向 IRC/端点识别；缺验证的态只能报告为未验证候选。（[见第 2 节](#2-前置条件)）
- 每态列全组分并核对元素、电荷守恒；单点层、频率层、温度、标准态和低频处理一致，不能用默认值补来源证据。（[见第 5 节](#5-提交前检查清单)）
- 方法改变若使结论翻转，须在 study.md 写各方法结果与不稳健性；符合实验 ee 或速率不能证明唯一机理。（[见第 6 节](#6-结果判据清单)）

## 1. 适用范围

常规研究按方法表审阅主族闭壳层同面路径。T255 可离线比较来源完整的开壳层候选，金属与开壳层科研方法待确认。把同一 study 中不同物种的有限构象系综 G 按计量组合为一条有序反应路径。纯本地确定性分析，不查询配置、不连接服务器、不修改 Attempt 或已有 thermo。计算前由 LLM 写 profile 定义、人审阅物种身份、路径、构象平衡和循环闭合假设；工具不推断机理，不证明构象覆盖完整。

科学规则来自 `archive/docs/end-to-end-reaction-computation-workflow.md` 的 R02、R06、R13、R14；仅采用守恒、共同参考态、热化学口径和不确定性分析，不沿用旧工作流。分子式纯函数改写来源见 `ag/_profile_sources.py` 文件头。

## 2. 前置条件

用于“已验证剖面”的极小点须通过 [Opt+Freq](opt-freq.md)，TS 须通过 [TS](ts.md) 方向审核及 [IRC](irc.md) 双向完成/端点识别。缺验证的态只能作为未验证候选报告，不能称作已验证边。标准态、浓度和参考盆地按 [reaction-plan](reaction-plan.md) 审阅；程序的可读 review 检查不替代这些科学要求。

每个物种独立生成 `ag thermo` 输出，并保留其各行引用的 study/attempts 下的 `facts.json`、`final.xyz`。读入的事实必须对应生成该 thermo 时的最终结果；改变输出、事实或热化学设置后，重新生成 thermo。不要手工改能量列。程序重算构象分配函数以核对 `ensemble_G`，不用 `weighted_mean_G`。

也可直接引用一组已取回完整 Gaussian 日志的 Attempt（需 manifest）；profile 用同版本 GoodVibes 4.3.0 在内存中计算 qRRHO，不写 facts/thermo。TS 用此通路，因为现有 `ag thermo` 只接受极小值。虚频不反转、不取绝对值；GoodVibes 不把反应坐标计入稳定振动配分函数。缩放默认均为 1.0；直接 Attempt 可用 `thermo_settings.frequency_scale/zpe_scale` 覆盖，缓存 thermo 必须与请求设置一致，T255 通路会从日志重算并核对缓存。两因子用途及该版本独立 ZPE 因子不传入 G 的限制见[方法表](../../auto-g16-study/references/acceptance-methods.md#数值设置与热化学依据)，不能把接口支持当作非默认因子的科学依据。

TS 每个构象必须有 `n_imag=1`，其 `review.md` 中保留具体方向审阅依据，并由审阅者加入两行明确结论：

```text
profile_review: pass
imaginary_mode_matches: true
```

这两行只是现有科学 review 的可读结论，不能由程序根据虚频数量自动补写。方向错误或审阅不通过写 `fail` / `false`，profile 拒绝。TS 作为路径验证的证据还需双向 IRC 及端点识别；本工具的审阅检查不等于 IRC 验证。minimum 状态的所有物种须 `n_imag=0`。

## 3. 输入模板

将 JSON 放在 `study/analyses/reaction.json`，所有文件引用相对于该 analyses 目录；Attempt 用本 study 中的目录名。示例只是结构模板，替换引用为真实本地结果后才能运行：

```json
{
  "reference": "R",
  "temperature_K": 298.15,
  "standard_state": "1M",
  "catalytic_cycle": false,
  "species": {
    "cat": {"thermo": "thermo-cat.json"},
    "sub": {"thermo": "thermo-sub.json"},
    "complex_ts": {
      "attempts": [
        {"attempt_id": "study-010-ts-c01", "degeneracy": 1},
        {"attempt_id": "study-011-ts-c02", "degeneracy": 1}
      ]
    },
    "product_complex": {
      "thermo": "thermo-product.json",
      "single_conformer_reason": "已审阅的刚性产物模型；本次只保留一个代表"
    }
  },
  "states": [
    {"id": "R", "kind": "minimum", "species": {"cat": 1, "sub": 1}},
    {"id": "TS", "kind": "ts", "species": {"complex_ts": 1}},
    {"id": "P", "kind": "minimum", "species": {"product_complex": 1}}
  ]
}
```

`states` 按前进方向交替排列 minimum、ts、minimum，可接续任意多步。每步由相邻三态定义；无势垒的缔合或解离不一定存在普通的一阶鞍点，不能为满足输入交替格式虚构 TS 或零能垒；本命令不表达这种边，须另行研究自由能/动力学模型并注明能力缺口。计量系数为正整数（分数计量先整体倍增），重复出现的自由物种需在各状态明确列出。元素和电荷取自实际几何与 facts；可在物种中额外填 `formula`、`charge`，工具会交叉核对；公式只接受如 `C4H10`、`CH3COOH` 的显式写法，不支持括号、点盐或同位素标记。

单构象必须逐物种提供非空 `single_conformer_reason`；即便简并度大于 1，只算了一个代表也要说明。构象归属、物理简并度和分子身份的判断仍由人负责，元素组成相同不证明是同一个物种。

### 自旋面与共同参考态

保留顶层 species，每个面单列 id、multiplicity、reference 与 states。状态 ID 全局唯一，每面可仅有一个极小点。片段中至多一个开壳层物种，多个开壳层片段交人审阅耦合。

```json
{"reference":"A","surfaces":[
  {"id":"singlet","multiplicity":1,"reference":"A","states":[{"id":"A","kind":"minimum","species":{"closed":1}}]},
  {"id":"triplet","multiplicity":3,"reference":"B","states":[{"id":"B","kind":"minimum","species":{"open":1}}]}
],"spin_comparisons":[{"a":"A","b":"B","reason":"填写经审阅的 R/U/RO 可比依据"}]}
```

将 closed、open 的来源放入 species。各面保留自己的零点。顶层 reference 指向共同比较的极小点，缺省时只列面内结果。
跨态只报告 ΔG(B−A) 和两侧来源，无跨态能垒、速率、选择性或跨度。多重度不写入 degeneracy 或 paths。检查同段自旋和稳定性证据，并由人审阅波函数、耦合、方法和科学适用性。

### 选择性与共同参考态

**局部能垒只在同一前体内有意义；跨前体比较必须回到共同参考态。**
例如前体 A 的 G=0、局部垒=10；前体 B 的 G=3、局部垒=9（均为 kcal/mol），共同参考下 TS 分别为 10 和 12，不是 10 和 9。不同前体的局部垒不得直接相加或比较；系综加权/比较前逐项核对共同参考态、标准态、热修正设置、计量与浓度项，并以独立动力学依据确认前体互变足够快。
`highest_local_barrier_TS` 是各步局部正向能垒的最大者标识；`step_decomposition` 是生成逐步分解的内部函数，结果写入 `steps[]` 的局部正逆垒及分解/换算字段，并非同名 JSON 顶层字段。两者都不能跨前体直接用作产物通量比较。
选择性同时报告 `lowest_ts.pairwise` 的 `lowest_ts_ddG_kcal`、`ensemble_ddG_kcal`、`difference_kcal`（系综减单结构），保留相同的产物顺序与 G_eff(b)−G_eff(a) 符号。
`lowest_ts` 在每个产物分支的全部 TS species/构象中选修正后自由能最低的单个结构，保留所在通道的真实 `paths`；不对构象求和、不乘构象简并度，后者仅报告。附 species、Attempt 来源与修正后 G；`lowest_conformer` 则对每个 TS species 各取最低构象，仍对多个通道及 paths 求和，不能替代单结构结果。
**单结构结果和系综结果不是同一个物理量；差值大说明结论对构象采样敏感，不代表哪个更正确。**
来源：[T139](../../../docs/redesign-tasks/T139-card-wording.md) A1–A3、[审计第 1、2、10 节](../../../docs/research/ts-guess-audit.md)；Laplaza 等，*J. Phys. Chem. Lett.* **2024**, *15*, 7363–7370，[DOI:10.1021/acs.jpclett.4c01657](https://pubs.acs.org/doi/10.1021/acs.jpclett.4c01657)。

立体或区域选择性用顶层可选字段，按产物汇总全部 TS 通道，例如：

```json
{"selectivity": [{"id": "products", "products": {
  "R": [{"species": "ts_r1"}, {"species": "ts_r2", "paths": 2}],
  "S": [{"species": "ts_s1"}, {"species": "ts_s2"}]
}, "perturb_kcal": 1.0}]}
```

所有 TS 均在 `species` 定义，可仅用于选择性而不出现在 `states` 中；
要求 n_imag=1、元素组成与电荷相同，并通过同样的协议及方向审阅。
产物标签顺序按定义固定；共同反应物零点、前因子及可比构象覆盖由人核实。
`paths` 为正整数，省略时明确报告“默认 1”；只计未枚举的等价路径，不能重复计算
系综 G 中已有的构象简并度。一个产物的多个 TS 贡献必须相加，不能挑两个 TS 代替产物比例。
同一条 `selectivity` 定义内，每个 TS 物种只能出现一次（包括跨产物）；重复项直接拒绝并报告首次及重复位置。路径简并只能用 `paths` 表达，不能重复列出物种。

复合方案在每个 Attempt 中加 `"spc_attempt_id": "study-012-sp-c01"`；所有物种都使用相同的频率层与单点层，不混用有/无单点修正。方法、基组、色散和溶剂从本地 Gaussian route 提取，区分两个层级。`Gen/GenECP/ChkBasis`、自定义 ECP、IOp、SCRF=Read 等缺少可确定完整定义的输入会明确报错；通用基组仅在严格普通 Gaussian 的冻结输入、manifest 与计算段可复核时接受。溶液 route 必须写出模型与溶剂，如 `SCRF=(SMD,Solvent=Water)`；等价方法的拼写差异可能需要核实后统一来源。

直接 Attempt 默认采用当前 thermo 的设置：298.15 K、1 M、Grimme 熵/Head-Gordon 焓修正、各 100 cm⁻¹、频率/ZPE 缩放 1、global inertia。可用顶层 `thermo_settings` 覆盖已有设置名；与 thermo 表混用时，未指定设置会继承第一份表，仍逐物种核对全部设置。如果指定温度与来源不符，必须重算热化学，不能仅更改 RT。

`standard_state` 指输出目标标准态（`1M` 默认，或 `1atm`），与来源 thermo 的浓度分别记录。已有 GoodVibes 1 M 修正不会再加一次。每物种修正后再乘计量；例如两个自由分子合成一个复合物，标准态贡献的分子数变化是 −1。

显式自由溶剂浓度用顶层字段，例如：

```json
{"explicit_solvent_concentrations_M": {"water": 55.5}}
```

`water` 必须是 species 中实际参与状态的独立极小值物种。只修正独立自由溶剂的化学势，不对复合物里已结合的水再额外修正。298.15 K 下 `RT ln(55.5/1) = +2.379646 kcal/mol`；消耗一个自由水时，相对能垒/反应自由能相应降低这个量。水的实际浓度由人根据体系确定，不自动套用纯水值。

```sh
ag profile <study_dir>/analyses/reaction.json --perturb 1.0 --json
```

输出为同一 analyses 下 `reaction-profile.json` 与 `reaction-profile.md`。可用 `--name reaction-profile-v2` 指定新文件名；任一目标已存在则整个操作报错，不覆盖。所有科学校验完成后才写两个输出文件。

**保留的科学解释与扩展模型（不是本命令新增输出）**

在 study 的本地分析中逐项记录，下表是科学整理模板，不是 CLI 文件格式：

| 物种/构象/通道 | 化学计量与显式组分 | 最终 E_SP | 频率层级 E、ZPE、热焓/熵及 G 修正 | 低频/标准态处理 | 简并度与系综 G | 来源及验证状态 |
|---|---|---|---|---|---|---|
| <填写> | <填写> | <单位> | <单位与公式> | <温度与已包含项> | <定义与单位> | <填写> |

**R13：组成自由能。** 对每个几何采用
`G_i = E_SP,i + (G_qRRHO,low,i − E_elec,low,i)`；分别保留原始频率层级的
零点能、热能、焓和 Gibbs 修正、最终单点电子能与低频处理。
括号中的 G 若已含标准态换算，就不重复添加。标准态修正按每个独立
物种计数，反应修正为各物种修正的化学计量和。实际浓度另以
`μ_i = G_i° + RT ln(a_i)` 表示，理想稀溶液可用 `a_i = c_i/c°`；
纯溶剂、气体及非理想体系须声明相应活度/压力模型，不能一律代入 1 M。

**重复找到同一个 TS 的次数不是简并度。**
进入系综前先在 DFT 层核对最终几何并跨搜索来源、跨 species 去重：多个低层构象可能收敛到同一个 DFT TS；不同 Attempt 不保证不同驻点，工具不自动完成这项审阅。
只使用有来源的真实对称简并，分别列构象简并度 d、等价路径数 `paths`、转动对称数 σ；已显式枚举的等价项不再重复计权，σ 不得再乘进前两者。`cluster --mirror` 的计数依赖去重输入和映射判据，不能直接当作真实简并导入 TS 统计。
来源：[T139](../../../docs/redesign-tasks/T139-card-wording.md) A1–A3、[审计第 1、2、10 节](../../../docs/research/ts-guess-audit.md)；Laplaza 等，*J. Phys. Chem. Lett.* **2024**, *15*, 7363–7370，[DOI:10.1021/acs.jpclett.4c01657](https://pubs.acs.org/doi/10.1021/acs.jpclett.4c01657)。

构象系综可写成 `G_ens = G_min − RT ln Σ_i d_i exp[−(G_i−G_min)/RT]`。
记录 d_i、σ_i 和 paths 的来源。转动对称数已进入热化学，路径数另记。按同一可快速互变盆地汇总，TS 虚频不进入稳定振动配分函数。

SMD 下 H/S 分项只是当前 RRHO/qRRHO 与单点替换模型的审计分项，
不能解释为实验溶液的焓熵分解；连续介质溶剂化自由能没有在此独立拆成
溶剂化焓与熵。仅改变热化学温度会重算分子热修正和相应标准态项，
不等于包含溶剂化自由能的温度依赖；温度效应结论须说明固定溶剂模型的近似。
布居只代表所选集合内归一化结果。构象互变相对实验/反应时间尺度很慢时，
按可快速互变的盆地分别处理，盆地间权重需初始条件或动力学依据，
不能把所有构象直接汇成一个全局平衡布居。

对每条具有已审阅 TS 的基元边 R ⇌ P，通过组成相同的 TS 定义：

```text
ΔG‡_forward = G_TS − Σ_r ν_r G_r
ΔG‡_reverse = G_TS − Σ_p ν_p G_p
ΔG_rxn     = Σ_p ν_p G_p − Σ_r ν_r G_r
ΔG‡_forward − ΔG‡_reverse = ΔG_rxn
```

ν 为各侧正的化学计量数；需计入相应旁观组分或化学势项来配平零点。
预反应复合物内禀能垒与从分离物种起算的表观能垒分开命名，不能混排。
每条边展示实际代入式及单位；缺物种、显式组分不配平、混方法或混参考态
就列为缺项，不插值补成完整曲线。这防止漂亮剖面掩盖不可比的能量。

**R14：连接到可观测量。** 见 [kinetics](kinetics.md) 的 Eyring、前因子和分子数说明。快速平衡及不可逆分流成立时，汇总共同零点下同一产物的全部通道，按权重计算比例、ee 或 dr。逐步正反 Eyring 换算和 energetic-span 都依赖各自模型假设。缓慢交换、多步可逆或产物互变须另做显式动力学。

覆盖结论统一使用 **在声明的通道范围与采样预算内稳定**，并列范围、预算、未覆盖通道和证据；数值稳定或未再发现新结构不证明全局完备。通道六态及派生/声明规则见 [TS 覆盖与失败记录](ts.md#覆盖与失败记录)；catalog 的“候选 / 采用 / 退役”是对象采用状态，不能当作通道覆盖状态。
来源：[T139](../../../docs/redesign-tasks/T139-card-wording.md) A4、[catalog v2 第 5 节](../../../docs/ag-catalog-2.md#5-通道派生与查询)。

输出应包括每个通道的覆盖、简并度、排除理由和仍缺的合理候选。
分别检查构象遗漏/逐一移除候选、能量扰动、溶剂、低频处理、标准态、
催化态布居与竞争机理；扰动范围按研究所需精度和方法证据选择。
关键能垒按[方法敏感性](../../auto-g16-study/references/acceptance-methods.md)
至少比较两类泛函的完整参考态与 TS 单点，报告一个合理遗漏候选或方法
改变是否足以反转排序。自旋态影响若超出闭壳层范围，记录范围缺口。

IRC 连通证明的是所审阅势能面的路径连接，不代表真实动力学轨迹或产物比例；
出现路径分叉迹象时另行研究局部势能面及适用的动力学，不能凭单条 IRC 排除分支。
TS 后分岔或产物分支不能唯一确定时，候选结果的归属用 `undetermined` 并列出候选通道；这些 TS 不放入 profile 的简单选择性定义，每个 TS 必须唯一归属，不能把同一 TS 重复塞入多个产物。报告标注“简单 TS 能垒比不适用”。单条 IRC 不能排除另一分支；本期不做轨迹计算。
涉及上述 catalog v2 登记时：**v4.6.0 在两台电脑部署完成之前，真实研究 study 不写 v2 事件**。
来源：[T139](../../../docs/redesign-tasks/T139-card-wording.md) A9/X4、[catalog v2](../../../docs/ag-catalog-2.md)、[审计第 11 节](../../../docs/research/ts-guess-audit.md)。

普通极小点、非共价复合物和受约束 TS 候选按
[reaction-plan 的分类后续路线](reaction-plan.md#候选分类与路径边界)分别处理后再决定能否进入本工具。

## 4. 资源建议

纯本地；无集群核数或 walltime。读取已有 thermo 表不需要重新算量化结果；直接 Attempt 通路需要已安装 GoodVibes/cclib。无需提交、服务器配置或系统确认对话框。

## 5. 提交前检查清单

- 每态显式列全旁观分子、对离子、显式溶剂与副产物，元素和电荷相对参考态一致，不能用能量零点隐藏不守恒。
- 单点层、频率层、温度、来源标准态、低频处理一致；数据缺失报错，不用默认值补齐来源证据。
- 分别核对构象系综、简并度、单代表原因，避免异构体误归入同一构象集合或等价构象重复计数。
- TS review 的方向结论真实可追溯；minimum 无虚频。
- 若 `catalytic_cycle=true`，人核对这是一次完整周转，首末状态包括同一再生催化剂及反应物/产物。末态是下一周转的首个中间体加净反应化学势，不能误把某个未闭合中间体当末态。程序不从结构自动识别循环闭合。

## 6. 结果判据清单

- 表格输出各状态 ΔG，以及每步 `G_TS−G_R`、`G_TS−G_P`、`G_P−G_R`，JSON/Markdown 均列出公式。
- `G_state=Σν_s G_ensemble,s`；`G_ensemble=−RT ln Σd_i exp(−G_i/RT)`。
- 标准态每物种 `RT ln(C_target/C_source)`；`C_1atm=1/(R_L_atm T)`。显式溶剂再加 `RT ln(c/C_target)`，两项单独显示。
- **S1（缔合熵）**：分子数变化的步骤必须同时报告正反 ΔH‡、−TΔS‡ 及反应 ΔH、−TΔS，标注“受缔合熵模型影响”。`molecule_count` 是每态计量数之和，`molecularity_change` 为 TS−反应物。H_ens 与 G_ens 用相同 p_i，S_ens=(H_ens−G_ens)/T；标准态及显式溶剂浓度修正全部计入 −TΔS。逐行 qh_H−T·qh_S 与 qh_G 须在 1e-6 Hartree 内一致，否则按报出的 Attempt 核查上游，不手改数值。
- 不默认替换熵模型；GoodVibes freespace 仅在该版本支持的溶剂下作为独立敏感性对照，明确为**实验性功能**。`ag thermo` 与 `ag profile` 当前没有 freespace 选项，不杜撰参数或把对照结果覆盖到主报告。
- 正反 `forward_kinetics` / `reverse_kinetics` 中 `k_s-1`、`half_life_s` 用 profile 温度和 κ=1；没有隧穿校正，不是微观动力学模型。半衰期为不可逆一级/准一级近似，不是可逆网络的弛豫时间；缔合方向注明“按标准态浓度的准一级近似，受缔合熵模型影响”。1 M 下 <5 kcal/mol 的双分子步骤标“接近扩散控制，不宜用 TST 速率解释”。
- `selectivity` 用修正后的 TS 系综 G，按 `w_p=Σ paths·exp(−G_TS/RT)` 汇总产物；输出比例 `fraction`、相对最低者的有效能垒 `effective_barrier_relative_kcal`、产物两两 `ddG_barrier_kcal=G_eff(b)−G_eff(a)` 和 `ratio_a_over_b`。用对数权重计算，不能直接指数化绝对分子能量。
- 两产物的 `ee_percent=100(P_1−P_2)` 按定义顺序，第一个标签占优为正；多于两个产物只报告分布和两两比值（dr），不输出 ee。`channels` 分开列 paths 及其来源、已计入系综的构象简并度；不能重复计权。只有对映产物才能将此差值解释为 ee；可逆步骤或后续选择性捕获时，简单 TST 的表观比例与 ee 不能等同于实验值。
- 可选 `perturb_kcal` 逐个 TS 物种加减指定能量（一次一个，其所有出现位置一起改变），报告各产物比例的最小/最大值及占优产物翻转；并列集合改变另报，区间包含基线，不代表联合误差界。另附最低构象同口径结果及扰动（保留 paths，不计系综混合/构象简并度熵），仅作敏感性参考；不与主系综结果混用。
- **S3（σ 与系综口径）**：读取“对称数”节逐构象 σ、来源、nosymm 与 RT ln σ。nosymm 混用、同物种 σ 不同或任一 σ>1 均警告，不自动报错或修正能量；RT ln σ 仅估算固定其他项时相对 σ=1 的贡献，不能直接作为混合系综能垒的修正。保留真实几何，逐结构核对 σ（C1 取 1）、统一对称处理、路径数另记；比较统一用系综 G，最低构象只作敏感性报告。
- **S9（低频截断敏感性）**：关键 |ΔΔG|<1 kcal/mol 时，同一比较的全部物种按 thermo 卡片用 50、100、150 cm⁻¹ 两截断同步重算并保留三档结果；直接 Attempt 同步 `thermo_settings.s_cutoff_cm1/h_cutoff_cm1`。报告结论是否翻转，不能仅改变 profile 的 RT。
- 循环按 [Kozuch–Shaik, Acc. Chem. Res. 2011, eq 9, DOI:10.1021/ar1000956](https://doi.org/10.1021/ar1000956)：遍历所有 TS/中间体对；TS 在中间体之后用 `G_TS−G_I`，之前用 `G_TS−G_I+ΔG_cycle`，取最大值为 δE。末态作为下一圈首态，不重复加入 TDI 候选。输出 TDTS、TDI、所有配对及并列最大值，不用全图最高点减最低点替代。
- 这是给定单一循环的能量跨度近似，不输出完整速率或证明某一个步骤决速；非放能循环只报告形式上的跨度，不推断正向 TOF。
- `--perturb x` 对每个 TS **状态**逐个加、减 x kcal/mol，保留其他状态不动，报告 TDTS/TDI 配对是否变化（包括并列）。这是逐项敏感性，不是所有误差组合的全局稳健性证明。非循环仅比较最大局部正向能垒，不称作动力学决速态。

**研究结论的进一步审阅（本命令不计算完整动力学网络或 KIE）**

- 逐边给出正反能垒与反应自由能，满足上述差值关系，说明公共参考态。
- 数值可追溯到每个物种与构象，缺项未静默删除；相应通道的有限覆盖明确。
- 动力学模型与平衡/可逆性假设一致；速率单位、选择性标签、温度、
  浓度和统计权重可核对。预测的归一化通道概率之和为 1。
- `study.md` 逐项列目标量、所需精度、实验速率/温度/选择性/KIE 与
  对照结论。KIE 须有同一模型下的同位素热化学/速率证据，不能用普通
  能垒直接声称算出了 KIE；没有数据或能力明确写缺失。
- SMD 焓熵分项、温度依赖近似、d_i/σ_i/路径数分工及慢互变盆地均已说明；无鞍点的边和分叉疑点另列，不以 IRC 连通声称真实动力学已验证。
- 若方法改变使结论翻转，必须在 `study.md` 写明各方法结果与不稳健性。
  结论可写“暂定”“无法区分”或“在所述机理、方法、模型和覆盖下得到支持”。
  符合实验 ee 或速率不能证明唯一机理。

## 7. 常见失败与处理

不守恒先修正状态组成；方法混用或温度不一致需统一并重算上游热化学；缺 review 或虚频方向不对需科学审阅。失败时不输出“部分有效”的完整曲线。缺计算只能提出后续计划，本工具不会新建或提交 Attempt。

负能垒先依次核对：① TS 是否连到所用的相邻极小点及相同构象盆地；② 是否遗漏预复合物或中间体；③ 取的是电子能、含 ZPE 能、G 还是 qh_G，单位和计量是否一致；④ Opt/Freq 势能面与 SP 精化层级是否改变排序；⑤ 参考态是分离物种还是复合物及其标准态/浓度。相对分离物种的 TS 可以低于零点；热修正或 SP 替换也可改变垒高，不能将所有负值一律判错，也不据此宣称无垒或直接解释 TST 速率。同一势能面上已连接的 TS 若低于相邻极小点电子能，仍须查证定位、连接及字段。补救只引用[失败诊断卡](failure-diagnosis.md#7-常见失败与处理)的统一表，不另复制菜单。

工具也拒绝频率阶段未明确收敛、振动模式不完整、非 SCF 最终能量方法及显式 5D/6D、7F/10F 不同；旧 facts 缺频率字段时提示 `ag facts <attempt> --refresh`。单原子只豁免模式完整性并注明，独立 Freq 同样检查；积分网格差异仅展示和警告。直接 Attempt 的 SPC（含 TS）按 thermo 相同的固定行号 Kabsch 检查，RMSD > 1e-3 Å 或输入哈希不符会拒绝；输出保留配对证据，缓存 thermo 沿用已有证据。

输出已存在时换新名字保留旧结果。只有系综热力学及给定路径的数值比较，不代表整个 study 已完成或机理已验证。

## 8. 常见坑

知识衔接：[GKB-0611、GKB-0630：能量跨度与能量图](../../auto-g16-gaussian-learning-library/references/research-workflow.md)。

- ΔΔG‡ 的符号连同通道顺序说明，少一个低能 TS 就可能反转选择性。
- 采样次数不是物理简并度；与实验相符仍可能存在未排除机理。

- 最大局部能垒、最高 TS 与能量跨度不是同一量；跨周转项必须包含 ΔG_cycle。
- 自由溶剂已按浓度计入后不能再对反应加同一项；显式水不是连续介质模型。
- 终点重复计为新的 TDI 会虚增跨度；切换参考态不能改变能垒或跨度。
- 增加的检查分别防止缺旁观物种造成假反应能、混协议造成假排序、把零/多虚频当 TS、混用加权平均 G、重复浓度修正和覆盖旧分析等具体错误，不引入通用合同或审批流程。

数值回归采用 Lv 等人模型循环的图 2（[Nat. Commun. 13, 36, DOI:10.1038/s41467-021-27813-4](https://doi.org/10.1038/s41467-021-27813-4)）：未加括号数值的 TDI −9.3、TDTS 23.9，跨度 33.2 kcal/mol；括号数值为 −8.5、23.7，跨度 32.2 kcal/mol。仅转录图中标有数值的点，不编造没有数值标注的 model_TS3。这是文献数值算术回归，不将文献方法当作本工具 Gaussian 输入通路的完整验收。

### 畸变–相互作用分析

已有可比的复合物与片段单点时，可用 `ag asm` 做电子能分解。先人工指定片段原子列表、
电荷和多重度，再用 `ag asm split <Attempt> --geometry input --atoms 1-3 --name first --out analyses/first.xyz --study <study>`
导出片段；优化或 TS 的最终坐标改用 `--geometry final`，读取 `final_input.xyz`。
保留 `original_atoms` 映射，按升序坐标准备片段单点，沿用复合物的方法和溶剂模型。
计算仍按 [Study 流程](../../auto-g16-study/SKILL.md)取得对应模式授权；自主模式前提见 [AGENTS](../../../AGENTS.md#自主运行)。本命令不会准备或提交计算。

将人工定义保存到 analyses JSON 后运行
`ag asm summary --definition analyses/asm-definition.json --out analyses/asm.json --study <study>`。
只支持单重态；核对片段覆盖、电荷、几何、方法和版本，输出 E_int 和有参照片段的 E_dist。
全部片段都有弛豫参照时才给总畸变能与 ΔE；两个竞争体系比较固定为 b − a，
同名片段的 ΔΔE_dist 直接相减其复合物几何下的能量，不要求参照。
这只是电子能分解，不含零点能、热校正或 BSSE 校正，不代替选择性模型、TS/IRC 验证或科学签字。
签字前同时引用 JSON/Markdown；几何通过报告内的路径和 SHA-256 间接绑定，须复算核对。
