# T256：APFS 跨重启目录身份修复、自主租约受控提前回收与状态超时收口

## 分支与目标

- 仓库：`Auto-Gaussian`
- 分支：`codex/t256-apfs-remount-lease-recovery-and-status-budget`；基于已合入 `T255` 的 `main` 最新 HEAD（`4fd99c540469d3264c24c86ae1430a0f07b2dd03`），独立工作树，一张任务单一个草稿 PR。
- 目标：
  1. **修复能独立核验原卷与原根的 APFS 重挂载误拒**。回认已有 T229 封存的 Slurm 手动写入登记，透出脱敏的预留核验失败阶段和分类。PBS 无封存历史登记继续执行现有目录连续性校验。
  2. **解决自主会话被强停后租约滞留 90 分钟及清理缺少审计留痕的问题**：租约补充可选本机进程身份，`ag autonomy recover` 增加受控提前清租路径（须已暂停且核实原进程已死/显式确认，清租后保持暂停并提示只读核清在途作业），并为匹配有效 `run_id` 的 `finish` 拒绝补充有界审计留痕。
  3. **收口 `ag status` 在高连接超时下的串行重试累加盲区**：补齐 SSH 保活参数并为单 Attempt 状态观察设置整体截止预算，防止单次调用静默累加至 750–900 秒。
- 资料：`ag/src/ag/_pbs_legacy_directories.py`、`ag/src/ag/autonomy_submission.py`、`ag/src/ag/autonomy.py`、`ag/src/ag/node_targeting.py`、`ag/src/ag/transport.py`、`ag/src/ag/status.py`、`ag/src/ag/cli.py`、`docs/DEVELOPING.md`、`ag/README.md`。

## 允许改动的路径

- `ag/src/ag/_pbs_legacy_directories.py`、`ag/src/ag/autonomy_submission.py`、`ag/src/ag/autonomy.py`、`ag/src/ag/node_targeting.py`、`ag/src/ag/transport.py`、`ag/src/ag/status.py`、`ag/src/ag/cli.py`、`ag/src/ag/monitor.py`（仅在需要透出脱敏预留诊断字段时按需修改，严禁破坏前端 `b79cc2fc` 的 `ag-monitor/1` 校验）。
- `docs/DEVELOPING.md`、`ag/README.md`、`skills-next/auto-g16-study/references/autonomous-run.md`：更新 APFS 跨重启目录身份口径、受控提前清租用法与状态超时边界说明。
- `ag/tests/`、`skills-next/tests/`：新增 `ag/tests/test_t256_remount_lease_timeout.py` 并按需补充既有定向回归，严禁删除或放宽既有安全断言。
- `docs/redesign-tasks/T256-apfs-remount-lease-recovery-and-status-budget.md`：纳入本任务单。

## 要做的

### 1. APFS 跨重启目录身份与预留诊断透出

1. **T229 安全边界。** 保留 test_t229_directory_identity.py 全部既有断言。原 APFS 卷与原 studies_root、study 目录均须有可靠绑定。闭合哈希、路径、inode 和目录创建时间不能单独证明原卷和原根。错卷、缺卷、重挂载父目录、符号链接、重建和历史记录事后补认仍拒绝。
2. **路径 A · PBS 历史目录证据。** 保留 APFS 原卷和历史事件证据、studies_root 与 study 双绑定、原始 claim/complete 与作业归属检查。保留历史截止点的 ctime 检查与防搬移门禁。无封存且缺乏完整区间连续性证据时继续拒绝。新增截止点后搬入目录的负向回归。任一锚点不明、证据冲突或未闭合且无活锁时拒绝。全部在途与 UNKNOWN 预留继续计入。
3. **路径 B · Slurm / manual-writers。** 新登记继续使用原有 T229 封存，在 macOS 以原生属性绑定持久卷、studies_root 和 study 目录。历史格式照读，原件不得补写。确切绑定 Slurm Attempt 的手动操作遇到仅设备号漂移的旧登记时，必须校验原 claim 封存与哈希绑定的完成记录，并保持所有预留计入。缺失、冲突或未闭合继续拒绝。
4. **诊断。** PBS 预留拒绝保留原总提示并附结构化阶段、原因分类。输出经过脱敏，禁止泄露路径、主机或研究名。保持前端 b79cc2fc 的 validate_monitor 与 validate_targets 兼容。

### 2. 自主租约受控提前回收与清理审计
1. **租约记录可选进程身份**：
   - `autonomy.start` 写入租约时记录可选本机进程信息（如 `holder_pid` 与进程启动时间戳，供同机存活核验；也允许调用方按需传入明确的外层句柄 PID），完全兼容不含这些字段的旧租约。
2. **受控提前回收（`ag autonomy recover --early`）**：
   - 保留现有 `ag autonomy recover` 默认行为（未满 90 分钟 `expires_at` 仍拒绝）。
   - 新增显式提前回收参数（如 `--early`，必须同时提供非空 `--reason`）：
     - 仅当 `state.phase == 'paused'` 时允许执行；`running` 或 `ended` 状态一律拒绝。
     - 若租约记录了本机 `holder_pid`（及启动时间戳），通过 OS 进程核查确认原进程已退出；若原进程仍存活且启动时间匹配，必须拒绝回收并返回存活 PID 提醒负责人先停止进程。
     - 若租约缺少 PID 信息（历史旧租约或无法同机核实），必须要求显式传入 `--confirm-process-stopped` 开关后方可执行。
     - 执行后：仅清除 `lease`、**保持 `phase == 'paused'`**（绝不自动恢复）、写入 `journal.jsonl` 事件（`early-recovered`，记录 `previous_lease`、`reason`、`pid_check` 与提前时长），并在返回 JSON 中附带明确提示（如 `in_flight_warning`），提醒负责人吊销本地租约不撤回已发远端操作、须先用只读 `ag status` 核清任何在途或 `UNKNOWN` Attempt。
3. **拒绝留痕（有界防刷）**：
   - 当 `autonomy.finish` 因租约过期、已清空或状态不符被拒绝，且传入的 `run_id` 与当前租约或 `journal` 中最近一次 `start` 的 `run_id` 匹配时，记录一条结构化诊断事件（`finish_rejected`，含时间戳与拒绝原因），使事后日志能明确区分“进程被强杀未进入 `finish`”与“`finish` 已调用但被拒绝”。

### 3. `ag status` 超时预算与 SSH 保活收口
1. **SSH 假死快速感知**：
   - 检查 `transport.py` 的 SSH 基础参数，补齐只读/常规连接均适用的 `ServerAliveInterval=15` 与 `ServerAliveCountMax=3`（或沿用既有配置测试兼容方式，不破坏已有命令构造断言），防止网络静默断开干挂到单命令超时上限。
2. **单 Attempt `status` 累计截止时间**：
   - 在 `status.check` / `transport.py` 之间支持可选的单次操作截止时间（deadline），默认给单 Attempt `status` 设定有界总时长上限（例如基于单次有效命令超时，限制同一 Attempt 在重试 + 串行回退路径上的总等待不超过有界上限，远低于 750 秒），剩余时间不足时不再发起新一轮 15 秒等待 + 重试或次级远端查询，直接抛出清晰的 `TransportError` 且保持本地 `status.json` 原样不变。

## 不允许

- 不削弱任何 6 条硬内核；不删除 APFS 历史取证或 `pbs-retirement` 模块；不因跨重启修复而跳过对在途 `.submit-claim`、`UNKNOWN` 预留或 stale 未闭合写入器的拦截。
- 不修改 `AGENTS.md`，不修改前端仓库，不破坏前端 `b79cc2fc` 的 `validate_monitor` / `validate_targets` 校验。
- 不连接任何真实集群，不修改本机真实配置或研究数据，不提交真实路径、主机名、用户名或研究名。

## 测试

- 新增 `ag/tests/test_t256_remount_lease_timeout.py` 并覆盖：
  1. 合成 APFS 重挂载覆盖 Slurm 已封存写入者，并验证 PBS 无封存目录在历史截止点后搬入 studies_root 仍被拒绝。仅在原卷、原 studies_root 与 study 双绑定、闭合证据通过时允许同一 Slurm 目录的 st_dev 漂移。核对完整保留在途及 UNKNOWN 计占。原卷/根缺失或冲突、inode 改变、重建、符号链接、历史事后补认及 stale 写入器均拒绝。完整执行 T229 既有用例，无删除或弱化断言。检查结构化诊断脱敏及前端 b79cc2fc 校验。
  2. `autonomy recover --early`：验证 `paused` + 进程已退出时提前清租成功且保持 `paused`、输出 `in_flight_warning`、旧 token 立即在发布门禁失权；验证 `running` 态拒、原 PID 仍存活拒、旧无 PID 租约缺 `--confirm-process-stopped` 拒；验证过期/失权 `finish` 写入 `finish_rejected` 审计事件且伪造 `run_id` 不写入日志。
  3. `status` 截止预算与 SSH 保活：使用合成时钟与假传输验证高 `connect_timeout_seconds=60` 下的重试/串行回退受单 Attempt 截止时间约束，不再累至 750–900 秒，且失败不修改 `status.json`。
- 同步运行受影响既有定向测试：`test_t229_directory_identity.py`、`test_node_targeting.py`、`test_pbs_named_unknown_account.py`、`test_autonomy.py`、`test_autonomy_submission.py`、`test_slurm.py`、`test_t254_workflow.py`、`test_core.py` 及 `skills-next/tests/test_card_consistency.py`。
- 精确暂存后运行 `--staged` 敏感扫描与 `git diff --cached --check`，全量交同 HEAD GitHub CI。

## 真实环境验证

- 本单离线实现并过 CI；合入 `main` 后立即与 Phase 2 剩余真机门禁一并在开发机独立工作树上完成 **Slurm D + PBS Part B** 组合验收（验证已封存 Slurm 登记的真实重启恢复与 PBS 的预留诊断，保持零手工删改登记）。

## 停止条件

- 发现必须改动允许路径外核心模块、破坏现有 `test_t229_directory_identity.py` / 前端 `b79cc2fc` 兼容、或同一问题修 2 轮仍不通过时立即停步报告。

## 合并前审阅与交付

- 修改 `AGENTS.md`：无。
- PR 首行：`Task: T256`，保持草稿等待独立监督方终审及负责人合并。

## 执行与审阅包

- Phase 2 的 detached 工作树、合成 D、真实配置及研究目录均留原样。T256 不复用这些目录。
- 本地仅执行上列受影响用例，统一使用 PYTHONPATH=ag/src python -m pytest -q。暂存后以本机敏感词文件扫描并运行 git diff --cached --check。
- 将分支推至 HTTPS 远端，向 main 创建草稿 PR，等待同一 HEAD 的全部 GitHub 检查通过后停步。
- 在 /tmp/t256-review/ 输出脱敏 summary.md、原始 t256.diff 及 SHA256SUMS。摘要含 PR、完整 HEAD、全部 Check Run 原始记录和定向测试结果，导出字节敏感扫描 0 命中。
