# T257：PBS 退役回执与已封存手动写入重挂载回认及预留诊断补齐

## 分支与目标

- 仓库：`Auto-Gaussian`
- 分支：`codex/t257-pbs-sealed-remount-and-retirement-diagnostics`；基于 `main` 最新 HEAD（`88136eb7180d17e3c9cde3fb1d2d2fce9c845931`），独立工作树，一张任务单一个草稿 PR。
- 目标：
  1. **修复已有 PBS 退役回执在 APFS `st_dev` 漂移时的误拒**：`pbs_retirement.py:279` 消费已有有效 T229 持久封存，在原卷、原 `studies_root`、study 目录及目录摘要全部匹配时允许仅 `study_device` 漂移。
  2. **将 T256 的已封存手动写入重挂载回认扩展至 PBS 手动操作**：解除 284 条带有效 T229 封存的活跃 PBS 登记在 `autonomy.py` 手动写入门禁处的阻塞，保留全部在途 `.submit-claim` 与 `UNKNOWN` 预留及 T229 防伪造底线。
  3. **补齐 `node_targeting.py` 退役回执核验的结构化诊断归类**：将 `pbs_retirement.live_verifier()` 纳入 `_ReservationEvidenceError` 捕获范围，避免落回兜底的 `reservation_reconciliation / evidence_unverified`，并保持前端 `b79cc2fc` 兼容。

## 允许改动的路径

- `ag/src/ag/pbs_retirement.py`、`ag/src/ag/autonomy.py`、`ag/src/ag/autonomy_submission.py`、`ag/src/ag/node_targeting.py`。
- `docs/DEVELOPING.md`、`ag/README.md`、`docs/redesign-tasks/T257-pbs-sealed-remount-and-retirement-diagnostics.md`。
- `ag/tests/`：新增 `ag/tests/test_t257_pbs_remount_retirement.py` 并按需补充既有定向回归，严禁删除或放宽既有断言。

## 要做的

### 1. PBS 退役回执的 APFS 重挂载回认（`pbs_retirement.py`）
1. 核查 `pbs_retirement.py` 第 279 行及目录摘要核验逻辑：
   - 当退役回执原件具备有效 T229 持久封存（原卷、原 `studies_root` 与 study 目录封存均匹配且未篡改）、路径与 `study_inode` 不变、仅 `study_device` 发生 APFS 重挂载漂移时，允许在核验目录摘要时按原登记的 `study_device` 口径比对同卷同目录的 1:1 目录项摘要。
   - 严守底线：回执封存缺失、封存冲突、原件被复制/改写、`study_inode` 或路径变更、目录内容或任意目录项发生变化（摘要不符）一律继续强拒；不修改磁盘上的既有退役回执原件。

### 2. PBS 手动操作的已封存重挂载回认（`autonomy.py`、`autonomy_submission.py`）
1. 将 T256 在 `autonomy.py` `manual_write_guard` / `_manual_writer_records` 中对“仅 `study_device` 漂移的已闭合原件消费 `sealed_writer_remount`”的能力，安全扩展至确切绑定 PBS Attempt（及合法手动写入动作）的分支：
   - 仍严格要求：路径与 `study_inode` 不变、仅 `study_device` 漂移、原 `.claim.json` 的 T229 持久封存有效、`.complete.json` 哈希匹配且已闭合。
   - 保留全部在途 `.submit-claim` 与 `UNKNOWN` 预留核验；缺失封存、封存冲突、未闭合或损坏的登记继续拒绝。
   - 无封存 PBS 历史目录继续走 `_pbs_legacy_directories.py` 现有逻辑，不放宽 `ctime` 截止与防搬移门禁，`test_t229_directory_identity.py` 全部既有反例零退化。

### 3. 退役回执失败的结构化诊断归类（`node_targeting.py`）
1. 在 `node_targeting.py:_unobserved_cores()` 中，将 `pbs_retirement.live_verifier(...)` 的 `(ValueError, OSError)` 异常纳入 `_ReservationEvidenceError` 包装范围（与 `read_pbs_reservations` 一致，不吞 `TransportError`）。
2. 在 `_reservation_diagnostic()` 中为退役回执核验失败补充脱敏的固定分类标签（如 `stage='reservation_registry'`、`reason='retirement_unverified'`，同样仅传固定标签给 `redact_stderr`，不泄露任何路径、研究名、主机名或卷 UUID）。
3. 使用前端真实提交 `b79cc2fcac1a2eff9e23c5ab06684fb4d36b0682` 的 `validate_monitor` 与 `validate_targets` 校验带该诊断字段的合成快照与节点候选，确认零报错且拒绝节点保持不可选。

## 不允许

- 不修改 `slurm.py`、不放宽 Slurm `sacct` 身份校验；不新增无封存历史组的人工封存入口；不削弱任何 T229 防错卷/缺卷/防搬移断言。
- 不修改 `AGENTS.md`、前端仓库、本机配置或研究数据；零真实 SSH/SCP。

## 测试

- 新增 `ag/tests/test_t257_pbs_remount_retirement.py`，覆盖：
  1. 合成 PBS 退役回执在仅 `st_dev` 漂移且 T229 封存有效、目录项未变时核验通过；反例（封存缺失/冲突、目录新增或改动任意项导致摘要不符、`st_ino` 变更）均强拒。
  2. 合成 PBS 手动操作（`status`、`fetch`、`submit` 等）在仅 `st_dev` 漂移且原登记已闭合、T229 封存有效时放行，并完整保留在途 `.submit-claim` 与 `UNKNOWN` 预留；反例（封存缺失/冲突、未闭合、完成哈希不符）均强拒。
  3. `pbs_retirement.live_verifier` 失败时，`observe_occupied_account` 与 `candidates` 均透出 `stage='reservation_registry'` 的脱敏诊断而非兜底的 `reservation_reconciliation`，且前端 `b79cc2fc` 的 `validate_monitor` / `validate_targets` 校验通过。
- 同步运行受影响既有定向测试：`test_t229_directory_identity.py`、`test_t256_remount_lease_timeout.py`、`test_node_targeting.py`、`test_pbs_named_unknown_account.py`、`test_autonomy.py`、`test_autonomy_submission.py`、`test_pbs_retirement.py`（如存在）及 `test_core.py`。
- 精确暂存后运行 `--staged` 敏感扫描与 `git diff --cached --check`，全量交同 HEAD GitHub CI。

## 已核对的基线证据与验收边界

- Group-1 的已有退役回执仍能验证原 T229 封存。原身份与当前身份仅 `study_device` 不同。对同卷目录逐项取元数据，在内存中仅按回执设备号恢复摘要口径即可重现原摘要。实现须先核实回执及卷、父根和目录绑定，保留目录项逐项验证、确切作业与账号绑定及实时普查。不能在卷归属不明时归一设备号。
- Group-2 的历史证据已通过。模拟 Group-1 通过后，全库本地核验可到达 Group-3，并在 `_pbs_legacy_directories.py:427` 处需要核对原研究文档内容。已核对的自主归属、事件顺序和时间顺序通过，未触发第 331 行。Group-4 在第 370 行需要原始归档载荷。仅将两份封存载荷哈希视为成立时，后续核验通过，未进入退役分支。这两组的内容核验仍待单独授权，离线回归不充作全账号现场验收。
- 活跃 PBS 组的 284 条旧登记全部闭合且原封存有效。保持取回及具名 PBS 提交各自的正式核验入口。退役回执核验仍须在机器锁外执行，以保留既有实时普查行为。
- Slurm D 的再次状态查询返回一行七列，名称 34 字符，作业与账号绑定均匹配，终态为 `CANCELLED`。终态后重复取消在本地拒绝。不完整取回采用前后两个独立探针并发布唯一回执，三项声明输出均缺失，`facts.json` 标记为 `incomplete`。上轮不匹配未重现，本工单保留既有 Slurm 身份校验。

## 停止条件与交付

- 发现越界、T229 冲突或同一问题修 2 轮仍不通过时立即停步报告。
- PR 首行：`Task: T257`，保持草稿等待独立终审及负责人合并。