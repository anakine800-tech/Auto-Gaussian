# 开发时查这份

本手册对应 `ag/` 与 `skills-next/` 新架构；操作示例中的尖括号均为占位符。
先读 [AGENTS.md](../AGENTS.md)、本次任务单和 [经验记录](LESSONS.md)；文档总入口见 [文档索引](README.md)，[改造方案](REDESIGN-PLAN.md) 只作历史参考。
当前代码是实现依据；遇到文档与实现不同，写明差异，不借文档修改扩大任务范围。

## 模块地图

以下均位于 `ag/src/ag/`，一个模块一行；模板在 `ag/templates/`，测试在 `ag/tests/`。

- `__init__.py`：包入口与 CLI 版本号。
- `cli.py`：参数解析、子命令挂载、配置选择与退出码。
- `config.py`：本机配置校验、集群选择及按 manifest 绑定目标。
- `clusters.py`：只读输出供前端发现的集群、档位和资源上限白名单字段；当前不发布预算余额。
- `study.py`：study 骨架、标识符、本地路径校验及固定自主摘要发布。
- `attempt.py`：prepare、不可变 manifest、输入哈希及统一的本地记录读取。
- `state.py`：允许的状态迁移和本地 status 原子更新。
- `journal.py`：追加本地动作记录。
- `locks.py`：提交串行锁和不可复用的独占声明。
- `autonomy.py`：本地计划/轮次/租约、暂停与恢复、实际提交消费、手动写入登记及最终发布保护。
- `autonomy_policy.py` / `autonomy_submission.py`：绑定计划的规则/方法核验、全机占用登记与提交/补救证据核对。
- `_autonomy_store.py`：autonomy 的描述符相对文件操作、短 OS 互斥、追加日志与原子状态；不修复旧日志。
- `confirm.py`：macOS 人工点击确认入口。
- `approval.py` 校验并消费一次性批准与范围批准，分别核验手动提交和手动取消的本机规则。
- `submit.py`：批次核验、确认、上传、提交及不确定结果处理。
- `submission.py`：一次性提交绑定及确切作业身份交叉校验。
- `budget.py`：按入口记录本地 ag 核时预估、预留与结算，保留共享入口未观测核数的核对。
- `cancel.py`：按手动授权取消确切作业，或在自主排队改投中核验新旧绑定并完成交接。
- `status.py`：PBS/Slurm 观察、程序完成证据及 unknown 只读核对；保留不完整取回所需的 PBS 首次/最近不活跃观察。
- `fetch.py`：校验输出大小和哈希，以不覆盖方式发布到本地；显式不完整取回及绑定的独占记录。
- `monitor.py`：只读采样集群，在本地缓存最新快照和历史。
- `overview.py`：只读汇总本机监控缓存、study 锁和部署来源。
- `backlog.py`：只读汇总本机工作积压及实测运行时长。
- `route.py`：档位建议、T185 阶梯选择和 T186 绑定计划的路由入口，共用正式预留与快照。
- `capacity.py` / `node_targeting.py`：同节点精确容量判断与 PBS 具名资源切分、绑定及准入。
- `doctor.py`：只读检查连接、调度器、目录和程序环境。
- `remote.py`：全部固定远程命令、参数白名单及路径检查；独立的 incomplete_output_observation 在可进入的父目录内区分缺失与无法核实，复用 output_observation 只读操作类别。
- `transport.py`：SSH/scp、只读重试与失效 mux socket 恢复、脱敏及可注入的 Transport 接口。
- `pbs.py`：PBS 节点与容量解析，供提交和监控共用。
- `slurm.py`：Slurm 提交、队列和记账输出的严格解析。
- `render.py`：声明参数校验及 PBS/Slurm 程序脚本渲染。
- `gaussian_input.py`：Cartesian Gaussian、QST2/QST3 输入与资源校验。
- `gaussian_relaxed.py`：显式放宽 Gaussian 输入的分段资源、文件引用和附加段底线检查。
- `crest_input.py`：CREST 约束输入的受支持子集校验。
- `parent_chk.py`：父 chk 声明、父子关联与提交时来源检查。
- `parent_chk_remote.py`：以固定描述符安全读取和独占复制 chk 的远端脚本文本。
- `cards.py`：读取实际部署卡片并保存文本、提交号和 dirty 状态。
- `review.py`：生成审阅骨架，检查判据完整性及 facts 是否过期。
- `_review_manifest.py`：签字前独占生成 study 证据清单，绑定文件字节与 ag 提交号。
- `facts.py`：本地 facts/final.xyz 输出入口，仅提取事实。
- `mode_review.py`：从正常结束的频率段导出位移与原子对距离。正式研究用 `--out` 写入 analyses；`_offline_mode_review.py` 为 `--offline` 独立登记产物。振动方向由人审阅。
- `_parse_outputs.py`：Gaussian/cclib、xTB、CREST 输出解析。
- `_irc.py`：Gaussian IRC 方向、路径点和完成事实提取。
- `geometry.py`：XYZ、显式能量单位、成键/立体标识及 RMSD 共用工具。
- `dedup.py`：能量窗口和对称性去重，记录排除原因。
- `cluster.py`：代表构象选择及可选镜像简并度。
- `graph.py`：只读展示 parents/relation 谱系和缺失父节点。
- `irc_compare.py`：保留原子编号的 IRC 端点几何比较，不代替科学验收。
- `topology.py`：本地比较提交与最终几何，报告拓扑/立体差异或指定 TS 原子对距离，独占输出 JSON 与 Markdown。
- `fragments.py`：复用半径规则识别连通片段，在 study analyses 下独占导出报告与保留原子编号、原始坐标行的 XYZ，不推断电子态或身份。
- `thermo.py`：GoodVibes qRRHO、单点修正和显式简并度布居。
- `_profile_sources.py`：反应曲线的来源、物种、方法和审阅检查。
- `profile.py`：守恒反应自由能曲线、能垒和敏感性分析。

prepare 先选择入口再解析资源。手动 `--cores`、`--mem-gb` 可覆盖档位资源，未给出的一项取显式档位或本入口的 `resources.default_tier`。
两个资源值都显式给出时可省略档位。其余缺少资源又没有档位来源的申请报错。
manifest 冻结实际核数和内存，覆写资源记 `tier="custom"`，提交复核当前硬上限并逐字节比对脚本。历史档位包按原配置映射和脚本核验。
clusters 继续按原资源白名单发布档位及可选的 default_tier，route 的普通建议模式仍按配置档位工作。
默认严格模式的 Gaussian prepare 在资源和时限检查后补缺失的 `%nprocshared`、`%mem`，在分配序号和目录前完成输入校验。
核数取最终申请，已有 Link0 值仍须符合申请和 R1 的 85% 内存上限。普通完整输入保留原字节，CP 沿用原片段转换。
仅实际补齐时新增可选 `auto_nprocshared` 整数或 `auto_mem_gb`，摘要注明来源；二者都不是提交授权。
输入和 bundle 哈希绑定最终保存字节，源文件不变；verified_files 只核验，不补齐、不重写旧 manifest 或哈希，缺少可选说明的旧记录照常读取。

Attempt 的编号继续用 `O_EXCL` 独占建立 `.sequence-NNN`，1000 起按自然位数写入。
按已知 study 前缀解析序号，供 Attempt 清单、图和路由记录做数值排序。
`--replacement-of` 校验同 study 的既有 Attempt，在新 manifest 与 prepare 事件中记录来源。
具名 PBS 的比例仅绑定 CPU 槽位，内存按实际档位或显式申请核对。旧半节点、四分之一和整节点脚本继续按原字节验证。
`ag nodes` 的比例选项按每核 2 GiB 展示前端可用档位，无匹配档位的选项保留 `tier=null`。
`ag clusters --json` 的 PBS `node_targeting` 保留 `1/2`、`1/4`、`1` 和默认 `1/2`。Slurm 的具名选择写到 manifest 和脚本，发现接口沿用原字段。
`ag-monitor/1` 保留档位字段类型和 30–600 秒的采样间隔要求。
`route.select_ladder` 与 `ladder_config_identity` 供 prepare 和提交核验共用。
函数只处理传入数据，要求 `study_key`、显示用 `study_id`、独立的 `round_id`（整个自主轮次）和 `run_id`（一次唤醒运行），输出 `ag-routing-ladder/1` 的身份、候选、原因、推荐及配置/快照/占用/唤醒证据哈希。
T186 可信适配须从全本机记录核对真实自主归属、全部活跃本地预留及提交绑定、运行事件和首次选格完整输入；T184 的意向计数不能当实际占用。
每条 placements 必须带 study_key、study_id 和 scheduler_job_name：核验 manifest 后 PBS 取 pbs_job_name，Slurm 取 attempt_id，用于真实调度快照身份比对。
study_key 是必填的 64 位小写 SHA-256，T186 须按安全校验后的本机绝对 study 目录生成并持久绑定目录身份；请求、placements、wakeups、batch.request 和本地去重一致使用 key，不允许缺失时回退到显示名 study_id。同名 study/Attempt 不跨来源合并，物理作业按确切调度身份去重，矛盾归属拒绝。纯算法不访问路径；T186 负责实际目录绑定及全本机适配。
`route --job-class main|small` 还需本轮计划与持有者参数，核验失败时报告阻塞。[路由用法](../ag/README.md#提交阶梯与整节点t185)
SCNet 类末级运行加排队最多 4 个。兜底排队上限 `routing.max_queued_jobs` 缺省为 2，取非负整数，由阶梯路由和 CREST/xTB 复核共用。两项均按全本机全部自主 study/round 的活跃记录合计，包含不同配置目录和 studies_root、旧轮活跃作业；非自主作业仍仅参与原有全部账号核数限制。批次放置数限定同一 round/run，逐轮 Attempt 预算和每次唤醒取消上限不变。
适配按共享账号及确切作业身份去重，未观测到的本地预留及 UNKNOWN 占用不得释放；不能核实则拒绝。T186 负责跨配置目录的共同注册与共同锁，并在共同锁内重新收集、核验和复算；现有配置目录内的 submit.lock 不够，换配置、study、round 或唤醒租约不能取得额外名额。
`batch_inputs` 保存首次选格的完整输入，用同一算法重放全部条件，不能仅凭原始空闲快照证明批次合格。
两份半节点位置在重放验证后，再以当前单节点剩余容量核对，避免首份读回导致第二份被误跳过，或外来占用后仍误放行。
T276 的日常 PBS 实时核验以目标登录账号为范围。所有配置、预留和未映射手动记录仍参加本机核算。独立账号的远程队列不作为目标账号的准入条件。
快照未知按实际候选排序阻断：低优先失效不阻已核实的首选，高优先未知不能被跳过；小体系复用非 queue、入口顺序、已有占用、格序的排序，以最靠前的可能占用排名比较。所有原占用、共享账号及全局额度核验保持；评估来源本身的当前节点与比例仍须核实。
`select_ladder` 的可选 `evaluate_from` 只含 study_key/attempt_id/record_sha256，调用方先核验原 reservation；等价读取/共享别名去重后须唯一匹配原绑定且哈希一致，冲突或多个物理绑定仍拒绝，原 cell/节点/资源/配置由 T186 不可变 recommendation 绑定。不得用 `exclude_ownership` 移除来源占用；仅精确来源豁免同对象快捷拒绝，其他占用及同对象阻断保留。
评估候选须不同 cell 且按原 main/small 排序严格更优。评估结果带 `evaluation_only=True` 和 `evaluate_from`，仅供判断候选。T239 使用独立核验的改投来源，经标准提交重新核对容量、排序和账号额度。旧 T187 组合只作历史证据。
路由示例与能力过滤见 [CLI 说明](../ag/README.md#提交阶梯与整节点t185)。2026-10-31 发布的 v4.8.0 记录了 T185/T186 的集成、真实验证及其范围。[发布说明](../CHANGELOG.md#v480)

### 普通 Gaussian 内联通用基组

严格手动 prepare 在分配序号前复核每个 Cartesian 中心的基组及 ECP，重建的中心定义随 manifest 归档。verified_files 从原字节重建定义。Gen Pseudo=Read 等价 GenECP。命名基组支持 STO-3G、受支持的 6-31/6-311 写法、Def2SVP/Def2TZVP/Def2TZVPP、LANL2DZ、SDD。接受显式 S/P/SP/D/F/G 收缩与受限格式的显式 ECP，命名 ECP 限 Cu 的 LANL2DZ/SDD。拒绝外部文件、可选中心、未覆盖或重复中心、冲突的 D/F 形式及其他读入段。
分析核对清单、输入字节与实际日志段。属同一元素但中心分配不均匀，物种间缺显式对应时拒绝比较。普通 route-only protocol、CP、IRC、ASM 和自主策略继续保留原方法边界。科学方法表待真机和负责人审阅。

### Gaussian 放宽输入的冻结与复核

为防止 Link1 后段绕过资源或文件检查，以及未核验方法被误当作已核验方法，
`prepare --template gaussian --relaxed-input` 使用独立校验器；默认路径与旧记录保持原样。
每一段必须显式提供 `%nprocshared` 和 `%mem`，核数匹配所选档位，内存遵守原 85% 上限；
放宽路径不继承、不猜测也不自动补齐资源。`--include-file` 可重复，附件只从显式参数收集，
主文件及直接引用的附件都在编号/目录分配前检查，随后 `verified_files` 对最终保存字节重验。
收集时逐级用目录描述符与 `O_NOFOLLOW` 打开路径，防止父目录在检查后被替换为链接；
读到的文件必须是普通文件，同 inode 别名拒绝。
解析只允许单层 include：主输入可直接引用多个显式附件，附件不能再引用附件。
最多 32 个附件、32 个 Link1 段，冻结输入与展开文本各最多 1 MiB。
附件只含数据片段，不能注入 Link0/route/Link1；未被引用的附件也拒绝。
GaussView 格式的 `Geom=Connectivity` 仅在显式坐标使原子数已知时接受，
Check/AllCheck 与 Connectivity 的组合明确拒绝。首个附加块须按顺序逐原子列行，
核验整数索引与有限数值键级；剩余尾段沿用原有数据语法，不代表 Gen/ECP、
ModRedundant 等完整科学分段顺序已获验证。
Opt 的 GEDIIS/NoTrust、SCF 的 NoIncFock/NoDIIS、IRC 的 GS2/CalcAll、
Freq 的 HPModes/SaveNormalModes 均纳入放宽语法；算法选择和力常数科学合理性不由这些检查证明。
[G16 输入顺序表](https://www.conflex.co.jp/gaussian_support/input.php) 是人工核对组合输入的依据，
不是当前尾段校验器已完整实现该顺序的声明；ReadFC/RCFC 用途见 [Opt 手册转载](https://www.conflex.co.jp/gaussian_support/opt.php)。

不再用 Units、EmpiricalDispersion/EM、Stable/Polar/Symmetry 的值白名单选择科学方案；
这不证明输入的算法名称、拼写或方法可用，方法口径仍未核验。纯 basename 中间的连续点
可以保留，父目录路径组件、路径分隔符、展开和别名检查不放宽。
Stable/Polar 的 Restart 继续拒绝；Polar 的 Raman/ROA 需读取旧力常数，DCSHG/Gamma
隐含频率读入，WorkerPerturbations 涉及 Linda 资源模型，也拒绝。这些危险选项的非空前缀
一并拒绝，防止 Gaussian 的最短唯一缩写绕过完整拼写检查；不扩为所有科学值的白名单。
依据为 Gaussian 经销方的 G16 手册转载：[Stable](https://www.conflex.co.jp/gaussian_support/stable.php)、
[Polar](https://www.conflex.co.jp/gaussian_support/polar.php)、[Symmetry](https://www.conflex.co.jp/gaussian_support/symmetry.php)
及[输入缩写规则](https://www.conflex.co.jp/gaussian_support/input.php)。语义核查不等于目标程序实测。

唯一的 manifest 放宽标记为 `input_validation`，准确字段是 `mode: "relaxed"`、
`skipped_checks: [...]`、`method_verified: false`。输入包中的 `input-validation.json`
另绑定该标记、主输入名称和附件记录，随 bundle SHA-256 冻结；标记、跳过项或包文件不一致即拒绝，
不能因为严格解析恰好成功而消除标记。输入、附件、脚本与 sidecar 都保留各自的字节哈希。
提交审计共用 `attempt.prepared_bundle(files)`，不要对新包直接比较 `bundle(files)` 的记录顺序：
旧记录仍按名称排序，放宽包按已哈希 sidecar 将主输入排首，其余按名称排序，摘要计算仍用规范名称顺序。
verified_files 直接复用 prepared_bundle 的 sidecar 结构核验与首位主输入身份，不重复解析同一 sidecar 或再检查同一后缀。
这是为兼容现有输出选择器而保留的主文件身份；经过 `verified_files` 核验后可用
`attempt.program_input_name(manifest)` 读取 Gaussian 主输入，不能按后缀从附件中猜选。
摘要展示完整各段 route、资源、几何/电子态来源或未知，并提醒 scan-peak 不可用、profile 可能不支持。
缺失的几何、电荷或多重度不伪造；既有科学解析和验收边界不变。

`skipped_checks` 总含 `scientific_method`；依据实际输入另列
`general_basis_semantics`、`ecp_semantics`、`scrf_read_semantics`、`nbo_section_semantics`、
`modredundant_semantics`、`coordinate_unit_semantics`、`checkpoint_geometry_science`、
`link1_scientific_consistency`、`additional_section_semantics` 中的适用项。
这些名称说明未核验的科学语义，不表示资源、模板、路径或授权检查被跳过。
本次不新增标记字段或 skipped_checks 名称；力常数的科学适用性仍由总是存在的
`scientific_method` 未核验状态表达，连接表使用既有附加段标记，不使旧已接受输入的标记漂移。

Geom=Check/AllCheck、Opt=ReadFC/RCFC 只能使用同 Attempt 的可追溯 chk 来源，
或现有专用父 chk 机制。放宽力常数检查证明的是来源与文件归属，不证明 Hessian 是否存在、
方法是否适用或原子/坐标取向匹配；不得称为通过严格路径的 `validate_force_constant_frame`。
本轮只开放 Opt 下的 ReadFC/RCFC，ReadCartesianFC 别名仍在拒绝集合内。
严格路径原有取向核验保留，不能为减少验证对象而改父 chk 读取或复制机制。
当前父 chk 机制要求父 Attempt 只有一个程序输入，放宽包含 sidecar，因此放宽 Attempt
不能作为该机制的父来源；严格父 Attempt 可以被放宽子 Attempt 显式声明。
手动 `approval.policies.<name>` 须显式配置 `allow_relaxed = true` 才能批准带 `input_validation` 放宽标记的 Attempt。
手动规则、一次性批准与人工对话框均使用现有字节核验、摘要和单次提交流程。自主放宽输入另核本轮计划与规则。
T186 放宽接口已接入：计划和有效规则均须允许例外，`verified_files` 重验实际主输入、
sidecar 与附件；每个 Link1 段仍核验获批收敛下限，方法继续为未核验而非自动匹配。
Stable 的 relaxed 语法不作本轮扩展；自主 policy 已有的 Stable 拒绝保持原样。
这不启用自主运行；最终组合验证、敏感审阅、非研究试点和负责人显式启用仍未被文档替代，
不能仅凭配置中的 `allow_relaxed` 获得权限。非研究合并前验证及实际阻塞记录在
[T188](redesign-tasks/T188-relaxed-gaussian-input.md)，离线通过不代替该验证。

## 自主运行的实现边界

[AGENTS 自主运行规则](../AGENTS.md#自主运行)约束每轮的启用与动作。T184 实现本地计划、租约、暂停和日志，T186 接入绑定计划的 prepare、submit 和 route。动作前核对计划与版本、有效期与实际消费、方法口径、节点、路由及唯一运行锁。逐 Attempt 保留提交摘要、授权来源、冻结的输入与上传后的哈希核验。

T237 接入对象隔离和跨唤醒 UNKNOWN 核清。T239 接入由计划和有效规则共同启用的[轻量排队改投](#t239-轻量排队改投)，自主取消限于该流程中的旧作业交接。T238 手动提交规则和 T240 手动取消授权各有独立入口。后端观察发布保护已接入，前端运行中写入限制的验证须查对应前端记录。

放宽输入的受控例外同样以 [AGENTS](../AGENTS.md#自主运行)为准；T188 组合保存跳过检查及方法口径未核验的事实，仍须逐次提醒。不能把可提交当作科学支持，也不能把本单文档当作启用开关。

启动前按 AGENTS 核对工具与验证依据，确认本轮计划、有效规则和唯一租约。达到 90% 实际提交阈值会暂停。2026-10-31 的 v4.8.0 已纳入 T185/T186/T188，并记录了先合并后验证的经过、监督确认和 T198 的调整。每个研究的启用与暂停状态由该研究的正式记录确定。[v4.8.0 验证记录](../CHANGELOG.md#v480)


<a id="t186-绑定计划的提交接线开发验证中未启用"></a>

### 自主运行的操作阈值

每次唤醒最多 60 分钟，旧租约到 90 分钟后才可接管并记录，失权会话停止推进。暂停期间只有持锁会话可观察或整理；暂停且无有效租约时用普通手动 `ag status` / `ag fetch`。手动接手不申请观察租约。

轮次核对计划、规则与 ag 提交号、RDKit 和 GoodVibes 版本，变更须重做授权。哈希或状态损坏、规则到期、计划或版本变化、实际 Attempt 消费达到 90%、取消结果不确定时暂停。已取得确切后继作业的改投交接按下文处置。连续两次唤醒全部可用入口失联或正式监控过期，同一唤醒三个不同对象出现同类失败，也触发暂停。首次失败或过期阻断依赖这些证据的动作，源证据缺失或相互矛盾时保留资源占用。链路中断豁免及 30 分钟补检查参见本节说明。

轻量改投默认要求原作业排队至少 6 小时且从未启动，无 chk 依赖，目的入口更优且有立即运行的证据。每对象每轮默认一次，上限两次；每次唤醒合计最多取消两作业。新旧作业叠加计占，取得后继的确切绑定后才取消旧作业。停滞类自主取消要求连续两次唤醒均无进展，当前实现只放行轻量改投中的自主取消。

同一对象同类确定失败最多补救两次，一次只作一个最小改动。科学方法口径包括泛函、基组、基函数类型、色散、溶剂及网格；最终 Opt/Freq 收敛标准不能放宽。放宽输入仍须限制在计划和规则显式允许的范围，逐次提醒、保存跳过的检查并标记方法未核验。科学判据参照现行方法表和卡片。

### T186 绑定计划的提交接线

`approval.autonomous_policies.<name>` 与旧 `approval.policies.<name>` 分开。
自主 prepare/submit 使用 `--autonomous-policy`，并同时要求 `--run`、`--token`、
`--plan-sha256`、`--object-id`、`--job-class`；缺项或核验失败不回退聊天批准或弹框。
手动 `ag submit --policy` 只读取手动提交规则。一个自主提交调用
只处理一个 Attempt/对象；连续调用的部分成功仍由每个独立归属和真实消费核对。
注释示例在 `ag/config.clusters.example.toml`；没有创建或启用真实规则。

自主规则字段为 schema、study_id、study_key、round_id、plan_sha256、routing_sha256、
templates、clusters、max_cores_per_job、max_walltime、max_attempts、quote、set_at、
expires_at、methods、allow_relaxed。各 cluster 明列 nodes、max_committed_cores、
max_queued_cores、max_jobs。`nodes=[]` 只接受未具名目标，非空只接受精确节点。
study_key 取安全绝对 study 路径的 SHA-256，共同登记另绑定 device/inode；同名 study
或不同配置根不能重置额度。全部字段参与规则哈希，未知/模糊字段和矛盾限额拒绝。

计划可选 `spec.submission_policy` 保存 templates、clusters、max_cores_per_job、
max_walltime、methods、routing_sha256、allow_relaxed；规则须一致或更窄，方法和
网格来自同一完整计划记录，不跨记录拼接较宽条件。Attempt 上限和有效期复用
`spec.attempt_limit` / `valid_until`。旧文本计划可回放，但不具备自主提交资格。

首次配置使用 `ag route --config-identity --json` 取得精确 `routing_sha256`，再把它
填入计划及规则。该入口仅调用 T185 的 `ladder_config_identity`，在任何计划、规则、
租约或监控读取之前执行；不依赖 study，不输出账号、主机、路径或入口名称，不查询
远端，不创建 registry、锁或 monitor 文件。只输出哈希；配置改变后须重新取得身份。
`--template`、`--tier`、`--study`、`--walltime` 及自主上下文等选择参数不得与其混用，
无须伪造模板/档位。缺少 T185 同一算法时明确报错，不复制算法或采用另一种摘要。

普通 Gaussian 从冻结文件核对方法、基组/类型、色散、溶剂、积分网格及 Opt/Freq/SCF
收敛下限。允许已核验的算法/循环数和输出选项变化，不把完整 route 字节相等当约束。
CREST/xTB/Multiwfn 使用各自受支持参数，gaussian-cp 保留专用片段限制。T188 组合时，
仅其正式 `verified_files`、主输入和不可变 input_validation 标记能启用放宽例外；
规则和计划均须允许，保存跳过清单并标“方法口径未核验”。每个 Link1 段仍核对
收敛下限，不能用放宽输入绕过最终 Opt/Freq 要求；这不扩大科学支持范围。

提交固定按配置提交锁 → 全机登记锁 → study 状态锁核验并消费，长网络 IO 在锁外。
全机登记位于标准本机配置根的 autonomy-studies/autonomy-reservations，独立
`autonomy-submit.lock` 不被手动提交的长网络过程占用。全机扫描交叉核对目录登记、
不可变 reservation、claim、摘要、submission/status、journal 以及 T184 消费；
缺失或截断不是零，未经人工解除的 UNKNOWN 保留额度。非零自主调度响应也保持 UNKNOWN，不能只凭
错误前缀断定从未提交；只有已记录的 dispatch 前 abort 证明未提交，且不退回历史计数。

`state.submissions` 按当前 round 汇总实际消费；规则改名、换配置、计划修订和唤醒
不清零。prepare 不消费提交次数；Attempt 上限及 90% 阈值只使用提交消费记录，
已经消费后在 dispatch 前中止的记录保留。准备应随用随备，不预先准备整批。
原始选择的请求、快照、placements、wakeups 和时间均持久化，再由 T185
同一算法重算。SCNet4/兜底排队2按全机所有 study/轮次核对，手动/非 ag 作业仍计
账号核心总数。CREST/xTB 复用旧路由顺序并叠加可信占用；不另建高斯阶梯。
T212 修正 `select_legacy` 将低优先过期入口也用于阻断首选的问题：新鲜度与 usage
预检查只覆盖 `suggest` 原顺序中推荐入口及其之前支持该模板和档位的入口。
共享账号核算仍接收全部配置、快照和预留；较低入口的预留、最小账号限额、
同账号自主活跃 4 个和全机兜底排队配置均参与限额。未知的推荐或相关高优先入口
仍拒绝，不另找下一入口；parent_cluster 与同对象占用检查不变。
只读 route CLI 使用同一绑定上下文，拒绝时不创建等待记录或修改状态。

prepare 的最终分配、远端建目录、复制父 chk、每次上传、最终 dispatch 都重新核验。
到 90% 原子记录暂停，已消费但未 dispatch 的成员保留 abort。dispatch 之前保存
不可逆边界；暂停不能撤回已发请求。晚到确切响应可补原作业绑定，但不恢复动作资格、
不倒退已观察到的 running/finished/fetched 状态，也不能重新提交同一 Attempt。

普通 PBS/Slurm 提交和 status/fetch 使用现行接口。改投只使用 T239 的正式入口和它核实的来源证据。
UNKNOWN 通过确切原作业证据恢复跟踪，或按本节规则核清。原 Attempt 的声明与消费一直保留。

仍持有效租约的观察使用既有持有者参数；`start --observe-only` 仅用于获准的自主观察，版本、哈希、唤醒截止与接管限制仍生效。暂停且无有效租约时直接手动观察，
禁止新 prepare/submit/resume/count。status/snapshot/fetch 的观察参数为 `--run`、
`--token`、`--plan-sha256`。网络与解析在锁外，最终状态/快照/输出/facts/journal 发布
在短事务内再次核对 owner。Slurm 结算先在配置锁内复核并发布预算，再单独复核并发布
状态；两者之间失锁不回滚先前合法结算。没有自主轮次的普通手动调用保留原行为。

手动 prepare/submit/fetch、独立 facts/refresh/reparse，以及会发布本地证据的
CLI status/snapshot 使用 writer 登记，
running 或有效 lease 时拒绝；
paused 且无有效 lease 方可写。90 分钟接管记录原租约，旧 token 不可用。
专属 writer flock 跨实际操作，但不长持全机/study 锁。崩溃登记通过
`ag autonomy manual-writers --study '<STUDY>'` 查看；只有没有活动 flock 的完整登记
能由 `release-writer --writer-id '<ID>' --quote '<逐字确认>'` 独占解除。
旧记录、作业状态与预算均保留。后续启动或取消分别核对各自授权。facts 外部 dry-run 不写 study，仍可读取预览。

同对象同 canonical 失败最多两次补救，必须由前次实际消费及已结束失败证据推导；
`--failure-class` 只是可选断言，不能省略或改名绕过。TS 正常结束但零虚频或方向不符
由 `ag autonomy scientific-review` 保存来源绑定的理由，标待人确认；方向判断必须
有对应 mode-review 及位移文件，代码只检查来源，不替代科学判断。完整输出及正式
Slurm 不完整失败取回可在已实现范围内作补救来源；PBS 诊断性不完整取回不自行证明失败。
没有退出回执的 PBS interrupted 可使用正式不完整取回所绑定的确切作业、两次相隔
达到入口窗口（默认 15 秒，有 Gaussian 终止尾标时可缩至 10 秒）的稳定非活动观察和最终核验作为来源；仅精确 ag-start 作业/时间与首张非活动观察
时间证明已达到冻结 walltime 时归为 walltime，否则归 interrupted。

资源核算与失败补救分别核验。历史手动终态不作本地在途预留；审计缺失留警告，
账号调度器清单中的实际作业照常统计。自主归属仍严格审计；自主终态只有相邻两张
完整、成功、新鲜监控快照都缺少确切作业号和唯一名时才释放本地资源占用；
两张均须晚于进入终态的证据，并以 `account_sha256` 匹配归属和当前账号。
旧快照缺少账号指纹时保留占用，不能在换账号后沿用同名入口的空清单。
`previous.json` 保存完整前驱，失败/控制快照也轮换，不能跨过失败拼成两张成功。
此核算结论不证明可再次提交旧 Attempt，也不解除 UNKNOWN。
Slurm 的两次提交核数检查也按同一严格证据重新核算：只从临时 ledger 副本排除
匹配 root/study/cluster/account/bundle 的已释放预留，实际核时账本、消费和声明不变。
当前账号清单中的实际作业仍计核，不把资源释放当作退回核时额度。

将手动已取消的 Attempt 用作自主补救来源，须先由负责人显式执行本地核清命令。符合条件的 UNKNOWN 也可由负责人用此入口核清：

```sh
ag autonomy resolve-attempt --study '<STUDY>' --attempt '<ATTEMPT>' --quote '<负责人逐字解除原话>'
```

该命令只读取已核实的本地证据、追加人审决定及哈希。取消须有上述两张缺席快照；
UNKNOWN 须由正式 status 成功按唯一作业名查询无匹配，并通过已有固定只读命令
确认 ag-start 不存在，观察账号指纹须匹配不可变归属；本地账号展开在查询前后也须一致。
观察须在实际消费后且不超过 600 秒。后一次失败或含糊观察
会使旧负面证据失效。解除不写旧 status/claim、不退回真实消费、不自动 resume，
也不授权提交；新 Attempt 仍须逐项核验计划、规则、owner、资源及字节。
历史人审决定保留；后继准备还需当前同类新鲜证据，发现新作业/回执不能沿用旧缺席。
取消后归 interrupted 的新补救受科学两次上限；UNKNOWN 人工解除不伪称从未派发。

人工核清的未绑定 UNKNOWN 在原 status 超过 600 秒后，可继续释放本地在途预留。
核算重放人审记录绑定的 status 原字节及负向观察哈希，交叉检查消费、账号、开始回执与作业绑定。
同一实际账号上的作业名须能唯一对应这条预留。该账号至少有一个入口提供正式 monitor 的
前后两张快照；有缓存的同账号入口均须满足条件。两张都晚于人审，时间严格递增，
在各自三倍采样间隔内，且本人作业明细、核数和可见作业身份一致。相同名字、可能的截断名、
其他 study 的同名预留、绑定或回执变化、缺失/损坏/过期或读到轮转冲突时恢复计占。
只有一张旧快照的别名也会阻止延续。后来一次等价的正式 status 可按原 600 秒规则使用；
它也过期且原人审字节已无法重放时，继续计占。
核算入口的 studies_root 须与不可变归属一致；另一根目录的空清单不能覆盖原目录里的作业。
status 在查完启动回执后才写观察时间，因此这个时间不能给之前的队列查询排序。
在 600 秒内使用正式 status 时，已有的前后两代监控清单都核对同名/截断冲突，
即使采样时间早于 status 完成时间；监控缺席本身不能延长这次 status 的 600 秒期限。
集群显示清单的重复作业号使缺席证据失效。路由复核所有同账号入口的快照有无及内容，
避免扫描时还没有文件的入口随后首采失败，却继续使用原核算结果。

体检行仍显示 Attempt 的真实 `state=unknown`，仅 `accounting_state=finished`
表示在途核算释放。路由在读取快照时核对核算引用的最新一代和有效期，并保留该轮原投放记录。
T227 人工解除仍须新鲜正式 status。T237 自动核清额外要求无运行回执及输出、同账号各入口连续两张派发后的新鲜缺席快照；后继提交再核验。运行卡列出逐 wake 命令。原声明、核时记账、实际消费和暂停状态保留。
提交复查使用已取得的本人实时清单。如果清单先于缓存出现可能匹配的行，重新计入该条未绑定预留，
并把实时作业照常计入账号总量。PBS 与 Slurm 共用名字歧义判据，Slurm 核数投影在原账本副本上复核。

对象的补救来源不可用、科学次数耗尽、facts 冲突或 placement 变化只记录该对象
“需要你看”；身份/哈希、配置/规则/计划/版本和 90% 预算问题仍全局暂停。
派发前 SSH 失败独立记录，同一唤醒同一失败不重复计数；首次禁止依赖该失败证据
继续动作，连续两次唤醒全部可用入口失联才触发 SSH 全局暂停。同对象每轮实际派发前失败上限为 2，
达到后该分支交人，不占科学补救两次额度，也不退回实际 Attempt 总预算。
未派发的科学补救后继保留原科学来源，不能通过 presubmit 链清零科学次数。

T217A 在每次 `autonomy start` 记录本机 monitor 的链路分类，各入口可配置 `relay_group`，
未配置为独立入口；本地配置读取只保留分类所需元数据，不要求远端凭据或构造 Transport。
`link_health` 只消费最近缓存，保留三倍采样间隔的新鲜度；缺失/损坏/过期为 unknown，
失败样本里的旧 last_ok_at 不构成恢复。全部 relay 失败且至少一个独立入口成功为
relay_outage，全部入口失败为 local_outage；这是规则分类，不证明物理故障根因。
`ag clusters --json` 顶层增量返回当前本地缓存的同一分类，不选 study、不采样、不建目录；
服务器页使用此字段，原 clusters 列表兼容。
start、动作边界分类变化及 `autonomy link-recheck` 追加日志；只读 status 返回最近已记录
`link_health` 和 `link_recheck`，年龄为判定时年龄，旧日志没有这两个可选字段。

补检查设置为本机 `autonomy.link_recheck_interval_minutes`（默认 30）和
`link_recheck_max_attempts`（默认 2，范围 0–2），取得 run 时冻结；CLI 立即返回、没有
后台睡眠或一次性自动化。卡片在同次唤醒内可中断等待，复读已授权 watch 的新缓存。
每次复测检查 owner、计划哈希、版本与原 60 分钟截止；next_at 必须严格早于截止，
默认间隔通常只能做一次。两次是上限，unknown 不补造恢复或继续安排不足证据的复测。
prepare/submit 每个现有动作边界重读缓存，local_outage 拒绝所有目标，relay 目标无
当前成功证据则 `PresubmitDeferred`；不删除路由候选、不改变顺序或放宽共享账号核算。
原本首选独立 SCNet 类 CREST 仍可按旧路由继续，不能由 relay 故障改投。
显式 relay_group 纳入配置路由哈希，未配置的旧哈希不变。

计数影响仅为该 run 观测过 relay_outage 后的 SSH 连续暂停豁免，恢复后也保留本 wake
豁免；不撤销已暂停状态。同一 round 内 SSH 连续性向前查找最近一次非豁免 wake，
跳过全部 ssh_pause_exempt：A 失败 → B 豁免 → C 失败时暂停；
A 失败 → B 豁免 → C 成功 → D 失败时不暂停，成功的非豁免 wake 打断连续失败。
真实 presubmit 失败明细与每对象每轮两次上限保留，
同 wake 对象仍不可重试。链路检查本身不消费 Attempt/科学补救次数；已消费后遭链路
阻断不退回次数或声明，派发后 UNKNOWN 只冻结该对象。消费前 `LinkDeferred` 只等待；消费后
同一拒绝记为 `failure_kind=link` 的真实 failed_presubmit，计入每对象每轮两次上限并禁止
同 wake 新建后继，不能按 object 拒绝排除计数。link 不是科学失败类别，也不伪造 SSH
实测；科学补救原来源沿不可变链保留，未派发中止不占科学补救额度。未观测 running 不据此改状态，
普通 fetch 与父 chk 专用复制均不改。本单只做合成回归，不启用自主运行或证明现场通过。

轻量排队改投之外的取消交给负责人按[手动取消核验顺序](#手动取消核验顺序)处理。唯一 owner 用
`ag autonomy update` 记录待人处理的分支。已证明结束失败的对象仍按本节的两次上限补救。

`autonomy_submission.audit` 继续只读审计旧手动证据；`autonomy status` 本身不扫描
全机 reservation，不能把其意图数或未做全局交叉检查的 JSON 当作提交许可。
跨唤醒快照过期和其他全局运行条件按现行动作入口核对。状态观察以初始 status 为发布基线，
避免慢查询覆盖后来取消或完成的状态。以下为 v4.8.0 发布前的开发验证记录，验证按
[T186 工单](redesign-tasks/T186-plan-bound-submission.md)留存：本地只跑受影响流程，
全量交 CI，真实验证前对最终组合另跑一次；不做 AST 比对。旧含 T187 组合仅为历史证据。
首轮审阅回应只交绑定新 head 的增量 diff、逐项答复、红绿证据及修订的未执行真实验证
草稿，不再重复整份源码包。T188 放宽语法现已补齐 Opt GEDIIS/NoTrust、SCF NoIncFock/NoDIIS、
IRC GS2/CalcAll、Freq HPModes/SaveNormalModes 八项；最终组合回归与真实验证仍须分别留证，
语法接入不等于现场通过。监督审阅、真实试点及显式启用完成前不能运行自主计算。

### T239 轻量排队改投

`ag autonomy reroute` 需要本轮有效持有者。确认计划中的 `spec.submission_policy.reroute` 和
本机 `approval.autonomous_policies.<name>.reroute` 都须配置 `entries`，规则范围可收窄。
原作业须为本轮已绑定、长期排队且从未启动的作业。新后继采用受支持、严格校验且无 checkpoint 依赖的科学输入，
保留原模板、方法、时限和谱系，按目标档位重新冻结资源行与脚本。授权名单内的目标须严格更优，并有满足即时运行要求的容量证据。
新旧作业叠加核算，先按标准流程提交到独立目录，取得新作业的确切绑定后再切换审阅和处理旧作业。

派发前失败时保留旧作业。新派发不确定时用 `ag autonomy reconcile-unknown` 核清；
已有确切后继、旧作业取消响应不明时保留 `superseded_cancel_pending`。
后续 `ag autonomy reroute-sweep` 重核新旧绑定及旧实例，按唤醒上限完成交接。
旧实例已离队时按证据释放并发占用，Slurm 核时继续按终态记账。
旧计数入口只记录历史意图。长时间停滞类取消仍走[手动入口](#手动取消核验顺序)。

该实现已合并并通过离线测试与 CI，真实集群验证待另行授权。
[命令、阈值和状态](../ag/README.md#长期排队改投) · [T239 验证边界](redesign-tasks/T239-lightweight-reroute-submit-new-then-cancel-old.md#7-真实环境验证)

### T216 只读全量核算体检

在获准运行检出的 Python 环境中，启动解释器时禁用字节码写入：

```sh
python -B -m ag.cli autonomy audit-reservations --json
```

体检复用实际提交核算的逐条判定，扫描全机手动/自主登记，以及配置和登记涉及的
study/Attempt。局部损坏会列出拒绝原因并继续后续记录；顶层目录、登记或来源
无法枚举/核实则报告 `coverage.complete=false` 及原因，不能报整体通过。
输出保留可取得的 study、Attempt、集群、档位、核数、内存、状态、核算分类及
警告/拒绝原因，未知值不从当前档位猜算。任一拒绝项汇总后非零退出。

历史手动 `prepared` 只有无 `.submit-claim`、无 `submission.json`、status 无作业号，
且没有 summary 等矛盾证据时，才排除本地预留并返回 `manual_unconsumed_excluded`
警告。旧 journal 不必通过新授权审计；坏 JSON、重复 key 或非对象条目只追加
`journal_warning`，不单独否定四项硬证据；其余可读条目中已发现的提交授权或
非 prepared 状态冲突仍拒绝，不能被相邻损坏条目掩盖。status/manifest 的坏 JSON、
重复 key、输入包损坏、目录/文件链接或替换及自主归属核验仍拒绝；不能把自主消费
记录降级为手动记录。历史文件和已消费次数不修改。

历史手动 Attempt 缺少批准摘要时，非终态记录在体检中显示为
`manual_unverified_reserved`。例如，调度器观测到 8 核，同时有一份待核的 8 核
预留，路由计 16 核。同号同名、别名当前展开到同账号、入队时间落在原提交窗口，
仍可能来自已改指的入口。pre-T16 的 default PBS 状态和早期 `submission.json`
都没有保存原物理账号指纹；后者的 `scheduler_cluster` 也不能证明原登录账号。

较晚的开始回执核清需要冻结摘要、远端输入字节和确切作业号。
`status.check` 将已核实的账号指纹及来源保存在 `start_reconciliation` 中。
完整的手动记录原本就能按既有绑定计一次。三个代际的同字节对照和旧资料核清方案见
[T226 诊断记录](redesign-tasks/T226-legacy-reservation-dedup.md)。

本入口不取得锁，不创建目录、登记、journal 或修复文件，不连接远程。
为保持账号核算口径一致，允许既有 `ssh -G` 本地配置展开；它不查询调度器或提交作业。
使用上述 `-B` 命令才能从首次导入前禁止 pyc；裸 `ag` 的首次模块导入不作这一保证。
扫描以只读来源及目录指纹作乐观复核，期间变动会拒绝；它不是原子全机快照，
也不能排除复核结束后的并发变更。结果不能作为提交、恢复、自主启用或容量放行凭据；实际动作仍须
按原流程重新核验。重启自主试点前在开发机运行，研究机启用前也须运行，结果可代替
手工整理本地预留，但不代替调度器全账号实时容量检查。

### 临时验收和 PBS 历史预留维护

终结的手动 PBS 研究如果只卡在 T230 的历史目录时间判据，可用实证退役：

~~~sh
ag pbs-retirement --group GROUP --json
ag pbs-retirement --group GROUP --seal-sha256 REVIEWED_SHA --quote '负责人逐字确认' --json
~~~

预览只读。核对全部原 writer 声明及完成哈希、原始提交和终态回执、研究目录指纹，
以及每个原 PBS 账号两轮一致的完整活跃清单。必须没有该研究的活动作业。
现有 ag 作业通过作业名哈希、工作目录和输出路径关联归属。
可用 `--assertions` 提供本机 JSON 中的 `manual` 与 `departed` 列表。
`manual` 的每项绑定 `cluster`、`job` 和人工核对依据 `source`。
`job` 含 `job_id`、`job_name`、`workdir`、`output`、`queued_at`，须与实时观测逐项一致。
`departed` 每项只填 `cluster`、`job_id`，记录当前离队而历史归属待证的条目。
历史总派发覆盖率记为未知。离队条目不代替原作业的终态回执。

封存时重新验证，负责人确认的哈希必须与重新生成的提案一致。回执独占写入本机配置区，
原研究与原登记保留。PBS 只读体检只报告本地回执核验结果。全局在线复核仍逐站核对完整清单和活动作业归属。
首次封存和最终退役发布均要求双轮普查，旧 `manual` 声明也须与当前作业逐一匹配。目录、登记或站点绑定变化时拒绝。
日常提交按下文 T276 的目标账号范围核验。缺少有效回执的研究沿用原件和历史时间检查。

临时副本上的模式导出使用 `ag mode-review ATTEMPT --study STUDY_DIR --pair 1-2 --offline --json`。
每次产生一个新的本机 `~/.local/state/ag-offline/mode-reviews/` 子目录。以完整
`registration.json` 和它绑定的三份产物核对导出；中断时可留有未登记的文件。
该操作只读取来源研究。正式研究使用 `ag mode-review ATTEMPT --study STUDY_DIR --pair 1-2 --out analyses/review.json --json`，沿用原有写锁与授权。离线模式与 `--out` 及自主归属参数互斥。

从日常安装的解释器执行 `python -B -m ag.cli autonomy audit-reservations --cluster ENTRY --json`。
此检查可以在集群不可达时运行。按 `source=manual_writer_group` 找到对应的
`registration_group`、`seed_claim`、`claimed_study_path`、`required_studies_root` 和 `reasons`。
若在 `study_identity` 阶段失败，原路径来自首条登记，`claim_count` 是文件数；
此时逐条登记及作业均有待核验。没有完成或释放回执的写入也会报告待核，体检不获取写锁。
若首条登记损坏，`location_hint_claim` 可给出同组其他原件记录的位置线索，整组继续报错。

历史预留核查须覆盖原父研究根及可能早于登记机制的同级研究。保留原台账；
若能找回整个原目录，复核身份并重跑体检。副本和单条完成回执只覆盖各自的内容。
采用站点接单资料核查时，需与全部可能的本地未回显提交逐笔核对；队列的一次可见清单
不能证明历史预留为零。该诊断不提供导入结算资料或人工清零的入口。证据不足时继续待核。

完整性失败时保留非零退出码及 `coverage.errors`，`pbs.local_placements` 为 `null`。
诊断逐一核对共享入口与所选 PBS 账号的身份。成功时列表给出本地已核条目和账号绑定情况，`unmapped` 表示原账号未能映射。
只有日常 PBS 入口能结合实时清单确定未回显核数。待新监控快照写出后，
执行 `ag nodes --cluster ENTRY --json` 和 `ag capacity --cluster ENTRY --tier TIER --target-node NODE --json`，
其中 TIER、NODE 取本次作业的原档位与节点。若 PBS 本人作业号与可见明细不一致，
保留采样时间和两份清单的差异，在后续完整采样中复核。维护记录只保存在本机。

## 提交流程：规范顺序

本节描述当前手动模式的 CLI 行为；自主模式的启用条件见上节。

规范顺序与当前 `submit.submit` 实现一致，参见已合并 [#209](https://github.com/anakine800-tech/Auto-Gaussian/pull/209)、[#224](https://github.com/anakine800-tech/Auto-Gaussian/pull/224)：
锁内校验输入和集群 → 核对显式批准记录/规则 → 核数及 Slurm 台账预检 → 打印摘要（无显式授权时 Mac 确认）→ 整批再校验字节和授权 → 独占消费批准 → 逐个 Attempt：声明 → Slurm 核时预留 → submitting → 独占存档本 Attempt 摘要 → 建目录 → 批量上传并逐文件核对大小、SHA-256 → 独占发布输入、qsub/sbatch → submission.json → submitted。PBS 显式批准和规则路径在消费批准前以及上传校验后各作一次实时准入检查；人工弹框保留展示用的提前采样及点击后的实时复查。Slurm 在建目录前按既有顺序复查占用。
这里“声明”指以 `O_EXCL` 创建 `.submit-claim`；有声明就不能再次提交该 Attempt。
声明放在确认之后，是为了让人在弹窗取消时 Attempt 仍保持 prepared、没有声明，之后可正常提交，不因取消而消耗一次提交机会。

核数统计包含该用户在目标集群的全部作业，不能只统计 ag 作业；还要计入已提交但尚未读回的占用。
PBS 和 Slurm 的单作业上限均为正整数 max_cores；运行加排队（含挂起）总上限均为 max_committed_cores，不再限制为单作业的四倍。
可选 max_queued_cores 在提交前和确认后限制排队、挂起和尚未读回的预留；同集群入口取已配置限额的最小值。scheduler_max_running_cores 仅记录调度器应实施的运行限额，ag 不设置或验证该配置。
具名 prepare 核对单个节点的身份与总规格、当前配置的禁投清单、单作业上限和时限。
现场使用 PBS 手动共享账号策略时，prepare 以只读节点表取得规格。普通手动选择复用正式监控缓存。
PBS 在确认后、批准与声明消费前，以及上传核验后、qsub 前各复查一次节点准入及占用。
发布器以监控缓存目录的独占锁轮换 `previous.json` 和 `latest.json`。预留核算短时持同一目录的共享锁读取一组快照，
释放锁后核对证据。确认后的准入复查和上传核验后的准入复查各允许一次完整的 PBS 只读重采样，
条件是本轮核算读到的快照被同一发布目录内正常的下一代取代。重采样重新读取队列、节点、本人作业清单和本地预留。
路径、账号或证据损坏、探针失败、容量拒绝、上传校验失败均沿用原错误路径。
上传、批准消费、提交声明和派发仍只执行各自原有的一次动作。
候选和实时复查共用 node_targeting.admission，容量提示复用精确内存字节。
Slurm 以 `node_target.name` 复用范围批准的节点限制，渲染 `--nodelist`。可选的 Slurm 入口
`denied_nodes` 为确切节点名单，同组入口共享禁投约束。无定向 Slurm 脚本用 `--exclude` 显式排除禁投节点。
分配内存未知时保留已核下界和容量未知；总规格、节点身份和观测一致性仍须核实。
候选保留 status 显示，节点及各比例选项增量返回 selectable/selectable_reason，选项的 capacity 附原容量结果。
调度派发前的复查仍覆盖全部本人作业，包含相应的本地未回显预留。ag 不限制运行中的核数。
Slurm 台账在远程写入前预留核数 × walltime，按结束证据结算，unknown 不释放。
`budget_core_hours` 不再作核时额度拦截，配置了该字段仍须是正的有限数；台账记录本地 ag 的预估、预留与结算，不代表平台余额，也不包含外部网页作业的消费。
这不取消核数、排队限额或台账完整性检查；缺失/损坏的台账及提交绑定仍拒绝，不能按零预留处理。
提交的本地 inventory 核对本批 Attempt，在途额度由各调度器的预留核算检查。
Slurm 在完整台账中逐条复核 `reserved` 的冻结包、状态和作业绑定，并利用手动 submit 登记及自主预留
检查登记后已声明但还未入账的 Attempt。结束写入登记后仍需核对其提交声明。早期仅记录 study 的登记，
只在对应 study 补查 Attempt。发现未入账的声明即停止核算，保留原状等负责人核对。
台账缺失或损坏时执行全库诊断。仅从未留下提交痕迹的入口可在台账缺失时按空账读。
`ag doctor` 及显式全量检查保留 studies_root 全库扫描，其中 Slurm 核对同账号各入口账目及活跃行。
父 chk 若已声明，在新目录中先专用复制并核对来源/目标哈希，再上传其他输入；不改变父文件。
上传使用确认后核验过的字节快照。建新目录时一并核对全部目标文件尚不存在，单次 SCP 将输入发送到该 Attempt 内独占创建的私有目录。读回的大小和 SHA-256 均匹配后，派发命令才用独占硬链接发布文件；目标冲突时停在派发前。暂存文件保留在该 Attempt 内。

负责人下达明确的计算意图并覆盖本次提交范围后，可用 `ag approve --range` 保存逐字原话及 study、入口、模板、核数、时限、Attempt 次数和可选节点限制。批准自创建起最长 24 小时，放宽输入须显式获准。随后凭批准 ID 直接提交，除非负责人要求先看摘要或新动作需要越出范围。

`ag-approval/2` 的消费位于 `approvals/<ID>.consumed/<ATTEMPT>.json`。不同配置和入口共用批准记录上的短本机锁，逐 Attempt 重核范围及余额后独占登记。消费绑定最终 bundle、入口与核数，已登记的消费不退回。尚未开始的批次成员保留额度，可在批准有效期和范围内继续用同一 ID；已有提交声明的 Attempt 不得再提。旧 PBS 跨代 APFS/FSEvents 回认仍按原版批准证据工作，不对 /2 消费做历史回认。遇到依赖该旧回认路径的身份漂移，保守拒绝核算并保留原件。

`ag-approval/1` 仍可绑定指定冻结包。负责人明确批准后，`ag approve --study <S> --attempt <ID> [--attempt <ID> ...] --quote '<逐字原话>' --hours 24`
在 study 的 `approvals/<批准ID>.json` 独占保存 prepared Attempt 的身份、bundle SHA-256、集群、核数和原话。
有效期从写入时起算，必须大于零且不超过 24 小时；此命令纯本地，不发起 SSH。
会话负责核对原话来自本 study 当前会话中的负责人；CLI 保存原话，不能验证其发言身份或替代人的批准。
`ag submit <ID> ... --approval <批准ID>` 整批核对；任何成员不匹配、损坏、过期或已使用都拒绝，不回退弹框。
核数预检、打印摘要和字节复核之后，再次核对有效期和记录内容，以 `O_EXCL` 创建 `.used` 标记；标记写入/落盘失败禁止远程写入。
记录本体不改；一个批准可覆盖多个 Attempt，但只消费一次，提交其中一部分也会消耗整条批准。中断或后续检查失败不恢复批准，也不重试提交。
摘要只在该 Attempt 已声明后独占创建，存档失败走 failed_presubmit 且禁止远程写入；后续未声明成员不预写摘要。批次中途停止后，仍为 prepared 且没有 `.submit-claim` 的剩余成员须重新取得批准，或改由负责人点击 Mac 对话框，之后才能提交；已有声明的成员不能重提。

长期规则仅在负责人明确指示后写入本机配置的 `approval.policies.<name>`；study、模板、集群均为明确名单，无通配符。
使用 `ag submit <ID> ... --policy <name>` 显式选择，核对核数和 walltime 上限；规则不匹配直接拒绝。
`ag doctor` 的 CLI 输出包含手动提交的 `approval_policies`。提交的 `--approval` 和 `--policy` 互斥，两者均省略时走 Mac 对话框。
`allowed_nodes` 按规则中的入口列出精确节点名。有非空名单的入口要求 Attempt 绑定名单中的节点；空名单或省略该入口只允许无定向提交。
`allow_relaxed` 是手动规则级布尔值，默认 `false`。具名放宽输入同时核对节点和 `allow_relaxed`。
特定验证对象的更窄授权仍须遵守，包括负责人亲手点击的要求。
[规则示例](../ag/config.clusters.example.toml) · [手动策略用法](../ag/README.md#具名-pbs-节点与放宽输入的提交授权)

每个实际获授权的提交在 Attempt 中独占保存 `submission-summary.json`（原始摘要、授权来源和 manifest 哈希），journal 追加 `submit_authorization`。
`submission.json.authorization` 记录 `method`（`approval` / `policy` / `dialog`）、`approval_id` / `policy_name`、`quote`、`rule_sha256`；
批准模式另记 `record_sha256`。规则/记录哈希基于排序键、紧凑 UTF-8 JSON；dialog 无原话或规则哈希，相关字段为 null。
摘要和 journal 在作业号获取前保存；响应不确定后由只读 status 找回唯一作业时，核对摘要绑定后将原授权写入 submission.json，不重新授权。
调度派发前追加 `submit_wait`，记录 manifest 准备时间、本次授权核验时间和 `--wait-reason` 提供的原因。
原因缺失记 `unknown`。具名手动 PBS 明确拒单时，`status.json` 的 `node_rejection`
和 journal 的 `submit_rejection` 记录节点、返回码与脱敏诊断，沿用永久声明和 failed_presubmit。

`ag overview --json` 只读本机来源、各入口正式监控缓存和 study 的锁及轮次状态。可用 `--study` 缩小本地 study 范围。该命令不采样、不展开 SSH 配置，也不建立锁或自动化；读到的轮次状态与租约不构成容量或动作授权。默认 `ag nodes --json` 返回 `disabled`、`cache_unavailable` 或 `ok` 以供批量查看，正式具名准入独立核验。

### 在途登记、迁移与核算体检（T277）

手动和自主提交仍在调度派发前落盘。配置目录内的 `pending-<group>/state.json`
使用 `ag-pending/2`。主键由研究父根绝对路径的摘要、study ID、Attempt ID 组成。
`entries` 是在途记录，确切回显另存 `echoed` 供反向审计。读取旧版先按原格式校验整个
`ag-pending/1` 的编码和摘要，从当前配置及本机登记找回覆盖的根。预览只在内存转换。
带提交锁的合法写入才升级。不同根的 PBS 同名记录独立核算，同一本 Slurm 账里不能
唯一归属的同名记录停止核算。

旧版回显后会删除在途行。T278 仅在已校验的 v1 覆盖范围内复核永久声明、冻结输入和作业绑定，
Slurm 还要匹配预留台账。只读体检标注已回显的在途作业，升级时补入 `echoed`。
可恢复的 PBS `interrupted` 仍放入 `entries` 计占。未绑定的在途缺项和 v2 缺项均拒绝推断。
早期手动 PBS `failed_presubmit` 仅在无自主预留、无摘要、无提交绑定和作业号，
且通过历史手动终态核算时认定为未派发。已有摘要和自主中止凭据仍按原规则核验。

配置目录另存 `pending-<group>.enabled.json`，绑定明确额度组、展开后的调度器登录账号、
覆盖的根和入口、代次及状态摘要。用户目录下的 `.config/ag/pending-witness` 按展开账号登记
各配置的标记和上限。已有登记缺目录、丢标记、状态回退、覆盖根失踪或代次不一致时停止。
首次启用检查本机登记、提交声明、绑定与 Slurm 台账。保留原件并与负责人核对，
不得删除文件重新初始化。多配置共用同一明确额度组，取最严总核和排队上限。
同一登录账号的不同别名先合并配置。不同用户目录、不同机器之间没有本地互斥保证。

提交锁内取得在途快照，派发前重算本机占用。账号短锁只做版本比较和登记发布。
若其他配置在此期间发布新一代，当前派发停止。确认、上传及调度器命令均在短锁外。
不确定回复仍保留永久声明和预留。已核验归属、消费、人工核清或自动核清、查询代次、
时效和同账号观察的 UNKNOWN 仅在本次核算排除。同名或截断名重现即恢复计占。
PBS 的 `interrupted` 可以恢复运行。精确活动回显只计一次，矛盾拒绝，单次缺席、
留存 C 行和未核清的派发继续保留。早期无授权摘要的闭合手动绑定仍按原口径处理。

Slurm 结算在发布权限有效时保全与该笔在途记录、冻结 manifest 和预期终账绑定的凭据。
先写台账，再更新在途集合。若中断发生在两者之间，核对凭据、原始授权、声明、
终账及确切作业绑定。拒绝记录还要有派发前失败证据。核实后仅在带锁写入中移除
残留记录，不重写终账，不重复计费。缺证或冲突时停止。多文件发布中断造成的标记
与代次冲突需另行核对，不自动修补。

入口改名或移除前，保留原配置，用存续入口的已选配置调用
`budget.prune_pending_entry(selected, old_name)`。该显式维护操作在提交锁及机器锁内
检查全部覆盖根、声明、回显、台账、归属及反向消费。旧入口仍有在途、可逆状态、
未结束的资源占用或 reserved 行时拒绝。通过后保留历史台账及摘要，移除旧入口配置，
再用新名称加入。旧名未移除时拒绝重新启用。升级前保全完整配置、登记和研究目录，
不能用旧版写入程序与新版混用。

`python -B -m ag.cli autonomy audit-reservations --json` 同时检查全机登记和在途覆盖。
加 `--cluster ENTRY` 检查对应 Slurm 或 PBS 账号。体检只读解码标记、登记和状态，
不建锁、不初始化、不结算。报告区分尚未启用、在途、已回显、已结算、未派发、
可恢复及缺失证据。核对失败时查看 `pending_state`、`pending_binding`、`pending_claim`、
`pending_ledger` 和 `pending_reserved_missing` 等记录。失败不发布部分余额。
`action_permitted` 恒为 false，仍须通过正式审批、实时准入和独立上线验收。


### 具名 PBS 的受限作业视图

具名节点按作业号逐核位交叉核对 `pbsnodes -a` 的分配与 `qstat -f` 的
`exec_host`。同一节点重复核位、核位互换、活动作业无法定位或归属有歧义，
都会阻止提交。节点表单方面多出作业时，`ag nodes` 可以显示 occupied。
`ag capacity` 使用同节点的核位、总内存与已分配内存。Torque 缺作业申请内存时，
即时余量为 unknown。路由在各队列总数与可见作业明细无法核对时保留他人排队数量未知。

有同入口站点证据后，负责人可在本地 `node_targeting.occupied_policy` 声明
`server`（作业号中的完整服务端后缀）、`queue`（当前入口队列）、
`queue_nodes`（允许其他账号占用期间投递的节点）与 `empty_only`（只准投空节点）。
已观测的具名排队请求也占用 empty_only 节点的投递位置。该限制下，监控和两次
fresh_check 各用一次已有的 `qstat -Q`，核对目标队列的等待数与可见作业请求。
物理空闲且可以排除等待者点名该节点时才放行；目标队列有不可见等待者、请求无法解析或
旧缓存缺少该队列核验时，物理容量仍可显示，但准入原因标为未知。另一个队列的汇总
缺口不会单独封锁本队列的空节点。各模式的节点名单必须互斥，且在该入口允许名单内。站点证据还须确认该登录身份用
`qselect -u` 可以列全本人所有活动作业，包括挂起、排队，以及任何数组的可辨标识。
该选项默认缺省，此变更没有为实际入口设置策略。

可选的 `remaining_nodes` 是同一 `occupied_policy` 中的第三份名单。负责人可将任意
允许的 PBS 节点显式列入，表示本地允许按单节点的剩余资源申请。仅使用此模式时，
填写该入口的 `server` 和 `queue`，将 `queue_nodes`、`empty_only` 设为空列表。
站点有明确禁令的节点保留在 `denied_nodes`，特殊核位限制仍由 `restricted_nodes` 表示。

对 `remaining_nodes`，ag 先核对节点状态、总规格、本人的完整额度和各入口预留，再按
本次冻结资源比较单节点剩余核位和所需内存字节。可见本人、可见他人或只在节点表出现的
作业都占用其确切核位。已占用节点须有节点表的作业核位或已分配 CPU 总数交叉核对；
仅可见作业的 exec_host 无法排除其他未列出的核位。96 核已用 15 核时还余 81 核，可以申请 24 或 48 核；已用 87 核时
余 9 核，两档均拒绝。64 核已用 32 核时可申请 32 核。以上均以该档位已配置且其它证据合格为前提。
若已知分配内存会使剩余内存不足，拒绝申请。Torque 只有部分作业的单节点内存申请可核对时，
也用这部分的字节下界识别已知不足。新监控在分配内存未知时显式保存已核的字节下界，
包括 0。旧占用缓存没有这个字段时须等待新监控采样；可核实的空节点仍可申请。
已核下界尚未排除本次请求、其余分配内存未知时可以申请，`capacity.availability`
保持 `unknown`，由 PBS 决定接单、排队与启动。此名单只表达本地申请选择。
确认后和上传后按原申请重新核验。手动 prepare 显式使用 `--allow-queue` 时，可在
`remaining_nodes` 或手动选择的节点申请排队。它把当前余量不足交给调度器处理，
仍需有效的总规格、节点及账号证据，且 `empty_only` 禁止此选项。
队列意图写入 manifest 的 `node_target.allow_queue` 并绑定脚本哈希。prepare 固定的核数、节点和输入字节不随余量变化。

启用该策略后，同一账号各入口的正式监控和提交的两次复查各用一次固定查询，由远端
`id -un` 产生唯一选择器。只取本人作业号，不查不可见作业的详情。
核对返回首尾、实际登录身份、完整普通作业号及 `qstat -f` 中本人各状态和资源。
传输层在脱敏前识别 OpenSSH 关于未采用后量子密钥交换的固定三行通告，保留原有脱敏后的 stderr。
查询成功、仅有完整通告且本人清单通过原有标记与明细核验时，T225 才采用结果。
只准全空节点的队列表采用同一分类并核对等待明细；其他 stderr 继续阻止使用相应证据。
监控在 warnings 中记 `ssh-kex-notice`，成功核实的本人视图记录 `occupied_queue_notice`，
实时提交复查在 stderr 提示。SSH 命令、传输选项及日志照常工作。
本人作业的申请核数还要与实际分配的所有节点核位核对。任何一个节点发现本人明细漏项
或分配冲突，换投空节点也会拒绝。不在目标节点和本人集合内的他人已完成数组记录不影响准入。

既有机器锁内按 study 和 Attempt 汇总预留。使用固定的 manual-writers 登记验证异根手动
study 的路径、目录身份及提交记录，并安全枚举其父研究根，覆盖同根尚无登记的旧版
study。符号链接或不符的目录身份会阻断核算。prepare 尚未消费额度；提交写操作返回后，已接单的
作业仍消耗额度。异根历史手动记录只绑定入口名时，活动 PBS 预留保守计入，遇相同作业号
而无法证明账号归属时拒绝。当前单作业、共同总额和排队额均须满足。登记损坏、已登记提交
找不到 Attempt、机锁缺失或读取失败时，账号证据为未知。完全没有当前配置、机器登记或
既有预留指向的历史研究根仍不可发现；本地核算也不能发现其他机器尚未回显的提交。
同一进程连续核算时依据登记目录及各文件身份复用已读的手动写入登记，重新检查未关闭声明的活跃锁。
每次均复核跨根及已关闭登记涉及的 Attempt。依赖跨设备 APFS、系统事件和退役证据的登记继续按正式来源核验。
已核清但仍无作业号的 UNKNOWN 若在实时本人列表重新出现可能匹配的名字，按 T227 的同一判据恢复计占。
普通排队模式仍要求本站队列许可、本账号证据和目标规格。按余量申请另需本次核数和已知内存条件满足。
`selectable` 表示可申请，`capacity.availability` 表示本次观察到的物理容量。
作业号和排队状态来自 PBS 接单回执及后续观察，程序开始另查绑定的启动回执。

### 手动共享账号准入

共享登录账号可以在同一站点策略显式填写 `manual_account_nodes`。它是 `remaining_nodes`
的子集，排除拒绝及特殊限制节点。具名手动 prepare 读取节点表核对总规格，
提交使用当前 `qstat` 和 `qselect` 一致的完整账号清单计入运行、挂起、排队及外部作业。
账号、节点核位、冻结资源和本机未回显预留继续逐项核验。
`manual_account_nodes` 只控制相应节点策略。具名和继承同组 `account_servers` 的非具名入口、显式批准、弹框确认、批次及自主提交共用下述实时核验。弹框前的占用估算不产生准入证明。点击后和上传后分别重新取证。

### PBS 日常目标账号核验（T276）

按调度器、规范化 SSH 配置及入口别名确定共享额度组，取组内最严格的总核与排队上限。再核对展开后的登录身份和 PBS 服务端。不同账号即使共用服务端后缀也分别核算。同一登录身份分属不同额度组时拒绝，诊断为 `account_identity_unmerged`。
核对全部回执的历史绑定。入口消失、身份无法展开、端点漂移或目标组为空均拒绝。复用本轮已核对的目标账号清单。清单为空且涉及本账号历史回执时，额外用一次只读服务端查询核对端点。只有已证实独立的账号可以免查远端。

全账号所有非 C 作业均计核，包含其他队列、挂起、同事和手工作业。外部作业无需逐一声明，也不会因被观察到而写入 `pending`。工作目录缺失时，核数及身份可核实且可见路径无冲突才可继续。工作目录来源矛盾、命中同账号任一入口的退役作业号、已声明离队的作业号、退役作业名或路径分量均拒绝。工作目录位于任一同组 `ag_root` 内时，还要核对研究和 Attempt 两级目录、`job.pbs.out` 与作业名哈希。
已回显作业按确切绑定去重，未回显及 UNKNOWN 预留继续占核。外根手动预留未映射时保守占核，遇同号歧义拒绝。

`ag nodes --cluster ENTRY --live --json` 直接用正式 PBS 查询显示获准手动候选。普通节点查询和路由仍用常驻监控缓存。
独立 CLI 可以给 `nodes --live`、`prepare`、`submit` 加 `--pbs-node-policy FILE`，
让节点策略只作用于当前调用。私有 JSON 包含 `cluster`、`manual_account_nodes` 和 `denied_nodes`。
例如 `{"cluster":"fixture","manual_account_nodes":["compute-a"],"denied_nodes":["compute-last"]}`。
文件仅指定有效站点中的手动名单及追加拒绝节点。原配置保有账号、核数上限、授权和资源口径。
具名提交继续绑定冻结包，且在批准消费前和上传后各作一次正式复查。

## 手动取消核验顺序

T240 为 `ag cancel` 提供三条手动授权路径。省略授权选项时由负责人点击 Mac 系统对话框。
`--approval` 选择 `ag approve-cancel` 生成的最长 24 小时的一次性批准，绑定 study、Attempt、入口和确切作业，
新式绑定还核对 manifest 哈希。
`--policy` 选择独立的 `approval.cancel_policies.<name>`，精确匹配 `studies`、`clusters` 和 `allowed_states`，
并核对 `quote`、`set_at` 和可选的 `expires_at`。显式授权失效或不匹配时直接拒绝。

首次取消先核对确切作业及状态，再核对授权。一次性批准先独占写 `.used`，再独占建立 `.cancel-claim` 后派发。已确认接受仍由 `ag status` 核查是否离队。历史 default PBS 的确切状态绑定继续适用。

再次取消前必须用升级后的 `ag status` 查询同一作业。最新查询须成功，并在上次取消结果后确认它仍活跃或在队。SSH 失败、调度器缺席、旧活动字段或 Slurm 单独的记账状态均不能放行。再次取消使用新的一次性批准、重新核验显式取消策略，或重新点击 Mac 确认。每次独占创建编号递增的 `.cancel-claim-N`，记录所依据的观察和授权。初始声明和历史记录原样保留。已完成或已取消的作业如仍活跃，核验分类为 `scheduler_residue`。

确切查询和取消派发在同一 Attempt 层串行，防止查询发生在上次派发尚无结果时。取消本地发布仍按配置锁、全机锁及 study 锁顺序；调度 IO 与人工确认在后两把短锁外。迟到的响应保留更晚的终态或不确定状态。

[CLI 与示例](../ag/README.md#手动取消) · [T251 验证范围](redesign-tasks/T251-range-approval-agents-slimming-and-overview.md#真实环境验证)

## 状态速查

完整允许迁移见 `state.TRANSITIONS`；状态描述执行证据，不能替代科学审阅。

| 状态 | 含义与下一步 |
| --- | --- |
| prepared | 本地准备完成；可请求人工确认提交。 |
| submitting | 已消耗单次声明，正在提交；中断后保留声明并人工核对，不手改回 prepared。 |
| submitted | 已取得并绑定作业号，尚无运行或完成证据。 |
| running | 调度器报告运行；继续只读观察。 |
| awaiting_second_observation | 首次证据不足，按 `next_observation_at` 等待。PBS 不完整取回默认要求相隔 15 秒，旧作业的正常完成标记仍用 60 秒。 |
| stalled | PBS 仍运行而声明输出至少 60 秒未变化；需结合进程/日志判断，不自动取消。 |
| interrupted | 无充分完成证据，且作业不活跃或报告异常；PBS 满足入口配置的稳定窗口、不活跃且无回执的两次观察后，可显式 fetch --incomplete。 |
| finished | 程序退出回执、旧 PBS 完成证据或 Slurm 终态已确认；检查退出码，再 fetch/解析/审阅。 |
| fetched | 声明输出已取回校验；仍需 facts 和科学审阅。 |
| cancelled | 调度器已受理经授权的取消请求。作业是否停止仍须独立确认。 |
| failed_presubmit | 确定未提交成功，如提交前失败或 PBS 明确拒绝；该 Attempt 已消耗，不能再提交。 |
| unknown | 提交/状态证据不确定；仅只读核对，不能把无记录当作未运行。 |

unknown 经唯一、匹配的作业证据可回到已知状态。唯一名查询没有匹配时，T217B 可从
同 Attempt 的固定开始回执取得严格 PBS/Slurm 作业号，按冻结提交来源晚到绑定后继续原状态判断；
多个匹配不使用回执消解歧义。无作业且无回执时保持 unknown，后续按本节自主核清条件或由负责人核对。
恢复复用完整 bundle/脚本与入口配置核验、claim/摘要/授权/journal 审计、一次性 submission，
并用现有固定 metadata 接口逐项复核该目录中冻结输入的大小/SHA-256；本地核验不冒充远端核验。
该分步读取是当前远端字节观察，不是不可变的历史上传回执或跨文件原子快照。
有精确调度记录时交叉核对号码、账号、完整作业名及已有队列字段；矛盾拒绝。
开始回执只有时间和作业号，入口依据是受控目录及冻结提交来源，不是独立历史调度记录。
`start_reconciliation.source` 标记 `frozen-submission+ag-start.json`；账号来源区分
手动的当前 SSH 身份与自主不可变 reservation，不虚构回执 owner/name/queue。
本地来源固定描述符，绑定前在原发布围栏核对文件未变、原状态及 owner/租约；不重传、不重提，
Torque 不调用 qstat -x。已绑定 Slurm 作业暂时不见于 squeue/sacct 时保留原状态并标未观测，
不能据此推断完成或释放 UNKNOWN。已有终态保留原完成证据。
手动模式对 failed_presubmit 或计算失败提出新 Attempt，经人确认；已启用自主模式只按 [AGENTS](../AGENTS.md#自主运行)判断是否允许有界补救。哈希不符、状态损坏或 UNKNOWN 不按普通失败补救；任何模式都不删除声明、不重用目录、不重提原 Attempt。
PBS 有退出回执时可 finished 并取回，即使队列仍显示 R（调度器残留）；清理只走确认后的 cancel。
T215 补齐具名 PBS 短作业缺少 exec_host 的放置证据：仅本次合法 ag-start.json
绑定确切作业号、实际 submission.json 与 manifest/status 一致，且 `verified_files`
核对整个冻结输入包及完整脚本字节后，才可采用 `node-guard+ag-start.json` 来源。
另以固定 SHA-256 识别已审阅的 node-target.pbs，并要求该完整 guard 位于冻结脚本
精确 shebang/注释头之后的首个可执行位置；当前 renderer 的实际顺序是节点 guard、
通用 guard、程序体，开始回执只在后续 ag_run 中写入。不凭片段包含或新版模板存在
推断旧作业受保护；无 guard、未知 guard、不同脚本/输入字节均拒绝。
该来源保留空 exec_host，另记确切作业号、脚本/bundle/guard 哈希和解析后的开始回执；
这是已知执行顺序形成的派生证据，回执本身不含 bundle 哈希或签名。
仅缺定位的 R/E/S/C 或已消失记录可以使用，排队记录不升级放置证据，明确 exec_host
不匹配仍拒绝；旧 verified 证据在原有清理场景下原样保留。
输入及绑定读取在共享锁外完成，复用本地来源描述符/元数据固定与最终核验，随后在
既有 status 发布围栏内写入；失去 owner 或来源变化不发布。这不改变完成判据、
UNKNOWN、授权、资源、取消或自主启用条件。真实验证按 [T215](redesign-tasks/T215-node-start-receipt-placement.md)
本次明确安排由协调方执行，离线通过不能视为现场通过。
旧 PBS 无回执时：完成标记 + 两次输出稳定；队列仍有 R/C 记录时还需会话进程证据，读取标记后再复核输出。
Slurm 从 squeue 消失仅触发 sacct 核对；终态中非零退出/信号以及 FAILED、TIMEOUT 等都不是科学成功。

`fetch --incomplete` 不新增状态，也不把 interrupted/finished/cancelled 改成 fetched。
PBS 的 `incomplete_observations` 记录不完整取回需要的两次稳定观察。输出变化、回执出现或重新入队都会清空或重置这组证据。运行中停滞和旧 PBS 正常完成标记仍按 60 秒判断。
Slurm 取回前后均只读核对 squeue 无此作业及 sacct 终态（TIMEOUT、CANCELLED、FAILED、OUT_OF_MEMORY、NODE_FAIL、COMPLETED）；COMPLETED 仅在缺声明输出时适用。
本地 cancelled 可显式不完整取回，但须核验 `.cancel-claim`、匹配确切作业号的 `cancel/succeeded` journal，以及 manifest/submission/status 绑定；单独改状态标签不能放行。
取回前后都独立核对结束证据。PBS 要有两次不活跃、无退出回执、声明输出稳定的 status 观察，间隔达到入口 `incomplete_observe_interval_sec`（默认 15 秒，最小 10 秒）。Gaussian 终止尾标可将间隔缩至 10 秒。还须实时核对确切作业已离队或为 C。Slurm 要有 squeue 无该作业及身份匹配的唯一受支持 sacct 终态。存在退出回执时改走普通 status/fetch，COMPLETED 且输出齐全也走普通 fetch。
独占记录绑定 manifest SHA-256、集群/作业身份、存在输出哈希、确认缺失项、结束证据和 ag 版本；记录与本地字节不符时 facts/父 chk 均拒绝。
已有不完整取回记录拒绝普通 fetch、重复 --incomplete 和 --add-missing，两个显式选项互斥；缺失文件不能被后续补放后静默升级成正常结果。
失败保留 `.partial`，验证全部通过后独占发布；本地发布失败仅撤回本次已创建的链接，暂存字节仍保留。远端无写入。
并发取回锁位于 `outputs/.partial/.fetch-incomplete.lock`，不放在 Attempt 根目录；签字清单不收集该暂存锁。
调度器 walltime 匹配仅设置 `error_hint` 和来源，不改变日志解析的 termination；有效不完整取回记录才将 normal 降为 incomplete，日志本身的 error 保留。

### 手动巡检与监控读冲突

手动巡检先用 `ag list --study demo --with-monitor --json`。按入口读取一次限长缓存，
沿用 `link_health` 的三倍间隔判据，并核对配置、调度器、本人身份与确切作业绑定。
旧单入口 PBS 沿用根缓存和原作业号。具名 PBS 即使快照没有入口名，仍须核对缓存位置和作业号前缀。
每个合格入口只作本地静态 SSH 身份展开。动态配置（Include、Match 或主机名规范化）和不完整证据
标为待核，避免执行额外命令或解析网络地址。

同一代正常运行或排队项不重复观察。检查 `monitor.reason` 和去重的 `status_ids`，
按原锁、租约和观察窗口选择必要对象，例如 `ag status demo-001-opt demo-002-sp --json`。
没有必要对象就不调用。持续缺样时排查入口，不逐次查询全研究。需要日志或几何才用
`ag snapshot demo-001-opt --json`。终态、取消后离队、UNKNOWN 及结算仍用正式证据。

Slurm 监控仅在探针前重读已证实的竞争。原登记目录与既有成员须未变，且新增声明或完成记录须通过原校验。
遇到已声明但旧台账缺项时，须核实同入口已原子发布匹配冻结身份的新预留。
所有入口和两类冲突共用 100、300 毫秒两次等待，释放本轮描述符和读取上下文后再等，随后重查全组。
最短周期 30 秒，隔离测试中千对登记的基线热读约 0.6 秒，取 5 秒为启动重扫的单调时钟截止。
已开始的检查完整执行。`ag.monitor` 的 DEBUG 记录给出轮数、实测读取和等待毫秒数。
持续冲突只发布一次失败，保留原成功时间、历史值和既有退避。损坏、稳定缺账及远端错误不重读。
普通预算、提交、审计和 PBS 快照轮换的处理各自独立。

按目录、研究身份和验证方式隔离进程内缓存。取目录指纹前固定缓存版本，每轮核对全部成员和文件指纹。
新增或变动的写入对逐份读回，活动声明重查原锁。只复用已完成且未变的普通记录。
原卷封存仍核对原件，跨设备及历史证明仍按原流程验证。定位记录不能证明账号归属，
缓存不保存实时普查、核数余额或放行决定。

### T254 批量观察与取回

PBS 与 Slurm 新冻结脚本先按原 umask 将回执完整写入 Attempt 同目录的临时文件，
再用 `ln -PT` 原子独占发布最终文件名；清理只作用于本次暂存文件。旧冻结包按原版
guard 逐字复核。两代回执沿用同一 JSON 契约和严格读取校验。
正常绑定的 status 用同一只读批探针读取回执、确切队列和声明输出。Slurm 的活跃队列行仍无需记账查询。
Slurm 生命周期沿用队列和记账证据，文件段失败单独列入 `file_observation_errors`。PBS 需要完整回执和输出证据，
原有 10/15 秒不完整取回观察窗、60 秒停滞/旧完成规则和读取完成标记后的输出复核保留。
共享探针响应收到时确定观察时间，之后逐项发布继续用该时间。存在取消声明的 Attempt 在 T251 锁内读确切队列，
已有 Slurm 观察器消费本次探针的原始队列段。UNKNOWN 及晚到绑定保留先后校验。

单 Attempt 的 status 远端查询合计最多 180 秒。共享探针已用时间计入每个参与 Attempt。
SSH 使用 15 秒保活间隔和 3 次未应答上限，重试等待与后续查询共用截止时间。
达到截止时间时抛出 TransportError 并保留 status.json 原字节。新的 UNKNOWN 查询开始时在 journal
记录观察标识，使旧的否定证据立即失效，即使本轮超时也不得凭旧证据释放预留。

fetch 在整个下载前后各核验一次声明的文件集合。普通取回和补取校验大小及 SHA-256，
不完整取回另外核对严格存在性、mtime 与所绑定的结束证据。输出集合过大时按同一时点拆分命令。
每个暂存文件单独校验本地字节，独占发布前再核对文件身份。普通及不完整取回的大输出集释放已核验的描述符，
在发布围栏外逐项重新核对字节和文件身份，链接时再逐项固定描述符，避免同时耗尽文件描述符。
批量命令的每个 Attempt 单独建立暂存目录、验证及发布。已有取回回执继续约束后续取回。

monitor 一条只读探针内保留各段退出码和 stderr。SSH 原始传输诊断与远端工具分段诊断独立处理，
仅真实的完整 OpenSSH KEX 提示可用于 PBS 占用证据校验。Slurm 存储检查按原一小时节流，
可选硬件或存储命令具有独立超时。入口缺少 timeout 程序时，由批次 SSH 总时限约束。
各入口并发采样并持自己的 T253 文件锁发布。每入口至多一个采样在途，
手动重试保持原身份与优先级。配置变更先收尾已开始的采样，再切换配置与处理已移除入口。
`ag-monitor/1` 和 `interval_seconds` 的 30–600 秒约束保持兼容。

新增的 `ag backlog`、`ag timings` 只加载本地配置及证据。显式归档只影响报告，
完整且当前的审阅和本地父子关系用于积压判断。后继需求缺少明确来源时显示未知。
耗时采用确切 Slurm 终态的 Elapsed 或绑定的程序起止回执。申请时限、排队时间和 CPU 时间均不计入。
[使用示例](../ag/README.md#积压与实测耗时)

## 集群绑定：读哪个记录

- `manifest.json`：prepare 后不改；记录目标 cluster/scheduler、相对远程目录、输入哈希、方法、父关联和可选卡片快照，不保存连接凭据。
- `submission.json`：提交后独占写入；绑定 Attempt、集群限定作业号和 manifest 原始字节的 SHA-256；与 status 交叉核验后才能取消或关联。
- `attempt.local_record`：函数，不是新文件；先读 manifest 并过滤集群，再按该调度器读取 status/submission，返回 manifest、状态和原始作业号。

扫描 monitor、预算、list/status 等时复用 local_record/local_records；别先用 PBS 解析器读取所有 status。
旧无 cluster 的 manifest 按 default PBS 解释；无前缀作业号仅属于 default PBS；有前缀也必须与 manifest 一致。
其他集群的 status 不参与当前扫描；本集群缺失/损坏绑定须报出具体 Attempt，不能静默跳过或用可变 status 代替。
核对案例见 [#229](https://github.com/anakine800-tech/Auto-Gaussian/pull/229)、[#235](https://github.com/anakine800-tech/Auto-Gaussian/pull/235)。

## 怎么加功能

### 本地命令

在 `ag/src/ag/` 写确定性模块；参考 dedup 的 `register(subparsers)` 并在 `cli.py` 挂载。
纯文件工具不加载远端凭据、不创建 Transport；只需 studies_root 时用现有 local_only 配置路径。
参数、JSON、错误及已有输出不覆盖都用合成数据测试；科学判据优先写卡片，不再建工作流框架。

`ag autonomy` 的实际命令、字段和恢复步骤见 [autonomy 使用说明](../ag/README.md#本地自主运行记录autonomy)。
除下述 `publish-study` 固定摘要外，它只在已有 study 的 `autonomy/` 写入，计划创建与负责人确认分开；版本取实际干净 ag 提交和已安装依赖。
计划字节不覆盖，动态对象写状态/日志；`begin --plan --quote` 明确创建授权轮次，`start` 只创建该轮内的一次唤醒租约。
`finish` 只关闭唤醒并保留轮次状态；`end --round '<ROUND_ID>' --reason '<原因>'` 才结束授权轮次，
其中轮次 ID 取 `begin` 输出的 `state.current_round`，必须在锁内核对并记入日志，避免迟到请求关闭新轮。
结束后 `start` 拒绝，须显式 `begin` 新轮次；无租约的 `end` 也不能省略 `--round`。
`totals` 保存全历史，`rounds` 保存逐轮计数，`runs` 保存逐次唤醒计数。计划修订、再次唤醒及接管不重置本轮预算；
`attempt_limit` 按当前轮次计数检查，新轮预算只能由显式 `begin` 创建，历史不清空。
`begin` 也保留暂停标志；新轮可取得暂停状态下的唤醒租约，但仍须显式 `resume` 才能恢复动作。
为了防止进程崩溃丢计数或旧进程恢复后继续写入，每次短操作在固定 `store.lock` 的 OS 互斥内
重放并校验日志、状态、计划及当前租约，先落盘追加事件再原子发布快照。
状态只落后于完整日志时才允许显式恢复；截断、未知状态、部分日志或哈希错误均拒绝，不能重置计数。
60 分钟到点即失去本次唤醒的动作资格，90 分钟后才能显式接管或用无令牌 `recover` 关闭过期租约；
默认恢复只关闭过期唤醒并保留轮次状态。暂停后可用 `recover --early --reason` 提前清租。
`start --holder-pid` 绑定本机外层会话 PID 及其启动时间。提前回收时须由本机核实原进程已退出，
核实须在记录 PID 的同一系统启动会话内进行。没有 PID 的旧租约须显式传 `--confirm-process-stopped`。清租仍保持暂停，先只读核清在途和 UNKNOWN Attempt。
每个有效唤醒至多记录一次 `finish_rejected`。恢复与接管保留证据，旧令牌不能操作新租约。

`action_guard(...)` 的锁只包短本地动作边界，不包网络或完整运行；`check(...)` 的返回值不能缓存为授权。
暂停由任何会话发布，仅与短操作串行，发布后的新动作检查拒绝；当前持有者仍可在原期限内观察、取回和整理。
T186 的 submission_guard 在 prepare/submit 边界重查，并按不可变声明/归属核对实际消费；
本地意图计数不是执行证据。可核验的版本/计划失效会在短事务中记录暂停；
避免在 `action_guard` 内嵌套获取同一把锁。自主取消只走[已绑定改投的交接入口](#t239-轻量排队改投)。
验证只用临时合成 study、模拟时钟及真实本地子进程；不读取研究数据、不改共享运行环境、不连接集群。

### T206：study.md 自主摘要发布

`ag autonomy publish-study --study '<STUDY>' --run '<RUN>' --token '<TOKEN>'
--plan-sha256 '<SHA256>' --json` 仅把已有 summary/pending 与自主目录链接发布到
study.md 的一个固定生成区块。Python 入口为
`study.publish_autonomy_summary(cfg, name, *, run_id, token, plan_sha256)`；返回
`changed`、`study_sha256`、`source_seq`、`source_journal_sha256`、`plan_sha256`。
不接受任意正文/输出路径；来源状态、对象表、计数和签字不写回。

先用现有 `autonomy update` 保存摘要与待决定事项，再发布，最后 `finish/end`。
结束摘要是待人确认的 summary 副本，不证明研究完成，也不创建科学签字。
暂停或到期计划的 observe-only 租约可以整理，但仍须有效 owner、计划哈希、相同运行版本和
60 分钟期限；已经 finish/end 或被接管的旧 token 拒绝，不能借报告恢复写权限。

正文读取、渲染、哈希和候选文件落盘在全机锁外；最终进入现有 observation guard，
用可选 `expected_source=(seq, journal_sha256)` 拒绝渲染期间的源事件变化。
再次核对目录和文件身份、类型、大小、纳秒 mtime/ctime，拒绝可检测到的人工编辑、同字节重写、
源文件替换、链接及越界。固定区块带内容校验；人的区块外正文/签字按原始字节保留，
人工修改过的区块或损坏/重复标记须人工核对，命令不强制覆盖。
原子 rename 发布整份候选；文件元数据核验属于乐观并发检查，不是对外部编辑器的强制互斥。

无变化返回 `changed=false`，不改文件 mtime，仍核验整理权。缺少 study.md 不重建。
状态更新和 Markdown 发布不是跨文件事务：失败不回滚已有状态，失败候选留在
`.autonomy-study-<随机值>.tmp`；命令不自动清理或重试。替换/目录 fsync 报错时可能已发布，
先检查文件；显式再次调用可确认字节已一致。详细验收见 [T206](redesign-tasks/T206-autonomous-study-summary.md)。

### 远程命令

先说明具体要防或解决的事故，在 `remote.py` 增加固定 Command，参数经白名单和路径检查；不接受 shell 文本。
只读操作同步加入 `transport.READ_OPERATIONS`；写操作不进入该集合，不获得自动重试。
**白名单测试必须同步更新**：参考 `test_core.py::test_remote_allowlist_and_paths`、`test_slurm.py` 和相应功能测试，断言完整命令、操作集合及坏参数拒绝。
覆盖链接替换、越界、SSH 255 和响应丢失；远端助手兼容目标 Python，不能拿本机版本替代。

远程操作优先走 ag 正式入口。确实缺少入口时将问题记录到工单，按约定新增经审阅的固定只读命令并验证。

### 程序模板

新增受审阅的 `ag/templates/` 程序体和 `.toml` 参数/输出声明，并同步 render、prepare/CLI、配置校验及 facts 解析入口。
不是只把文件放进目录：`render.declaration` 的程序白名单也须显式更新。
复用 `_guard.sh`，私有 scratch、独占回执、只执行一次；不随意 source 平台环境脚本。
CREST 可选 `programs.crest.executable` 独立绝对路径，doctor 与模板使用同一解析函数；省略时继续使用 xTB 安装根的 bin/crest 并保持原渲染字节。
用假程序检查成功/非零退出、输出和回执；保持既有 PBS 渲染结果逐字节不变，不重写旧 prepared bundle。

### 调度器

沿 config、固定 remote 命令、纯解析、render、submit/status/cancel/doctor/monitor、预算和 submission 绑定逐处接入。
按集群选 Transport；核对属主、完整作业名和确切作业号；全用户占用含数组与非 ag 作业。
测试提交响应丢失、队列读回延迟、终态/缺失记账、跨集群同号、预算预留与取消目标；Slurm 保留 `--no-requeue`。
不要新增通用调度抽象来预留未知需求；参照 [T16](redesign-tasks/T16-slurm.md) 的具体接入点。

### 卡片

放在 `skills-next/auto-g16-recipes/cards/`，同步 Skill 索引和 `skills-next/tests/test_skill_format.py` 的卡片清单。
固定八个二级小节（保留编号）：
1. 适用范围
2. 前置条件
3. 输入模板
4. 资源建议
5. 提交前检查清单
6. 结果判据清单
7. 常见失败与处理
8. 常见坑

每卡最多 **285 行**，“常见坑”最多 **10 条**；超限先合并或删除，不随最长卡片重新抬高上限。
TS 拆分后总入口及各阶段卡均遵守此上限，不再保留 ts 的 400 行例外；入口保留现有锚点和可直接提取的第 6 节清单，旧 Attempt 快照不改。
为防止已实现工具仍被卡片写成缺功能、复制的方法骨架继续漂移，CI 的
`skills-next/tests/test_card_consistency.py` 从实际 CLI 注册核对子命令和选项。
“待 Tn”只能引用 `docs/redesign-tasks/open-tasks.txt` 中的任务，完成时同 PR 移除记录与标记。
方法/基组只在 `acceptance-methods.md` 定义；骨架使用占位符，具体 route 仅限逐例标明的“流程验收示例”，且组合仍须在方法表中。

第 6 节写可逐项审阅的判据；只有显式 `prepare --card <名称>` 才保存卡片文本、Git 提交号和 dirty 状态。来源优先为本机部署的 recipes，未部署时才用当前检出的卡片；须核对实际来源。
无快照的 manifest（包括未传 --card 的新 Attempt）须在 `review init --card <名称>` 指定审阅卡片，来源只保存在 review.md，不补写 manifest；已有快照不能被 --card 替换，review check 使用保存的判据，不追着最新版改旧 Attempt。见 [#228](https://github.com/anakine800-tech/Auto-Gaussian/pull/228)。

## 测试与敏感信息

### 开发机分工与合并前真实验证

负责人 2026-10-16 决定：开发机可以连接集群，所有开发任务（包括合并前真实验证）都在开发机完成；计算机只负责研究 A 计算。此决定取代历史经验中“开发会话不连接集群”的分工描述。
T62 的远程观察改动虽通过离线测试，真实运行却出现 unreadable 并由 T65 回退。涉及证据清单、远程命令、提交、状态或取回的工单须写明真实验证对象、步骤和阶段。通常合并前在开发机上用非研究 study 执行；负责人明确批准的整批验证可在离线与 CI 通过后合入受控集成分支，在发版前统一用非研究对象完成。公开记录只保留执行版本、范围和脱敏结论。

| 改动或目的 | 时机与证据 |
| --- | --- |
| 远程或上述证据路径改动 | 按工单与负责人授权执行。列非研究对象、确切执行提交、固定命令及次数、预期、授权范围和停止条件。 |
| 纯文档或纯本地分析工具 | 相关卡片与链接核对或本地合成回归。 |
| 发布后安装、构建、服务与配置验收 | 在具体部署授权和维护窗口内按 [运维文档](OPERATIONS.md) 执行。 |

自主开发、旧的一次性命令授权、PR 合并都不授权新的现场操作。更窄的验证对象、命令和人工点击要求优先。

### 测试范围

T211 修复 T188 测试曾尝试打开真实 HOME 自主登记锁的事故：仓库根与
`ag/tests/conftest.py` 自动加载同一测试插件，收集前设置临时 HOME，每个用例再使用
独立 HOME（与用例的 `tmp_path` 分开，保留空输出目录等断言）；`Path.home()`、`~` 展开及默认配置随之隔离。常用根目录、单文件和
`ag` 子目录入口均无需开关，不在启动测试的 shell 中改 HOME。pytest 缓存也在临时目录，
用例及会话结束恢复环境；异常退出只可能留下临时材料。已有用例需要另一合成 HOME 时，
应改测试进程的 HOME，保持路径展开和子进程一致，不只替换 `Path.home()`。

测试保护用 Python audit hook 阻断 open、目录枚举和文件变更，补充 stat/readlink、
描述符相对 os.open、描述符读写及 DirEntry 检查；先检查路径，再解析链接并复查目标。
包装后的 OS 函数保留原有 `os.supports_*` 能力身份，结束时恢复函数和集合，不改变生产能力检查。
旧绝对路径或把 Path.home 改回原值不能避开。隔离错误继承 BaseException，产品的
`except OSError/Exception` 不能把违规变成通过；负向回归只保护临时模拟 HOME 哨兵。
T213 在 pytest 的代码帧路径/源码查询处识别 `<frozen ...>`、`<string>` 等完整虚拟文件名，
直接保留显示名并返回无源码，不进入 inspect/stat；会话结束恢复这两项 pytest 属性。
普通绝对路径（即使 basename 长得像虚拟文件名）仍按原保护检查，不捕获原始隔离错误。

只读例外按启动时 `git ls-files` 的确切文件清单，包括 CI/hook 源码；新源码先精确暂存。
源文件的字节码读取、父目录元数据/枚举及 pytest 的固定包/虚拟环境探测也列入有限例外。
当前检出的 editable 安装另只读放行 `ag/src/ag.egg-info/` 的 `PKG-INFO`、`SOURCES.txt`、
`entry_points.txt`、`top_level.txt`、`dependency_links.txt`、`requires.txt` 六个确切元数据文件。
解释器、ag/pytest 启动脚本为确切文件；标准库、site-packages 和已安装 gettext 翻译目录
只读。Conda 的 RDKit 与标准时区发行数据仅放行解释器 prefix/base_prefix 下的
`share/RDKit/Data`、`share/zoneinfo` 与 `share/tzinfo`；两个固定时区目录对应已核实的
解释器编译内置 TZPATH，后者也供不存在时区的 fallback 探测。不按任意 `RDBASE`、`PYTHONTZPATH`、`TZDIR`
环境变量扩大许可，写入和链接解析后的越界仍拒绝。其他 editable checkout 的搜索路径移除。真实 HOME、整个工程目录和未跟踪的
研究/config 文件不获内容读取或写入许可。Git provenance 仅放行当前检出的固定
rev-parse/status 查询，关闭可选锁和全局/系统 Git 配置；合成临时仓库可正常用于回归。
需要探测相对缺失输入的用例切到合成临时目录；需要探测固定输入旁的可选文件时先复制输入到临时目录。

subprocess.Popen 自动为 Python 脚本、`-c`、`-m` 和继承环境的后代安装 sitecustomize
保护，显式 env/PYTHONPATH 不会丢掉它；直接 Python 启动的 `-E/-I/-S` 及组合选项拒绝。
fork 继承保护；子进程引导失败直接退出。边界：这不是 OS 沙箱，不控制保护启用前的
解释器/插件启动、已打开的缓冲对象、无 audit 的原生库或 Shell/Git 等外部命令内部 IO，
也不保证恶意绕过或并发链接替换的安全性。外部命令测试仍须只用临时合成路径；禁止用
真实用户目录做负向探针。不能因临时 HOME 就声称任意外部程序受保护。

单工单在本地只跑受影响的定向测试，纯文档以对应 Skills 测试和链接、命令核对为主。用[既有 CI](../.github/workflows/ag-tests.yml)验证对应提交的完整后端和 Skills 回归，以及通用公开扫描。整批收尾或发版前在本地运行全量回归。前端工作按对应仓库的定向、CI 与发布口径执行。

### 本地证据与签字

`parse_facts` 只返回内存中的事实和几何文本；thermo/profile/review check 不生成或改写 facts.json。
`ag facts` 比较新旧解析内容时排除 `ag_provenance`；解析内容相同则保留旧文件原始字节和 mtime，
不归档、不补写缺失的 provenance，升级提交号不会使既有证据失效。只有解析内容不同时才列出差异并拒绝；
人工核对后用 `ag facts <id> --refresh`，先保留原始字节为 `facts.<SHA-256前12位>.json`，再原子写入新版。
已有几何仍不得覆盖。新 facts 的 `ag_provenance` 记录解析器 checkout 的提交号与 dirty 状态；
review 快照绑定该来源，不能用当前 HEAD 或 Skills 提交号代替。旧记录缺版本时明确报告未知。

T207 为独立 `facts`、`review init`、`review manifest`、`mode-review` 增加成组的
`--run`、`--token`、`--plan-sha256`。本地 API 分别为 `facts.write_facts`、
`review.init`、`_review_manifest.create`、`mode_review.create`，使用对应的
`run_id`、`token`、`plan_sha256` 关键字参数。它们复用现有
`observation_publication_guard(action='organize')`：当前 owner 在暂停或计划到期后
仍可整理已有证据，但须满足已确认计划、版本和 60 分钟唤醒期限。所有来源核验结束后、
第一次正式写入前再次核验资格，不能缓存分析前的许可。

无 owner 的规范 study 写入登记现有 `manual_write_guard`，登记覆盖完整分析过程，
使租约获取与人工写入互斥；原先不能取得 ag 租约的独立旧目录仍保留人工工具兼容。
不接受部分 owner 参数，不回退人工权限。`review check` 不接受写入 owner 参数；
`facts --reparse --dry-run --out` 保持不写 study、不登记 writer 的外部预览。
自主 facts 拒绝 `--refresh` 和 `--reparse`，冲突保留旧字节交人核对；
`review manifest --accept-unresolved` 仍只供人工逐项核对后使用，owner 参数不能冒充该确认。

解析、计算、哈希、报告正文预写和文件 fsync 在共享锁外完成；最终短锁仅核验
固定来源的文件描述符/目录身份及元数据、资格，并独占发布。来源变化（含同字节文件
替换或恢复 mtime）、新旧 fetch 回执变化、输出冲突均拒绝。review/mode/manifest
使用本地候选文件与独占硬链接，成功后清理本次候选；发布拒绝或失败时保留已准备的
候选供核查。mode 的多个成员不是跨文件事务，局部失败可能留下部分成员，不能据此
声称完整报告或自动重试覆盖。预写数据已 fsync，不把链接发布当作完整的断电事务保证。
对不合作的外部编辑器只做发布前的乐观核验，不宣称能排除最后一瞬间的任意改写。

fetch 自动 facts 继续使用原 guard 与 `build_facts` 发布接口；scientific-review
继续独立核对实际提交归属及 mode/位移文件来源，结果标为待人确认。T207 不新增
科学签字、自动刷新或任意文件写入口；不改变科学算法、阈值或自主运行启用前提。
人工 fetch 在现有 writer 登记与 `manual_publication_guard` 内向自动 facts 传递人工上下文，
不把无租约的 state 字典误作自主 owner；status 仍保留它需要的状态，公共 guard 返回格式不变。

签字前运行 `ag review manifest --study <dir>`；它无需配置或网络，独占创建
`analyses/review-manifest-<UTC时间>.json`。清单包含 study.md、全部 facts.json/review.md，
以及从 study/review 和已引用分析文件递归发现的 analyses/ 输出，记录相对路径、字节数和 SHA-256。
文档用 Markdown 链接、反引号路径或显式 `analyses/文件名`；分析 JSON 支持相对文件路径，
包括 profile 的 `thermo` 引用。含空格路径用 Markdown 尖括号链接或反引号；二进制输出只哈希不解析。
普通引用的 `missing` / `escapes_study` 进入 `unresolved_references`，退出码 4 且不写清单；签字人逐项核对后可显式 `--accept-unresolved`，清单保存完整列表与确认时间，每次重跑重新收集。
study 内存在的 analyses 外显式引用（`outside_analyses`）及无 analyses 同名文件的裸名（`unqualified_name`）只列信息，不新增收录，不需该参数。
study 内符号链接、歧义、非法显式路径、空分析目录、收集期间哈希变化，以及 JSON 专用指针 `thermo` / `frozen_evidence` 的缺失或越界仍是硬错误，接受参数不能绕过。
远程 URL 不下载。未被引用的分析输出不纳入清单，因此签字前先在 study.md/review.md 写全依据；分类细节见 [review manifest](../ag/README.md#签字证据清单review-manifest)。生成清单不是科学签字；向人展示清单后，
将清单路径和命令返回的清单 SHA-256 一起记入签字记录。旧清单保留，每次签字生成新的清单。

新测试只用合成配置、合成小分子和假 Transport/假 ag，不读取真实配置、研究数据或连接集群。
从现场问题改写脱敏样例时，虚构身份和值，但保留空格、截断、换行、列宽、返回码和缺字段的真实形态。
既有经审阅的小分子 fixture 留作回归，不把原始现场日志、chk 或私有研究 fixture 加入提交。
PBS 兼容性要比较渲染字节或固定哈希，不能只比较脚本语义；本任务没有模板变化。
从仓库根目录、已具备项目依赖的 Python 环境运行：

```sh
PYTHONPATH=ag/src python -m pytest <受影响测试文件> -q -rs
# 精确暂存本任务文件后：
python scripts/scan_public.py --staged --terms-file ~/.config/auto-gaussian/sensitive-terms.txt
git diff --cached --check
```

不要设置私有日志 fixture 环境变量。macOS 跳过的 Linux 方言检查由 Linux CI 补足，报告跳过原因。
扫描器只覆盖部分常见模式；还要人工检查 diff、PR 正文和提交元数据中的主机、用户名、作业号、凭据及绝对路径。
提交前在本机核对 author/committer 都使用 GitHub noreply 邮箱；不要把身份检查的原始输出贴到 PR。
按工单列明的阶段与授权完成真实验证，单独记录执行版本、范围和结果。离线、现场调度与科学验收分别留证。

## 角色与审批

负责人做决定、控制合并、科学签字和计算授权。监督方负责工单与 PR 审阅，执行方按任务单开发。真实环境操作须经负责人授权。

| 事项 | 由谁决定 | 说明 |
| --- | --- | --- |
| 合入 main | 负责人 | 指定集成分支经负责人显式授权后由总控合流 |
| 修改 AGENTS.md | 负责人明确批准 | 在 PR 中写明批准记录 |
| 修改方法表（方法、基组、窗口、热化学设置） | 负责人确认 | 在 acceptance-methods.md 写明确认日期 |
| 涉及 remote、submit、cancel、status、fetch 的代码 | 普通流程由监督方审阅 | 负责人显式授权的集成批次由总控逐项审阅后合流，汇总在合入 main 前交独立监督方终审 |
| 卡片与 Skills 修改 | 监督方审阅 | 卡片一致性测试必须通过 |
| 真实计算的提交 | 负责人批准；ag 逐项核对 | 手动模式使用范围批准、一次性批准、显式长期规则或 Mac 人工点击；自主模式须满足 [AGENTS](../AGENTS.md#自主运行)启用前提，旧规则不赋权；具体对象的更窄限制仍有效 |
| 真实计算的取消 | 负责人批准，ag 核对绑定和授权 | 手动取消使用点击确认、独立一次性批准或独立本机规则。自主取消限于已授权的轻量改投交接。 |
| 科学签字（机理假设、结构、代表构象集合、最终结果） | 负责人 | 签字前先生成证据清单 |
| 计算平台与软件许可的科研用途认定 | 负责人 | 记入 study.md |
| 创建 tag 和 release | 负责人在 GitHub 网页操作 | 版本号与 CHANGELOG 先经 PR 合并 |

监督方审阅评论的首行为 `<!-- ag-review head=<短哈希> -->`，正文写“通过”或逐条列出需要修改的项；只发评论，不推送他人分支、不合并、不改 Issue、不碰集群。PR 更新后按新的 head 重新审阅。

## PR 与发布

一张任务单、一个 `codex/<任务名>` 分支、一个 PR；描述第一行写 `Task: Tn`，模板见 [TEMPLATE.md](redesign-tasks/TEMPLATE.md)。
只写改了什么、验证结果和实际阻塞（结构/提交/解析/科学审阅/环境）；不另造规章、合同或指标体系。
监督方评论首行是 `<!-- ag-review head=... -->`；用 `gh pr view <编号> --comments` 读取，逐条修改并回复。
普通流程中，涉及 `remote`、`submit`、`cancel`、`status`、`fetch` 或 `AGENTS.md` 的改动在合并前由监督方审阅。负责人显式授权的集成批次按工单由总控逐行审阅，汇总交独立监督方终审后再由负责人合入 main。修改 AGENTS.md 须有负责人明确批准。
有冲突在本地 fetch 后 rebase 到最新 main，检查差异并重跑受影响测试；不用网页编辑器解决冲突。
main 由负责人合并。指定集成分支的合流须经负责人显式授权，执行会话不直接推 main 或修改分支保护。

发布任务同步 `ag/pyproject.toml` 与 `ag/src/ag/__init__.py` 的版本号，并在新架构 `CHANGELOG.md` 写变更、兼容性和验证。
版本取发布任务指定值，核对包元数据与 `ag --version` 一致；若尚无新架构 CHANGELOG，在发布任务中创建，不改 `archive/CHANGELOG.md`。
版本/CHANGELOG 经 PR 审阅、测试、人工合并后，由人在 GitHub 网页创建对应 tag 和 release；文档 PR 不顺带发版。

## 合并后同步本机运行版本

合并不会自动部署，也不要求每次合并立即更新运行检出。目标选择、安装来源、版本核验和回退统一见 [部署目标与授权适用表](OPERATIONS.md#部署目标与授权适用表)；常规发布按确切 tag，开发机采用已审阅合并提交的长期口径仍是待确认建议。
已有具体更新授权只覆盖所列机器、前后端提交和操作。授权使用 main 检出时，先核对分支、干净工作区及确切目标；只有快进结果等于该目标时才执行 `git pull --ff-only`。目标漂移、分叉或本地改动时停止，不强制重置。
后端在获准运行检出的 `.venv` 中维护依赖；日常真实计算只调用该检出的 `.venv/bin/ag`，核对完整 HEAD、包版本和 Python 导入位置。清除临时 `PYTHONPATH`，不能用开发 worktree 或 PATH 中的旧 ag 代替运行版本。
用未合并代码做真实验证，须在工单写明对象、步骤与阶段并取得批准，在开发机的临时 worktree 使用非研究 study；验证证据留在仓库外，worktree 不再需要时归档。计算机只负责研究 A 计算，研究 A 不作为开发验证对象。
Skills 软链接指向获准运行检出的 `skills-next`，核对实际解析目标与 Git 来源；部署后核对链接不改变旧 Attempt 快照。
前端从本机约定的固定运行检出目录构建和运行，停止旧实例后从该目录重启，
核对其调用的后端也是上述 `.venv/bin/ag`；不从临时 worktree 启动日常前端。
固定目录的具体值只记在本机配置，不写进公开仓库；同步检出不授权提交或取消计算。

## 公开仓库检查（T116）

当前文件的审计发现研究与环境信息会进入工单和夹具，因此 CI 对全部 Git 跟踪文件运行
`python scripts/scan_public.py`，提交前检查暂存 blob，不让未暂存的安全副本遮住待提交内容。
通用模式涵盖 IP、个人目录、非 noreply 邮箱、私钥头及常见令牌前缀；不打印命中原文。
`archive/` 已纳入相同的失败规则；任何未豁免的通用命中均拒绝检查。
确认为合成例子、公共资料或语法误报时，可在同一行写 `# scan-public: allow 原因`；空原因拒绝。
通用扫描仅检查 UTF-8 文本；二进制文件计数并跳过，不能识别研究身份、图像中的信息或所有凭据格式，仍须人工检查。

合并后在开发机与研究用计算机的每个后端检出启用一次：

```sh
git config core.hooksPath .githooks
python scripts/scan_public.py --terms-file ~/.config/auto-gaussian/sensitive-terms.txt
```

本地词表 `~/.config/auto-gaussian/sensitive-terms.txt` 每行一个正则表达式（普通词可直接写），
空行和以 `#` 开头的注释跳过；特殊字符需要按正则规则转义。不存在时提示并跳过词表，
通用检查仍运行；无效正则拒绝检查。词表命中不接受行豁免，`archive/` 与其他目录相同。
词表内容由负责人和 Codex 在本机维护，不进入仓库、工单、PR、评论或提交说明。
`SCAN_PUBLIC_TERMS_FILE` 仅供使用临时词表验证 hook；日常不设置该变量。
前端使用前端仓库自带的 `.githooks` 和扫描器；在前端检出执行
`git config core.hooksPath .githooks`，再运行上述全量词表检查。
研究用计算机同步后同样启用；只在合并后 PR 评论记录命中数量，不公开命中内容。

### PBS 核算与本地 APFS 重新挂载（T229）

PBS 全账号核算需找到其他研究根内尚未被调度器回显的 Attempt，包括早于写入登记的同级目录。
首次独占建立手动写入声明、研究位置登记或自主预留时，若研究父目录、研究目录及原始登记均可从可写 APFS
取得卷 UUID、文件 ID 和纳秒创建时间，ag 会将这些身份与原始登记字节的摘要合成一个扩展属性，
在写入原件的同一描述符上独占设置后再 fsync。原 JSON 编码、登记名及消费哈希保持原格式。
父目录也参与绑定，以免把原研究单独移回新建的同名父目录后漏查旧的兄弟研究。

正式 PBS 核算复核每一条原登记。挂载设备号改变时，须从对应原件读取扩展属性，
并与实时内核事实和原始字节核对。缺失、复制、归属冲突、只读快照和更换父目录均不能用于跨设备号核验。
在同一目录混用不同版本时，每条历史登记分别检查。旧生产者生成的记录维持原设备号核验。
只读操作不会补签。旧版能继续读取新 JSON，但遇到设备号漂移仍按旧规则拒绝。
备份工具可能剥离扩展属性，复制会改变原件的文件身份。生产升级不能用复制注册库来恢复旧记录。

扫描从已识别的所有研究根枚举兄弟目录，对目录成员、各 Attempt 原始证据及原登记重新核对；
确认后和调度派发前仍沿用现行的两次实时检查。确切绑定 PBS 或 Slurm Attempt 的手动写入入口也会消费已有封存。
只有路径和 inode 不变且仅设备号漂移时，才重新核验原 claim 的卷、父根和目录封存以及匹配 claim 哈希的完成记录。
手动 `ag prepare` 在分配 Attempt ID 前，按本次选定的配置入口确认 PBS 或 Slurm 调度器。
进入和结束写入时，对每条设备号漂移的登记执行上述原件复核。该路径不补签旧记录，也不授予提交权限。
手动准备期间在内存中保留进入时已核验的漂移声明和完成回执原文。退出时按原登记 ID 逐对比对，
允许其他写入者追加登记。原登记整对消失、设备号改回当前值并重算哈希或回执变化时，
拒绝为本次写入生成完成回执，保留未闭合声明供检查。
未指定有效入口的准备操作、其他未绑定 Attempt 的操作、未闭合或无封存的漂移登记仍不能凭设备号变更放行。
全部在途声明和 UNKNOWN 继续计入预留。
无封存且缺乏原位连续性证据的 PBS 历史登记继续受 ctime 截止点限制。

PBS 退役回执也必须在原件上验证原卷和原根封存。仅设备号漂移时，目录摘要按旧设备号复核已验证同卷的全部目录项。
新增、替换、跨卷或变更的目录项仍须拒绝。保留实时普查及确切作业和账号绑定校验。
PBS 快照和节点选择在拒绝预留证据时可返回 `occupied_queue_diagnostic`（`stage` 和 `reason`）。
退役回执核验失败的分类为 `reservation_registry / retirement_unverified`。字段只含脱敏分类。
Apple 的 `fgetattrlist` 提供内核属性，`fsetxattr` 的 `XATTR_CREATE` 只用于这次新建的原件。

### 早期 PBS 登记的系统事件索引（T230）

在 macOS 上，早期登记缺少 T229 创建时的目录凭据。已有登记的设备号变化且正常 PBS 预留读取失败时，可在安装了候选版本的解释器中运行以下只读检查。

```sh
python -m ag.pbs_legacy_index
```

该命令先在机器锁外发现历史事件，再取得短锁，核验发现期间记录的原件和目录，并以同一索引重新执行完整本地核算。并发变更导致原件不一致时退出。它直接读取 APFS 原件与各卷的 FSEvents，输出可复核的索引摘要。登记、研究目录和原文件上的属性保持只读。索引只保存路径摘要和事件编号。安装这个新文件需要独立授权。取得授权后可运行以下命令，参数使用刚刚复核的摘要。

```sh
python -m ag.pbs_legacy_index --install <REVIEWED_SHA256>
```

安装会重新执行核算、比对摘要并独占发布已同步的完整字节。重试会核对已有文件。已有字节不同或文件损坏时保留现场，由负责人在本地归档该派生索引后再检查。中断留下的临时文件不参与读取。

正常的 PBS 读取按编号向系统查验原登记、父根和目录中的历史操作。人工提交要求正规审批消费、提交与冻结 manifest 在原 writer 的开始、完成之间互相对应。快照要求发布动作、元数据与载荷对应。已结束的自主研究可使用全局预留、消费日志及核实过的摘要发布。使用每一份接受的来源时会检查同卷、文件身份与当前目录元数据。内核历史已淘汰时，T230 本身不再提供正面证据。只读检查通过不改变后续的提交授权或集群上线验收。

首次安装新索引时，先记录原研究根的 APFS 身份和所在卷的 FSEvents 数据库 UUID。发现和重新核算结束后，在独占创建的暂存文件上绑定这两者、索引原文和该文件的 APFS 身份，回读后才独占安装。卷号重新分配时仍使用当前打开的目录描述符查询事件库。UUID 缺失或变化时停止新安装。JSON 格式保持不变。既有同字节索引不补写扩展属性，正常 T230 回查仍依赖内核返回的正面证据。

### 核实首次绑定机制启用前的 PBS 目录来源（T266）

此路径仅用于未绑定的原址 T230 索引。要求保留安装成功时的原始执行档案、另一次部署的完整归档和同一研究根下独立封存的 T245 原件。已有原件、旧索引、回执、扩展属性和历史时间均不得改写。T263 的事件库与绑定要求不变。

在已验证的部署版本上，显式选取本机安装档案及切换目录预览。路径、研究、作业、账号与凭据详情只在本机核对。不要搜索、上传或转交执行档案正文。只接受原始 `.jsonl` 或 `.jsonl.zst`，输入至多 32 MiB。按当前解释器的 `sys.base_prefix/bin/zstd` 解压，超时 20 秒，最多解压 96 MiB，每行至多 1 MiB。日常账号读取只核对所选安装档案的原件身份及完整字节摘要，不再解压。

~~~sh
python -B -m ag.pbs_cutover_origin --anchor PRIOR_RETIREMENT_KEY --installation ORIGINAL_ARCHIVE --cutover CUTOVER_DIRECTORY
~~~

核对唯一的安装命令、工作目录、执行时间、索引对象数和摘要。索引创建和变更必须落在该次执行期间。部署备份与两份清单、切换保全、完整审计、原始登记和当前原件须一致。独立核验每组目录、原始写入对、全局归属、冻结输入和作业。所有历史证据受同卷和旧回执封存时间约束。共享研究中的 Slurm 对象须核对独立站点、写入窗口、日志和预算，不据此解除任何声明或预留。

确认全部提案和摘要后，使用负责人对此精确提案的原话执行一次发布。锁内复核后独占创建两份 APFS 绑定文件，完整重读并确认后才能生效。中断、冲突、已存在或结果不明时保全现场，禁止自动重试。

~~~sh
python -B -m ag.pbs_cutover_origin --anchor PRIOR_RETIREMENT_KEY --installation ORIGINAL_ARCHIVE --cutover CUTOVER_DIRECTORY --seal-sha256 REVIEWED_DIGEST --quote '负责人对本次提案的原话'
~~~

两个命令均为本机核验，`action_permitted` 恒为 `false`。此凭据只证明逐份登记的原目录身份。每轮核算重验原件及当前归属，仍须核算所有其他研究和未回显预留。历史派发覆盖仍为 `unknown`。实际准入须按 T276 取得目标账号的完整实时清单，检查当前共享账号容量和原有授权。预览、发布或离线体检通过均不能确认恢复提交。

### 早期 PBS 根目录事件已过期时的封闭记录复核（T263）

仅适用于首次安装时已绑定原件及事件库的 T230 索引。还须有独立封存的同根 PBS 退役原件，且全部旧登记都可核清。**T263 对既有未绑定索引在事件过期后继续阻断恢复**。不得删除、重装或补签旧索引，不得回填时间或修改旧回执。先前版本的封闭复核凭据不能替代本版证据。

只有原父目录的唯一索引事件经完整查询确实无匹配，才可进入复核。目标事件路径或文件 ID 冲突、缺字段、解码失败、事件流丢失或部分缺失均拒绝。在同一事件库内，退役时刻后一秒的历史查询须为零，当前事件编号须高于索引内所有事件编号。索引只限定核对范围。事件查询为空本身不能证明旧作业已结束。

以原退役回执内绑定的 `sealed_at` 为上界。原索引的创建时间和元数据变更时间均须早于该上界。各组写入对和未退役研究的原件以已绑定索引的创建时间为限，退役研究的目录另按原回执中的摘要和时间核对。触碰回执或索引不能延长时间窗口。跨卷、目录替换、外部硬链接、漏组、未闭合写入及新写入仍会拒绝。

逐一核验每个 Attempt，包含不会进入已派发作业清单的准备态。未声明提交的 `prepared` 和保留声明的 Slurm `failed_presubmit` 都必须符合未派发时的状态格式。发现调度残留、作业号、队列状态、观测、运行回执或其他无法解释的字段时，整组停止复核。正常提交前失败仍保留原声明和既有核算规则。

已派发对象核对冻结输入、提交、授权、日志末态和状态。按调度器、账号指纹、服务端及完整作业号核对全部旧组，别名入口共用归属。无证据区分的历史号码复用同样拒绝。以下核对仅用于封闭复核。

- 本机调度观测须处于提交声明与状态写入之间。统一按微秒核对声明、观测、状态更新时间、文件修改和元数据变更时间及该组历史上界。嵌套观测中的时间如存在，须与调度观测一致。
- PBS 的观测和程序退出回执须属于同一确切作业，退出码须为相符的整数。退役研究还要逐作业比较两次读取的退出时刻，本地有开始回执时也要比较开始时刻。按带时区的时间比较同一来源，不用本机提交声明时间推断远端开始时刻。
- Slurm 仍以原提交绑定的调度集群和 sacct 终态为准。允许未取得文件观测。已有观测、开始和退出回执须匹配去掉本地入口前缀的确切作业号，不能用其他作业的回执佐证本次提交。

先用已部署且经过验证的版本执行离线预览。参数为已有退役回执的研究键。预览输出包含本机私有的研究和作业标识，保留在本机。

~~~sh
python -B -m ag.pbs_history_review --anchor EXISTING_RETIREMENT_KEY
~~~

核对返回的研究全集、各组写入数、作业归属、终态、全局消费、目录和证据摘要，记录负责人对这份精确提案的逐字决定。只有确认后才能使用相同原件重新计算摘要，并向独立本机登记区独占发布一份受 APFS 原件封存的复核记录。每个研究根只允许创建一次。此前已存在、发布中断、结果不明或复读不一致时保留现场，不覆盖，不自动重发。

~~~sh
python -B -m ag.pbs_history_review --anchor EXISTING_RETIREMENT_KEY --seal-sha256 REVIEWED_SHA256 --quote '负责人对上述确切提案的原话'
~~~

两个命令均不访问调度器，不授予提交权限。新凭据绑定原索引、已有退役原件、完整写入对、提交及目录树。跨研究复用原件清单时重新核验研究根和事件库 UUID。同一轮里已确认过期的根事件若再次出现，停止复核。独占发布后仍持有机器锁，使用新的读取集合核验完整回执字节，重做本地核算并逐字节比较提案。预览结束、发布前和发布后的整组读取结束时，均须复核事件库身份。发布中断或复核失败时保留现场，禁止自动重试，不能报告封存成功。复核已结束的自主记录时检查原始消费、重放日志和发布摘要，完整核算仍须反向核对预留。其他调度器上的提交前失败仍保留原声明，只允许有明确证据的状态进入正常核算，不能据此释放预留。封存后新增或变动的旧组必须停止使用并审阅。

正式共享账号核算用到封闭历史时，即使反复命中同一研究的缓存，也在预留扫描和文件复查完成后，按本轮核验过的原件所在根目录重新读取 APFS 身份和事件库 UUID。身份缺失或变化时，当次即报告待核，不返回可用于准入的核数。未用到封闭历史的读取不增加事件库查询。

后续先用只读 PBS 登记体检，再用具名入口重新查看容量。正式操作仍须完成 T276 目标账号实时核验、全账号调度与预留检查以及原有提交授权。既有凭据每次重验，预览成功、独占发布成功或离线审计通过均不能代替准入，也不解除通用自主运行的设备身份检查。恢复前需要单独进行获准的非研究验证。

### 已有原位封存的手动 PBS 组退出在途分类（T265）

适用对象是已经有 T245 原件的单个手动组。原回执必须仍绑定本机 APFS 原卷、父根、研究目录和回执文件。即使旧索引未绑定、事件流中断或设备号重新分配，也可以按组核对。单有 T245 回执不会启用这条路径。

#### 预览和独占发布

以下两条命令都会访问原站点。仅在获准的维护窗口内，使用已审阅版本和原配置，先单独运行第一条。研究键是原回执的 64 位小写十六进制文件名去掉扩展名。提案含本机路径、作业和站点信息，只在本机审阅。

~~~sh
python -B -m ag.pbs_final_retirement --group GROUP
python -B -m ag.pbs_final_retirement --group GROUP --seal-sha256 REVIEWED_SHA256 --quote '负责人对本提案的逐字确认'
~~~

1. 停止新写入，待在途写入者闭合。核对原登记的全部声明和完成对、审批及消费、冻结输入、派发、日志、状态、完整目录树和每个确切作业。已派发项须能核对原 `ag-approval/1`，按消费时刻检查当时的有效期。无产物的其他写入窗口不提供正面证据。每份实际派发只能对应一个窗口。只接受有精确终态的 `finished` 或 `fetched`，未派发的 `prepared` 单列并永久禁止再写。含自主归属、混合调度、未对齐的消费、取消痕迹或未决对象时整组停止。
2. 预览和发布各自从原站点复读每笔历史作业的开始与退出回执，核对原 T245 封存，并重新取得两轮完整一致的账号清单。原有外部归属也须能按 T245 规则复核。作业号、名字、目录、输出、登录账号、服务端或两轮资源状态冲突时停止。清单变化须重新审阅。远端操作全部在机器锁外。
3. 负责人核对提案的 `evidence`、`inventory`、`active` 和摘要后才可执行第二条。摘要必须与重新取证结果完全一致。首次独占写入前在机器锁内重验读集合。按组分别在本机配置区的 `pbs-final-claims`、`pbs-final-retirements`、`pbs-final-confirmations` 留下永久写入声明、提案及确认文件。三个原件均按 T229 绑定，旧文件与旧扩展属性不动。确认文件先用临时名独占写入并回读，复验通过后用排他硬链接建立正式名，核对文件身份及范围，再去掉本次临时名。两个名字并存时不能使用。
4. 中断、缺件、重复发布、损坏或读中变化时停止。保留三个目录、原回执、声明、台账和所有临时名，禁止手动改名、覆盖、补签、重发或清空。单独移走提案与确认文件不会恢复写权限。发布成功只说明这个组已封存，返回的 `action_permitted` 始终为 `false`。

#### 普通核算与故障定位

`ag autonomy audit-reservations --cluster ENTRY --json` 不连接集群，也不取得写锁。查看 `pbs.final_retirements` 的已退役与未派发清单、`manual_writer_group` 行的核验阶段、`coverage.errors` 和 `pbs.local_placements`。其他未核清组可与本组的局部证明同时出现。整体失败时 `pbs.local_placements` 为 `null`，不能拿局部清单算余额。历史总派发覆盖率仍为 `unknown`。正式准入还需要本轮目标账号的新鲜普查。

T276 取代 T265 日常准入时跨站普查和逐作业归属核验的要求。日常证明仅供本轮目标账号使用，绑定回执摘要、账号指纹、服务端、入口和确切成员。混合回执仍整体核对本机原件，只排除目标范围内已核实的成员，其他成员照常分类。目录来源核验不授予额度。全局在线复核和发布均不得采用局部证明。
从实际开始获取清单到最后复核最多 60 秒，包含上传后的合并探测及本地核算。超时即拒绝，不能从进入退役核验时重新计时，也不能复用预览或前一轮清单。最终退役发布的双轮普查仍遵守原有时限。日常核算不逐作业远程取回执。

本机重新查验三个原件、T245 原件、全组文件和全部作业。登记及既有目录位置清单限定最低覆盖范围，防止整组和对应目录同时消失。新增研究和未登记的兄弟照常枚举。全机登记、预留与消费双向检查、跨入口冲突检查后，仅逐一排除证明中的完整 Attempt 路径。最后复核原站点、原卷、封存组目录元数据和写入对。已核实的封存组不再检索旧事件。日常核算只对目标账号证明覆盖的成员跳过普通在途分类。外部作业、未回显、UNKNOWN 和未映射项按原规则核算，已回显不重复计入。提交前的两次正式准入检查和每个 Attempt 的永久提交声明均保留。

#### 其他历史记录

| 范围 | 需要的原始证据和处理 |
|---|---|
| 仅有早期手动登记 | 同设备或有效的 T229 仍按原规则核算。若须跨代回认，T230 要核实原目录、写入事件和审批消费。仅最后的时间判据不通过且其余证据齐备时，可另行审阅 T245。 |
| 已结束的自主研究 | 还须核对原研究登记、每笔预留与消费、计划和日志重放、租约已结束、原摘要发布和站点绑定。仅有结束状态不能释放预留。 |
| PBS 与 Slurm 混合 | 按原实例与登录账号分别核对。PBS 要有确切作业与退出证据。Slurm 保留原台账和消费，依原提交的集群、作业号及 sacct 证据核清。提交前失败须有原始未派发证据，错误文本本身不够。 |
| 只有无绑定索引且旧事件丢失 | 无法凭同根其他回执推定该组归属。需要能独立验证、涵盖该组及原父根的同期原件和无遗漏证明。T263 仍要求首次绑定的索引及同代事件库。缺证继续阻断。 |

此机制依赖原件及其独立登记仍可核查。不能发现从所有登记和可枚举目录中都已消失且从未被记录的对象。整机回滚或所有独立证据同时被撤走时，保全现场并交负责人核查。旧报告、备份副本、年龄、空队列及现做摘要都不能替代原件。上线、真实组签发、全账号恢复、接单与科学验收分别核实。
