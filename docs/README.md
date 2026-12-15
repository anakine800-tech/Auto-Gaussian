# 文档索引

按角色进入。现行约束以 [AGENTS.md](../AGENTS.md) 为准，历史记录用于追溯版本、决策和验证范围。

## 负责人（研究者、合并者）

- [项目入口](../README.md) · [CLI 手册](../ag/README.md) — 安装、配置与日常命令。
- [运维与部署授权](OPERATIONS.md#部署目标与授权适用表) · [发布交接](handoff-v4.md) — 配对版本、备份、验收和回退。
- [CHANGELOG](../CHANGELOG.md) · [前端仓库](https://github.com/anakine800-tech/Auto-Gaussian-Frontend) — 发布内容与配套界面。
- [事实字段](ag-facts-1.md) · [对象及采用记录](ag-catalog-2.md) · [候选诊断](g0.md) — 核对记录含义与兼容边界。
- [角色与审批](DEVELOPING.md#角色与审批) — 授权、签字与合并分工。

## LLM 研究会话

- [Study Skill](../skills-next/auto-g16-study/SKILL.md) · [study.md 模板](../skills-next/auto-g16-study/references/study-md-template.md) — 研究推进与里程碑签字。
- [Recipes Skill](../skills-next/auto-g16-recipes/SKILL.md) · [方法与验收设置](../skills-next/auto-g16-study/references/acceptance-methods.md) — 选卡、核对方法与判据。
- [结构 Skill](../skills-next/auto-g16-structures/SKILL.md) — 结构读入、立体化学与构象准备。
- [TS 工作流](../skills-next/auto-g16-recipes/cards/ts.md) — [初猜](../skills-next/auto-g16-recipes/cards/ts-guess.md)、[搜索与频率](../skills-next/auto-g16-recipes/cards/ts-search.md)、[IRC 与端点](../skills-next/auto-g16-recipes/cards/irc.md)。

## Codex 开发

1. [AGENTS.md](../AGENTS.md) — 硬内核、范围与 Git 规则。
2. 本次任务单。新工单用 [模板](redesign-tasks/TEMPLATE.md)，待办见 [open-tasks.txt](redesign-tasks/open-tasks.txt)。
3. [开发手册](DEVELOPING.md) — 模块、操作顺序及验证流程。
4. [开发与现场经验](LESSONS.md) — 已知故障与回归边界。

## 审阅者

- [安全硬内核](../AGENTS.md#3-硬内核任何情况下都不能违反) · [测试与敏感信息](DEVELOPING.md#测试与敏感信息) — 核对差异的风险和证据覆盖。
- [PR 与发布](DEVELOPING.md#pr-与发布) · [卡片一致性测试](../skills-next/tests/test_card_consistency.py) — 审阅格式与现有检查。

## 历史文档

- [历史流程验收](handoff-v4.md#验收与验证状态) · [发布记录](../CHANGELOG.md) · [历次运维交接](OPERATIONS.md#1-标准更新步骤)。
- [v4 改造记录](REDESIGN-PLAN.md) · [开发任务单](redesign-tasks/)。旧版归档保存在 Git 基线 `db8f611db5b771e8f40e05281b73dd72592ecb42`（`v4.9.0`），归档标签 `archive-snapshot-202612` 待负责人创建。
- [调研目录](research/) · [ORCA 接入调研](research/orca.md) · [仓库瘦身评估](research/repo-slimming.md)。
- [TS 初猜指南整理版](../skills-next/auto-g16-recipes/references/ts-initial-guess-guide.md) — 来源、章节去向及更正。
