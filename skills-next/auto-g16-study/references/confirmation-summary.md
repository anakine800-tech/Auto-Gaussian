# 提交确认摘要

从 `ag prepare` 的输出和已审阅的 study 信息填表，bundle 以 ag 的冻结记录为准。负责人要求预览或准备越出已批准范围时，只展示本次拟提交的 Attempt。缺失字段说明依据。若准备后改动输入，重新 prepare 一个新 Attempt 并核验其摘要与授权。实时总核数由 `ag` 在提交时复核。

已启用自主模式按 [AGENTS](../../../AGENTS.md#自主运行)以已确认计划约束替代逐次展示，但仍逐 Attempt 保存下列完整摘要、输入与 bundle 的完整哈希并核验授权；表内短哈希仅便于阅读。当前旧规则不能启用自主模式，以下聊天批准与 Mac 点击说明保留当前手动 CLI 语义。

Study：<study_id>；卡片：<manifest.card.name>；Skills 提交：<git_commit 前 7 位>；工作区：<clean / dirty>；用途：<验收 / 研究>。

实际入口：<cluster>；partition：<本机配置核对值；PBS 写不适用>。仅在本次使用 SCNet 时：CREST 显式 `--cluster scnet-test`（`赠送分区`），Gaussian 只能 `--cluster scnet`（`正式分区`）；default 与 SCNet 的选择沿用 study 安排。`赠送分区` 不可用、无权限或额度满时停下报告，不自动改投 `scnet`。资金来源：<负责人核对的赠送 / 正式专项说明；不明写未知>，不代表实时余额。

| Attempt | 结构（SMILES 或结构名） | 电荷 / 多重度 | 立体化学警告 | 方法与依据（文献先例 / 本课题既有方案 / 兜底方法） | 完整 route / 程序参数 | 模板 | 档位 | 核数 | 调度内存 GB | walltime | 远程目录（相对 ag 根） | bundle 哈希前 12 位 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| <id> | <结构> | <Q / M> | <明确列出；无则写无> | <填写> | <完整内容，不用省略号> | <manifest.template> | <manifest.tier> | <manifest.cores> | <manifest.mem_gb> | <HH:MM:SS> | <study_id/attempt_id> | <prepare 输出> |

档位按所选入口实际配置填写，可为 `mini / simple / general / complex / max / ultra` 中已配置的档位，不限三档；新 prepare 省略 `--tier` 时须有该入口的 `resources.default_tier`。保存后以 manifest 的实际档位、核数、调度内存及 walltime 为准，不按当前默认值重算旧摘要。配置变更后的旧资源是否仍可提交须由 ag 核验，不承诺兼容、不重写旧 manifest 或 bundle。

“方法与依据”列按所属类别填写，与显式传入的 `--method-basis` 及 manifest 的 `science.method_basis` 一致：文献先例写 DOI 加主文页码或 SI 位置；本课题既有方案写来源计算或 study，并声明“不是文献先例，精度未经验证”；兜底方法引用方法表并明确声明。

每个 Gaussian 输入的 Link0：<逐个列出 `%nprocshared`、`%mem`、不带路径的 `%chk`>。缺失的核数/内存由新 prepare 按实际档位补齐；显式值不自动覆盖。`%mem` 不超过调度申请内存的 85%，保留程序开销余量；此余量不减少调度申请量，也不用于判断节点能否容纳作业。
CREST / xTB 没有 Gaussian route，明确写“不适用”并列完整程序参数；本地 RDKit 和 thermo 不提交，不用此摘要。

当前占用 <N> 核（运行 <R>、排队 <Q>；按集群上本人全部作业统计，含挂起、其他电脑和非 ag 提交的作业）；本批新增 <B> 核；**提交后合计 <T> / 上限 <resources.max_committed_cores> 核**。单作业不超过 <resources.max_cores> 核。
ag 不限制运行中的核数：集群空闲时，排队作业可能同时运行，最多 <T> 核。以上数字由 ag 获取，Slurm 包含本地台账中尚未被调度器显示的预留。
若当前工具不能提供可靠的总核数，报告缺口，不能以估计的 0 代填；不要绕过 ag 查询。

同一卡片、同一方法才合并为一张批量摘要，每个 Attempt 一行。若总核数超过上限，拆成可容纳的批次，待先前作业完成后再核验下一批授权。

3D 预览：http://localhost:<端口>/#/<study>/<attempt>（查看器启动方式见前端 README）

负责人在本 study 当前会话明确下达计算意图、覆盖本次提交范围后，记录逐字原话和范围，凭批准 ID 直接提交。负责人要求先查看或范围不足时，先展示上表并等待决定。

```sh
ag approve --range --study '<STUDY>' --quote '<负责人逐字原话>' \
  --cluster '<CLUSTER>' --template gaussian --max-cores-per-job 8 \
  --max-walltime 04:00:00 --max-attempts 2 --hours 4 --json
ag submit '<ATTEMPT>' --approval '<APPROVAL_ID>'
```

`--cluster` 和 `--template` 可重复。只有明确允许指定节点或放宽输入时才分别使用 `--allowed-node CLUSTER:NODE` 或 `--allow-relaxed`。在范围、有效期和剩余额度内可复用同一批准。每个提交的 Attempt 独占登记一个名额，已登记名额不恢复。

也可继续用 `ag approve --study <study_id> --attempt <id> --quote "<负责人逐字原话>"` 生成 `ag-approval/1`。其批次重复 `--attempt`，提交部分成员也会消费整条批准。

不得自行授权、概括原话或扩大覆盖范围，含糊时先问清楚。跨会话或跨 study 转述无效。有效期最长 24 小时。明确选用的批准失效或不匹配时停止。

批次中途失败或停止时先报告。剩余仍为 prepared 且无 `.submit-claim` 的成员，按实际剩余额度或取得新授权后方可提交。摘要随每个 Attempt 的 claim 独占存档，已有 claim 的成员不得重提。

负责人明确设定匹配的长期规则时，可用 `ag submit <id> ... --policy <规则名>`。未指定批准或规则时仍由负责人亲手点击 Mac 确认。提交均归档摘要并复核核数。手动取消按 [Study 技能](../SKILL.md)取得独立授权，再用 `ag cancel` 核验确切作业绑定。
