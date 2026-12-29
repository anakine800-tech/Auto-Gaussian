# Auto-Gaussian CLI

`ag/` 是独立 Python 项目，负责作业生命周期的安全控制和确定性本地工具。
下面的普通计算命令使用手动模式。自主动作须核对本轮计划、规则和启用状态。
[项目入口](../README.md) · [自主实现与验证边界](../docs/DEVELOPING.md#自主运行的实现边界) · [版本记录](../CHANGELOG.md)

作业命令的通用退出码为 `0` 成功、`1` 校验失败或拒绝操作、`2` 环境错误、`3` 提交结果不确定。各命令的专项状态见其说明。

## 安装与依赖

按[根目录安装步骤](../README.md#安装)为每个检出创建独立 `.venv`。开发与 CI 使用
`python -m pip install -e 'ag[test,chem]' 'rdkit==2026.3.3'`。其中 `test` 提供 pytest，
`chem` 提供 cclib、NumPy 和 GoodVibes。运行与测试要求同一提交的 Git 元数据、`ag/templates/`
和 `skills-next/`。Release 源码归档可用于浏览与构建，wheel/sdist 只含 Python 项目。

[固定版本的 RDKit 文件列表](https://pypi.org/project/rdkit/2026.3.3/#files)提供 Python 3.11 的
Linux x86-64/ARM64 和 macOS ARM64 wheel。macOS Intel 须核对已有 `chem` 环境能否提供
同一版本，`--system-site-packages` 可复用它。记录实际环境及输入以便复现。
Gaussian、xTB、CREST、调度器和 OpenSSH 分别准备并遵守各自许可。

## 部署 Skills

从获准且长期保留的运行检出链接 `auto-g16-study`、`auto-g16-recipes`、`auto-g16-structures`、
`auto-g16-literature`、`auto-g16-chemdraw-structures` 和 `auto-g16-gaussian-learning-library`。
先检查既有目录和链接，将旧部署放入 `~/.codex/skills-disabled/` 下新建的备份目录。
确认目标名空闲后，按实际 Skill 名称和检出位置逐个建立链接。

```bash
mkdir -p "$HOME/.codex/skills"
ln -s '<REPO_ROOT>/skills-next/<SKILL_NAME>' "$HOME/.codex/skills/<SKILL_NAME>"
```

核对链接中的 `SKILL.md` 及其 Git 来源，并在新的 Codex 会话确认可见。
[部署目标与授权](../docs/OPERATIONS.md#部署目标与授权适用表) · [Skills 目录](../skills-next/)

## 集群配置与路由

在本机维护 `~/.config/ag/config.toml`。在 `local` 填写 `python` 和仓库外的 `studies_root`，
在 `clusters.<CLUSTER>` 填写 scheduler、SSH 配置、受控远程根、程序和入口所需的队列参数。
历史单集群配置仍以 `default` PBS 读取。
[多集群样例](config.clusters.example.toml) · [单集群样例](config.example.toml) · [专用 SSH 配置](#在新-mac-上重建直连-ssh-配置)

- 入口的 `ssh.connect_timeout_seconds` 接受 15–60 的整数，默认 15。比默认值多出的秒数也加到命令总超时、上传超时和下载无进展阈值。慢链路可参照[采样与连接说明](../docs/OPERATIONS.md#6-采样间隔建议)。
- PBS 与 Slurm 的 `resources.max_cores` 限制单作业。`max_committed_cores` 约束运行加排队，缺省取单作业上限。同组入口共享最小总上限及最小已配置 `max_queued_cores`，本人非 ag 作业、挂起及适用的本地预留也计入。`scheduler_max_running_cores` 记录由调度器执行的运行上限。`budget_core_hours` 仅供旧配置兼容，已有 Slurm 台账随配置一起迁移。
- `resources.tiers` 配置 `mini`、`simple`、`general`、`complex`，可增补 `max` 和 `ultra`。新 `prepare` 可用所选入口的 `resources.default_tier`，显式 `--tier` 优先。入口可设 `resources.max_walltime`，prepare 和 submit 均核对。PBS 的 `resources.pbs_max_mem_gb` 缺省 120 GiB，可配置任意正整数作为单作业内存上限。
- 入口的 `allowed_templates` 省略时允许全部，空列表禁止新 prepare。仅列 `gaussian` 或 `gaussian-cp` 时可省略 `programs.xtb`；仍须配置真实 `programs.gaussian.g16root`。独立安装的 CREST 可用 `programs.crest.executable`，此时 prepare 建立 Attempt 前会只读核验远端路径。
  [资源规则](../docs/DEVELOPING.md#提交流程规范顺序) · [资源档位与回退](../CHANGELOG.md#v461) · [独立 CREST 与台账迁移](../CHANGELOG.md#v440)

路由建议读取本机正式 monitor 快照，结合入口配置、用户额度和同一节点的容量。有效快照须成功且在采样间隔的三倍内。可在 `routing.studies."<study>"` 按 study 覆盖配置顺序。自主路由共用 `routing.max_queued_jobs` 限制全机兜底排队作业数，缺省为 2，设为 0 时关闭兜底排队。省略 `--walltime` 的建议不核对请求时长。选择后用 `prepare --cluster` 固定入口，`ag cluster` 用于本地构象聚类。

```bash
ag clusters --json --verify-studies-root '<STUDIES_ROOT>'
ag route --template gaussian --tier general --walltime 04:00:00 --study '<STUDY_ID>' --json
```

`clusters` 只读本机配置，目录核对返回 `studies_root_matches`。路由建议也只读本机，实际放行取决于提交时的实时核对与授权。详见[路由建议](../docs/redesign-tasks/T117-route-suggestion.md)、
[时限筛选](../docs/redesign-tasks/T155-route-walltime.md)与[自主提交阶梯](#提交阶梯与整节点t185)。

## 准备与手动提交

```bash
ag prepare --study '<STUDY_ID>' --cluster '<CLUSTER>' \
  --template gaussian --input '<INPUT_GJF>' --card opt-freq \
  --tier simple --walltime 01:00:00 --label optfreq \
  --method-basis '<方法依据>'
ag approve --range --study '<STUDY_ID>' --quote '<负责人逐字原话>' \
  --cluster '<CLUSTER>' --template gaussian --max-cores-per-job 8 \
  --max-walltime 01:00:00 --max-attempts 2 --hours 4
ag submit '<ATTEMPT_ID>' --approval '<批准ID>'
```

`prepare` 要求 `--method-basis`。填写文献 DOI 与位置、已有方案及来源（注明没有文献先例且精度未经验证）、或兜底方法声明。
在负责人明确授权的计算范围内可直接提交。完整结构、立体警告、电荷和多重度、route、方法依据、资源、目录和哈希保存在 `submission-summary.json`。负责人要求预览或需要越出批准范围时先展示摘要。
手动 `prepare` 可用 `--cores N` 和 `--mem-gb M` 指定单作业的核数与 GiB 内存。
只给一项时，另一项取显式 `--tier` 或所选入口的 `resources.default_tier`。两项都给时可省略档位。
定制申请在 manifest 记为 `tier: "custom"`，实际核数、内存、时限与输入字节随包冻结。
普通严格 Gaussian 和 Gaussian CP 缺少 `%nprocshared` 时按最终核数补齐。缺少 `%mem` 时按 R1 填入
`min(核数 × 2, floor(申请内存 × 0.85))` GB。输入中已有的资源值须符合最终申请。

`--target-node NODE` 接受一个确切 PBS 或 Slurm 节点。PBS 启动守卫核对节点及核位，
Slurm 脚本使用 `--nodelist`。具名 prepare 先核对节点总规格、禁投清单与作业上限，
节点被占用时仍可生成准备包。PBS 在消费授权前和上传后核对实时准入。
准备时给出 `--allow-queue`，可在站点策略支持的 PBS 节点申请排队，即使余量为零。
站点只准空节点的限制、节点总规格、核位证据及全账号额度仍适用。无具名策略的 PBS 手动选择须有正式监控快照中的确切规格。
Slurm 入口可设 `denied_nodes = ["<NODE>"]`，禁投节点不能点名，无定向脚本以 `--exclude` 排除。
自定义资源与 PBS 显式排队使用手动提交授权。

同一 study 内 Attempt 的序号显示为 001 至 999，随后为 1000、1001 等。
替代准备包可用 `--replacement-of '<ATTEMPT_ID>'`，让 manifest 和 journal 记录同 study 的被替代 Attempt。
替代包走独立编号与授权。提交时可用 `--wait-reason '<已知原因>'` 记录准备、授权核验和派发之间的等待原因。
缺少原因时 journal 记为 `unknown`。已明确拒单的具名 PBS 作业在本机状态和 journal 中保存目标节点与脱敏后的诊断。
同 study、同集群的父 checkpoint 复用须声明 `--parent-chk`，并核对因来源和取向而异的科学限制。
[父力常数检查](#严格-gaussian-输入读取父力常数) · [父 checkpoint 报告](../docs/parent-chk-report.md)

`ag approve --range` 记录最长 24 小时的范围批准。可重复 `--cluster` 与 `--template`，在名单、时限和余额内可换入口或创建后继 Attempt。每次提交独占消费一个名额。具名节点需 `--allowed-node CLUSTER:NODE`，该入口须绑定获准节点；未列出节点的入口仅允许无定向提交。放宽输入需 `--allow-relaxed`。

`ag approve --study <STUDY> --attempt <ID> --quote '<负责人逐字原话>'` 仍生成原一次性批准，可重复 `--attempt` 形成批次。提交可用 `--approval` 或显式选择 `--policy`，两者均省略时请负责人点击 Mac 对话框。
详见[手动提交核验顺序](../docs/DEVELOPING.md#提交流程规范顺序)
与[按节点及输入类型的授权](#具名-pbs-节点与放宽输入的提交授权)。

## 手动取消

用 `ag cancel '<ATTEMPT_ID>'` 时，默认由负责人在 Mac 对话框亲手确认。负责人在本 study 当前会话明确点名单个 Attempt 并逐字批准时，可在本机写入一次性取消批准。

```bash
ag approve-cancel --study '<STUDY_ID>' --attempt '<ATTEMPT_ID>' \
  --quote '<负责人逐字取消批准>' --hours 2
ag cancel '<ATTEMPT_ID>' --approval '<取消批准ID>'
```

批准最多 24 小时，绑定 study、Attempt、入口和确切作业号。对新式提交同时绑定 manifest 哈希。
既有默认 PBS 的历史状态绑定按原口径核对。也可显式选择负责人设定的本机取消策略，例如
`ag cancel '<ATTEMPT_ID>' --policy '<规则名>'`。下例的范围是单个 study 在 `default` 入口处于 `submitted` 状态的 Attempt。

```toml
[approval.cancel_policies.water-validation]
studies = ["water-validation"]
clusters = ["default"]
allowed_states = ["submitted"]
quote = "<负责人对该范围的授权原话>"
set_at = "<含时区的 ISO 时间>"
```

`studies`、`clusters` 和 `allowed_states` 是精确名单。可选 `expires_at` 须有效。
允许的状态为 `submitted`、`running`、`stalled`，以及有调度器残留证据时的 `scheduler_residue`。
显式选用的批准或规则校验失败即拒绝。`--approval` 与 `--policy` 互斥，提交批准与自主规则不授予手动取消权限。
核对确切绑定、状态与授权后，先消费一次性批准的 `.used`（如适用），再独占创建本次取消声明。
再次取消前用升级后的 `ag status <ATTEMPT_ID>` 查询，须在上次取消结果后成功确认同一作业仍活跃或在队。随后用新的取消批准、重新核验的显式取消策略或 Mac 点击派发一次。失败、缺席或旧字段不能充作活跃证据。原 `.cancel-claim` 与逐次声明均保留。
[手动取消核验顺序](../docs/DEVELOPING.md#手动取消核验顺序)

## 批量状态查询

手动查看一个研究的进度，先用现有常驻监控。例如，研究名为 `demo` 时运行

```sh
ag list --study demo --with-monitor --json
```

只读这个研究的 Attempt 和相关入口的最新缓存，每入口至多读一次。用本机静态配置的
`ssh -G` 展开核对账号，不连接远端、不重采样、不登记写入者。原 `ag list` 输出保持不变。
`attempts` 中的 `local_state` 是本地状态，`monitor` 中的 `source`、`sampled_at`、
`scheduler_state` 和 `reason` 分别说明快照来源、采样时间、调度状态和待核原因。
只有新鲜且唯一匹配的正常运行或排队行可直接看进度。同一代命中无需再查。

`status_ids` 按本地顺序列出需要正式核对的去重 ID。核对原因与当前观察窗口后再查询。
例如只有两个对象出现状态变化或离队迹象时运行

```sh
ag status demo-001-opt demo-002-sp --json
```

列表为空时不要省略 ID 执行 `ag status`。缓存缺失、过期、单次样本、配置或账号无法核实、
采样失败时，不沿用上次成功的数据，也不因此把整个研究加入查询。先看 `reason` 和
`ag overview --study demo --json`，持续失败时报告入口和原因，只核对确有需要的对象。
需要日志或几何时才运行 `ag snapshot demo-001-opt --json`。正式观察可能写入本地证据。
缓存不能确认终态或取消离队、核清 UNKNOWN、结算或释放预留，不能作为再次取消依据或科学签字。

`ag status <ATTEMPT_ID> [<ATTEMPT_ID> ...] --json` 按输入顺序返回状态列表。也可用
`ag status --study <STUDY>` 查询该 study。普通的已绑定 Attempt 在一个只读探针中查询调度器、回执和声明输出。
单个 Attempt 的远端查询预算为 180 秒，包括共享探针、连接重试及后续证据查询。超时保留原 status.json。
APFS 重挂载后，确切绑定 PBS 或 Slurm Attempt 的手动操作可以核验已闭合的原写入登记封存。
PBS 退役回执凭原件封存和完整目录摘要回认设备号漂移，仍须核验实时账号普查。
PBS 无封存历史登记继续执行原目录连续性检查。退役回执核验失败时，预留诊断返回脱敏的
`reservation_registry / retirement_unverified`。
同一入口的多个已绑定 Attempt 共用一条队列查询。批量队列无法安全拆分时逐单执行确切查询。
待核清的 UNKNOWN、自主观察以及已有取消声明的 Attempt 按各自核验顺序查询。取消复核使用取得锁后读取的原始确切队列证据。

批量查询遇到单项失败时继续其余 Attempt。失败项含 `attempt_id`、`error` 和 `cli_exit_code`。
任何项仍为 UNKNOWN 时命令返回 3，否则返回本批最高的 CLI 错误码。Slurm 的 `exit_code` 是作业退出码。
PBS 的观察窗口和旧作业的追加证据见[状态速查](../docs/DEVELOPING.md#状态速查)。

## 监控与容量快照

`ag overview --json` 汇总所有配置入口的现有监控缓存、本机 study 的运行状态与锁，以及当前 ag 可执行路径、Python 解释器、导入位置、版本、可识别的 Git 提交和 Skills 链接。以模块方式运行时，`ag_executable` 为 null，解释器仍可核对。用 `--study <STUDY>` 缩小 study 范围。只读取本地，不发起 SSH 或重新采样。

`ag nodes --cluster '<ENTRY>' --json` 从缓存读取具名节点，入口未启用时返回 `disabled`，无新鲜快照时返回 `cache_unavailable`，均可用于持久批查。实际具名提交另核对节点准入。

`ag monitor --watch 30` 在前台只读采样并保存 `ag-monitor/1`。间隔为 30–600 秒，单入口可配置
`monitor_interval_seconds`。省略该字段时 PBS 用 watch 间隔，Slurm 至少 60 秒。
多集群快照保存到 study 根下的 `.ag-monitor/<CLUSTER>/latest.json`。旧单集群读取 `.ag-monitor/latest.json`，
两个 default 来源并存时须核查歧义。每个入口合并调度器和当次可选硬件或存储查询，并发入口独立发布。
快入口到期后可继续采样，即使另一入口仍在等待。前端读取原 `ag-monitor/1` 快照。采样失败保留 `last_ok_at` 对应的旧证据，
无新鲜证据时容量为未知。Slurm 监控只对探针前已核实的本地登记追加或匹配的新预留重读同组台账，
最多重读两次。稳定缺账、证据损坏或远端失败时，保留原件并按报错核查，不手工补账或重提。
服务部署、退避和恢复见[运维文档](../docs/OPERATIONS.md#3-常驻服务及回退)。

`ag monitor --retry '<ENTRY>' --track --json` 为运行中的 watch 登记一次本地追踪请求。
认证或主机指纹修复后可显式加 `--auth-fixed`。查看 `retry-status.json` 的请求标识及终态可核实对应采样，
默认不加 `--track` 时保留四键响应。详见[请求与配置重读](../docs/redesign-tasks/T149-monitor-retry-reload.md)。

`ag capacity --cluster '<ENTRY>' --tier '<TIER>' [--target-node '<NODE>'] --json` 只读本机快照，
按同一节点的精确核数和内存返回 `fits_total` 和 `availability`。容量未知、可申请排队和观测时足够各有证据含义。
具名 PBS 入口用 `ag nodes --cluster '<ENTRY>' --json` 查看 `selectable`、比例和容量。
PBS 展示非完成作业，运行核数按分配值、排队按申请值；前端展示值与提交预留分别核算。
Slurm 作业明细只含本人，另提供分区汇总及用于容量判断的节点记录。PBS 的 `scheduler_timezone`
须经核对后配置，时间矛盾时按 `timezone-mismatch` 处理，耗时退回到已用 walltime。
`display_name`、`display_order` 用于显示。更多字段及兼容性见
[同节点容量](../docs/redesign-tasks/T156-node-capacity.md)、
[作业与硬件字段](../docs/redesign-tasks/T114-monitor-all-jobs-hardware.md)、
[PBS 数组作业](../docs/redesign-tasks/T77-pbs-array-jobs.md)、
[时区与内存精度](../docs/redesign-tasks/T148-pbs-monitor-accuracy.md)、
[退避与旧缓存](../docs/redesign-tasks/T127-monitor-resilience.md)和
[具名节点说明](../docs/T145-node-targeting.md)。

## 积压与实测耗时

`ag backlog --study <STUDY> --json` 按 study 列出已结束未取回、已取回未完成审阅、审阅完成且尚无已准备后继的 Attempt。
可以用可重复的 `--needs-successor <ATTEMPT_ID>` 确认后继需求，用可重复的 `--archived <ATTEMPT_ID>` 列出明确归档项。
这两个选项只影响本次报告。后继尚未准备且需求未知的项单独显示。年龄以能核对的退出回执、本地生命周期日志、
不完整取回回执或审阅文件的修改时间计算，缺证据时显示未知。

`ag timings --study <STUDY> --json` 按入口、申请核数、计算类型和基组规模汇总历史实测运行小时。
每组显示样本数、中位数、范围和样本来源。优先采用已确认的 Slurm 终态记账耗时或与确切作业绑定的程序起止回执。
`basis_scale` 使用明确记录的基函数数，或可核对的基组及函数类型，缺失以 `null` 表示。
两个命令均只读取本机文件，可省略 `--study` 汇总所有 study。

## 提交阶梯与整节点（T185）

旧 `ag route --template gaussian --tier general --walltime 04:00:00 --json` 继续提供本地快照建议。
新 `--job-class main|small` 模式要求 `--study`、`--round-id`、`--run-id`、`--object-id` 和 `--walltime`，
T186 已接通可信记录读取与 CLI，须核对有效绑定上下文，不接受人工传入“已通过”或占用 JSON。
两种模式均不运行 SSH、不创建目录、不写文件；T186 已接入提交时重算，路由建议不能代替动作时核验。

`routing.ladder` 是按顺序排列的本机配置表，格子写明 `id`、`cluster`、`classes`（main/small）、
`tier`、`condition`、`max_placements`；具名入口另设有序 `nodes` 和 `node_fraction`。
`empty` 要求批次起点全空；`free` 要求 `min_free_cores` 且同一节点内存足够；
`jobs` 要求对象已等待一次真实唤醒，且该实际集群中全本机自主作业的运行加排队少于 `max_jobs`（SCNet 类上限为 4）；
`queue` 每节点或入口最多排一个，全本机自主排队/预留记录合计最多两个，同一实际资源的多个入口不能多占名额。
两项上限跨本机全部自主 study/round，包含不同配置目录和 studies_root，旧轮仍活跃的作业继续计入；非自主作业不占这两项自主名额，仍计入原有全部账号核数限制。
`round_id` 标识整个自主轮次，`run_id` 只标识一次唤醒运行；改变 study、round 或 run 均不重置上述活跃作业名额。
每个格子在同一 round/run 批次内最多放一至两个作业，`jobs` 和 `queue` 每次最多一个。合成配置见 [配置示例](config.clusters.example.toml)。

`ag.route.select_ladder` 是无 I/O 的共用选格函数。它接收配置、快照、作业类别、时限、必需的 `study_key`、显示用 `study_id`、`round_id`、`run_id` 和对象身份、
经本地适配核验的提交/预留记录及唤醒历史，可选父集群和 `batch_inputs` 保存的首次选格完整输入，返回候选、拒绝原因及配置/证据哈希。
输出同时保留 round/run 身份。哈希只标识输入，不能证明调用者提供的记录真实；适配必须核对 manifest、submission、声明/台账及运行事件，
不能使用 T184 状态中仅代表意向的提交计数；T186 已将实际记录接入该函数。
T186 从全本机记录核验真实自主归属，按共享账号及确切作业身份去重，保留尚未观测到的预留与 UNKNOWN 占用；
证据不明不能按零处理。T186 已接通跨配置目录的共同注册与共同锁，并在共同锁内重新收集、核验记录、快照及选格结果；
现有各配置目录的 submit.lock 不覆盖全本机，不能把先前建议缓存为提交许可。

共用选格参数以现有测试为例：`snapshots` 按入口传入完整 `ag-monitor/1` 数据；
`placements` 每项必须有 study_key、study_id、scheduler_job_name，以及 cluster、attempt_id、job_id（原始或限定号；reserved/unknown 可为空）、state（reserved/unknown/queued/running/finished）、cores、mem_gb，
以及 round_id/run_id/object_id、cell_id、target_node/capacity_node、manifest_sha256、record_sha256。
适配核验 manifest 后，PBS 的 scheduler_job_name 取 pbs_job_name，Slurm 取 attempt_id，再与快照比对。
`study_key` 为必填的 64 位小写 SHA-256；T186 可信适配须按安全校验后的本机绝对 study 目录生成，并持久绑定目录身份。
选择器请求、placements、wakeups、批次 request 与本地去重均使用此 key；study_id 仅作显示，缺 key 不回退到同名标识。
不同 studies_root 的同名 study_id/attempt_id 不合并；物理作业仍按共享账号和确切作业身份去重，矛盾归属拒绝。
纯算法只校验传入 key，不访问路径；真实目录绑定、共同注册和跨配置锁由已合并 T186 适配负责。
同批成员另带首次选择的 config_sha256、selected_at、batch_input_sha256；无自主归属的本地预留仍需计入账号额度。
`wakeups` 每项有 study_key、study_id、round_id、run_id、object_id、started_at；waiting_since 来自该 study 对象等待事件，不能由模型自行填写。
`batch_inputs` 以 evidence.input_sha256 为键，保存首次完整 snapshots、placements、wakeups、request 和 selected_at；
request 包含 study_key、study_id、template、job_class、walltime、round_id、run_id、object_id、waiting_since、parent_cluster。
这些是选择器输入，不是新增授权记录；T186 适配从不可变文件与重放事件构造，并核对选择与 manifest 资源一致。

`select_ladder(..., evaluate_from=None)` 可对已核验原 reservation 评估更优候选；可选字典只接受
`study_key`、`attempt_id`、`record_sha256` 三项，等价读取/共享别名去重后须恰好匹配一条原绑定且哈希一致；冲突或多个物理绑定仍拒绝。
原格子由 T186 的不可变 recommendation 填入 placement，cell、节点、资源和配置身份须一致；不能调用 `exclude_ownership` 删除原记录。
仅这条确切来源豁免“同对象已放置”的快捷拒绝，原占用继续参与全部核数、名额和节点容量检查，其他同对象记录仍按原规则阻断。
候选必须与来源不同 cell 且严格更优，复用 main/small 现有排序；省略参数时原行为和输入哈希不变。
结果带 `evaluation_only=True` 及 `evaluate_from`，仅供评估。T239 使用单独的经核验来源，在标准提交过程中复算排序、单节点容量与新旧叠加后的账号占用。

两份半节点任务通过首次选格的完整输入重放同一算法，确认批次起点满足全部选格条件，再逐次核对当前剩余容量；
只保留一张原始快照不足以证明首次选格合格。已读回的作业不重复计入，
未读回预留仍计入，外来占用可阻止第二份放置。快照须成功、采样间隔有效且不超过三倍间隔，未知资源不作空闲。
逐格核验后，只有排序可能优于最佳合格候选的未知快照才阻止推荐；低优先格失效保留诊断，不阻断已核实的首选。小体系沿用非 queue、入口顺序、已占用节点、格序的排序，未知占用仅按最靠前的可能排序作比较，不作为容量证据。评估原作业自身的当前定位仍须核实。
CPU 和精确内存必须在同一节点满足；全部本人作业、共享入口最小额度、单作业上限和时限限制继续生效。
父 chk 候选仅限父入口，无合规空位时只能在该入口限额内排队。小体系在配置入口顺序内优先使用已有占用且有容量的节点。
主体系仅支持 Gaussian。自主阶梯的具名入口仍使用 Gaussian 计划，CREST/xTB 沿用原自主建议模式。
手动 Multiwfn 可选配置了程序且允许模板的 PBS 入口。

具名 PBS 的 `prepare --node-fraction 1` 绑定整节点的 CPU slots，`1/2` 和 `1/4` 分别绑定一半和四分之一。
内存按档位或手动申请核对。旧档位默认 `1/2`，脚本与 bundle 仍按原字节核验。
选择必须先于 prepare；prepare 后入口、节点与资源不可变，路由建议不授权提交。
`ag nodes` 可列出整节点；`ag clusters` 比例元数据复用 `node_targeting.FRACTIONS`，依次返回 `1/2`、`1/4`、`1`，默认仍为 `1/2`。本单不扩展前端工作。
T185 的开发期待办、v4.8.0 先合并后验证的经过和监督确认，见[该版发布说明](../CHANGELOG.md#v480)。

## 在新 Mac 上重建直连 SSH 配置

当前传输方式是 Mac 通过专用 OpenSSH 配置直连集群。准备本机可用的 `ssh`、`scp`，
以及由本人或管理员提供的连接资料、私钥和经可信渠道核验的服务器主机公钥。
这些资料只保存在本地，不能放进仓库、PR 或可分享的 study 记录。

### 1. 准备专用 OpenSSH 文件

在仓库外创建专用配置文件。下面**所有值都是占位符**，必须先按下表替换；
路径填写本机绝对路径，不使用另一台机器的原路径。

```sshconfig
Host <SSH_ALIAS>
    HostName <REMOTE_HOST_OR_IP>
    Port <SSH_PORT>
    User <REMOTE_USER>
    IdentityFile "<ABS_PRIVATE_KEY_FILE>"
    IdentitiesOnly <YES>
    StrictHostKeyChecking <YES>
    UserKnownHostsFile "<ABS_KNOWN_HOSTS_FILE>"
    BatchMode <YES>
    ConnectTimeout <TIMEOUT_SECONDS>
    ProxyJump <NONE>
    ProxyCommand <NONE>
```

| 字段 | 替换规则 |
| --- | --- |
| `Host` | 本地自选别名，与下文 `ssh.host` 完全一致；使用字母、数字、点、下划线或连字符，以字母或数字开头 |
| `HostName` | 管理员提供的真实集群地址，只填在本地 |
| `Port` | 管理员提供的 SSH 端口 |
| `User` | 实际远程账户名，不从 Mac 账户名推断 |
| `IdentityFile` | 本机私钥文件的绝对路径，不是公钥文件；对应公钥应已获远程账户授权 |
| `IdentitiesOnly` | 将 `<YES>` 替换为 `yes`，限制认证使用配置的身份 |
| `StrictHostKeyChecking` | 将 `<YES>` 替换为 `yes`，拒绝未信任或改变的主机密钥 |
| `UserKnownHostsFile` | 保存已核验服务器公钥的本地文件绝对路径 |
| `BatchMode` | 将 `<YES>` 替换为 `yes`，不在命令中等待密码输入 |
| `ConnectTimeout` | 将 `<TIMEOUT_SECONDS>` 替换为 `15`；`ag` 也会在调用 SSH 时指定此值 |
| `ProxyJump` / `ProxyCommand` | 将 `<NONE>` 替换为 `none`，保持直连，不沿用旧中转链路 |

使用独立文件，避免从旧配置 `Include` 不明的代理或身份设置。`ag` 会使用
`ssh -F <SSH_CONFIG_FILE> <SSH_ALIAS>`，并强制 `BatchMode=yes`、
`StrictHostKeyChecking=yes` 和连接超时 15 秒；不会通过交互式密码或自动接受新主机密钥来补齐配置。

如果私钥有口令，先在本机通过可信的密钥管理方式将它解锁并加入 SSH agent，
使后台 SSH 可用；不要把私钥口令写入配置。

### 2. 建立可信主机记录并设置权限

将可信渠道提供且已核验指纹的服务器公钥写入 `UserKnownHostsFile` 指向的本地文件。
记录必须匹配实际 `HostName` 和端口；非默认端口的 OpenSSH 主机标识形式为
`[<REMOTE_HOST_OR_IP>]:<SSH_PORT>`。仅收集到一个主机公钥不等于已经确认服务器身份。
不要通过关闭主机密钥检查、盲目信任扫描结果或删除旧信任记录来消除报错。

在占位符替换后，为已创建的配置、私钥和主机记录文件设置仅本人可读写权限：

```bash
chmod 600 '<SSH_CONFIG_FILE>' '<ABS_PRIVATE_KEY_FILE>' '<ABS_KNOWN_HOSTS_FILE>'
```

这些是本机文件操作，不需要连接服务器。配置文件及私钥的父目录也应仅允许本人管理。
可以用下面的命令只查看 OpenSSH 的最终配置，不发起连接；输出含私密机器信息，留在本地：

```bash
ssh -G -F '<SSH_CONFIG_FILE>' '<SSH_ALIAS>'
```

检查输出中的地址、账户、端口、身份文件、known-hosts 文件、主机密钥检查和代理设置。

### 3. 在 config.toml 中引用

将 [config.example.toml](config.example.toml) 复制到本机固定入口
`~/.config/ag/config.toml`；若已有配置先检查，不能用样例覆盖。
保留样例的全部节和四个资源档位，然后替换所有占位符。
下面是需要填写的机器相关字段示意，**不是可单独使用的完整配置**：

```toml
[ssh]
config_file = "<SSH_CONFIG_FILE>"
host = "<SSH_ALIAS>"

[remote]
allowed_root = "<ABS_REMOTE_SDL_ROOT>"
ag_root = "<ABS_REMOTE_SDL_ROOT>/ag"

[scheduler]
queue = "<TORQUE_QUEUE>"

[resources]
max_cores = <MAX_CORES_INTEGER>
max_committed_cores = <MAX_COMMITTED_CORES_INTEGER>

[programs.gaussian]
g16root = "<ABS_GAUSSIAN_EXECUTABLE_DIRECTORY>"

[programs.xtb]
root = "<ABS_XTB_CREST_INSTALL_ROOT>"

[local]
python = "<ABS_CHEM_PYTHON_EXECUTABLE>"
studies_root = "<ABS_LOCAL_STUDIES_ROOT_OUTSIDE_GIT>"
```

- `ssh.config_file` 填前一步创建的专用 SSH 文件绝对路径；`ssh.host` 填其中的 `Host`
  别名，不能把 `HostName` 的地址误填为一个未定义的别名。
- `remote.allowed_root` 填已存在的 SDL 根目录；`remote.ag_root` 必须严格等于它加上
  `/ag`，不填末尾斜杠。实际作业目录为 `<ABS_REMOTE_SDL_ROOT>/ag/<STUDY_ID>/<ATTEMPT_ID>`。
  远程路径不能包含空格、父目录组件 `..` 或符号链接，根目录需有访问和写入权限。
- `programs.gaussian.g16root` 的当前含义是**直接包含 `g16` 可执行文件的目录**。
  doctor 检查 `<ABS_GAUSSIAN_EXECUTABLE_DIRECTORY>/g16`，不是再向下一层找程序。
- `programs.xtb.root` 下应有 `bin/xtb`、`bin/crest` 和运行时所需的 `share/xtb`。
- `local.studies_root` 必须在任何 Git checkout 之外；`local.python` 记录所选化学环境的
  解释器。该字段不会自动切换当前 shell 的 Python，运行 `ag` 前仍需激活正确环境。
- `resources.max_cores` 是单作业和各资源档位的核数上限。PBS、Slurm 各入口都显式填写正整数，Gaussian 的每个档位须能放在一个节点上。
  保留 `mini`、`simple`、`general`、`complex` 四档定义。PBS 的 `queue` 填管理员确认可用的队列。
- `resources.max_committed_cores` 限制本人运行加排队的总核数。省略时取本入口的 `max_cores`，显式设置时可填任何不小于 `max_cores` 的整数。例如单作业 48 核的入口可以设总额度 2000 核。
- `resources.max_queued_cores` 可选，单独限制排队核数。配置时须为正整数，规划时宜取总额度以内的值。提交把本次申请同时加入总核数和排队核数核算。
- 核算覆盖该账号的全部作业，包括其他电脑和非 ag 提交的作业。运行核数计入总额度，排队、挂起及适用的本地未观测预留同时计入排队和总额度。确认前检查整批申请，确认后在每个作业提交前复查。`qstat` / `squeue` 无法统计时拒绝提交。
- 多个队列入口使用同一调度器、同一规范化 SSH 配置文件路径及同一登录别名时，共享一次远程作业统计，并合计各入口适用的本地预留。总上限取组内各入口有效总额度的最小值。排队上限取组内显式配置值的最小值，整组均省略时，排队核数仍计入总额度。
- `resources.scheduler_max_running_cores` 可选，记录由调度器管理员实施的同时运行核数上限。`ag route` 用它评估候选，`ag submit` 仅在摘要中展示，运行限额的设置与执行由调度器负责。集群空闲时，排队作业可能同时启动。
- 每次 SSH/scp 调用（含只读重试）追加到配置目录内 `ssh-log/<集群名>-<YYYY-MM>.jsonl`。
  日志只含 UTC 时间、集群名、工具、操作类型、尝试序号、结果、返回码、耗时和错误类别，
  不含连接信息、命令、路径或 stderr 原文。文件权限为 0600，拒绝符号链接；
  写入失败仅警告，不改变原操作或重试规则，不自动删除历史日志。
- `ag monitor` 的 `ag-monitor/1` 输出在 `own` 中增量提供 `cores_running`、
  `cores_queued`、`committed_cap`；`core_cap` 表示单作业上限，`over-cap`
  按 `committed_cap` 判断。旧缓存可以缺少这些增量字段。

### 4. 用 ag doctor 验证

完成本地替换和主机信任准备后，在选定的 Python 环境中运行：

```bash
ag doctor --json
```

这是一次真实的**只读 SSH 环境检查**，会读取身份和作业清单、查询 `qstat -Q`、
检查允许根目录的访问/写权限及非符号链接条件，并检查 Gaussian、xTB、CREST 文件是否可执行。
它不会创建远程探测文件、提交作业、运行计算程序或清理服务器。

通过时退出码为 0，JSON 中 `ok`、`ssh`、`identity`、`scheduler`、`allowed_root`
为 `true`，并列出 `programs`、`occupied_cores`、`max_cores`、`max_committed_cores` 和 `inventory_seconds`。
`occupied_cores` 用于展示当前用户作业占用；提交时仍会重新核算容量。

doctor 通过只说明上述环境检查通过；它不验证科学方法、真实计算成功或研究完成，
也不替代提交授权核对或手动取消的人工对话框。可执行文件检查不会启动程序验证版本或运行依赖。

配置校验不通过时通常返回 1，SSH 或远程检查错误通常返回 2。
遇到错误，先保留脱敏信息，交由人核对相应配置或环境；不要运行提交来“试连接”。
当前只读传输对 SSH 连接失败/超时最多间隔 15 秒重试一次；这不允许重提作业，
真实环境意外仍须按 [AGENTS.md](../AGENTS.md) 停下来报告。

## UNKNOWN 只读恢复：status

已启用的自主轮次中，T237 的派发不确定仅冻结对应对象。后续 wake 用 `ag autonomy reconcile-unknown` 核查原账号与远端目录。命令返回 `tracking`、`reconciled_absent` 或 `unknown_pending_reconcile`。核清后仅可准备新 Attempt，原来的输入、声明和消费保留。详见[自主运行卡](../skills-next/auto-g16-study/references/autonomous-run.md)。

PBS 的入口配置 `incomplete_observe_interval_sec` 接受至少 10 的整数，默认 15 秒。缺退出回执时，`fetch --incomplete` 要求两次非活动观察的全部声明输出大小及 mtime 一致。Gaussian 终止尾标可将间隔缩至 10 秒。

`ag status` 按唯一作业名查不到记录时，可使用同 Attempt 目录的 `ag-start.json`
晚到绑定合法作业号，再进入原状态判断。恢复核对冻结输入/脚本、入口和远程目录、
原 claim/授权及已有绑定，并通过原固定接口逐项核对远端冻结输入的大小/哈希；精确调度记录如有矛盾就拒绝。
这是当前远端字节核对，不替代历史上传回执。无作业也无开始回执仍保持 UNKNOWN，
等负责人按原 `resolve-attempt` 处理；不重传、不重提，也不使用 Torque 不支持的 `qstat -x`。

这项证据标为 `frozen-submission+ag-start.json`：回执只含时间和号码，账号、作业名和入口
依据冻结来源及当前身份核验，自主另核原 reservation 账号，不冒充独立历史调度记录。
已绑定 Slurm 作业暂时不见于 squeue/sacct 时保留原状态并标未观测，不因缺观测新建 UNKNOWN。

## 运行中日志快照：snapshot

`ag snapshot <ATTEMPT_ID> [--study <study>] [--max-bytes 20000000] [--json]`
只读复制已提交、有绑定作业号且尚未取回的 Attempt 的主程序日志。Gaussian 的日志名
由输入 stem 决定，xTB 为 `xtb.out`、CREST 为 `crest.out`，均取模板声明的第一项输出；
不接受远程路径。已取回（含不完整取回）的 Attempt 请直接看 `outputs/`。

每次独占创建 `<Attempt>/snapshots/<UTC时间戳>/`，包含原始日志字节和 `snapshot.json`：
读取时间、读取前远程大小/mtime、实际字节数、截断标记、本地 SHA-256、作业号及最近
本地状态。默认最多 20,000,000 字节；超过上限只保留读取前文件末尾的指定字节数。
读取使用 Linux `/proc/self/fd`、GNU `stat`/`tail`/`head` 和 `base64`，无远程临时文件；
拒绝链接、非普通文件、文件替换和短读。正在写入的日志不是原子文件系统快照。

Gaussian 摘要列出片段中的 SCF 次数/末次能量、Step number 记录数/末次步号、末次
四项收敛表原文、末次正常/错误终止标记及是否看见 Freq 输出标记。截断后仅统计片段，
丢弃开头可能不完整的一行；未见标记不代表相应阶段未开始。xTB/CREST 只保存主日志。
**运行中快照，不是结果，不能用于签字或分析。** 快照不写 `outputs/`，不更新状态、
journal、取回标记或 facts；不主动调用 `ag status`。后续 fetch/facts/证据清单不消费
这些快照。SSH 经现有 transport 记录到脱敏 ssh-log，操作类别为 `output_observation`。

## 取回输出：fetch

一次可运行 `ag fetch <ATTEMPT_ID> [<ATTEMPT_ID> ...] --json`，附加选项对本批各项生效。
单项继续返回一个对象，多项按输入顺序返回列表。失败项含 `attempt_id`、`error` 和 `cli_exit_code`，其余项继续取回。
每项在下载前后分别批查声明文件。取回时逐文件核对 SHA-256，下载暂存内容通过校验后才独占发布。

`ag fetch <ATTEMPT_ID> --json` 成功后自动在本地调用 `build_facts(refresh=False)`，
`--incomplete` 成功后也会解析，并保留不完整结果标记及原状态。新增的 `facts` 字段报告
`written`（首次写入）、`unchanged`（已有内容相同）、`conflict`（差异拒绝写入）、
`failed`（解析异常）或 `skipped`。可用 `--no-facts` 跳过；`--add-missing` 始终跳过，
缺少化学依赖也跳过，reason 分别为 `no-facts`、`add-missing`、`dependency-unavailable`。
每次成功取回后向 study journal 追加 `action=facts`、`result=auto`、`detail=facts` 记录，
包括跳过结果；补取原有记录不变。失败摘要仅保留首行、至多 300 字，study 内路径相对化，
其他绝对路径截去。冲突或解析失败会在 stderr 提示，但不回滚取回、不改变状态，退出码仍为 0。
已有 facts 内容相同时保留原字节和修改时间；不同时绝不自动覆盖。请人工核对差异后才使用
`ag facts <ATTEMPT_ID> --refresh`。journal 写入失败也只提示，请保留 JSON 输出以供核对。

补取时用 `ag fetch '<ATTEMPT_ID>' --add-missing --json`。仅适用于已取回的 Attempt，
会核对所有声明输出与已有本地文件，只独占写入缺失项并单独记录。已有 facts 不随补取刷新。

显式的 `--incomplete` 只下载确认存在且可读的声明输出，逐文件核对大小与 SHA-256，并记录确认缺失项。
PBS 与 Slurm 的结束证据、取消后取回和异常分支见[状态速查](../docs/DEVELOPING.md#状态速查)。
保留原 Attempt 状态及独立取回记录。不完整结果禁止进入 thermo/profile，读取父 checkpoint 的可行性须单独审阅。
下载按无进展阈值停止，基础值 60 秒，可随入口 SSH 连接超时顺延，另有 24 小时硬上限。超时后保留暂存内容。

## 严格 Gaussian 输入的坐标写法

`ag prepare --template gaussian` 要求每个显式分子结构的 x、y、z 坐标写成实数，包括 QST2 和 QST3 的每一组。
例如，原子序数为 8 的氧原子可以写成 `8 0.0 -1.0 +2.0`。也可使用 `.5`、`1.`、`1e-3` 或 `+2E0`。
裸整数坐标会在分配 Attempt 编号前报错，提示源文件行号、坐标轴和保留数值的改写示例。荷电、多重度、原子序数和扫描索引仍使用整数。

旧 Attempt 若尚未创建永久提交声明，手动和自主提交都会先复核其冻结输入。有裸整数时，会在确认和访问集群前报告冻结文件中的行号。请在源文件副本中修正坐标，再用 `ag prepare` 创建新的 Attempt。已声明的历史包仍可按原字节核对、恢复回执及读取旧结果。

## 严格校验 GaussView 连接表

普通单段 Gaussian 输入的 route 声明 `Geom=Connectivity` 时，在显式 Cartesian 坐标后留一空行，
再按坐标顺序从 1 到原子总数逐行列出连接。每行先写原子编号，后面可写多对“邻居编号 键级”。
邻居编号须落在坐标范围内，键级须为有限数值。仅含本原子编号的行也有效，包括孤立原子。
例如，水分子按 O、H、H 排列时可写为：

```text
1 2 1.0 3 1.0
2
3
```

严格模式可以在连接表后隔一空行接原有非 TS 的 `Opt=ModRedundant` 段，沿用原扫描与冻结坐标判据。
连接表须显式声明，声明后缺表即拒绝。QST 多结构、checkpoint 几何、通用基组段和 Link1 超出这条严格路径的范围。
已写齐资源的输入按原字节冻结。表的校验仅覆盖行序、编号和键级的数值语法，化学成键仍需审阅。
旧版严格输入可能已声明连接表却缺表。若 Attempt 已有永久提交声明，
迟到回执等只读核对按当时支持的输入格式复核，仍须核对原冻结字节、脚本及科学摘要。
仍待提交的旧包在提交前按当前语法复验，缺表即拒绝。

## 严格 Gaussian 输入读取父力常数

在默认的单段 Gaussian 输入中，Opt 或 IRC 使用 `ReadFC`、`RCFC` 或
`ReadCartesianFC` 时，prepare 须声明父 Attempt、关系和父输入的确切 chk 文件名，
例如 `--parent <父Attempt> --relation opt_from --parent-chk <父Attempt>:water.chk`。
子输入写 `%oldchk=parent.chk` 并另写 `%chk=child.chk`。只指定输出 chk 或只记录父子关系时，
prepare 会在分配 Attempt 编号前拒绝。

父子须属于同一 study、同一集群。请从父作业的 `final_input.xyz` 取坐标；
已有 NoSymm 规则也允许使用 `final.xyz`。prepare 和新提交前均按原子顺序和输入取向
逐行比较，每个原子的距离上限为 0.0001 Å。历史记录可继续复核，旧的 prepared Attempt
发起提交时也须通过来源和取向检查。chk 内是否存有目标 Hessian、其方法是否适合本步，仍需科学审阅。

## 显式放宽 Gaussian 输入

`ag prepare --template gaussian --relaxed-input` 选择受控放宽校验；默认仍使用原严格校验，
旧 manifest 和 bundle 不补字段、不改字节。`gaussian-cp`、xTB、CREST 和 Multiwfn
不接受此选项。`--method-basis` 仍必填；输入被接受不代表方法、输出解析或 profile 已支持。

```sh
ag prepare --study '<STUDY>' --template gaussian --input '<INPUT.gjf>' \
  --relaxed-input --include-file '<BASIS.inc>' \
  --tier '<TIER>' --walltime '00:30:00' --label relaxed \
  --method-basis '兜底方法：非研究小分子语法验证；科学方法未核验'
```

`--include-file` 可重复，只收集明确提供的普通文件；Gaussian `@basename` 引用只能指向
这些文件。主文件和附件均按最终字节核验、保存并绑定输入包哈希，源文件不改；不会按引用
隐式读取任意路径。缺失附件、链接、越界文件名、引用环和危险指令会在分配 Attempt 前拒绝。
所有 Link1 段均核对资源、文件引用和外部程序调用；放宽不允许覆盖脚本、清单或只读父 chk。
每一段都必须显式写 `%nprocshared` 和 `%mem`；核数匹配档位，内存不超过档位的 85%。
此路径不继承或自动补齐缺失资源。
当前只接受主输入直接引用附件的单层 include，附件内再次出现 include 即拒绝；
最多 32 个附件、32 个 Link1 段，冻结输入总字节数和展开后的文本各不超过 1 MiB。
附件仅接受数据片段，不接受 Link0、route 或 Link1；每个打包附件都必须被引用。

支持的受控范围包括 Gen/GenECP、SCRF=Read、NBO 附加段、TS 与 ModRedundant、Link1、
Geom=Check/AllCheck，以及原扫描白名单之外的坐标数、步数、通配符、笛卡尔冻结、Units 和
多种附加段。Checkpoint 几何只能引用本 Attempt 前段已声明的来源，或通过现有
`--parent` / `--relation` / `--parent-chk` 机制绑定父 chk；缺失几何、电荷或多重度保持未知，
不会补造。无法确认安全的文件读取、写入或语法组合仍拒绝。
SCRF 读入段限数值 `eps`/`epsinf`，NBO 限已列入白名单的分析标志，Gen/GenECP 和
ModRedundant 附加段接受受限的数据语法。GaussView 格式的 `Geom=Connectivity` 仅在显式坐标
提供原子数时接受；首个附加块须按顺序逐原子列行，索引为整数、键级为有限数值。
Check/AllCheck 与 Connectivity 的组合拒绝；连接表之后沿用既有尾段数据语法，不声称 Gen/
ModRedundant 等完整科学分段顺序已验证。不接受任意文件读写、External、IOp 或外部 NBO 程序。
本轮只开放 `Opt=ReadFC`、`RCFC` 两个选项，`ReadCartesianFC` 别名仍拒绝；
已开放选项要求可追溯的同 Attempt 前段或专用父 chk 来源。
放宽路径只证明来源、文件归属和冻结字节，不声称父文件确有适用的 Hessian，也不验收力常数的
方法、原子映射或坐标取向；既有严格路径的父力常数取向核验保持不变。
放宽语法还接受 Opt 的 `GEDIIS`、`NoTrust`，SCF 的 `NoIncFock`、`NoDIIS`，
IRC 的 `GS2`、`CalcAll`，Freq 的 `HPModes`、`SaveNormalModes`；接受选项不代表科学方案已核验。
Units、色散及 Stable/Polar/Symmetry 不再按科学选项值白名单筛选，方法仍标为未核验；普通 basename 中间的连续点不视为父目录组件。
已知读取与资源边界仍保留：Stable/Polar 的 Restart、Polar 的 Raman/ROA（读取旧力常数）、
DCSHG/Gamma（隐含频率读入）及 WorkerPerturbations（Linda 工作进程分配）均拒绝，包括这些选项的前缀缩写。
这不拒绝普通 Freq=Raman；其余路径、命令、每段资源和 checkpoint 来源检查不变。
现有父 chk 机制只接受单程序输入的父 Attempt；放宽包带有校验 sidecar，当前不能作为父来源。

不可变 manifest 中的唯一放宽标记为 `input_validation`。显式放宽普通 SP 输入的最小合成示例为：

```json
{"input_validation":{"mode":"relaxed","skipped_checks":["scientific_method"],"method_verified":false}}
```

使用 Gen、Link1 等语法时，校验器按实际输入增加对应跳过项。包内 `input-validation.json` 同时绑定该标记、
主输入名称和附件记录，随输入包哈希冻结；篡改标记、清单、附件或主输入会使提交前复核失败。

准备和提交摘要逐段列出完整 route、几何来源及资源，明确标注“方法未核验”和跳过的检查，
并展示冻结主输入、附件全文及全部输入哈希。`scan-peak` 拒绝放宽来源，即使 route 恰好可由旧解析器识别。
thermo/profile/facts 的科学接受条件没有扩大，解析成功也不会消除放宽标记。
手动 `--policy` 需要规则显式允许放宽输入。一次性批准按冻结输入包核验，要求人工点击的真实验证仍须负责人逐次确认。
T186 放宽接口已接入开发代码：计划与有效规则均须允许放宽，逐段保留收敛下限、字节核验及未核验标记。
Stable 的 relaxed 语法保持现状；自主 policy 原有的 Stable 拒绝不因本次扩展而解除。
接口接入不启用自主运行；最终组合验证、敏感审阅、非研究试点和负责人显式启用仍须完成，
不能只凭 `allow_relaxed` 字段获得权限。
合并前非研究验证矩阵见 [T188](../docs/redesign-tasks/T188-relaxed-gaussian-input.md)。

### 具名 PBS 节点与放宽输入的提交授权

以下手动规则适用于已配置节点定向的 PBS 入口。示例假设 `compute-a` 有 16 个槽位，
半节点对应的档位为 8 核、16 GB。请用负责人批准的实际节点、study 和额度填写。

```toml
[approval.policies.water-node]
studies = ["water-validation"]
templates = ["gaussian"]
clusters = ["default"]
max_cores_per_job = 8
max_walltime = "00:30:00"
quote = "<负责人对该范围的授权原话>"
set_at = "<含时区的 ISO 时间>"
allowed_nodes = { default = ["compute-a"] }
allow_relaxed = true
```

用 `ag submit ATTEMPT_ID --policy water-node` 提交已准备的 Attempt。每个入口单独核对节点名。
非空名单要求 Attempt 绑定其中一个节点，省略名单或留空只允许无定向提交。
放宽输入另须 `allow_relaxed = true`。省略此字段或设为 `false` 均拒绝放宽输入。
节点准入、档位、账号额度与输入哈希仍逐项核验。成功回执写入 `authorization.method=policy`、
`policy_name` 和 `rule_sha256`。脚本应显式指定规则名，可加 `--json` 读取拒绝原因
`error` 和退出码 `exit_code`（策略不匹配为 1）。
普通手动提交省略批准参数时显示 Mac 确认对话框。

自主规则在 `approval.autonomous_policies.water-round` 中设 `allow_relaxed = true`，
在其 `clusters.default` 表中设 `nodes = ["compute-a"]`，并在本轮已确认计划中放行相应范围。
调用方使用 `--autonomous-policy water-round` 并传入本轮的 `--run`、`--token`、
`--plan-sha256`、`--object-id` 和 `--job-class`。回执保留 `authorization.method=autonomy-policy`、
`plan_sha256` 与 `ownership_sha256`，供归属核验和 UNKNOWN 恢复使用。完整规则见
[自主策略配置示例](config.clusters.example.toml)。

## 弛豫扫描与 TS 初猜

默认严格校验下，Gaussian 的 Cartesian 输入后可使用 `Opt=ModRedundant` 扫描段，B/A/D 为键长、
键角、二面角，F 冻结行照旧；不得与 TS/QST 混用。一条 S 行保持原有 1–50 步、
摘要、facts 和 `scan-peak` 行为；xTB `$scan` 继续只允许一行（1–100 点）。
一维行为不变的唯一例外：Gaussian 一维、二维 S 行的步长都必须含小数点，
例如 `5.0`、`-5.0`、`.5`、`0.04`；整数写法 `5` 在准备时拒绝并提示改为 `5.0`。
这是提前拦截真实验证中 Gaussian L101 已会拒绝的输入，不自动改写输入字节。
Gaussian 两条 S 行表示二维网格：每维 1–20 步，包含起点，
`(n1+1)×(n2+1)` 不超过 144 点。两坐标不能共用全部原子（包括反向和重排）。
准备摘要分别显示两维起点、步数、步长、终点、单位和总点数；每点都是一次约束优化。
两维扫描的耗时约为把一个一维扫描重复另一维点数次，需相应估算 walltime。

`manifest.json` 的 `science.scan` 一维格式不变；二维格式如下（坐标顺序与 S 行一致）：

| 字段 | 含义 |
| --- | --- |
| `dimensions` | 固定为 `2`。 |
| `coordinates` | 两个定义；每个含 `coordinate`、`start`、`steps`、`step_size`、`end`。 |
| `coordinates[k].coordinate` | `kind`（B/A/D）、`atoms`（1-based 原子编号）、`elements`、`unit`（angstrom/degree）。 |
| `expected_points` | 两维各自 `steps + 1` 的乘积。 |

取回后 `ag facts <attempt>` 的 `scan` 保留这些定义并新增：

| 字段 | 含义 |
| --- | --- |
| `points` | `(n1+1)×(n2+1)` 的嵌套数组；`points[i-1][j-1]` 为网格点 `[i,j]`，缺失为 `null`，不插值。 |
| 每个非空点 | `point: [i,j]`（1-based）、`target_values`、`coordinate_values`（两维实测值）、`energy_hartree`、`converged`、`geometry_frame`（1-based XYZ 帧号）。 |
| `energy_kind` | Gaussian 为 `scf`；未报告能量为 `null`。 |
| `saddle_candidates` | 候选网格编号列表，如 `[[2,2]]`；仅作初猜提示，不是 TS 判定。 |
| `geometries`、`geometries_sha256` | `scan_points.xyz` 及其 SHA-256；无几何时前者为 `null`，后者不出现。 |

只将有 `Optimization completed/stopped` 证据的二维点定位；未结束的最后一次优化
不作为完成点，其格子保持 `null`。已完成优化但取不到几何的点则无法定位，
会保守地使整个扫描报错，不作为未完成点填入 `null`。
按各点几何实测两个坐标，各自唯一对到最近目标，
偏差必须严格小于半步长；半步边界按坐标的十位小数精度保守拒绝。
二面角以 360° 周期比较，因此跨 ±180° 可定位；周期别名无法唯一定位则拒绝。
无几何、无法匹配、重复占格或点数超出声明都使整个扫描报错。
网格编号不依赖 Gaussian 遍历顺序；XYZ 帧保留输出顺序，以 `geometry_frame` 关联。

鞍点提示要求内部点自身及上下左右四点都有能量且收敛，沿一个方向严格极大、
另一方向严格极小；边界和有缺失/未收敛邻点的点不列出。

```bash
ag scan-peak <attempt> --point 2,2 --out <new-seed.xyz> --json
```

二维必须人工指定候选，未指定或指定非候选均拒绝并列出全部候选；一维仍默认导出
最高严格局部峰，可用 `--point <序号>` 选择其他局部峰。导出仍为 XYZ，报告仍包含
`peak`、`relative_energy_reference`、`neighbors_before/after`、`warnings`、`jumps`、
`warning_thresholds`、`note`、`out`；二维另注明 `dimensions: 2`，使用 `coordinates` 和
`saddle_candidates` 替代一维的 `coordinate` 和 `local_maxima`。候选含相对能，
以全部已收敛点最低能为零（kcal/mol）；before/after 分别为两维负/正方向的紧邻点。
跳变检查沿网格边进行。已有输出拒绝覆盖，XYZ 哈希须与 facts 相符。
完整科学判据见 [TS 卡片](../skills-next/auto-g16-recipes/cards/ts.md)：初猜仍需 TS 优化、
频率方向审阅和双向 IRC。

### 一维扫描诊断与草稿

先用 `ag scan-path` 审阅相邻点的键变化、接触、二面角及能量跳变，再用 `ag scan-peak`
选择合格局部峰。`--expect-bond` 可重复声明发生变化的成键对，B 扫描的指定原子对会自动纳入。
`--gaussian-ts` 与 `--route` 可同时导出几何和输入草稿。输出路径和候选 ID 须各自为新值。
`--dry-run` 仅预览候选登记，仍会写出几何或草稿。对接下来的 TS 优化与科学判据见
[初猜卡片及示例](../skills-next/auto-g16-recipes/cards/ts-guess.md)、
[草稿校验参数](../docs/redesign-tasks/T133-scan-peak-ts-input.md)与
[连续性阈值和字段](../docs/redesign-tasks/T136-scan-path.md)。

### QST2 端点映射与输入草稿

```bash
ag qst-endpoints '<STUDY_DIR>' --reactant '<REACTANT_ATTEMPT>' \
  --product '<PRODUCT_ATTEMPT>' --mapping '<MAPPING_JSON>' \
  --route '# <METHOD>/<BASIS> Opt=(QST2,CalcFC)' --out '<NEW_QST2_GJF>' --json
```

输入为同一 study 下已取回且优化已收敛的两端 Attempt。电荷与多重度须一致，已知虚频数须为零，
未知时提示审阅。提供完整的一一对应映射，例如 `{"product_to_reactant": [[1, 3], [2, 1], [3, 2]]}`，
每对为从 1 开始的“产物原编号、反应物原编号”。工具按映射重排产物，仅旋转和平移。
若对称等价映射的 RMSD 改善超过 0.01 Å，默认拒绝；人工审阅后可用 `--keep-mapping --reason` 记录保留理由。
该容差只用于报告比较。草稿写入新文件，资源在另一次 prepare 时确定。
旋转后的新取向不得用于读取旧 checkpoint 的 Cartesian 力常数。
[端点选择、对齐选项与登记](../docs/redesign-tasks/T134-endpoint-qst2.md#要做的)

### G0 候选诊断

`ag g0` 读取已登记的候选几何，提供完整性、距离、立体与振动模式的本地报告。
单候选可用 Gaussian 频率或显式指定受支持的本地 xTB Hessian 导入结果。
排序和模式投影用于候选审阅，TS/Freq 与双向 IRC 仍按卡片验证。
[窗口、模式和可选登记](../docs/g0.md) · [xTB Hessian 导入](../docs/research/xtb-hessian-import.md#8-t176-本地导入接口)

## 本地审阅与旧 Attempt

`ag review init <ATTEMPT_ID> --json` 从准备时保存的卡片生成审阅骨架，
`ag review check <ATTEMPT_ID> --json` 检查判据、依据、结论和 facts 新鲜度。
两者只需要配置中的 `local.studies_root`；多集群配置里无关的 SSH 或程序环境字段
不会阻止本地审阅，远程操作仍使用完整配置校验。

旧 manifest 没有卡片记录时，可以明确补指定：

```bash
ag review init <ATTEMPT_ID> --card opt-freq --json
ag review check <ATTEMPT_ID> --json
```

生成的 `review.md` 会注明“卡片为审阅时补指定，非准备时记录”，保存当时的 Skills
完整提交号、dirty 标记和卡片内容。后续 check 使用保存的内容，不随当前卡片更新而改变。
manifest 保持原样；准备时已有卡片的 Attempt 不接受替换，已有 review.md 也不会被覆盖。
完整性检查通过不表示科学审阅通过或 study 完成。

## 签字证据清单：review manifest

```bash
ag review manifest --study '<STUDY_DIR>' --json
# 签字人逐条核对 unresolved_references 后：
ag review manifest --study '<STUDY_DIR>' --accept-unresolved --json
```

也支持位置参数 `ag review manifest '<STUDY_DIR>'`。命令无需配置或网络，
独占创建 `analyses/review-manifest-<UTC时间>.json`，记录 study.md、全部 facts.json/review.md
及递归引用的 analyses 文件的大小和 SHA-256；已有清单、签字及证据不改写。
生成清单不是科学签字，签字仍须绑定清单路径及返回的 SHA-256。

Markdown/文本中的显式 `analyses/` 前缀保留 T62 的 study 根目录语义。其余文本
和普通 JSON 引用先按源文件目录解析，非绝对且不以 `./`、`../` 开头
的路径允许回退到 study 根目录；两处存在且不是同一文件时拒绝，根目录回退记录
`resolved_from: study_root`。目录引用展开成员，记录 `expanded_from`。
普通 JSON 描述文字不推断成文件；远程 URL 不下载。

引用分成以下四类，按每次出现的位置记录，不按目标去重：

| 类别 | 处理 |
| --- | --- |
| `missing` | 无法解析的路径；裸文件名在源目录和根目录都找不到、但 analyses 任意位置有同名文件时也属此类，不猜测选择该文件。 |
| `escapes_study` | 字面规范化后越出 study；不访问外部目标，也不检查外部路径的符号链接。 |
| `outside_analyses` | study 内存在但在 analyses 外的显式引用，不新增收录；保存在信息性 `referenced_outside_analyses` 列表。 |
| `unqualified_name` | 不含 `/` 的裸名，源目录、根目录都找不到且 analyses 下无同名文件；不收录，保存在信息性 `unqualified_names` 列表。 |

前两类进入 `unresolved_references`，包含相对源文件 `source`、行号或 JSON 字段
`location`、原文 `value`（绝对路径替换成 `<absolute path>`）和 `reason`。
列表非空时终端逐条列出，退出码 **4**，不写清单；核对后显式加 `--accept-unresolved`
才写入，并保存完整列表、`unresolved_accepted: true`、UTC 确认时间
`unresolved_accepted_at`。每次重新运行重新收集，不沿用上次确认。
信息性条目无需确认，不改变退出码；终端每类只显示条数（JSON 中为
`outside_analyses_count` / `unqualified_name_count`），详情保存在清单中。

study 内符号链接、歧义、非法显式路径、空分析目录、收集期间证据哈希变化仍是硬错误，
不能用接受参数绕过。JSON 的 `thermo`、`frozen_evidence` 保留原解析基准，
缺失或越界仍硬拒绝，不获得普通 JSON 回退或裸名豁免。
已签 `ag-review-manifest/1` 只哈希、不展开；schema 名保持不变。
没有上述新分类条目时清单格式不变。

## 本地自主运行记录：autonomy

`ag autonomy` 在已有 study 的 `autonomy/` 内保存计划、运行租约和日志，
计划和租约操作只加载本地配置。改投和 UNKNOWN 核清按各自用途加载完整配置。`scientific-review` 另在原 Attempt
保存待人确认的来源记录，不改 facts、签字或 `study.md`。T186 已接入开发中的
自主 prepare/submit 和已结束失败的有界补救。手动取消来源须先由负责人显式解除。计划确认和资格检查本身不能启用
自主计算。所有子命令默认输出 JSON，接受 `--json`。

组合 T185 后，可在创建计划前读取当前本地路由配置身份：

```sh
ag route --config-identity --json
```

返回的 `routing_sha256` 用于计划 `submission_policy.routing_sha256` 和自主规则的
同名字段。该入口不要求已有 study、计划、规则或租约，只读本地配置，不查询集群、
不创建登记或监控文件，也不赋予动作资格；只能与 `--json` 搭配，不能混用路由选择参数。
未组合 T185 的同一身份算法时明确拒绝，不改用原始 TOML 文件哈希。

再准备计划正文 JSON，依次执行；尖括号内容须替换为实际值：

```sh
ag autonomy init --study '<STUDY>'
ag autonomy plan --study '<STUDY>' --input '<PLAN_JSON>'
ag autonomy confirm --study '<STUDY>' --plan '<PLAN_ID>' --sha256 '<PLAN_SHA256>' --quote '<负责人确认计划的逐字原话>'
ag autonomy begin --study '<STUDY>' --plan '<PLAN_ID>' --quote '<负责人明确开始新授权轮次的逐字原话>'
ag autonomy start --study '<STUDY>' --plan '<PLAN_ID>' --owner '<SESSION_ID>'
ag autonomy status --study '<STUDY>'
```

`plan` 返回新 `plan_id`、完整计划和 SHA-256，创建不会自动确认。
`confirm` 核对原计划字节、哈希、版本和有效期后追加原话；CLI 不能验证说话者身份，
会话须核对负责人确已确认。已有计划文件从创建起即不覆盖；修改计划须先结束当前唤醒运行，
再创建、审阅和确认新计划，旧确认不转移。

计划、授权轮次和一次唤醒运行分别记录：`begin` 只在 `phase: ended` 时接受明确原话，
核验已确认且仍有效、版本一致的计划后创建新的 `current_round`，历史保留在 `rounds`。
`begin` 输出的 `state.current_round` 是本轮 ID，结束时须用它明确指定目标轮次。
`start` 只在该轮 `running` / `paused` 时取得一次运行租约，不另开授权轮次。
同轮可以有多次唤醒；唤醒间采用新确认的修订计划也保留本轮已用计数。
`begin` 保留之前的暂停标志；新轮若处于 `paused`，取得唤醒租约后仍须显式 `resume`，新预算不自动撤销暂停。

`<PLAN_JSON>` 只含下列字段；版本和创建时间由命令从实际运行环境取得，不能由输入替换：

| 字段 | 值与含义 |
| --- | --- |
| `goal` | 非空目标文本 |
| `comparison_groups` | 非空字符串列表，列出比较组 |
| `method_policy` | 非空方法口径文本 |
| `mechanism_scope` | 非空机理范围文本 |
| `system_rules` | 只含 `main`、`small` 的对象，两项均为非空判定规则文本 |
| `estimated_hours` | 正的有限数，耗时预估（小时） |
| `attempt_limit` | 正整数，本轮实际提交次数上限；旧本地意图预检也复用此值，实际 prepare 不消费次数 |
| `valid_until` | 晚于创建时间的 Unix 时间戳（UTC 秒） |
| `submission_policy` | 可选的结构化提交边界；实际自主提交必需，具体字段见下述开发手册 |

保存的 `versions` 包含 `ag_version`、完整 `git_commit`、`dirty` 和实际安装的
`rdkit`、`goodvibes` 版本。创建计划要求 ag 源码检出干净、提交可核验且两项依赖版本可读，
避免同一提交号下不同未提交源码沿用旧计划。确认、开始及动作检查核对当前版本与计划一致；
版本改变须创建并重新确认计划，不硬编码历史依赖版本。

`start` 返回本次唤醒的 `run_id` 和 `token`，持有者后续命令须同时提供。令牌只在开始结果中返回，
状态查询不公开令牌哈希。单次运行从开始起严格少于 60 分钟；到 60 分钟时旧持有者不能再写入或通过动作检查，
租约仍保留至 90 分钟，不能借恢复或续期延长本次唤醒。正常结束应在 60 分钟内执行 `finish`。
`finish` 仅关闭本次唤醒和租约，授权轮次继续保持 `running` / `paused`；`end` 才明确结束整个授权轮次。

```sh
ag autonomy check --study '<STUDY>' --run '<RUN_ID>' --token '<TOKEN>' --sha256 '<PLAN_SHA256>' --for-action prepare
ag autonomy update --study '<STUDY>' --run '<RUN_ID>' --token '<TOKEN>' --input '<UPDATE_JSON>'
ag autonomy pause --study '<STUDY>' --reason '<暂停原因>'
ag autonomy resume --study '<STUDY>' --run '<RUN_ID>' --token '<TOKEN>' --reason '<明确恢复原因>'
ag autonomy finish --study '<STUDY>' --run '<RUN_ID>' --token '<TOKEN>' --reason '<本次唤醒结束原因>'
```

`<UPDATE_JSON>` 只含 `summary`（字符串）、`pending`（非空决定事项的字符串列表，可为空列表）、
`objects`（对象 ID 到动态内容的映射）。它不接受计划、租约、计数等生命周期字段。
`pause` 无需持有者令牌，只等待短文件事务；发布后检查拒绝新的准备、提交、补救、取消和改投动作。
暂停时当前持有者仅可检查 `observe`、`fetch`、`organize` 并整理记录或结束，仍受原期限、计划及版本核验约束。
`finish`、租约恢复和接管不会清除本轮暂停，必须由当前持有者显式 `resume` 才能恢复；无回复或超时不视为恢复。

同一授权轮次中的两次唤醒和显式结束示例：

```sh
ag autonomy start --study '<STUDY>' --plan '<PLAN_ID>' --owner '<FIRST_SESSION>'
ag autonomy finish --study '<STUDY>' --run '<FIRST_RUN>' --token '<FIRST_TOKEN>' --reason '<第一次唤醒完成>'
ag autonomy start --study '<STUDY>' --plan '<PLAN_ID>' --owner '<SECOND_SESSION>'
ag autonomy finish --study '<STUDY>' --run '<SECOND_RUN>' --token '<SECOND_TOKEN>' --reason '<第二次唤醒完成>'
ag autonomy end --study '<STUDY>' --round '<ROUND_ID>' --reason '<明确结束授权轮次>'
# 此时再次 start 会被拒绝，必须先显式 begin 新轮次。
ag autonomy start --study '<STUDY>' --plan '<PLAN_ID>' --owner '<LATER_SESSION>'
```

每次 `end` 都须提供 `--round '<ROUND_ID>'`；命令在锁内核对当前轮次并写入日志，避免迟到的结束请求关闭较新的轮次。
如果该轮仍有当前租约，还须提供 `--run '<RUN_ID>' --token '<TOKEN>'` 并通过持有者期限核验；
无租约时可直接显式 `end --round '<ROUND_ID>' --reason '<原因>'`。新轮次须重新 `begin --plan --quote`，不会由定时唤醒自行产生。

90 分钟到期后，可显式接管仍有效的计划；日志记录被接管租约与原因，新运行生成新令牌，旧持有者不能写入、恢复或结束新运行：

```sh
ag autonomy start --study '<STUDY>' --plan '<PLAN_ID>' --owner '<NEW_SESSION_ID>' --takeover-reason '<接管原因>'
ag autonomy recover --study '<STUDY>' --reason '<关闭过期租约并保留记录的原因>'
```

上面两条是不同处理方式。无令牌的 `recover` 可在 90 分钟到期后记录并关闭旧租约，
即使旧计划已经过期，也可随后创建新计划；它只关闭唤醒，保留授权轮次状态与计数，不会开始运行或清除暂停。
提前清租须先暂停，然后执行 `ag autonomy recover --study '<STUDY>' --early --reason '<原因>'`。
如果 `start` 使用了 `--holder-pid`，提前清租必须由记录该 PID 的本机证实原进程已退出。
旧租约没有 PID 时，还须传 `--confirm-process-stopped`。清租后保持暂停，并提示用只读 `ag status` 核清在途和 UNKNOWN Attempt。
提前清租记录 `early-recovered`。当前或最近一次唤醒的 `finish` 被拒时最多记录一次 `finish_rejected`。

计数只追加本地意图，按请求、对象、失败类别、授权轮次和唤醒运行追溯：

```sh
ag autonomy count --study '<STUDY>' --run '<RUN_ID>' --token '<TOKEN>' --kind remedy --request-id '<REQUEST_ID>' --object-id '<OBJECT_ID>' --failure-class '<FAILURE_CLASS>' --evidence '<本地意图依据>'
```

`kind` 为 `attempt`、`remedy`、`cancel` 或 `reroute`。同一请求 ID 在同次唤醒以相同内容重试仅返回确认，不重复计数；
改内容或改运行复用请求 ID 会拒绝。`totals` 保留全部历史，`rounds` 保留逐轮计数，`runs` 保留逐次唤醒计数。
`attempt_limit` 限制新增 `attempt` 意图及旧本地 `check --for-action prepare` 预检；
实际 prepare/submit 不用这些意图数作提交预算，而核验真实消费及不可变归属。
`finish`、再次唤醒、接管或修订计划均不重置本轮消耗。
只有显式 `end` 后重新 `begin` 才开始新的轮次预算，旧轮次和全历史累计仍保留。
`autonomy check --for-action submit` 的旧意图预检不据意图计数拒绝已计数的最后一个 Attempt；
实际自主提交仍执行真实消费预算及 90% 暂停核验。
实际自主消费保存在 `state.submissions`，由提交入口与不可变归属、声明及绑定交叉核对。
本命令不运行全机审计，JSON 仍明示 `submission_counts_verified: false`；
不能把人工增加意图计数或本地状态显示当作实际提交或取消许可。

已证实结束失败的作业可在同一计划内新建 Attempt 补救，
同对象同失败最多两次；仍运行、尚未核清的 UNKNOWN 和未经人工解除的取消来源不能作为普通失败补救。
负责人可用 `ag autonomy resolve-attempt --study '<STUDY>' --attempt '<ATTEMPT>' --quote '<原话>'`
基于已核实的本地新鲜证据显式解除取消/UNKNOWN；不改旧声明、不退回预算、不自动恢复运行，
后续仍只能准备新 Attempt 并重新通过完整授权与资源核验。
人工核清的未绑定 UNKNOWN 超过 600 秒后，若还能核对当时的 status、无启动回执或绑定，
且同账号连续两张新鲜正式快照都能排除该作业，仍可释放本地在途额度。
作业名有歧义、出现新作业或回执、快照过期/缺失或证据变化时重新计占。
提交复查在已有实时清单中看到本账号同名或疑似截断的作业时，会同时计入该作业和旧预留。
`autonomy audit-reservations` 可同时查看生命周期的 `state` 和额度用的 `accounting_state`。
核时账本和实际消费继续保留，后继来源仍需新鲜正式 status。
### 长期排队改投

在已确认计划的 `submission_policy.reroute` 和本轮配置的 `approval.autonomous_policies.<规则名>.reroute` 中均列出 `entries`。源、目标入口均需在名单内。缺少此表的旧计划和规则默认关闭。可选的 `min_queue_minutes` 默认为 360，`max_per_object` 默认为 1，`max_per_wake` 默认为 2，次数上限均为 2。规则只能缩小已确认的范围。达到阈值的原作业仍需有一致的调度器身份、从未启动及无 chk 依赖的证据。

```sh
ag autonomy reroute --study <STUDY> --attempt <OLD> --policy <RULE> --run <RUN> --token <TOKEN> --plan-sha256 <SHA>
ag autonomy reroute-sweep --study <STUDY> --policy <RULE> --run <RUN> --token <TOKEN> --plan-sha256 <SHA>
```

持锁会话每次正常唤醒先用 sweep 巡检本轮已消费的后继。派发前失败保留旧作业，派发响应丢失时用 T237 核清。新绑定核验成功后，审阅转向新 Attempt，旧作业在自主状态的 `queue_handoffs` 中显示为 `superseded_cancel_pending`。每次补发前核对旧实例，每个旧作业同次唤醒最多发一次。发现旧实例在交接中已启动，记录 `superseded_started_before_cancel`。核实旧作业离队后释放并发占用，Slurm 核时预留保留至 sacct 终态。手动取消按[独立授权流程](#手动取消)执行。轻量改投已通过离线测试和 CI，真实集群验证待另行授权。

旧 `count/check` 的取消/改投意图只供历史记录，不能赋予执行权限。
对象拒绝只记录对应分支“需要你看”；派发前失败每对象每轮最多 2 次，独立于科学补救额度，
实际 Attempt 消费不清零。第一次派发前 SSH 失败停止依赖动作，连续两次唤醒失败才全局暂停。
具体接口和验证边界见[开发手册](../docs/DEVELOPING.md#自主运行的实现边界)。

文件均位于 study 的 `autonomy/`：`plan-<PLAN_ID>.json` 为不可变计划；`journal.jsonl` 为追加事件；
`state.json` 是含 `seq`、`journal_sha256`、`state` 的原子快照；`store.lock` 是不删除、不更换的短操作 OS 互斥文件。
状态保存授权轮次的 `phase`（`running` / `paused` / `ended`）、暂停标志、`current_round` / `rounds`、
当前计划、租约、`runs` 唤醒历史、
摘要、待决定、动态对象及计数；只读输出另给当前 `plan_sha256`、`versions`。
日志含序号、前项 SHA-256、时间、动作及数据；每次先追加并落盘日志，再原子发布状态并同步目录。
普通命令要求状态与完整日志一致，`status` 和 `check` 不创建文件或修复记录。

若进程在日志落盘后、状态发布前退出，普通操作拒绝继续；仅可显式恢复已核验的旧快照：

```sh
ag autonomy recover --study '<STUDY>' --run '<RUN_ID>' --token '<TOKEN>' --reason '<核验后的崩溃恢复原因>'
ag autonomy start --study '<STUDY>' --plan '<PLAN_ID>' --owner '<NEW_SESSION_ID>' --takeover-reason '<过期接管原因>' --recover
```

第一种仍要求当前持有者和 60 分钟内期限；第二种要求 90 分钟过期接管。
无租约的有效旧快照也可用无令牌 `recover` 发布。完整初始化事件是唯一允许恢复缺失初始快照的情形；
其他缺失状态、截断或修改的状态、部分日志、哈希不符均拒绝，计数不会退回零。
恢复追加新记录，保留旧日志与失败遗留文件；不要手工删除锁、截断日志或重跑初始化来清除错误。

供后续集成的 `action_guard(...)` 在同一短互斥内核对计划哈希、版本、持有者、期限与暂停，
只能包住短本地声明或决定，不能包住网络操作或完整运行，也不能嵌套调用其他 autonomy API（会再次获取锁）。
`check(...)` / CLI `check` 只表示检查当时的结果，
不能缓存为以后提交的许可证；后续入口须在各动作边界重新检查，并独立满足现有提交、取消及证据要求。
T186 的 submission_guard 在可核验的版本/计划失效时原子记录暂停；不得在持锁的
`action_guard` 内嵌套调用 `pause()`。实际字段、提交/观察参数和 writer 恢复步骤见
[开发手册](../docs/DEVELOPING.md#t186-绑定计划的提交接线)。

## 临时验收和 PBS 预留排查

在临时研究副本上核对振动模式时，可把全部产物写入本机独立的离线目录：

```sh
ag mode-review '<ATTEMPT>' --study '<研究副本目录>' --pair 1-2 --offline --json
```

结果中的 `offline_review` 给出本次新目录，其中有报告、两份位移坐标及登记
`registration.json`。登记保存来源研究、Attempt、manifest 和产物哈希。
移走临时研究副本后，离线导出不会给日常 PBS 核算留下待核登记。正式研究要把
结果写回 `analyses/` 时，使用新的输出名，照常核验研究写入权限：

```sh
ag mode-review '<ATTEMPT>' --study '<研究目录>' --pair 1-2 --out analyses/review.json --json
```

`--offline` 和 `--out` 须二选一。离线导出不接受自主归属参数 `--run`、`--token`、`--plan-sha256`。

具名 PBS 入口因本地预留无法核验而停用时，在日常安装的 Python 环境中运行：

```sh
python -B -m ag.cli autonomy audit-reservations --cluster '<入口名>' --json
```

查看 `manual_writer_group` 中的登记组、首条 claim 给出的原路径、需要覆盖的父研究目录
和失败原因。失败时命令非零退出，`pbs.local_placements` 为 `null`。本地核算成功后，
仍须用新鲜监控核对 PBS 的本人作业清单、作业明细及原申请的节点余量。
复验步骤见[开发手册](../docs/DEVELOPING.md#临时验收和-pbs-历史预留维护)。

## 本地开发与验证

从仓库根目录运行 `python -m pytest ag/tests`，测试通过替身模拟远程操作。
提交前仅暂存本次改动，再运行 `python scripts/scan_public.py --staged`。私有词表与全仓核对见[运维说明](../docs/OPERATIONS.md#9-公开仓库保护)。
不要把真实配置、SSH 输出、主机公钥记录、私钥或 study 产物用作公开测试数据。

CLI 子命令模块通过 `register(subparsers)` 注册，用 `set_defaults(func=handler)`
指定处理函数；确定性本地工具与远程作业控制分别维护，科学判据放在 `skills-next/` 的卡片中。

## 结构、热化学与证据入口

- `ag graph --study '<STUDY_DIR>' --json` 查看 Attempt 谱系。`ag catalog show '<STUDY_DIR>' --json`
  查看对象及采用结果，`ag catalog suggest '<STUDY_DIR>'` 只打印来源建议。事件登记、预览、升级和兼容性见
  [对象与采用记录](../docs/ag-catalog-1.md)和[通道与候选台账](../docs/ag-catalog-2.md)。
- `ag fragments '<ATTEMPT_OR_XYZ>' --study '<STUDY_DIR>' --out 'analyses/<NEW_REPORT>.json' --json`
  报告原子映射、分子式与不确定接触，多片段时另导出单片段 XYZ。电荷与多重度由人确认。
  [复合物与片段审阅](../skills-next/auto-g16-recipes/cards/complex.md)
- `ag irc-compare` 比较两个方向经独立优化后的端点和参考物种。`ag mode-review` 导出振动位移。
  [IRC 命令与证据](../skills-next/auto-g16-recipes/cards/irc.md) · [振动方向与临时验收](#临时验收和-pbs-预留排查)
- `ag cp-report` 报告气相 Counterpoise，并可通过 `--solvent-sp` 和两次 `--solvent-fragment-sp`
  接入同几何的已有溶剂单点。缺片段值时溶剂相互作用能保持未知。
  [片段模板、报告与验证](../docs/ag-cp-1.md) · [Counterpoise 卡片](../skills-next/auto-g16-recipes/cards/counterpoise.md)
- `ag profile '<PROFILE_JSON>' --name '<NEW_PROFILE_NAME>' --json` 使用已审阅物种和可比热化学来源，
  `--perturb 1` 给出逐 TS 的能垒扰动。`selectivity` 可按产物汇总通道权重与构象，自由能曲线按已确认
  的离散极小点及 TS 建立。速率和选择性使用带明确假设的 TST 换算。
  [profile 卡片](../skills-next/auto-g16-recipes/cards/profile.md) · [最低 TS、系综与差值](../docs/redesign-tasks/T135-profile-three-numbers.md)
- `ag facts` 输出确定性解析结果，检测到差异时经人审阅再用 `--refresh` 存档旧 facts 并发布新版。
  CREST 诊断保留日志来源、行号、警告及错误，构象集合缺失时继续报告不完整。
  [解析口径](../docs/ag-facts-1.md#t159crest-本地诊断) · [版本与证据维护](../docs/DEVELOPING.md#本地证据与签字)

## 本地分析命令：结构比较（topology）

`ag topology <ATTEMPT_ID> --out <NEW_REPORT.json>` 中，片段数只有在不确定接触按
“相连／不相连”两种处理均同向变化时才据此判为 `changed`；若片段数结论依赖这些接触，
列出接触证据，并在没有已确定的键变化时保留 `unknown`，已有确定键变化则保留 `changed`。
两种处理都不变则继续原有连接/立体比较，状态不代替科学审阅。
`topology` / `irc-compare` 在含全部 H 的编号连接与逐片段总电荷相同时，双向枚举共振式：
等价时保留原始键级差异并记录 `resonance_check`、`resonance_equivalent` 和
`bond_differences_resonance_equivalent`；达到每向 1000 式上限或失败保留 unknown，立体比较独立进行。

## 本地分析命令：构象局部判别（dedup）

`ag dedup` 可按使用者指定的二面角分组保留局部不同的构象，避免局部转动被整体
RMSD 稀释。所有新选项均为可选；不加时保留原来的行为与输出格式。
分组组合相同后，仍按原来的 RMSD、能量差和能量窗口判断。

```bash
ag dedup conformers.xyz --charge 0 --out study/analyses \
  --dihedral-bins '1,2,3,4:-90,90@s-cis,s-trans' \
  --dihedral-bins '5,6,7,8:-60,60,180@rot0,rot120,rot-120' \
  --report-distance 9,10 --contact-atoms 9,10 --contact-cutoff 3.0 --json
```

编号是 XYZ 中从 1 开始的原子序号（不含前两行）。示例的 1–2–3–4 表示酰基
二面角，5–6–7–8 表示新键转子，9、10 可替换为要审阅的 B···O 原子对。
这些编号仅为示意，须按实际结构和已审阅的分组定义替换；不会自动推断构象家族。
跨来源模式 `--source A=route-a.xyz --source B=route-b.xyz` 支持同样的选项，
仍沿用已有的几何合并或 `--representative lowest` 同方法 Hartree 能量口径。
各来源须使用相同的原子编号含义；局部描述符按原始 XYZ 编号计算，不跟随 RMSD
的对称原子重排重新映射。

- `--dihedral-bins A,B,C,D:b1,b2,...[@name1,name2,...]` 可重复。
  分界必须在 −180° 到 180° 内严格升序，并在周期意义下互异（不能同时列 −180 和 180）。
  第 1 组为 `[b1,b2)`，依次递推，最后一组从最后分界跨周期到第一个分界；
  恰在分界的角属于从该分界开始的组。每个分界对应一个组名，省略时为 `bin1` 等。
  例如 `-90,90` 的第 2 组包含 +179° 与 −179°。
- `--report-distance I,J` 可重复，按定义顺序报告 Å 距离，不影响合并。
- `--contact-atoms I,J,K,...` 可重复，取所有编号的并集；
  `--contact-cutoff X` 默认为 3.0 Å，可为非负有限数，重复时最后一个值生效。
  接触包括至少一端在所选集合中、距离严格小于阈值的所有原子对，
  包括成键对和氢，排除自身，去重并按编号排序；它只供审阅，不影响合并。
  指定 cutoff 时须同时给 contact-atoms，避免误以为仅给阈值就会生成接触指纹。

JSON 仅在启用新选项时增加下列字段：

- 顶层 `descriptors`：`dihedral_bins`（atoms、boundaries、names）、
  `distance_pairs`、合并后的 `contact_atoms` 和 `contact_cutoff`。
- `kept` 与 `excluded` 各行及跨来源 `members`：`dihedrals`（有符号度数，
  范围 `[−180,180)`）、`bins`（从 1 开始的组号）、`distances`（Å）均按定义顺序排列；
  `contacts` 为排序后的 `[i,j]` 列表。
  `near_boundary` 在任一二面角距任一分界的周期差小于 5° 时为 true，供人工筛查，
  不调整分组。未请求的数组为空，未请求二面角时 near_boundary 为 false。
- 被合并行另有 `max_periodic_dihedral_difference`（与实际代表构象比较的最大周期差，
  单位为度，未请求二面角时为 null）；跨来源的被合并成员也保留此值。
- 顶层 `kept_by_bins`：最终保留代表中 RMSD 低于阈值但组号组合不同的所有配对，
  含原始全局 `indices`、`rmsd` 和双方 `bins`。此审阅列表不按能量差过滤，
  不表示每对都仅因分组而保留；不包含已被同组合代表合并或被能量窗口排除的帧。

重复或越界编号、错误分界/组名、共线或重合导致未定义的二面角均报错，
不会跳过坏定义或给它默认组号。所有帧先验证描述符再筛选，即使帧随后可能被能量窗口排除。

## 本地分析命令：构象集合清单

`ag ensemble` 汇总已保存的 dedup、Attempt facts 和可选热化学表，生成同名 JSON 与 Markdown。
相对路径在提供 `--study` 时相对 study 根目录；输出必须位于 `analyses/` 内、与 merged JSON
和它绑定的 XYZ 同目录，任一输出已存在就拒绝。

```bash
ag ensemble --study '<STUDY_DIR>' --merged analyses/group/merged.json \
  --out analyses/group/ensemble.json --label '构象集合' \
  --route crest=sample-001 --sp sp-001 sp-002 --opt opt-001 opt-002 \
  --thermo analyses/thermo.json
```

`--sp` 也可给一个只含本 study Attempt ID 的 JSON 列表。匹配保持输入原子顺序，
不对齐或改编号；多重匹配保留歧义。不同路线的 xTB 能量不可比较时，只列路线内相对能。
热化学数值直接复制，不重算布居、不选代表构象、不作科学验收。
字段与空值语义见 [ag-ensemble/1](../docs/ag-ensemble-1.md)。

需要在集合中查看局部构象时，可重复传入与 `dedup` 相同的定义：

```bash
ag ensemble --study '<STUDY_DIR>' --merged analyses/group/merged.json \
  --out analyses/group/ensemble-local.json \
  --dihedral-bins '1,2,3,4:-90,90@s-cis,s-trans' \
  --report-distance 5,14 --report-distance 1,4
```

原子编号与分组名称须按实际 XYZ 和已审阅定义替换。每个候选的 `local` 报告
二面角（度）、组名、距分界小于 5° 的标记和距离（Å），Markdown 同步展示。
`bin_summary` 按组合计数，在组内首个有能量的 thermo → opt → sp → xTB 层级中
选最低能候选；等能取最小编号，无可比能量时为 null。仅报告距离时组合为 `[]`。
此汇总不改变候选集合或科学验收状态；不支持 `--contact-atoms`。
不传上述参数时，保持原有 JSON/Markdown 输出，不自动继承 merged 的描述符。
新增字段仍属于 `ag-ensemble/1`，具体语义见上述字段文档。

## 本地分析命令：通道采样覆盖

`ag channel-coverage` 按明确填写的 CSV 通道表汇总 `ag-ensemble/1` 清单，
同时报告通道与产物分支的候选、路线、SP、Opt、热化学、歧义和未匹配记录数量。

```bash
ag channel-coverage --study '<STUDY_DIR>' --channels analyses/channels.csv \
  --out analyses/channel-coverage.json --imbalance-ratio 0.5
```

CSV 必须含 `channel_id,product_branch,ensemble_manifests`，可选 `note`；
清单相对 study 根目录，多个用分号分隔。CSV 和输出均位于 `analyses/` 下，
同名 JSON/Markdown 已存在就拒绝；只读本地已保存记录，无需集群。
阈值只提示候选、SP、Opt 数的相对不均衡，不判定覆盖是否足够。
最低候选依 thermo > opt > sp > xTB 的可用能量选择；多清单 xTB 零点无法比较时
保留各清单最低值并说明原因。字段及计数口径见 [ag-channel-coverage/1](../docs/ag-channel-coverage-1.md)。

## 本地分析命令：thermo / profile 输入一致性

T255 的手动普通 Gaussian 支持受限内联 Gen/GenECP（含 Gen Pseudo=Read）。基组与 ECP 的中心定义从冻结字节核对。拒绝外部文件、可选中心、缺失或重复中心。离线 thermo/profile 输出分段自旋来源。profile 通过 spec 的 surfaces 和 spin_comparisons 显式比较等组成、等电荷的不同多重度，只在共同参考和同层口径得到核对时输出带符号的自由能差。见 [剖面卡](../skills-next/auto-g16-recipes/cards/profile.md#自旋面与共同参考态)。真实铜体系验证及科学方法确认另行完成。

`ag thermo` 只汇总同一组成、电荷、多重度且频率层方法/程序版本一致的构象集合。
单点修正必须全有或全无；全有时单点层的方法/程序版本也必须一致。
不一致时列出 Attempt 和差异字段，不生成布居表。
**分子式相同不等于同一物种，是否属于同一物种的构象集合仍由人审阅。**

`thermo` 与 `profile`（缓存 thermo、直接 Attempt 两条通路）共用频率证据检查：
`freq_step_converged is True`、`vibrational_modes_complete is True`，独立 Freq 同样适用。
明确失败时附收敛表或实际/预期模式数；未知值不按通过处理。
旧 facts 缺字段时提示先人工核对原日志，再运行 `ag facts <attempt> --refresh`，分析不改写 facts。
单原子只豁免模式完整性，并在 JSON/Markdown 注明无振动模式；仍要求频率阶段明确收敛。
thermo 的零虚频要求、profile 的唯一 TS 虚频及方向审阅要求保持不变。

profile 直接 Attempt 的 SPC（包括 TS 精化）复用 thermo 配对检查：
核对 manifest 绑定的 SP 输入字节、固定原子行序、全部原子的 proper Kabsch 对齐，
RMSD ≤ 0.001 Å；不做反射或原子置换，SP 输入不能是优化、IRC 或扫描。
JSON/Markdown 记录 RMSD、SP 输入及频率最终几何 SHA-256；缓存 thermo 保留其原有配对证据。

`protocol()` 增加 `basis_function_type`：显式 5D/6D、7F/10F 参与方案比较，
未指定记 `basis_default`，不推断与某个显式形式等价。
积分设置由 `integration_grid()` 单独读取 Int/Integral 写法，记录在每个构象的
`integration_grid.frequency/single_point` 中；未指定为 `program_default`。
同一集合、频率与 SP 层或整个 profile 的网格设置不同时，仅在 JSON/Markdown 警告；
不参与 `protocol()` 相等比较。默认网格依程序版本而异，不推断与显式网格等价。

电子能目前来自 `SCF Done`，因此 `protocol()` 只接受 `SCF_ENERGY_METHODS` 常量中的
HF/普通 DFT 名称（大小写不敏感，支持 R/U/RO 前缀及方法名中的连字符；前缀不在方案比较中消去）：

```text
HF LSDA SVWN SVWN5 SLYP BLYP BP86 BPW91 BPE BPBE G96LYP G96P86 G96PW91
PW91LYP PW91P86 PW91PW91 MPWLYP MPWPW91 MPWPBE PBE PBE0 PBEPBE PBE1PBE
B3LYP B3LYP5 B3P86 B3PW91 B1B95 B1LYP B1PW91 B98 B971 B972 B97D B97D3
MPW1PW91 MPW1LYP MPW1PBE MPW3PBE MPW3LYP MPW1B95 MPWLYP1M
O3LYP OLYP OPBE X3LYP CAM-B3LYP LC-WPBE WB97 WB97X WB97XD
M05 M052X M06 M06L M062X M06HF M08HX M08SO M11 M11L MN12L MN12SX MN15 MN15L
TPSSTPSS TPSSH REVTPSS REVTPSSH VSXC HCTH93 HCTH147 HCTH407 THCTH THCTHHYB
SOGGA11 SOGGA11X N12 N12SX HSEH1PBE HSE1PBE HSE2PBE OHSE1PBE OHSE2PBE
```

保留普通 DFT 的内置色散及显式 `EmpiricalDispersion` / `Em` 设置。
这份名单只界定能量提取能力，不替代科学方法表或程序自身支持范围。
`NON_SCF_METHOD_PREFIXES` 拒绝以下方法族及其派生写法：MP2/MP3/MP4/MP5、CC、QCISD、
CBS、G1/G2/G3/G4、B2（含 B2PLYP）、mPW2（含 mPW2PLYP）、DSD/DOD/revDSD/revDOD、
PBE0DH/PBEQIDH、PWPB95、XYG、wB97X-2、ONIOM、AM1/PM3/PM6/PM7、PDDG、MNDO、
CNDO/INDO/ZINDO、DFTB、UFF/Dreiding/Amber、CIS、EOM、BD、CAS、SAC、TD。
未知名称也拒绝并提示“当前只支持 SCF 能量的方法”，不将相关能、复合能或激发态能误当 SCF 能。
共享 `protocol()` 的 `ag asm` 与 T79 `ag irc-review` 同样受方法限制和基函数形式比较影响；
T79 若晚于此改动合并，需要 rebase 并验证其协议比较和测试。

## 本地分析命令：畸变–相互作用分析

`ag irc-review` 按 IRC 卡片四条判据分别核对 forward/reverse，并导出逐点电子能、
目标键长、日志行号与路径 XYZ。判据①只能给出工具部分的结论；仍需人工审阅连续性与化学身份。

```sh
ag irc-review --study '<STUDY_DIR>' --ts '<TS_ATTEMPT>' \
  --forward '<FORWARD_IRC>' --reverse '<REVERSE_IRC>' --pair 1-2 \
  --forward-reference '<EXPECTED_FORWARD>' --reverse-reference '<EXPECTED_REVERSE>' \
  --forward-endpoint '<FORWARD_OPT_FREQ>' --reverse-endpoint '<REVERSE_OPT_FREQ>' \
  --irc-compare analyses/endpoint-comparison.json --out analyses/irc-review.json
```

缺失 reference、端点或比对证据对应 `unknown`。默认降能阈值保持 3 kcal/mol；正降能不足阈值且
其他三项工具核对通过时记 `met_by_endpoint_optimization`，不改变实际降能。
四个输出文件均须不存在；签字 study 的只读核对可显式写到 study 外的新报告，输入仍限同一 study。
详见 [ag-irc-review/1](../docs/ag-irc-review-1.md)；`--energy-noise` 默认容许 0.01 kcal/mol 上升噪声。

`ag asm split` 按人工指定的原子编号导出片段 XYZ，保留 `original_atoms` 映射；
`ag asm summary` 核对已有 Gaussian 电子能、几何、电子态和方法口径后，汇总相互作用能、
可选参照下的畸变能及两个竞争体系的差值（b − a）。片段电荷与多重度由人指定。

```sh
ag asm split '<ATTEMPT>' --study '<STUDY_DIR>' --geometry input \
  --atoms 1-3 --name first --out analyses/first.xyz
ag asm summary --study '<STUDY_DIR>' --definition analyses/asm-definition.json \
  --out analyses/asm.json
```

`input` 取提交几何，`final` 取 `final_input.xyz`；坐标逐原子核对，不做对齐或重排。
所有文件限同一 study，输出独占创建。只用电子能，不含零点能、热校正或 BSSE 校正，
不判断选择性来源。定义、公式及几何哈希的间接证据绑定见 [ag-asm/1](../docs/ag-asm-1.md)。

## 独立转换 Gaussian 检查点

`formchk` 在 PBS 子作业内运行 Gaussian 16 的转换工具，取回包含 `parent.fchk` 的
`parent_fchk.zip`。该模板是手动后处理入口。集群配置中若有 `allowed_templates`，
须显式允许 `formchk`。具名 PBS 仍使用 `ag nodes` 核对目标节点、比例和资源档。

先核对本地保全检查点的 SHA-256，再用于准备转换。将下例中的占位符替换为真实值。

```sh
ag prepare --study STUDY --template formchk --cluster CLUSTER --tier mini \
  --walltime 00:30:00 --label export-fchk \
  --parent PARENT --relation checkpoint_export --parent-chk PARENT:source.chk \
  --param=--source-sha256=SHA256 --method-basis '转换已有 Gaussian 波函数'
```

具名 PBS 在上述命令另外指定 `--target-node NODE --node-fraction 1/4`，并选择与该选项
匹配的资源档。父作业必须是同 study、同集群的 Gaussian Attempt，文件名必须匹配冻结输入
中的 `%chk`。已取消的父作业也可用于转换，提交检查要求确切作业号已离队且实际文件哈希
与冻结值一致。按照正常确认流程提交后处理 Attempt。

```sh
ag submit CHILD
ag status CHILD
ag fetch CHILD
```

`ag fetch` 在子 Attempt 的 `outputs/` 保存 ZIP、`formchk.out` 和 `job.pbs.out`，
并核对传输前后的哈希。新准备的模板在转换前核对私有检查点副本哈希，允许 FormChk 写回
该副本。发布 ZIP 前，模板核查 FCHK 的原子、坐标、能量字段与数值数组长度，并检查 ZIP。
解压后仍应与同一检查点的可信源日志核对 SCF 能量，以及按研究需要检查轨道和密度，
尤其是原计算中断时。已冻结的旧包保留原脚本，须准备新 Attempt 才能使用新版模板。

## Multiwfn 非共价相互作用分析

`ag prepare --template multiwfn --analysis igm|igmh --grid low|medium|high --fragments <CSV>`
在已配置 `programs.multiwfn` 且允许该模板的 PBS 入口运行固定版本 Multiwfn 2026.10.1。IGM 接收最多 50 帧 XYZ；IGMH 复用正常结束
Gaussian 父 Attempt 的 chk，作业内 formchk，fchk 留远程。片段 2–4 个，由人确认。
`ag fetch <Attempt> --no-facts` 后用 `ag nci-report <Attempt> --out analyses/<new>.json`，
输出原子/原子对贡献、片段汇总、版本与输入输出哈希；不代表相互作用能量分解。
配置、命令示例、格点与文件大小、完整输出名单和 JSON 字段见 [ag-nci/1](../docs/ag-nci-1.md)。

### 链路检查与同次唤醒补检查（T217A）

本机入口可选 `relay_group = "relay"`，未配置表示独立入口。只读 `ag clusters --json`
顶层增量返回当前 `link_health`，不依赖 study、不采样、不建目录，适合服务器页展示。`autonomy start` 自动读取最近
monitor 缓存；`autonomy status --study <STUDY> --json` 顶层可选 `link_health` 返回
`status`、`observed_at` 和 `entries`（入口 name、relay_group、sampled_at、age_seconds、
interval_seconds、status、reason）。分类为 healthy/relay_outage/local_outage/cluster_failure/unknown，
单入口为 success/failed/unknown。年龄对应判定时间；无字段的历史记录不推定正常。
该接口只读本地状态，不接触服务器，不代表动作获准。

全部 relay 失败且至少一个独立入口成功判链路中断，全部入口失败按本机断网处理；
缺失、损坏及三倍采样间隔之外为未知，不能沿用失败快照的旧成功值。
链路中断阻止 relay prepare/submit，原本独立的 CREST 路由可继续，不因故障改投。
所有资源、方法、版本、租约、暂停、单次提交与 UNKNOWN 规则保留。

本机 `[autonomy]` 设置 `link_recheck_interval_minutes = 30`、`link_recheck_max_attempts = 2`
（次数可为 0–2）。`link_recheck` 返回 attempts、max_attempts、interval_minutes、last_checked_at、
next_at、reason、run_id、run_until。没有 next_at 就不继续等；默认第二次到 60 分钟截止，
因此通常只能做一次。到期不延长租约，不创建一次性/周期自动化。

```sh
ag autonomy link-recheck --study <STUDY> --run <RUN> --token <TOKEN> --plan-sha256 <SHA256> --json
```

此命令立即返回，只在已到 next_at 且原 owner 仍有效时消费一次补检查并读取现有 monitor 缓存；
不睡眠、不触发网络探测、不重试任何 Attempt。等待方式与逐次核对见自主运行卡片。
全机 SSH 连续暂停计数豁免仅限观测过 relay_outage 的 wake，实际失败明细和对象上限不清零；
派发后不确定仍是 UNKNOWN。快照未知不等于恢复，前端只展示后端结果。

消费前的 `LinkDeferred` 仅等待，不分配新 Attempt 或消费；已经消费后在建目录、上传或
派发边界遇到相同拒绝，则保存 `failed_presubmit` 和 `failure_kind=link`，计入既有对象每轮
两次上限，并阻止同 wake 缓存恢复后新建后继。下一 wake 仍须所有前提通过，只能新建 Attempt；
两次耗尽即交人。该记录不伪造 SSH 实测、不占科学补救名额，不退回原声明与真实消费。
