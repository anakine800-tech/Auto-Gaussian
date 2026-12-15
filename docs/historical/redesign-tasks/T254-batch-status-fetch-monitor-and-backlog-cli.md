# T254：状态/取回/监控批量并发提速、分段积压与实测耗时参照

## 分支与目标

- 仓库：`Auto-Gaussian`
- 分支：`codex/t254-batch-status-fetch-monitor`；基于已合入 `T253` 的集成分支 `codex/phase2-t251-t254` 最新 HEAD，一张任务单一个 PR。
- 目标：
  1. **`ag status` 合并探针与批量查询**：单 Attempt 查询由 3–4 次串行 SSH 压为单条 `ProbeBatch`，并支持 `ag status A1 A2 ...` 批量复用同集群查询。
  2. **`ag fetch` 批量元数据探针与多 Attempt 取回**：合并远端多文件存在性/大小/哈希校验探针（大幅削减当前单次不完整取回 20+ 次 SSH 的往返开销），并支持 `ag fetch A1 A2 ...` 批量取回。
  3. **`ag monitor` 单入口合并探针与多入口并发采样**：单入口多条只读命令合成单条 `ProbeBatch`，多集群入口并发采样（大幅缩短整轮刷新耗时），严格保持前端 `ag-monitor/1` 兼容。
  4. **纯本地 CLI 分段积压与实测耗时参照**：新增只读统计命令/子输出，按“结束→取回→审阅→后继就绪”分段列出积压并区分历史归档；输出按入口、核数与任务类型分组的本地历史实测耗时参照。
- 资料：`ag/src/ag/remote.py`、`ag/src/ag/transport.py`、`ag/src/ag/status.py`、`ag/src/ag/fetch.py`、`ag/src/ag/monitor.py`、`ag/src/ag/cli.py`、`ag/src/ag/facts.py`。

## 允许改动的路径

- `ag/src/ag/remote.py`、`ag/src/ag/transport.py`、`ag/src/ag/status.py`、`ag/src/ag/fetch.py`、`ag/src/ag/monitor.py`、`ag/src/ag/cli.py`（及新增纯本地只读统计辅助模块，如 `ag/src/ag/backlog.py` 或并入 `overview.py`）。
- `docs/DEVELOPING.md`、`ag/README.md`：更新批量 `status`/`fetch`、并发监控与分段积压/耗时参照命令说明。
- `ag/tests/`：更新 `READ_OPERATIONS` 白名单测试、批量探针测试、并发监控与本地统计回归。
- `docs/redesign-tasks/T254-batch-status-fetch-monitor-and-backlog-cli.md`：纳入本任务单。

## 要做的

1. **`ag status` 单条 `ProbeBatch` 与批量查询**：
   - 在 `remote.py` 新增固定只读批量探针（复用 `_probe_batch`，加入 `transport.READ_OPERATIONS`）：PBS 将 `ag-start.json`、`ag-exit.json`、`qstat -f <job>`、`output_observation` 合为 1 次 SSH；Slurm 将 `ag-start.json`、`ag-exit.json`、`squeue`/`sacct` 与输出观测合为 1 次 SSH。
   - 保留全部既有状态判定、10/15 秒观察窗口、`UNKNOWN` 晚到绑定与 KEX stderr 处理语义不变。
   - CLI `ag status` 支持一次传入多个 Attempt ID（兼容既有单 ID 用法与 `--json` 输出），同集群多作业复用单次队列观测，单作业异常不污染其余作业状态。
2. **`ag fetch` 批量远端探针与多 Attempt 批量取回**：
   - 在 `remote.py` 与 `fetch.py` 中，将下载前/后的逐文件存在性、大小与 SHA-256 远端元数据检查合并为单条只读 `ProbeBatch`（加入 `READ_OPERATIONS`），覆盖普通 `fetch`、`--add-missing` 与 `--incomplete` 路径。
   - 严格保留全部下载完整性护栏：单文件原子 `.partial` 下载、下载前后远端与本地 SHA-256 逐项核对、不完整取回独占回执绑定与禁静默升级语义。
   - CLI `ag fetch` 支持一次传入多个 Attempt ID，逐单保持独立事务与失败隔离（一单失败保留其 `.partial` 并明确报错，不破坏已成功单的独占发布）。
3. **`ag monitor` 单入口合并 `ProbeBatch` 与多入口并发采样**：
   - 在 `remote.py` 与 `monitor.py` 中，将单入口原本 3–5 条只读采样命令合为单条 `ProbeBatch`（保留 PBS `nodes`、`jobs`、`own_jobs`、`queues` 与存储用法的逐段退出码及 KEX stderr 分类）。
   - 多入口采样改为并发执行（如按入口使用受控线程池），单一慢入口超时或 `SSH 255` 不阻塞其余入口按时落盘；各入口写缓存继续遵守既有 `LOCK_EX` 原子发布锁。
   - **前端兼容硬约束**：`ag-monitor/1` schema、字段名、类型与 `interval_seconds` 范围（`30–600` 秒）保持与 `Auto-Gaussian-Frontend`（`b79cc2fc`）100% 兼容。
4. **纯本地只读分段积压与实测耗时参照**：
   - 新增纯本地零 SSH 统计输出（独立子命令或集成至 `ag overview` / `ag backlog`、`ag timings` 支持 `--json`）：
     - **分段积压**：按“已结束未取回 → 已取回未审阅 → 已审阅待准备后继”分段统计本地各 study 积压时长与清单，并能区分显式历史归档项。
     - **实测耗时参照**：基于本地已完成 Attempt 的 `facts.json`/`status.json`/`manifest.json`，按 `(cluster, cores, task_type, basis_scale)` 分组汇总样本数、中位小时与范围，供选服与估时参考。

## 不允许

- **本单不做**以下已由负责人裁剪的项：运行中长任务步进度/收敛趋势监控、前端科学审阅并列证据页、PBS 集体重启/断电事件批量恢复汇总。
- 不把任何写操作加入 `transport.READ_OPERATIONS`，不给写操作增加自动重试，不弱化 `fetch` 哈希与 `.partial` 隔离。
- 不修改前端仓库，不改变 `ag-monitor/1` 既有字段语义或 `30–600` 秒校验区间。
- 不连接真实集群，不提交真实主机名、集群名、研究名或日志数据。

## 测试

- 单工单本地仅运行受影响的定向测试：
  - `test_core.py`、`test_batched_probes.py`、`test_parent_chk.py`：更新 `READ_OPERATIONS` 白名单断言，验证新增 `ProbeBatch` 的 POSIX `sh -n` 语法、段失败隔离与防伪造信封校验；
  - 假 `Transport` 统计调用次数：断言单次 PBS/Slurm `ag status` SSH 次数降至 1 次、`ag fetch --incomplete` 远端元数据探针合并显著下降、多入口 `ag monitor` 单入口探针合并且慢入口不阻塞快入口；
  - 批量 `status`/`fetch` 的部分失败隔离与单文件哈希不符拒绝回归；
  - 纯本地分段积压与分组耗时参照统计（使用合成 study 夹具）及前端 `ag-monitor/1` 兼容校验测试。
- 精确暂存后仅运行 `--staged` 敏感扫描与 `git diff --cached --check`，禁止单单跑本地全量回归或全仓扫描；全量回归以对应 HEAD 的 GitHub CI 为准。

## 真实环境验证

- 按负责人批准口径离线验证与 CI 全绿后合入集成分支；四单全部合入后，由负责人在发版前统一使用指定 Slurm 入口及恢复开机后的 PBS 完成组合真机验收。

## 停止条件

- 新增 `ProbeBatch` 在目标 POSIX `sh` 下出现兼容性问题、并发监控引入锁争用或破坏 `ag-monitor/1` 校验、或同一测试/CI 连续修 2 轮仍失败时立即停止并报告。

## 合并前审阅与交付

- 需要总控逐行审阅并在最终批次汇总交独立监督方终审。
- 修改 `AGENTS.md`：无。
- PR 描述首行：`Task: T254`。

## 负责人补充约束（2026-12-12）

- `ag fetch` 元数据探针仅可合并同一时点的多文件查询。严格保留下载前与下载后两个独立远端校验时点，逐项核对本地下载字节 SHA-256，并保留 `.partial` 隔离与原有完整性检查。

本批仅在总控逐行审阅通过、同一 HEAD 的 GitHub CI 全绿且暂存区敏感扫描零命中后，由获显式授权的总控合入指定集成分支。最终汇总 PR 保持草稿，交独立监督方终审及负责人合并。全程离线，真机组合验收后置至发版前，先 Slurm，后 PBS。
