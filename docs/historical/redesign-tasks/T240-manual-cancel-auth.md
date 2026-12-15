# T240：手动 `ag cancel` 受控免弹窗授权与本机取消策略

## 1. 问题、目标与基线事实

### 1.1 问题背景
现行 `AGENTS.md`（第 3 节第 4、6 条）与 `ag/src/ag/cancel.py` 对手动 `ag cancel` 强制要求负责人亲手点击 Mac 系统对话框确认。T239 仅覆盖「已确认自主计划 + 自主规则显式启用 `reroute` + 新 Attempt 已取得确切作业绑定」的长期排队改投旧作业无弹窗取消；当负责人远程对话或不在 Mac 旁、需要手动终止某个手动作业（无论排队、运行中、停滞还是调度器残留）时，`ag cancel` 仍会卡在 Mac 弹窗。

### 1.2 任务目标
在不削弱手动取消既有防误删硬内核的前提下，为手动 `ag cancel` 增加两条受控免弹窗授权路径：
1. **一次性会话逐字批准（`--approval`）**：负责人明确点名待取消的单个 Attempt 后，经专用取消批准命令生成一次性批准记录，核验通过即免弹窗取消。
2. **本机显式取消策略（`--policy`）**：在 `~/.config/ag/config.toml` 中配置独立于提交策略的取消策略段，按显式白名单（study、集群、允许取消的状态）受控放行单次精确取消。

### 1.3 已核实基线事实
- 目标仓库：`Auto-Gaussian`（前端无联动改动）。
- 核实基线：`origin/main` = `e690cd88a8898bed87ef511e08fd7244c9256cd1`（已合并 T239 PR #417）。
- 现行 CLI 与模块现状：
  - `ag cancel <AttemptID> [--json]`（`ag/src/ag/cli.py`、`ag/src/ag/cancel.py`）：读取不可变作业绑定，经 Mac 对话框确认后独占创建 `.cancel-claim`，单次派发 `qdel` / `scancel`，将 `cancelled` 或 `failed_or_unknown` 写入 journal，不自动重试。
  - 现行手动提交授权（`ag/src/ag/approval.py`、`ag/src/ag/config.py`）：一次性提交批准为 `ag-approval/1`（存 study `approvals/<id>.json`，提交前独占写 `.used`）；本机手动提交策略位于 `approval.policies.<name>`；自主策略位于 `approval.autonomous_policies.<name>`。
  - 历史 PBS 作业兼容：无 `submission.json` 的历史 Attempt 沿用 `status.json` 中的确切 `job_id`，集群固定为 `default`。

### 1.4 负责人已定决策（不可擅自更改）
1. **授权范围**：同时支持一次性逐字批准（`--approval`）与本机显式取消策略（`--policy`）；旧提交策略默认拒绝取消，取消策略使用独立配置段。
2. **状态覆盖**：免弹窗覆盖现行 `ag cancel` 全部合法可取消状态（`submitted`、`running`、`stalled`、`scheduler_residue`）；其中本机取消 `--policy` 必须显式配置 `allowed_states`（无隐式全通默认），允许在配置中显式写入 `running` / `stalled`。
3. **硬内核保留**：严格保留一次性 `.cancel-claim` 不自动重试、无参保留 Mac 弹窗且显式授权失败直接报错绝不静默回退弹窗、兼容无 `submission.json` 的历史 PBS 作业。
4. **一次性取消批准粒度**：通过独立子命令 `ag approve-cancel` 1 对 1 绑定单个 `<AttemptID>`。
5. **验收门禁**：本单合并前以完整离线单测/回归测试与 CI 通过为门禁；真实集群远程免弹窗取消验证留待后续版本升级后另行授权，本单不操作真实集群。

---

## 2. 开工条件与分支要求

- 仓库：`Auto-Gaussian`
- 基线：基于最新 `origin/main`（不早于 `e690cd88a8898bed87ef511e08fd7244c9256cd1`）新建独立工作树与分支。
- 分支名：`codex/t240-manual-cancel-auth`
- PR 约束：单任务单 PR，PR 正文第一行必须为 `Task: T240`，并将本工单文件纳入该 PR（路径 `docs/redesign-tasks/T240-manual-cancel-auth.md`）。

---

## 3. 允许改动的路径

仅允许修改以下文件或目录：
- `docs/redesign-tasks/T240-manual-cancel-auth.md`（纳入本任务单）
- `AGENTS.md`（更新第 3 节手动 `ag cancel` 及批准/策略规则，保持与实际代码一致）
- `ag/src/ag/cli.py`（扩展 `ag cancel` 参数并新增 `ag approve-cancel` 子命令）
- `ag/src/ag/approval.py`（实现 `ag-cancel-approval/1` 生成、校验、跨类型隔离与消费逻辑，以及取消策略匹配）
- `ag/src/ag/cancel.py`（接入 `--approval` / `--policy` 授权核验、并发消费顺序、审计字段与零静默回退逻辑）
- `ag/src/ag/config.py`（解析与校验 `approval.cancel_policies.<name>`）
- `skills-next/auto-g16-study/`（仅同步其中与手动 `ag cancel` 授权入口直接冲突的说明段落，不做顺手改写）
- `ag/tests/`（新增及更新单元测试与回归测试）

> 如核对源码后发现必须同步改动上述路径之外的文件（例如独立 schema/journal 模块或已有 CLI 辅助模块），须先按停止条件暂停说明，不得擅自越界修改。

---

## 4. 实施要求

### 4.1 CLI 接口与行为约束
1. **扩展 `ag cancel`**：
   - 命令签名：`ag cancel <AttemptID> [--approval <批准ID> | --policy <规则名>] [--json]`
   - `--approval` 与 `--policy` 互斥，同时传入时直接报错退出。
   - 两者均省略时，完全保持现行 Mac 系统对话框交互确认行为。
   - 传入 `--approval` 或 `--policy` 后，任何校验失败均必须直接非零退出并给出明确拒绝原因，**绝不允许静默回退到 Mac 弹窗**。
2. **新增 `ag approve-cancel`**：
   - 命令签名：`ag approve-cancel --study <S> --attempt <ID> --quote <逐字原话> [--hours <小时>] [--json]`
   - 仅接受单个 `--attempt <ID>`（1 对 1 绑定），不支持单条取消批准挂载多个 Attempt。
   - `--hours` 默认 `24`，合法范围为 `> 0` 且 `<= 24`（与 `ag approve` 一致）；`--quote` 必须为非空文本。
   - 创建批准记录前，必须先从目标 Attempt 解析并核验其不可变作业绑定与当前可取消状态；若 Attempt 不存在、不属于该 `study`、缺少确切 `job_id` 或当前处于不可取消状态，则拒绝生成批准记录。

### 4.2 一次性取消批准记录（`ag-cancel-approval/1`）
- **存储与 Schema**：沿用 study 的批准记录目录（`approvals/<id>.json`），显式写入：
  - `schema`: `"ag-cancel-approval/1"`
  - `action`: `"cancel"`
  - `id`、`created_at`、`expires_at`、`quote`、`study`
  - `attempt_id`、`job_id`、`cluster`
  - `binding_source`（区分标准 `submission.json` 绑定与历史 PBS `status.json` + `default` 绑定）；标准绑定须同时记录 `manifest_sha256`。
- **跨类型强隔离**：
  - `ag cancel --approval` 必须校验 `schema == "ag-cancel-approval/1"` 且 `action == "cancel"`，明确拒绝 `ag-approval/1`（提交批准）或其他未知 schema。
  - `ag submit --approval` 必须明确拒绝 `ag-cancel-approval/1`（以及 `action == "cancel"` 的记录），防止取消批准被误用于提交。
- **执行期复核与并发顺序（关键安全不变量）**：
  1. 在写入 `.used` 或 `.cancel-claim` 之前，完成全部只读前置校验：批准文件存在且解析合法、schema/action 匹配、未过期、`.used` 尚未存在、目标 Attempt 的 `study` / `attempt_id` / `job_id` / `cluster` / `binding_source`（及适用时的 `manifest_sha256`）与批准记录完全一致、当前状态属于合法可取消状态、且 `.cancel-claim` 尚未存在。
  2. 先以独占方式创建批准消费标记 `.used`（若已存在则立即报错退出，且不触碰 `.cancel-claim`）。
  3. 再以独占方式创建 `.cancel-claim`（若已存在则报错退出，防止重复派发）。
  4. 最后派发一次 `qdel` / `scancel`，并将结果写入 journal。

### 4.3 本机独立取消策略（`approval.cancel_policies.<name>`）
- **配置位置与隔离**：
  - 读取 `~/.config/ag/config.toml` 中的 `approval.cancel_policies.<name>`。
  - 与 `approval.policies.<name>`（手动提交策略）及 `approval.autonomous_policies.<name>`（自主策略）完全隔离；`ag cancel --policy <name>` 仅查找 `approval.cancel_policies.<name>`，绝不回退读取提交策略或自主策略。
- **字段校验**：
  - `studies`（必填）：非空精确字符串列表；禁止 `*` 或任何通配符写法。
  - `clusters`（必填）：非空精确字符串列表；禁止 `*` 或任何通配符写法。
  - `allowed_states`（必填）：非空字符串列表，元素必须全部属于 `{"submitted", "running", "stalled", "scheduler_residue"}`；不提供隐式全通默认，缺失、为空或包含未知值时直接拒绝。
  - `quote`（必填）：非空字符串。
  - `set_at`（必填）：合法时间戳。
  - `expires_at`（可选）：合法时间戳；配置后若已过期，直接拒绝。
  - 校验失败必须返回清晰错误信息，不得静默忽略无效配置或降级放行。
- **执行期匹配**：
  - 将目标 Attempt 按 `cancel.py` 现有状态逻辑映射为规范状态令牌之一：`submitted`、`running`、`stalled` 或 `scheduler_residue`（对应 `finished` / `fetched` 且 `scheduler_residue=true`）。
  - 精确校验 `study in policy.studies`、`cluster in policy.clusters`、`canonical_state in policy.allowed_states`，并完成确切 `job_id` 与不可变绑定核验后，方可跳过 Mac 弹窗进入 `.cancel-claim` 与远端取消。
  - 不新增批量或通配取消命令；每次调用仅取消单个指定 `<AttemptID>`。

### 4.4 必须保留的硬内核与兼容性
1. **一次性 `.cancel-claim` 不自动重试**：取消派发前独占创建 `.cancel-claim`；响应成功记 `cancelled`，SSH 断链或响应不明记 `failed_or_unknown` 并停机交人，只允许后续以 `ag status` 只读核对，不引入任何自动重试逻辑。
2. **历史 PBS Attempt 兼容**：无 `submission.json` 的历史 PBS 作业沿用 `status.json` 的确切 `job_id` 与固定集群 `default`，可正常走 `ag approve-cancel` + `ag cancel --approval` 以及包含 `clusters = ["default"]` 的 `ag cancel --policy`。
3. **不影响 T239**：不得改变 `ag autonomy reroute` / `reroute-sweep`、自主规则解析及 `queue_handoffs` 状态机行为。
4. **可审计输出与日志**：取消成功或 `failed_or_unknown` 时，journal 记录及 `ag cancel` 输出（含 `--json`）应清晰记录授权方式（`dialog` / `approval` / `policy`）、对应标识（`approval_id` 或 `policy_name`）、授权原话（适用时）以及核验后的 `job_id`、`cluster` 和规范状态。

### 4.5 规则与文档同步
- 更新 `AGENTS.md` 第 3 节相关条目：将手动 `ag cancel` 的确认方式更新为「负责人亲手点击 Mac 对话框、一次性会话逐字取消批准（`ag approve-cancel` / `--approval`），或本机显式取消策略（`approval.cancel_policies.<name>` / `--policy`）」，同时保留确切 `job_id`/集群核验、`.cancel-claim` 一次性约束与禁止绕过 `ag` 直接运行 `qdel`/`scancel` 的规定。
- 仅在 `skills-next/auto-g16-study/` 中存在与上述规则直接矛盾的语句时做最小同步。

---

## 5. 非目标

- 不新增批量取消、按 study/状态通配取消命令。
- 不放宽 `.cancel-claim` 约束，不实现手动取消的跨唤醒自动重试。
- 不修改 T239 自主改投或 `approval.autonomous_policies`。
- 不做顶层 `README.md`、`docs/DEVELOPING.md` 全面精简或 GitHub 元数据整理（留待 `T241`）。
- 不做版本号升级或 `v4.8.3` 发版打包（留待 `T242`）。
- 不修改前端仓库 `Auto-Gaussian-Frontend`。

---

## 6. 验收与测试要求

### 6.1 必测场景（离线单元与回归测试）
开发会话须补充自动化测试并覆盖以下全部场景（通过 mock/隔离调度器调用与弹窗钩子验证，不触碰真实集群）：
1. **无参数兼容**：不传 `--approval` / `--policy` 时仍走 Mac 对话框确认，原有行为与退出码不变。
2. **互斥参数拒绝**：同时传 `--approval` 与 `--policy` 直接非零报错，不触发弹窗、不写 `.cancel-claim`、不派发取消。
3. **一次性批准全状态成功**：`ag approve-cancel` 为 `submitted`、`running`、`stalled`、`scheduler_residue` 四类状态分别生成 `ag-cancel-approval/1`，`ag cancel --approval` 免弹窗成功执行，不调用弹窗，写 `.used` 与 `.cancel-claim`，journal 与 `--json` 包含完整授权审计字段。
4. **一次性批准拒绝与边界**：
   - 批准已过期、已被消费（`.used` 已存在）、`study`/`attempt_id`/`job_id`/`cluster`/`manifest_sha256` 任一不匹配、目标状态已变为不可取消、或 Attempt 已有 `.cancel-claim` 时，直接非零报错，绝不静默回退弹窗，且前置校验失败时不误消费 `.used`、不写 `.cancel-claim`。
   - **跨类型强隔离**：`ag cancel --approval <提交批准ID>` 被拒绝；`ag submit --approval <取消批准ID>` 被拒绝。
   - 不可取消状态（如 `prepared`、无残留的 `finished`/`fetched`、缺 `job_id`）调用 `ag approve-cancel` 直接拒绝。
5. **本机取消策略成功与拒绝**：
   - `approval.cancel_policies.<name>` 匹配 `studies`、`clusters` 与 `allowed_states`（包括显式启用 `running`/`stalled`）时免弹窗取消成功，审计落盘正确。
   - 指向旧 `approval.policies.<name>`（提交策略）或不存在策略名时直接拒绝，绝不回退弹窗。
   - 配置缺失必填字段、`studies`/`clusters` 含 `*` 通配符、`allowed_states` 为空或含非法值、`expires_at` 过期、或目标状态不在 `allowed_states`（例如策略仅允许 `["submitted"]` 但目标为 `running`）时，直接拒绝且不回退弹窗。
6. **硬内核与历史 PBS 兼容**：
   - 免弹窗取消在远端派发失败/超时时保留 `.cancel-claim`，写 `failed_or_unknown`，不自动重试；再次调用直接因 `.cancel-claim` 存在而拒绝。
   - 无 `submission.json` 的历史 PBS Attempt（`status.json` 含 `job_id`，集群为 `default`）可通过 `--approval` 与 `--policy`（含 `clusters = ["default"]`）正常免弹窗取消。
7. **既有回归**：原有 `ag approve` / `ag submit`、手动 `ag cancel` 以及 T239 相关测试全部保持通过。

### 6.2 仓库检查命令
按 `docs/DEVELOPING.md` 与仓库 CI 约定运行新增及受影响模块的 `pytest` 回归（并在 PR 中列出实际执行的命令、范围与结果），同时执行仓库的敏感信息与暂存检查，确保无私有信息进入提交。

---

## 7. 真实环境验证边界

- **本单合并前不执行真实集群验证**：严禁在本单开发与测试期间连接真实 HPC 集群、执行真实 `qdel`/`scancel` 或操作任何研究 study 目录。
- **后续验证衔接**：本单合并并随 `v4.8.3`（`T242`）部署后，由负责人另行授权对指定非研究测试作业执行一次远程免弹窗取消核验（涵盖一次性批准与取消策略配置校验）。

---

## 8. 停止条件

遇以下任一情况必须立即停止并汇报，等待负责人决定：
1. 发现必须修改第 3 节允许路径之外的文件。
2. 同一缺陷连续修复两次仍未解决。
3. 源码实际约束与第 1.4 节负责人决策或现行硬内核存在冲突。
4. 工作树或暂存区出现非本任务产生的改动或未跟踪文件风险。

---

## 9. 交付物与审阅重点

### 9.1 交付物
- PR（分支 `codex/t240-manual-cancel-auth`，首行 `Task: T240`），包含入库工单 `docs/redesign-tasks/T240-manual-cancel-auth.md`、代码、规则更新与测试。
- PR 正文说明：实现摘要、CLI 与 `config.toml` 示例（脱敏）、实际执行的测试命令与结果、以及本单未做真实集群验证的明确标注。

### 9.2 独立审阅重点
1. 跨类型隔离是否彻底（`ag-approval/1` 与 `ag-cancel-approval/1`、`approval.policies` 与 `approval.cancel_policies`）。
2. 任意显式授权失败路径是否存在静默回退 Mac 弹窗的漏洞。
3. 前置校验 → `.used` 独占消费 → `.cancel-claim` 独占创建 → 单次远端派发的顺序是否在并发与异常路径下严格成立。
4. 历史 PBS Attempt（无 `submission.json`）在生成批准与执行取消时是否完整兼容。
5. `AGENTS.md` 与实际代码参数、字段和错误处理是否逐项一致，且无私有信息泄露。