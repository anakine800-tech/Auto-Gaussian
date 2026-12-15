# T238：打通节点定向与放宽输入模式的常设策略免弹窗支持

## 1. 问题、目标与背景资料

### 触发情境与问题
在 macOS 计算环境执行日常或半自动提交时，反复出现 `osascript` 原生确认对话框（「不提交」「提交」，300 秒超时默认取消），严重阻塞无人值守流程。经双机排查确认两个代码层原因：

1. 基线中的手动 `--policy` 无法为具名 PBS 节点或放宽输入授权。显式选择规则会直接报错，因此操作者需要另走一次性批准或交互确认流程。
2. 手动或脚本调用 `ag submit` 时省略授权参数，会进入 macOS 确认对话框。脚本可以显式指定有界规则以便即时得到成功或拒绝结果。

### 目标与预期变化
- 手动 `--policy` 选择 `approval.policies`，新增按入口列出的节点名单与放宽输入开关。成功回执记录 `authorization.method=policy`、策略名和规则哈希。
- 自主 `--autonomous-policy` 使用既有 `approval.autonomous_policies`、已确认计划和有效租约。成功回执保持 `authorization.method=autonomy-policy`，以便回执恢复和归属核验继续使用绑定的计划与归属哈希。
- 保持向后兼容与最小权限安全：未显式声明允许节点定向或放宽输入的旧版策略仍维持原有拒绝行为，不悄然扩大历史旧规则的授权面。
- 为脚本与自主调用提供清晰的非交互拒绝路径（例如策略不匹配时明确返回结构化错误码与原因，而不陷入 300 秒 AppleScript 等待）。

### 参考基线与资料
- 参考基线：`main` 提交 `0de87064`（若 T237 先合并，则基于 T237 合并后的 `main` 变基，避免 `submit.py` 冲突）。
- 相关源码：`ag/src/ag/approval.py`（103–129、157–202 行）、`ag/src/ag/submit.py`（563–566、607–608、633–641、705 行）、`ag/src/ag/confirm.py`（5–36 行）、`ag/src/ag/config.py`。

---

## 2. 开工条件与分支规范

- **前置依赖**：与 T237 同改 `ag/src/ag/submit.py`，建议在 **T237 合并后**基于最新 `main` 合并，避免冲突。
- **分支名**：`codex/t238-policy-node-targeting-relaxed`
- **PR 规范**：PR 描述首行必须为 `Task: T238`。
- **工单入库**：将本任务单文件以 `docs/redesign-tasks/T238-policy-approval-node-targeting-and-relaxed.md` 纳入同一 PR。

---

## 3. 允许改动的路径

- `docs/redesign-tasks/T238-policy-approval-node-targeting-and-relaxed.md`
- `ag/src/ag/approval.py`
- `ag/src/ag/submit.py`
- `ag/src/ag/confirm.py`
- `ag/src/ag/config.py`
- `ag/src/ag/cli.py`（仅限提交参数/非交互模式传递，若需要）
- `ag/config.example.toml`、`ag/config.clusters.example.toml`、`ag/README.md`
- `ag/tests/` 下对应测试文件（如 `test_approval.py`、`test_node_targeting.py`、`test_relaxed_attempt.py`、`test_confirm_labels.py` 等）

---

## 4. 实施要求

1. **扩展策略显式能力开关（兼容旧策略）**：
   - 手动规则支持 `allowed_nodes.<cluster>` 精确节点名单和布尔值 `allow_relaxed`。自主规则复用已有 `clusters.<cluster>.nodes` 和 `allow_relaxed`。
   - **向后兼容**：省略新字段的旧策略默认视为不允许节点定向与放宽输入，保留既有拒绝行为与回归测试。
   - 显式开启相应能力的手动策略在通过 study、模板、集群、资源、时限和输入字节核验后，按上述手动回执格式记录。自主路径只补组合回归，保留原有计划绑定、归属核验和 UNKNOWN 恢复。
2. **保持硬安全边界与手动保护**：
   - 不移除输入与确认哈希一致性核验，不绕过 `max_cores` / `max_committed_cores` / `max_queued_cores` 检查。
   - 未显式传入 `--policy` / `--approval` 的常规人工 `ag submit` 与人工 `ag cancel` 继续保留 `confirm.confirm()` 保护。
   - 当调用方显式指定 `--policy`（或处于非交互/自主上下文）但策略校验失败时，立即返回明确拒绝原因（指出缺失哪项策略授权），**不得**降级回落到 `osascript` 弹窗。
3. **提供可直接复用的配置文档与脱敏样例**：
   - 在 `ag/config.example.toml` 与 `ag/README.md` 中补充“具名节点定向入口 + 放宽输入”的常设策略与自主策略配置示例，说明与 `--policy` 的配合用法。

---

## 5. 非目标

- 不修改外部 AI 客户端（如 Codex 本机 `~/.codex/config.toml` 的 `approval_policy` / `sandbox_mode`）配置；该部分在机器运维同步环节单独处理。
- 不取消手动 `ag cancel` 的交互确认保护（自主无弹窗取消在 T239 实现）。
- 不修改前端提交抽屉 UI。

---

## 6. 验收与测试

1. **旧策略向后兼容**：未声明节点定向或放宽输入权限的旧策略用于对应提交时，仍被准确拒绝，且不会触发 `osascript` 弹窗。
2. **新策略免弹窗放行**：
   - 配置显式允许节点定向的策略 + `submit --policy` -> 通过核验、不调用 `confirm.confirm()`、回执记录策略授权。
   - 配置显式允许放宽输入的策略 + `submit --policy` -> 通过核验、不调用 `confirm.confirm()`。
   - 在同一 Attempt 上同时启用具名节点和放宽输入，通过计划绑定的自主策略免弹窗提交，断言回执为 `autonomy-policy` 并核验归属。
3. **非匹配拒绝与手动保护**：
   - 策略范围不匹配（如集群/核数超限）时直接报错返回，不降级弹框。
   - 无 `--policy` / `--approval` 的普通手动 `ag submit` 仍触发 `confirm.confirm()`。
4. **回归测试**：运行 `pytest ag/tests/test_approval.py ag/tests/test_node_targeting.py ag/tests/test_relaxed_attempt.py ag/tests/test_confirm_labels.py` 及新增测试；执行敏感信息扫描。

---

## 7. 真实环境验证

- 合并前按本单执行离线验证。部署后由负责人配置手动规则并验收一条非研究具名节点作业，核对 `--policy` 全程免弹窗且回执为 `authorization.method=policy`。

---

## 8. 停止条件

- 若发现节点定向或放宽输入在 `approval.py` 之外还存在影响回执审计格式或前端解析的耦合点，停止并回报由负责人确认兼容方案。
- 涉及范围外模块改动或同一问题修复两次仍失败时停止回报。

---

## 9. 交付与审阅

- **交付物**：PR、新增策略字段文档与脱敏示例、离线测试与敏感扫描证据。
- **审阅重点**：旧策略是否严格维持拒绝以防权限静默扩大；策略校验失败时是否绝不回落弹框；提交回执的授权审计字段是否完整可追溯。
- **合并顺序**：本批第 3 个合并（紧随 T237）。
