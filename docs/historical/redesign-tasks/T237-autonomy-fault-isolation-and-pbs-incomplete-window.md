# T237：自主运行单对象异常隔离与 PBS 不完整取回观察窗口可配化

## 1. 问题、目标与背景资料

### 触发情境与问题
在长周期无人值守自主运行中，当前实现存在过度保守的“局部异常连坐整轮暂停（`paused`）”以及过长的 PBS 不完整取回等待门槛，导致日常高频中断：

1. **已接受具名 PBS 作业查落点断链一次即暂停整轮（已核实）**：`submit.py`（第 118–129、393–416、582–593 行）中，具名 PBS 作业已被调度器接受并保存确切绑定，但在随后的落点查询发生一次瞬态 SSH 断链时，`report_autonomous_transport()` 因 `dispatched=True` 直接调用 `pause_if_current_owner()` 暂停整轮。
2. **单对象校验错误与普通异常连坐整轮（已核实）**：`autonomy_submission.py`（第 237–245、1923–1941 行）、`attempt.py`（第 198–213 行）、`submit.py`（第 574–594 行）和 `autonomy.py`（第 913–928、1073–1083 行）中，部分仅涉及单个对象的 `_require()` 抛出普通 `ValueError` 或单次操作 `OSError`，被外层兜底分支一律按整轮异常写入 `paused`，而非仅通过 `ObjectRefused` 隔离该对象。
3. **`UNKNOWN` 作业直接停死整轮且缺少自动核清闭环（已核实 + 负责人决定 2A）**：`submit.py`（第 819–862 行）和 `autonomy.py`（第 517–546 行）在单次派发结果不确定产生 `UNKNOWN` 时直接将整轮设为 `paused`，阻塞同轮所有其他无关对象的正常推进。
4. **PBS 无 `ag-exit.json` 时的 300 秒硬编码二次观察（已核实）**：`fetch.py` 第 316 行与 `autonomy_submission.py` 第 1548 行硬编码 300 秒稳定观察间隔，且不允许明确的 `Normal termination` / `Error termination` 尾标绕过；配合长间隔采样会导致故障补救严重滞后。
5. **停止规则混用（已核实）**：`AGENTS.md` 中第 3 节第 40 行（临时只读查看）和第 5 节第 74 行（开发会话真实环境）的“异常即停”容易被自主研究会话误用，覆盖第 3 节第 53–57 行的自主容错与补救规则。

### 负责人明确决定（本单必须落地）
- **采取“整轮不停、单对象隔离 + 自动核清”方案（方案 2A）**：
  - 保留核心安全底线：**Attempt 至多提交一次、输入与确认哈希一致、远端目录不覆盖、确切作业绑定、资源统计边界**。
  - 单作业故障、`UNKNOWN`、已接受作业的落点查询瞬断，均**只隔离受影响对象本身**，同轮其余无关对象继续自主推进。
  - 对 `UNKNOWN` 对象支持后续轮次自动只读核对调度器与远端状态；一旦取得明确“队列中无该作业且未产生活跃运行”的核清证据，允许自动为该对象新建下一个 Attempt 重新提交（独立新目录，不覆写原远端目录），无需人工恢复整轮。

### 参考基线与资料
- 参考基线：`main` 提交 `0de87064`（建议在 T236 合并后基于最新 `main` 开分支）。
- 相关源码：`ag/src/ag/submit.py`、`ag/src/ag/autonomy.py`、`ag/src/ag/autonomy_submission.py`、`ag/src/ag/attempt.py`、`ag/src/ag/fetch.py`、`ag/src/ag/status.py`、`ag/src/ag/observation_remote.py`、`ag/src/ag/config.py`、`AGENTS.md`。

---

## 2. 开工条件与分支规范

- **前置依赖**：无强代码依赖；建议在 T236 之后合并，作为 T238 / T239 的异常隔离基线。
- **分支名**：`codex/t237-autonomy-fault-isolation`
- **PR 规范**：PR 描述首行必须为 `Task: T237`。
- **工单入库**：将本任务单文件以 `docs/redesign-tasks/T237-autonomy-fault-isolation-and-pbs-incomplete-window.md` 纳入同一 PR。

---

## 3. 允许改动的路径

- `docs/redesign-tasks/T237-autonomy-fault-isolation-and-pbs-incomplete-window.md`
- `ag/src/ag/submit.py`
- `ag/src/ag/autonomy.py`
- `ag/src/ag/autonomy_submission.py`
- `ag/src/ag/_autonomy_store.py`（若需持久化单对象隔离/`UNKNOWN` 自动核清状态）
- `ag/src/ag/attempt.py`
- `ag/src/ag/fetch.py`
- `ag/src/ag/status.py`
- `ag/src/ag/observation_remote.py`
- `ag/src/ag/config.py`
- `ag/config.example.toml`、`ag/config.clusters.example.toml`
- `AGENTS.md`、`ag/README.md`、`docs/` 下对应的自主运行卡/说明文档
- `ag/tests/` 下对应测试文件与新增回归测试

---

## 4. 实施要求

### 4.1 已接受具名 PBS 作业的落点查询断链不再暂停整轮
- 当具名 PBS 作业已拿到调度器接受回执并建立确切绑定，后续仅在查询落点时遭遇瞬态传输失败（如 SSH 超时、`Broken pipe`、`Connection closed`）时：
  - 保留确切作业绑定与资源预留，将落点状态标记为 `unverified`。
  - **不得**因该次落点查询失败调用 `pause_if_current_owner()` 暂停整轮。
  - 在后续正常轮询/状态检查时允许自动补查并回填落点信息。

### 4.2 单对象异常与整轮硬故障严格分流
- 梳理 `autonomy_submission.py`、`attempt.py`、`submit.py` 和 `autonomy.py` 中的异常捕获边界：
  - **仅隔离单对象（不写整轮 `paused`）**：单个对象的补救来源校验失败、单对象本地准备/解析异常、单对象派发前瞬态 SSH 超时、单对象 `UNKNOWN` 冻结、单对象达到重试上限。以上情况均应登记在对应对象记录中（可追踪原因与次数），让同一轮次中的其他无关对象正常继续调度、观察、取回与补救。
  - **保留整轮 `paused`（真正全局硬红线）**：计划哈希/版本/有效期失效、写动作期间授权被撤回或变更、显式预算上限触发（如轮次消费硬红线）、以及连续多轮所有可用传输入口彻底不可达等全局级故障。
- 若存在全局/单对象共用的 `_require()`，明确拆分为整轮级与对象级校验，避免单对象 `ValueError` 被外层误判为全局故障。

### 4.3 `UNKNOWN` 单对象冻结与自动只读核清闭环
- 派发越界后产生 `UNKNOWN` 时：
  - **不暂停整轮**，改为将受影响对象与该 Attempt 标记为对象级 `unknown_pending_reconcile`（冻结该对象的新增提交，保留其保守资源计占，避免重复提交或核数穿透）。
  - 后续唤醒自动对该 `UNKNOWN` Attempt 执行只读核查（结合已有 T227 连续监控证据或调度器精确只读查询与远端目录检查）：
    - 若发现作业实际已入队/运行并可建立确切绑定，则恢复为正常跟踪状态；
    - 若连续核验确认调度器中确实无此作业、且远端不存在正在写入的活动运行证据，则自动解除该对象的 `UNKNOWN` 冻结（保留原 Attempt 为已核清终止记录并释放保守预留），允许后续调度为该对象**新建下一个 Attempt**（新目录）重新提交；
    - 若证据矛盾或无法确认，则维持该对象单独冻结并记录待人工查看，**绝不影响同轮其他对象**。

### 4.4 PBS 无回执 `fetch --incomplete` 观察窗口可配化与终态快速通道
- 取消 `fetch.py`（第 316 行）与 `autonomy_submission.py`（第 1548 行）中写死的 300 秒常量，改为通过配置读取（建议支持集群级/全局配置项，如 `incomplete_observe_interval_sec`，并设合理的兼容默认值与安全下限，如默认 `60` 秒或可显式调低至 `30–60` 秒；具体字段命名由开发对齐现有 `config.py` 风格后在文档标明）。
- 当 PBS 作业无 `ag-exit.json`、调度器查无此作业或已为 `C` 状态时：
  - 若远端 `.log` 尾部已明确出现 Gaussian `Normal termination` 或 `Error termination` 标记，且两次短间隔读取确认文件大小与 `mtime` 未变化（例如间隔满足较短安全确认阈值或单次复读确认，无需硬等 300 秒），允许通过不完整取回/终态取回校验进入后续补救流程。
  - 若无明确终止标记（疑似被强杀或静默中断），则按可配置的 `incomplete_observe_interval_sec` 执行双次观察比对，且保持非阻塞（证据未满时间差时记录基线并立刻跳过该对象继续处理其他对象，绝不 `sleep` 阻塞循环）。
- 保留对存在 `ag-exit.json` 作业的既有快速路径，不影响 Slurm 既有的 `squeue` + `sacct` 路径。

### 4.5 明确 `AGENTS.md` 与运行卡的停机边界
- 在 `AGENTS.md` 中清晰区分：
  - 开发会话真实环境验证（第 5 节）与临时手动只读查看（第 3 节第 40 行）的“异常即停”；
  - 已显式启用的自主研究轮次（第 3 节第 53–57 行）遵循“单对象异常隔离、瞬态断链不连坐、仅全局红线暂停整轮”。
- 同步更新自主运行卡中提及 300 秒硬等待与跨对象停轮的过时描述，与新实现保持一致。

---

## 5. 非目标

- 不改变单 Attempt 至多提交一次、远端不覆盖、输入哈希校验和账号级核数上限等硬内核。
- 不在本单修改常设策略对节点定向/放宽输入的准入规则（由 T238 处理）。
- 不在本单实现自主取消与改投功能（由 T239 处理）。
- 不修改监控守护进程 `monitor.py` 的核心采样架构。

---

## 6. 验收与测试

开发会话需补充并运行覆盖以下场景的离线自动化测试（`pytest`）：

1. **已接受具名 PBS 作业查落点断链**：模拟 `submit` 已获 PBS 作业号后落点查询抛瞬态传输异常 -> 断言作业绑定保留、落点为 `unverified`、**轮次状态保持活跃（非 `paused`）**，同轮下一个对象可正常继续。
2. **单对象校验异常隔离**：模拟对象 A 在准备/补救来源校验中触发单对象错误 -> 断言对象 A 被记录隔离、轮次不暂停、对象 B 在同一轮正常提交。
3. **全局硬故障仍暂停**：模拟计划哈希变更、授权过期或轮次消费硬红线 -> 断言仍原子写入 `paused`。
4. **`UNKNOWN` 隔离与自动核清闭环**：
   - 对象 A 派发越界产生 `UNKNOWN` -> 对象 A 冻结并保留保守预留，轮次不暂停，对象 B 正常推进；
   - 后续模拟调度器与远端证据确认对象 A 无活跃作业 -> 自动核清并允许为对象 A 新建下一个 Attempt，不覆写旧 Attempt 目录；
   - 模拟核清证据矛盾 -> 对象 A 保持单独冻结，不影响对象 B。
5. **PBS 不完整取回窗口与终态快速通道**：
   - 配置自定义短窗口（如 60 秒）时，`fetch --incomplete` 与 `autonomy_submission` 均按配置生效而非硬编码 300 秒；
   - 缺少 `ag-exit.json` 但 `.log` 已有 `Error termination` 且调度器无作业、输出稳定 -> 可跳过 300 秒硬等待进入补救；
   - 输出仍在增长（大小/`mtime` 变化）-> 仍正确拒绝取回并重建基线。
6. **回归套件**：重点运行 `test_autonomy.py`、`test_autonomy_submission.py`、`test_incomplete_fetch.py`、`test_node_start_placement.py`、`test_unknown_start_binding.py`、`test_remote_observation.py` 及新增用例；执行敏感信息扫描。

---

## 7. 真实环境验证

- **是否需要**：合并前以完整离线测试和回放夹具为主；涉及 PBS 真实行为的短窗口不完整取回与 `unverified` 落点补查，可在合并后部署前的非研究测试窗口做一次最小只读/非研究作业核验（需负责人另行授权，本单不自动授权操作集群或研究 study）。
- **停止条件**：非研究核验若出现重复提交同一 Attempt、远端文件被覆写或预留核数泄漏，立即停止并回报。

---

## 8. 停止条件

- 若梳理异常链路时发现需要改动超出第 3 节允许范围的核心模块，或改动会破坏既有硬内核，立即停止并回报。
- 同一测试回归反复修复两次仍失败时停止并说明阻塞。

---

## 9. 交付与审阅

- **交付物**：PR、离线测试命令与通过记录、新增配置项清单及文档更新说明、敏感扫描核查记录。
- **审阅重点**：是否还有漏网的单对象 `ValueError`/`OSError` 会把整轮打成 `paused`；`UNKNOWN` 自动核清是否严格保证绝不原位复投或覆写远端文件；保守预留是否在核清后准确释放且无双计/漏计；`fetch.py` 与 `autonomy_submission.py` 的窗口配置是否读取同一来源避免口径分裂。
- **合并顺序**：本批第 2 个合并（T236 之后，T239 之前）。