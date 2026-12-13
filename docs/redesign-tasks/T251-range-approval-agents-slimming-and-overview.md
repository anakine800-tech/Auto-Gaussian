# T251：范围批准、AGENTS.md 瘦身、取消死锁修复与纯本地总览

## 分支与目标

- 仓库：`Auto-Gaussian`
- 分支：`codex/t251-range-approval-agents-slimming`；基于集成分支 `codex/phase2-t251-t254`（初始基线 `ea78c411ab19ee95ac0cbce75fe550291049b21f`），一张任务单一个 PR。
- 目标：
  1. 全面瘦身并更新 `AGENTS.md`（**负责人已明确批准本次修订**），同步更新 `docs/DEVELOPING.md` 与 `docs/redesign-tasks/TEMPLATE.md` 的分层测试与暂存区扫描口径。
  2. 新增 `ag-approval/2` 范围批准（兼容 `ag-approval/1`），解耦“人的计算意图授权”与“单次机器级 `bundle_sha256` 哈希”，支持默认直提与换集群/重打 Attempt 复用授权。
  3. 解除 `cancel.py` 的永久 `.cancel-claim` 单次锁死：若取消后经新一次 `ag status` 确认作业仍在队列/活跃，允许再次授权取消。
  4. 新增纯本地零 SSH 的 `ag overview --json`（含当前运行来源核对字段）与非报错版只读 `ag nodes` 汇总。
  5. 更新 `skills-next/` 工作流：落实范围批准默认直提，并根治“paused 无租约仍申 observe-only 租约”“取消重投误等二次文件稳定性观测”“取回前乱跑 ag doctor”与旧观察窗口残留文案。
- 资料：`AGENTS.md`、`ag/src/ag/approval.py`、`ag/src/ag/cancel.py`、`ag/src/ag/submit.py`、`ag/src/ag/fetch.py`、`ag/src/ag/cli.py`、`ag/src/ag/monitor.py`、`ag/src/ag/node_targeting.py`、`docs/DEVELOPING.md`、`docs/redesign-tasks/TEMPLATE.md`、`skills-next/`。

## 允许改动的路径

- `AGENTS.md`：按下方第 1 项清单全面瘦身与修正。
- `docs/DEVELOPING.md`、`docs/redesign-tasks/TEMPLATE.md`、`ag/README.md`：承接下沉的自主运行实现参数、更新范围批准/再次取消/总览命令说明与新默认测试口径。
- `ag/src/ag/approval.py`、`ag/src/ag/submit.py`、`ag/src/ag/cancel.py`、`ag/src/ag/fetch.py`、`ag/src/ag/cli.py`、`ag/src/ag/node_targeting.py`、`ag/src/ag/monitor.py`（或新增独立只读模块 `ag/src/ag/overview.py`）：实现 `ag-approval/2`、可重试取消、纯本地 `ag overview --json` 与非报错版 `ag nodes`。
- `skills-next/`：更新研究与配方卡片及对应测试。
- `ag/tests/`、`skills-next/tests/`：补充定向单测与卡片一致性回归。
- `docs/redesign-tasks/T251-range-approval-agents-slimming-and-overview.md`：纳入本任务单。

## 要做的

1. **`AGENTS.md` 全面瘦身与现代化修正（已获负责人批准）**：
   - 明确保留 6 条真硬内核：§3.1 单次 `O_EXCL` 提交声明、§3.2 远端不覆盖不删除、§3.3 `UNKNOWN` 只读核清、§3.8 路径边界与禁符号链接、§3.9 全账号核数上限与 `denied_nodes`（明确本地预留只兜短期在途与 `UNKNOWN`，不再强求跨代 APFS 内核取证）、§3.10 不泄密。
   - §3.4 与 §3.5 拆分为“范围批准（`ag-approval/2`）/ 策略授权”与“本地冻结字节 == 远端上传文件 SHA-256 完整性校验”。
   - §3.6 修正永久 `.cancel-claim` 死锁：保留只经 `ag` 取消确切绑定作业号，允许在后续 `ag status` 确认作业仍在队/活跃时再次授权取消。
   - §3.7 保留模板白名单与禁任意远程写命令，移除繁琐的 7 条手写只读远程查看登记流程。
   - §3 自主运行压缩为 5 条原则红线（唯一持有者、绑定计划与额度上限、单对象隔离、全局异常暂停、中间判断不代科学签字），删除“本次文档修改不启用”“44 核”等过时字句，将 60m/90m/6h/30m/90% 等实现阈值下沉至 `docs/DEVELOPING.md`。
   - §2 移除已迁入 `archive/` 的旧冻结目录表；§5 对齐通用监督方与新分层测试口径（单单本地定向测试 + `--staged` 敏感扫描，全量交 CI，整批收尾/发版前本地全量）；§6 改为默认归档 `submission-summary.json`、仅在负责人显式要求或越界时停顿展示；科学范围移除硬编码“仅主族闭壳层”，改为指向 `skills-next/` 现行方法表与科学核对清单（不抢跑提前开放过渡金属）。
2. **`ag-approval/2` 范围批准（兼容 `ag-approval/1`）**：
   - 保持现有 `ag-approval/1` 读取与单次 `.used` 消费完全向后兼容。
   - 新增 `ag-approval/2`（如 `ag approve --range` 或对应清晰参数），独占写入 `studies/<S>/approvals/<ID>.json`，绑定：`study_id`、逐字 `quote`、`created_at`、`expires_at`（不超过 24 小时）、允许集群集合 `clusters`、允许模板集合 `templates`、`max_cores_per_job`、`max_walltime`、`max_attempts`（正整数）、可选 `allowed_nodes` 与 `allow_relaxed` 开关。
   - 消费机制：每次提交按 Attempt 独占登记一次消费记录（如 `O_EXCL` 写入消费槽位/目录项），确保累计消费数严格不超过 `max_attempts`，且不因换集群、换节点或重打新 Attempt 而作废剩余额度；越出任意范围字段或超时立即报错拒绝，绝不静默回退弹窗。
3. **解除 `cancel.py` 永久 `.cancel-claim` 死锁**：
   - 当某 Attempt 曾触发取消但取消命令因 SSH 断连/调度器未接受而失败，或虽有历史取消尝试但**此后新一次 `ag status`** 仍观测到确切作业处于活跃/排队状态时，允许凭新的显式授权（或弹窗确认）发起下一次取消。
   - 保留对已确认取消且无后续活跃证据时的防误重发保护；保留 `fetch.py` 对 `cancelled` 不完整取回的取消凭证核验兼容（既有 `.cancel-claim` 语义不破坏，逐次取消记录可追溯）。
4. **纯本地零 SSH `ag overview --json` 与非报错版 `ag nodes`**：
   - 新增 `ag overview --json`：全程零 SSH，一次性读取本机所有配置入口的最新监控缓存状态、当前 study 锁/自主运行状态，以及**当前运行来源核对信息**（`ag` 可执行路径、`ag.__file__`、版本号、可识别的 Git 提交号及已部署 Skills 软链接状态）。
   - 优化 `ag nodes`（只读查看模式）：当某入口未启用 `node_targeting` 或暂无新鲜缓存时，返回结构化空状态/清晰状态码与说明，不再抛未捕获异常打断批查。
5. **文档与 `skills-next/` 同步止血**：
   - 更新 `docs/DEVELOPING.md` 与 `docs/redesign-tasks/TEMPLATE.md` 的默认测试与 `--staged` 敏感扫描口径。
   - 更新 `skills-next/auto-g16-study/` 与 `skills-next/auto-g16-recipes/`：
     - 写入 `ag-approval/2` 范围批准与默认直提流程（负责人下达明确计算意图即直提，除非显式要求先打包看摘要）。
     - 明确 `paused` 且无有效 lease 时直接走手动 `ag status`/`ag fetch`，禁止申请 `observe-only` 租约空等。
     - 明确区分“取消后重投仅需单次 `ag status` 按确切作业号核实退出”与“显式 `ag fetch --incomplete` 才需两次稳定观察”。
     - 禁止取回前例行运行 `ag doctor`；清净残留的旧 60 秒/300 秒观察指引与旧自主占位文案。

## 不允许

- 不修改 `ag/src/ag/remote.py` 的远程命令白名单语义或弱化任何上传哈希校验、`O_EXCL` 提交声明与 `UNKNOWN` 冻结规则。
- 不在本单修改 `attempt.py` 的 999 序号上限或资源/节点解绑（留给 `T252`），不修改 `ag-monitor/1` 快照 schema 以免影响前端 `b79cc2fc`。
- 不在本单删除 APFS/FSEvents 历史取证或 `pbs-retirement` 模块，不提前开放过渡金属/开壳层代码能力（留给 `T255`）。
- 不连接任何真实集群，不提交真实主机名、集群名、用户名、研究名或绝对路径。

## 测试

- 单工单本地仅运行受影响的定向测试：
  - `ag-approval/2` 创建、范围内多次复用、越界（集群/核数/时限/模板/节点/过期/超次）拒绝与 `ag-approval/1` 兼容测试；
  - `cancel.py` 断连失败后经新 `status` 确认仍在队时允许再次授权取消、以及 `fetch --incomplete` 取消证据兼容性测试；
  - `ag overview --json`（断言零 SSH 派生与运行来源字段）及 `ag nodes` 非报错回归；
  - `skills-next` 一致性测试。
- 精确暂存后仅运行 `--staged` 敏感扫描与 `git diff --cached --check`，禁止单单跑本地全量回归或全仓扫描；全量回归以对应 HEAD 的 GitHub CI 为准。

## 真实环境验证

- 本单按负责人批准的新口径执行离线验证与 CI 全量后合并入集成分支；涉及范围批准提交与再次取消的真机验证统一纳入发版前非研究组合验收。

## 停止条件

- 发现必须改动范围外核心模块、破坏 `ag-approval/1` 或前端快照兼容、或同一测试/CI 连续修 2 轮仍失败时立即停止并报告。

## 合并前审阅与交付

- 需要总控逐行审阅并在最终批次汇总交独立监督方终审。
- 修改 `AGENTS.md`：是（负责人已明确批准，PR 正文须注明）。
- PR 描述首行：`Task: T251`。

## 负责人补充约束（2026-12-12）

- 历史 `ag-approval/1`、既有 `.cancel-claim` 及归档记录保持兼容，禁止批量迁移或回写历史 Attempt。新规则适用于新发起的手动操作。既有作业必须由升级后新一次 `ag status` 确认同一绑定作业仍在队或活跃，并取得新授权，才能再次取消。失败或断连本身不能充当活跃证据。
- 负责人已批准本单修订 `AGENTS.md`。集成分支受控合流须经负责人显式授权，`main` 合并权仅归负责人。范围批准不改变自主运行授权或单次提交约束。

本批仅在总控逐行审阅通过、同一 HEAD 的 GitHub CI 全绿且暂存区敏感扫描零命中后，由获显式授权的总控合入指定集成分支。最终汇总 PR 保持草稿，交独立监督方终审及负责人合并。全程离线，真机组合验收后置至发版前，先 Slurm，后 PBS。
