# T252：解除 999 序号上限、自由资源与节点解绑及派发追溯

## 分支与目标

- 仓库：`Auto-Gaussian`
- 分支：`codex/t252-resource-node-unbinding`；基于已合入 `T251` 的集成分支 `codex/phase2-t251-t254` 最新 HEAD，一张任务单一个 PR。
- 目标：
  1. 解除单个 study 最多 999 个 Attempt 的硬编码上限（1–999 保持 3 位格式完全兼容，1000 起无缝扩展为 4 位及以上）。
  2. 解绑固定 `RESOURCE_TIERS`、200 GB `pbs_max_mem_gb`、`mem = 2 × cores`、`TARGETED_TEMPLATES` 模板限制与 `multiwfn` 绑定单一入口限制，支持命令行自由指定 `--cores`、`--mem-gb` 与 `--target-node`（PBS/Slurm 通用）。
  3. 放行“已分配内存未知”且总规格/已知下界满足的节点提交（被调度器拒单后记录拒单节点供回避）；允许 `remaining_nodes` / 手动节点按需显式排队占位；解除 `prepare` 对节点瞬时占用的硬拦截。
  4. 补充 `replacement_of` 替代包追溯与派发前等待原因记录，解除 `route.py` 硬编码的全局排队上限 `2`。
- 资料：`ag/src/ag/attempt.py`、`ag/src/ag/config.py`、`ag/src/ag/node_targeting.py`、`ag/src/ag/route.py`、`ag/src/ag/submit.py`、`ag/src/ag/render.py`、`ag/src/ag/cli.py`、`ag/src/ag/study.py`、`ag/src/ag/facts.py`。

## 允许改动的路径

- `ag/src/ag/nci_report.py` 仅允许在 `prepare_inputs` 解除 Multiwfn 的 `default` 单入口硬编码及同步修正该错误提示，仍须校验 PBS 调度器。

- `ag/src/ag/attempt.py`、`ag/src/ag/study.py`、`ag/src/ag/config.py`、`ag/src/ag/node_targeting.py`、`ag/src/ag/route.py`、`ag/src/ag/submit.py`、`ag/src/ag/render.py`、`ag/src/ag/cli.py`、`ag/src/ag/facts.py`（及引用 3 位序号正则的只读解析辅助模块）。
- `docs/DEVELOPING.md`、`ag/README.md`：更新自由资源、节点排队、序号扩位与 `replacement_of` 文档说明。
- `ag/tests/`：补充定向单测与兼容性回归。
- `docs/redesign-tasks/T252-resource-node-unbinding-and-sequence-expansion.md`：纳入本任务单。

## 要做的

1. **解除单 study 999 序号硬编码上限**：
   - 修改 `attempt.py` 中 `range(1, 1000)` 序号分配逻辑：1–999 仍生成 3 位 `.sequence-001`..`.sequence-999` 与 `<study>-001-<tag>`，完全兼容历史研究；达到 1000 及以上时自动使用不补零的自然位数（如 `.sequence-1000`、`<study>-1000-<tag>`），并同步检查全仓库所有假设序号恰为 3 位数字的正则、排序与查找逻辑（确保按数值顺序排序，不出现字典序 `"1000" < "999"` 错乱）。
2. **自定义 `--cores` / `--mem-gb` 与命令行 `--target-node`**：
   - `ag prepare` 保留既有 `--tier` 完全兼容，同时支持显式传入 `--cores <N>`、`--mem-gb <M>`（可单独或组合覆写，Gaussian 自动 `%nprocshared`/`%mem` 同步按实配值计算）。
   - 解除 `config.py` 中 `pbs_max_mem_gb` 的 120–200 GB 硬编码上下限（改为正整数上界配置），解除 `node_targeting.py` 的 `mem_gb = cores * 2` 绑定，解除 `TARGETED_TEMPLATES` 仅限 `gaussian`/`formchk` 的限制（允许 xTB/CREST/Multiwfn 等审阅模板指定节点），解除 `route.py` 将 `multiwfn` 写死在 `'default'` 入口的限制，并将 `route.py` 中写死的 `len(queued) >= 2` 改为可配置项（保留默认行为与兼容）。
   - 支持 PBS 与 Slurm 通过命令行 `--target-node` 指定目标节点（Slurm 在模板渲染层按既有安全转义映射 `--nodelist`），同时**严格强制校验单作业 `max_cores`、全账号 `max_committed_cores`/`max_queued_cores` 及 `denied_nodes` 站点禁令**（任何禁令节点均绝对拒绝）。
3. **内存未知放行、允许排队占位与解绑 `prepare` 瞬时占用**：
   - 在 `node_targeting.admission()` 中：当目标节点总核数/总内存满足需求且已知已分配内存下界未超限时，不再因“节点上其他作业已分配内存未知”而拦截提交；若 `qsub` 明确拒单导致 `failed_presubmit`，在状态/日志中结构化记录拒单节点与原因，便于会话回避该节点并以新 Attempt 重投。
   - 支持对 `remaining_nodes` 或手动指定节点按显式开关/策略允许排队占位（即使当前节点空余核数为 0，只要全账号 committed/queued 上限与单节点总规格满足即放行排队）。
   - **`prepare` 阶段解绑瞬时占用**：`ag prepare` 仍校验静态节点规格、`denied_nodes`、`max_cores` 与壁钟上限，不再因监控缓存显示节点当前正忙而阻断打包（支持在取消旧作业的同时并行准备新 Attempt），实时准入统一由 `ag submit` 执行。
4. **替代包与派发前等待追溯**：
   - `ag prepare` 支持可选 `--replacement-of <ATTEMPT_ID>`，校验目标 Attempt 属于同一 study 并写入 `manifest.json` 与 `journal.jsonl`。
   - `ag submit` 与 `journal.jsonl` 清晰记录批准/准备至派发间的等待原因标记（缺失原因时显式标 `unknown`，不臆测）。
5. **前端向后兼容护栏（必须核对）**：
   - `ag-monitor/1` 快照与 `ag clusters --json` 输出继续保留既有 `RESOURCE_TIERS` 与 `node_targeting` 比例字段格式，确保 `Auto-Gaussian-Frontend`（基线 `b79cc2fc`）的 `validate_monitor` 与 `actions.py` 零报错。

## 不允许

- 不弱化单作业 `max_cores`、全账号 `max_committed_cores`/`max_queued_cores`、`denied_nodes` 站点禁令或任何 6 条硬内核。
- 不破坏现有 `--tier` 提交流程及历史 3 位序号 Attempt 的读取、校验与排序。
- 不修改前端仓库，不破坏 `ag-monitor/1` 既有字段类型或 `30–600` 秒区间校验。
- 不连接真实集群，不提交真实节点名、集群名或研究数据。

## 测试

- 单工单本地仅运行受影响的定向测试：
  - 序号 998 → 999 → 1000 → 1001 分配、查找、排序与既有 3 位 Attempt 兼容测试；
  - 自定义 `--cores`/`--mem-gb`/`--target-node`（含超 `max_cores`、命中 `denied_nodes` 必拒；含 PBS/Slurm 模板渲染字节核验）；
  - 内存未知放行与 `qsub:` 拒单记录、`remaining_nodes` 满载显式排队、`prepare` 节点忙碌时不阻断但 `submit` 仍做实时准入；
  - `--replacement-of` 追溯与监控快照前端兼容性测试。
- 精确暂存后仅运行 `--staged` 敏感扫描与 `git diff --cached --check`，禁止单单跑本地全量回归或全仓扫描；全量回归以对应 HEAD 的 GitHub CI 为准。

## 真实环境验证

- 按负责人批准口径离线验证与 CI 全绿后合入集成分支；自由资源与节点排队真机验证统一纳入发版前 Slurm/PBS 组合验收。

## 停止条件

- 改动导致现有模板渲染破坏默认行为、破坏前端快照校验、或同一测试/CI 连续修 2 轮仍失败时立即停止并报告。

## 合并前审阅与交付

- 需要总控逐行审阅并在最终批次汇总交独立监督方终审。
- 修改 `AGENTS.md`：无。
- PR 描述首行：`Task: T252`。

## 负责人补充约束（2026-12-12）

- 保留 `allowed_templates`、`programs.multiwfn` 配置可用性、父 chk 绑定和全部科学核验。补充非 `default` PBS 入口通过、Slurm 与未配置 Multiwfn 入口拒绝的定向回归。
- Slurm 的 `--target-node` 仅用于 CLI、manifest 与 `job.slurm` 渲染。严禁在 `ag clusters --json` 或 `ag-monitor/1` 为 Slurm 输出 `node_targeting`。补充合成回归断言，兼容前端基线 `b79cc2fc` 的 `autog_frontend/actions.py` 第 229 行校验。

本批仅在总控逐行审阅通过、同一 HEAD 的 GitHub CI 全绿且暂存区敏感扫描零命中后，由获显式授权的总控合入指定集成分支。最终汇总 PR 保持草稿，交独立监督方终审及负责人合并。全程离线，真机组合验收后置至发版前，先 Slurm，后 PBS。
