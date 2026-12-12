# T248：监控快照增量输出作业分配节点

## 分支与目标

- 仓库：`Auto-Gaussian`
- 分支：`codex/t248-monitor-job-nodes`；基于最新 `main`（核查基线 `3f75a5b560637b4b7054a9474ee664ef40d07a4d`），一张任务单一个 PR。
- 目标：在 `ag-monitor/1` 快照的作业记录（`own.jobs` 与 `cluster.jobs`）中增量输出分配节点列表 `nodes`，使前端服务器详情页能够展示运行中 PBS 作业具体分配在哪些节点上，且不新增任何远程 SSH 命令。
- 资料：`ag/src/ag/pbs.py`（`job_fields`）、`ag/src/ag/monitor.py`（`observation`、`slurm_observation`）、`ag/tests/test_monitor.py`、`ag/tests/test_monitor_all_jobs.py`、`docs/DEVELOPING.md`。
- 与前端配套：与前端 `T249` 共用 `nodes` 字段口径；本单不破坏现行前端 `v4.8.2` 兼容性，应先于或独立于 `T249` 合并。

## 允许改动的路径

- `ag/src/ag/pbs.py`：在 `job_fields()` 中从现有 `exec_host` 提取去重节点列表。
- `ag/src/ag/monitor.py`：将 `nodes` 字段透传至 PBS 作业行，并在 Slurm 作业行中显式填 `None`。
- `ag/tests/test_monitor.py`、`ag/tests/test_monitor_all_jobs.py`（或新增针对本单的监控测试文件）：补充合成回归测试。
- `docs/redesign-tasks/T248-monitor-job-nodes.md`：纳入本任务单。

## 要做的

1. **PBS 作业节点提取（`ag/src/ag/pbs.py`）**：
   - 在 `job_fields()` 返回字典中新增键 `nodes`（类型 `list[str] | None`）。
   - 当作业处于运行或退出中状态（`job_state in ('R', 'E')`）且 `exec_host` 非空时，按 `+` 拆分各槽位项，取每项 `/` 之前的节点名，剔除空串，按**首次出现顺序去重**生成 `list[str]`（例如 `node01/0-7+node01/8-15+node02/0-3` → `['node01', 'node02']`）。
   - `exec_host` 缺失、分配项缺少 `/`、无可识别的节点名、节点名含空白，或作业处于非 `R`/`E` 状态时，`nodes` 为 `None`。`Resource_List.nodes` 只表示请求。
   - 保持现有 `cores`、`cores_kind`、时间与内存解析逻辑完全不变。
2. **监控快照透传（`ag/src/ag/monitor.py`）**：
   - PBS `observation()` 自动继承 `job_fields()` 返回的 `nodes` 字段，确保 `own.jobs` 与 `cluster.jobs` 均包含 `nodes`。
   - Slurm `slurm_observation()` 中每个作业行显式包含 `nodes=None`（本单不修改 `remote.py` 的 `squeue` 格式，不新增或改动任何远程命令）。
   - 保持 `ag-monitor/1` 既有 schema、排序键、500 条截断及脱敏规则不变。
3. **跨仓共同约定（供 `T249` 消费）**：
   - 字段名：`nodes`（位于 `own.jobs[*]` 与 `cluster.jobs[*]`）。
   - `nodes` 可为 `None` 或非空 `list[str]`，列表中每项为不含空白的非空字符串，按首次出现顺序去重。旧快照可以缺省该字段。

## 不允许

- 不修改 `ag/src/ag/remote.py`、`ag/src/ag/transport.py`、`ag/src/ag/submit.py`、`ag/src/ag/status.py`、`ag/src/ag/node_targeting.py` 或任何远程命令。
- 不修改 `ag/templates/`、冻结目录或已有 Attempt；不改变 `ag-monitor/1` 的既有字段语义。
- 不提交真实主机名、真实节点名、用户名、作业号、绝对路径、凭据或研究数据；合成样例使用 `node-a`、`compute-1` 等虚构名。

## 测试

- 新增/补充合成单元测试覆盖：
  1. PBS 单节点多槽位（如 `node-a/0-7+node-a/8-15`）→ `nodes == ['node-a']`。
  2. PBS 跨多节点（如 `node-b/0-3+node-a/0-3+node-b/4-7`）→ `nodes == ['node-b', 'node-a']`（保序去重）。
  3. PBS 排队作业（`Q`/`H`，即使带有 `Resource_List.nodes`）→ `nodes is None`。
  4. PBS 运行作业缺少 `exec_host`、分配项缺少 `/` 或节点名含空白 → `nodes is None`，作业行仍可读取。
  5. Slurm `slurm_observation` 作业行包含 `nodes: None`。
  6. 既有监控与全员作业测试全部通过。
- 单工单推送前本地运行受影响的定向测试和敏感扫描。全量回归以 PR 对应 head 的 GitHub CI 为准。整批收尾或发版前，再在本地统一运行 `PYTHONPATH=ag/src python -m pytest ag/tests skills-next -q -rs`。
- 核对 `ag.__file__` 指向当前工作树；记录解释器版本、完整 head、退出码及实际通过/跳过统计。
- 精确暂存后运行 `python scripts/scan_public.py --staged --terms-file ~/.config/auto-gaussian/sensitive-terms.txt` 与 `git diff --cached --check`，并人工核对 PR 文本与 noreply 提交身份。

## 真实环境验证

- 本单仅修改本地监控快照字段解析，不涉及 `remote.py`、远程命令、提交、状态、取回或证据清单，按开发手册属于**合并前离线验收**，无需合并前集群实测。
- 发布后部署验收：待后续发版并部署至双机后，在监控快照与配套前端（`T249`）中自然核对。

## 停止条件

- 发现需要修改范围外文件（例如需要改动 `remote.py` 或 `node_targeting.py`）；同一问题修两次仍未解决。

## 合并前审阅与交付

- 需要监督方审阅：是（核对与前端 `T249` 的共同字段口径及兼容性）。
- 修改 `AGENTS.md`：无。
- PR 描述第一行：`Task: T248`；写明改动、离线测试结果、敏感扫描结果及与 `T249` 的字段约定。
- 用 `gh pr view <编号> --comments` 读取 `<!-- ag-review head=... -->` 评论，逐条处理并回复；合并由负责人操作。