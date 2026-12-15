# T236：清理旧“四倍核数上限”文档残留与配置样例对齐

## 1. 问题、目标与背景资料

### 触发情境与问题
现行代码与 `AGENTS.md` 第 3 节第 9 条（第 43 行）已支持按集群显式配置 `resources.max_committed_cores` 和 `resources.max_queued_cores`，且早在 T106（`551d3b22` / PR #313）即移除了 T51 的“总核数不超过 `4 × max_cores`”限制。但仓库文档中仍残留过时说明：

- **已核实冲突**：`ag/README.md` 第 188–192 行仍记载“四倍上限”以及“PBS 单作业最多 44 核”，与现行 `config.py`（第 412–423、525–560 行）及 `submit.py`（第 624–628、653–666、745–770 行）实际行为矛盾。
- **实际影响**：AI 代理会话与维护者在阅读文档时会误按 `4 × max_cores`（例如 48 核入口误算为 192 核）核算配额，干扰正常的资源规划与自主提交判断。

### 目标与预期变化
- 全面清理仓库文档与配置样例中过时的“四倍总核数上限”和“PBS 单作业固定 44 核”描述。
- 将文档口径与 `AGENTS.md` 第 43 行及现行源码对齐，清晰说明 `max_cores`、`max_committed_cores`、`max_queued_cores`、`scheduler_max_running_cores` 及同集群多入口取最小值的实际语义。
- 完成后，任何阅读顶层 `README.md`、`ag/README.md`、`docs/` 或示例 TOML 的会话，都不会再得出“存在通用 4 倍总核数硬上限”的错误结论。

### 参考基线与资料
- 参考基线：`main` 提交 `0de87064`（开工前请核实当前远端 `main` HEAD）。
- 现行规则出处：`AGENTS.md` 第 43 行。
- 源码对照：`ag/src/ag/config.py`（412–423、525–560 行）、`ag/src/ag/submit.py`（624–628、653–666、698–700、745–770 行）。

---

## 2. 开工条件与分支规范

- **前置依赖**：无，本批最先合并。
- **分支名**：`codex/t236-docs-resource-cap-alignment`
- **PR 规范**：一张任务单、一个分支、一个 PR；PR 描述首行必须为 `Task: T236`。
- **工单入库**：将本任务单文件以 `docs/redesign-tasks/T236-docs-resource-cap-alignment.md` 纳入同一 PR。

---

## 3. 允许改动的路径

- `docs/redesign-tasks/T236-docs-resource-cap-alignment.md`（纳入本工单）
- `ag/README.md`（修正第 188–192 行及同文档中其他冲突配额说明）
- `README.md`（若检索到过时的四倍上限或 44 核表述则同步修正）
- `ag/config.example.toml`（核对并补充 `max_committed_cores`、`max_queued_cores` 注释与样例）
- `ag/config.clusters.example.toml`（核对多集群样例注释，展示大额度显式配置而不暗示 4 倍限制）
- `docs/` 下现行文档（仅限检出过时四倍核数/44 核描述的现行文档；**不得修改** `archive/` 或历史已归档任务单/CHANGELOG 中的历史记录）

---

## 4. 实施要求

1. **检索并清点残留**：在 `README.md`、`ag/README.md`、`ag/config*.example.toml` 及 `docs/`（排除历史任务单与 `archive/`）中检索 `4 倍`、`四倍`、`4x`、`4 *`、`192`、`44` 等与资源配额相关的过时描述，逐条核对源码行为后修正。
2. **明确现行配额口径**：在 `ag/README.md` 对应章节写清：
   - `resources.max_cores`：单作业核数硬上限，按集群配置，无全局 44 核限制。
   - `resources.max_committed_cores`：运行加排队总核数上限，显式配置时须 `>= max_cores`，无“4 倍上限”；省略时默认等于 `max_cores`。
   - `resources.max_queued_cores`：可选的独立排队核数上限；配置时独立校验，且不应大于实际规划的 `max_committed_cores`。
   - `scheduler_max_running_cores`：标注为调度器侧执行参数，`ag` 仅用于路由参考而不强行拦截。
   - 同实际集群多队列入口共享统计，总上限和排队上限分别取组内已配置值的最小值。
3. **保持示例脱敏**：示例配置中使用匿名集群名与示例数值，不写入任何真实主机名、账号或私有研究环境信息。

---

## 5. 非目标

- 不修改 `ag/src/ag/` 下的任何 Python 产品代码（现行代码已支持任意显式 `max_committed_cores` 与 `max_queued_cores`）。
- 不修改 `archive/` 目录、历史 `CHANGELOG.md` 或已归档的 T51/T106 历史任务单。
- 不在本单修改本机私有配置文件（各机器本地 `~/.config/ag/config.toml` 在对应运维环节单独更新）。

---

## 6. 验收与测试

1. **文档一致性核查**：
   - `ag/README.md` 不再存在“四倍上限”或“PBS 单作业最多 44 核”等与源码冲突的说明。
   - 配置样例中的字段名与 `ag/src/ag/config.py` 的解析字段完全一致（不使用不存在的 `max_total_cores`）。
2. **离线测试与敏感信息扫描**：
   - 运行配置与配额相关回归测试（如 `pytest ag/tests/test_caps.py ag/tests/test_shared_cluster_caps.py ag/tests/test_core.py`）确认配置样例仍可被解析或不受破坏。
   - 按仓库规则执行敏感信息扫描（如 `python ag/tools/scan_sensitive.py` 及暂存区人工核查）。

---

## 7. 真实环境验证

不需要连接计算集群或执行真实作业。

---

## 8. 停止条件

- 若在核查 `config.py` / `submit.py` 时发现现行代码仍存在未察觉的 4 倍上限硬编码或其他会阻断大额度（如排队 1000 核、总额 2000 核）的校验逻辑，立即停止并回报具体文件与行号，由负责人决定是否扩大本单范围。
- 发现改动需越出允许路径或触发敏感词检查异常时停止并回报。

---

## 9. 交付与审阅

- **交付物**：包含工单与文档修正的 PR、检索清点记录、离线测试与敏感扫描结果。
- **审阅重点**：是否遗漏现行文档中的四倍上限表述、字段名是否与代码一致、是否误改历史档案、是否泄露私有信息。
- **合并顺序**：本批第 1 个合并。