# T253：修复 PBS 监控换代竞态误杀提交与热路径全盘扫盘优化

## 分支与目标

- 仓库：`Auto-Gaussian`
- 分支：`codex/t253-pbs-monitor-race-and-hotpath`；基于已合入 `T252` 的集成分支 `codex/phase2-t251-t254` 最新 HEAD，一张任务单一个 PR。
- 目标：
  1. **根治 PBS 预留复核撞上后台监控快照换代误杀提交的竞态缺陷**：读取本地监控快照与 `monitor.publish()` 轮换加共享锁协调，并在提交前两处 PBS 复核中对监控文件换代错误提供**至多一次有界只读重采样兜底**，避免无害的后台刷新把已写 `.submit-claim` 的正常 Attempt 烧废成 `failed_presubmit`。
  2. **消除热路径常态全盘扫盘**：移除 `status.inventory()`、`budget.read()` 常态遍历全机 `studies_root` 的空转开销，并优化对数千份历史已完成 `manual-writers` 登记文件的重复扫描。
- 资料：`ag/src/ag/monitor.py`、`ag/src/ag/node_targeting.py`、`ag/src/ag/submit.py`、`ag/src/ag/status.py`、`ag/src/ag/budget.py`、`ag/src/ag/locks.py`、`ag/src/ag/autonomy_submission.py`。

## 允许改动的路径

- 负责人补充批准修改 `ag/src/ag/autonomy_submission.py`，仅限监控快照 `LOCK_SH` 读锁协调、有界只读重采样配合与 `manual-writers` 热路径读取优化。禁止改动无关自主状态机或删除 APFS 和 pbs-retirement 模块。

- `ag/src/ag/monitor.py`、`ag/src/ag/node_targeting.py`、`ag/src/ag/submit.py`、`ag/src/ag/status.py`、`ag/src/ag/budget.py`、`ag/src/ag/locks.py`、`ag/src/ag/attempt.py`（仅热路径登记索引/读取优化）。
- `docs/DEVELOPING.md`：补充监控快照读锁协调、单次有界只读重采样与热路径对账边界说明。
- `ag/tests/`：补充并发换代竞态回归与热路径扫盘计数测试。
- `docs/redesign-tasks/T253-pbs-monitor-race-fix-and-hotpath-scan-cleanup.md`：纳入本任务单。

## 要做的

1. **PBS 监控快照换代竞态根治（锁协调 + 有界重采样兜底）**：
   - 在 `monitor.py` 与读取监控缓存/预留的路径中：与 `monitor.publish()` 轮换 `latest.json`/`previous.json` 所持的 `LOCK_EX` 协调，读取端获取短时 `LOCK_SH` 原子完成一次快照集合读取，从根源消除读写撕裂。
   - 在 `submit.py` / `node_targeting.py` 确认后与上传后至 `qsub` 前的两处 PBS 复核中：若仍检测到监控快照在预留读取窗口内发生换代（明确识别换代类异常，不吞掉容量超限、身份变更、SSH 错误、哈希不符或 `UNKNOWN`），执行**至多一次只读重采样**（重新完整获取实时队列、节点、本人作业清单与本地预留）；新一轮全部通过才继续派发，若第二次仍遇到换代或任一条件不满足则立即中止并保留原错误交人。
   - 严格保证：重采样仅限只读探针，**上传（`scp`）与 `qsub`/`sbatch` 派发保持严格单次、零自动重试**。
2. **消除 `status.inventory()` 与 `budget.read()` 常态全盘扫盘**：
   - `status.inventory()` / `check_local_inventory()`：提交热路径仅校验本次目标 Attempt 与活跃在途记录，不再每次全盘遍历 `studies_root/*/attempts/*`；完整全库体检留给 `ag doctor` 或显式校验命令。
   - `budget.read()`：当 Slurm 台账文件存在且结构完整时，常态读取仅核对台账中 `state == 'reserved'` 的活跃预留条目（不漏算在途与 `UNKNOWN` 核时），不再每次监控或提交都全盘扫 `studies_root` 寻找遗漏 `.submit-claim`；台账缺失、损坏或运行 `ag doctor` 时仍执行完整全库重建/核对。
3. **优化海量历史 `manual-writers` 热路径扫描**：
   - 针对本机 `manual-writers` 长期积累数千份历史记录的现状，在 `_unobserved_cores()` 与相关读取路径中优化筛选/缓存策略（例如优先按活跃 PID/时间窗或轻量索引跳过早已结案且无在途预留的历史记录），**严禁删除磁盘上任何历史登记原件**，且不得漏算任何活跃在途或 `UNKNOWN` 预留核数。

## 不允许

- **本单不做**“把提交从 6 次 SSH 压到 3 次 SSH”或取消提交后 `observe()`（负责人已决定砍掉该项以聚焦稳定性）。
- **本单不删除** APFS/FSEvents 历史取证与 `pbs-retirement` 模块（本机仍有生效退役记录与索引）。
- 不得把重采样扩大到容量拒绝、身份变化、哈希不符、SSH 错误、上传或 `qsub` 写操作。
- 不破坏 `ag-monitor/1` 格式与前端 `b79cc2fc` 兼容性；不连接真实集群。

## 测试

- 单工单本地仅运行受影响的定向测试：
  - 模拟监控快照在确认后和上传后 `qsub` 前换代：验证 `LOCK_SH` 保护生效；验证单次换代经只读重采样一次后成功派发（且 `upload`/`submit` 仍严格各 1 次）；验证连续两次换代正确中止且不派发；验证重采样后若容量超限或身份变更必拒；
  - `status.inventory()` 与 `budget.read()` 断言不再全盘遍历历史已终结 Attempt，同时不漏算 `reserved` / `UNKNOWN` 预留，台账缺失时仍能全量核对；
  - 大量（如合成 500+）历史 `manual-writers` 下的 `_unobserved_cores()` 正确性与扫描次数回归。
- 精确暂存后仅运行 `--staged` 敏感扫描与 `git diff --cached --check`，禁止单单跑本地全量回归或全仓扫描；全量回归以对应 HEAD 的 GitHub CI 为准。

## 真实环境验证

- 按负责人批准口径离线验证与 CI 全绿后合入集成分支；PBS 监控并发复核真机验证统一纳入发版前组合验收。

## 停止条件

- 锁协调导致死锁风险、重采样误吞非换代安全错误、或同一测试/CI 连续修 2 轮仍失败时立即停止并报告。

## 合并前审阅与交付

- 需要总控逐行审阅并在最终批次汇总交独立监督方终审。
- 修改 `AGENTS.md`：无。
- PR 描述首行：`Task: T253`。

## 负责人补充约束（2026-12-12）

- `budget.read()` 常态核对 reserved 条目并联动核对活跃在途写入登记。不得漏算已创建 `.submit-claim` 但尚未落入台账的孤儿预留。台账缺失、损坏或运行 `ag doctor` 时仍须全库对账。

本批仅在总控逐行审阅通过、同一 HEAD 的 GitHub CI 全绿且暂存区敏感扫描零命中后，由获显式授权的总控合入指定集成分支。最终汇总 PR 保持草稿，交独立监督方终审及负责人合并。全程离线，真机组合验收后置至发版前，先 Slurm，后 PBS。
