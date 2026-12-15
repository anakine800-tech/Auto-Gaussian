# T241：GitHub 门面信息与核心文档精简对齐

## 1. 问题、目标与基线事实

### 1.1 问题背景

`Auto-Gaussian` 自 `v4.8.2` 以来已陆续合入 WO02 与 T236–T240，但面向外部读者与协作者的核心入口文档存在两类问题：
1. **顶层 `README.md` 结构臃肿**：目前平铺 15 个章节，混杂了按版本增量堆叠的“新增命令用法与证据维护”、专项算法细节（如 QST2、G0）、阶段性验收状态与版本历史，新读者和使用者难以快速看清项目定位、安全硬内核与日常入口。
2. **文档与当前源码存在已核实的漂移**：
   - `README.md` 仍以 `v4.8.2` 为口径，写着「自主取消和自主改投尚未启用」，与已合入的 T239（显式启用的轻量排队改投）和 T240（手动 `ag cancel` 受控免弹窗授权与独立取消策略）不一致。
   - `docs/DEVELOPING.md` 仍保留 T238 之前对手动策略具名 PBS 节点与放宽输入的限制描述。
   - GitHub 仓库主页（About 描述、Topics）仍停留在早期 `Auto-G16` / 单一 `RTwin/PBS` 表述且缺少 Topics 标签。

### 1.2 任务目标

1. **精简并重组顶层 `README.md`**：压缩为 6–7 个聚焦、易扫读的章节，把细碎命令用法、专项功能说明与历史记录妥善下沉或指向既有二级文档，确保**下沉而不丢弃有效信息**。
2. **消除已核实的文档与代码漂移**：将 `README.md`、`docs/DEVELOPING.md`、`ag/README.md`（按需）与 `docs/README.md` 对齐至当前 `main`（含 WO02、T236–T240）的实际行为与准确验证边界。
3. **整理 GitHub 主页元数据更新建议**：在 PR 说明中给出脱敏、可直接审阅执行的仓库 About 描述与 Topics 建议（不直接改动线上仓库设置，由负责人审阅后自行更新）。

### 1.3 已核实基线事实

- 目标仓库：`Auto-Gaussian`（前端仓库 `Auto-Gaussian-Frontend` 与 `v4.8.2` 一致，本单不改前端代码）。
- 核实基线：`origin/main` = `4e93dab4c761ded00b0ac5c8b61d6b92bdcef557`（已合并 T240 PR #418）。
- 自 `v4.8.2`（`7d4774b01b038bf7f074ae5b5392e1d7049d2254`）起已合入 `main` 的后端关键能力：
  - **WO02**（PR #413）：避免确定性 SSH 重试、恢复过期 mux socket、批量探针。
  - **T236**（PR #414）：集群资源上限文档对齐。
  - **T237**（PR #416）：自主对象故障隔离、不确定派发与跨唤醒 UNKNOWN 对账。
  - **T238**（PR #415）：手动提交策略显式支持按集群配置 `allowed_nodes` 与 `allow_relaxed`。
  - **T239**（PR #417）：轻量排队改投（`ag autonomy reroute` / `reroute-sweep`，先取得新 Attempt 确切绑定再取消旧作业；当前为离线与 CI 验证，真实集群验证待另行授权；T187 已关闭并由 T239 替代）。
  - **T240**（PR #418）：手动 `ag cancel` 受控免弹窗路径（`ag approve-cancel` / `--approval` 与独立本机策略 `approval.cancel_policies.<name>` / `--policy`；保留 `.cancel-claim` 一次性约束、零静默回退弹窗与历史 PBS 兼容；当前为离线与 CI 验证，真实集群验证待 `v4.8.3` 部署后另行授权）。

### 1.4 负责人已定决策

1. 本单聚焦文档精简、漂移修复与 GitHub 主页元数据文案建议，不顺带重启其他代码维护或历史功能草稿。
2. 文档内容必须严格区分“已合并实现（离线/CI 验证）”与“已完成真实集群验证”，不得把 T239 / T240 的离线测试误写成已完成现场集群验收。
3. 不在本单修改版本号或生成 `v4.8.3` Release Notes（留待 `T242`）。

## 2. 开工条件与分支要求

- 仓库：`Auto-Gaussian`
- 基线：基于最新 `origin/main`（不早于 `4e93dab4c761ded00b0ac5c8b61d6b92bdcef557`）新建独立工作树与分支。
- 分支名：`codex/t241-docs-github-streamline`
- PR 约束：单任务单 PR，PR 正文第一行必须为 `Task: T241`，并将本工单文件纳入该 PR（路径 `docs/redesign-tasks/T241-docs-github-streamline.md`）。

## 3. 允许改动的路径

仅允许修改以下文档路径：
- `docs/redesign-tasks/T241-docs-github-streamline.md`（纳入本任务单）
- `README.md`（顶层首页重构与漂移修复）
- `docs/README.md`（精简导航描述、校验入口与链接）
- `docs/DEVELOPING.md`（同步 T238–T240 相关开发约束与现有能力描述，消除过时限制）
- `ag/README.md`（仅在需要承接从顶层 `README.md` 下沉的命令/专题细节或同步 T240 手动取消命令说明时修改，不做大面积重写）

> 如核对仓库测试后发现存在校验 `README.md` 段落或链接的文档测试需要同步微调，须先核实具体测试文件并按停止条件汇报说明，不得擅自修改产品源码或 `AGENTS.md`。

## 4. 实施要求

### 4.1 顶层 `README.md` 瘦身与重组

将顶层 `README.md` 精简为 **6–7 个清晰章节**，突出可读性与快速定位（具体标题措辞由开发结合仓库既有风格润色，但须覆盖以下骨架）：

1. **项目简介与核心能力**：用简洁段落概括 `Auto-Gaussian`（面向 Gaussian 16 的审计式计算化学工作流，支持 PBS 与 Slurm、结构准备、受控提交/取消、证据留痕与研究工作流），用简短清单说明当前支持范围与明确边界（如主族闭壳层口径、不替代科学判断）。
2. **安全硬内核（速览）**：一页内看清最核心不变量——每个 Attempt 至多提交一次（`O_EXCL`）、远端不覆盖/不删除、输入字节与哈希冻结、`UNKNOWN` 只读核对、确切作业绑定取消与一次性 `.cancel-claim`、手动与自主授权严格隔离。详情指向 `AGENTS.md`。
3. **安装与配置入口**：保留最小可用安装步骤与配置位置概览，详细安装、多集群配置与双机运维直接链接至 `docs/OPERATIONS.md` 与 `ag/README.md`，避免在顶层重复长篇配置片段。
4. **核心工作流与命令速查**：
   - 按日常研究顺序给出紧凑的命令速查表（`init` / `prepare` / `approve` / `submit` / `status` / `fetch` / `facts` / `review` / `approve-cancel` / `cancel` / `monitor` / `doctor` 等，以当前实际 CLI 为准）。
   - 准确说明当前取消与改投边界：手动 `ag cancel` 默认 Mac 对话框确认，并支持一次性逐字批准（`ag approve-cancel` / `--approval`）与独立本机取消策略（`approval.cancel_policies.<name>` / `--policy`）；自主轻量排队改投（`ag autonomy reroute` / `reroute-sweep`）须由已确认计划与自主规则共同显式启用；其余未授权自主取消仍禁止。
   - **避免硬编码容易过期的版本号**（例如正文不再多处写死 `v4.8.2`），版本历史与发布说明统一指向 `CHANGELOG.md` 与 GitHub Releases。
5. **文档导航**：给出简洁的二级文档跳转表，指向 `docs/README.md`（角色入口）、`ag/README.md`（CLI 与输入模式详解）、`docs/OPERATIONS.md`（部署与运维）、`AGENTS.md`（硬内核与规则）、`docs/DEVELOPING.md`（开发与测试）、`skills-next/`（研究会话技能卡）。
6. **配套前端与许可**：简洁链接至 `Auto-Gaussian-Frontend`，保留许可证与必要的仓库架构目录速览（如保留简明 study 目录结构树，去掉冗长历史验收流水账）。

**信息下沉与无损原则**：
- 原 `README.md` 中的“新增命令用法与证据维护”、QST2、G0、Skills 部署细节、历史验收状态等内容，先逐项核查是否已在 `ag/README.md`、`docs/OPERATIONS.md`、`CHANGELOG.md` 或 `docs/` 下完整保留。
- 已有权威位置的内容在顶层改为一行说明加相对链接；若存在仅在顶层 `README.md` 出现的有效用法说明，先无损迁入 `ag/README.md` 对应位置，再在顶层精简。

### 4.2 同步 `docs/DEVELOPING.md` 与 `docs/README.md`

1. **`docs/DEVELOPING.md`**：
   - 核查并更新第 460 行附近（及全篇同类段落）关于手动策略的过时限制：同步 T238 已支持的按集群 `allowed_nodes` 与 `allow_relaxed` 权限、T239 显式启用的轻量排队改投，以及 T240 独立的 `approval.cancel_policies.<name>` 与 `ag approve-cancel` 路径。
   - 核查测试与开发约定段落，确认与现行源码及 CI 一致，不改写未核实的开发流程。
2. **`docs/README.md`**：
   - 保留现有的五类角色入口结构（负责人、LLM 研究会话、Codex 开发、审阅者、历史文档），适度压缩冗长描述，使每条入口一眼可读。
   - 逐一校验所有相对路径与锚点链接，修复任何失效链接或过时口径。

### 4.3 真实代码口径核对（强制）

所有写入文档的命令名、参数名、配置段名与状态名，必须对照当前 `HEAD` 源码（`ag/src/ag/cli.py`、`config.py`、`approval.py`、`cancel.py`、`autonomy_policy.py`）逐项核对，不得凭印象补写。

### 4.4 GitHub 主页元数据建议（放入 PR 正文，不直接改线上设置）

在 PR 正文中附一节「GitHub 仓库元数据建议」，供负责人审阅后自行执行或授权更新，内容包含：
- `Auto-Gaussian` 与 `Auto-Gaussian-Frontend` 的推荐 About 描述（简洁准确，去过时命名 `Auto-G16` 与单一 `RTwin/PBS` 表述）。
- 推荐 Topics 列表（各 6–8 个精准标签）。
- 对应可直接复制执行的 `gh repo edit` 参考命令。

## 5. 非目标

- 不修改任何 Python 源码（`ag/src/`）、模板（`ag/templates/`）或测试行为。
- 不修改 `AGENTS.md`（已在 T240 同步）或 `skills-next/` 规则。
- 不修改版本号、不写入 `v4.8.3` 的 `CHANGELOG.md` 条目、不创建 tag 或 Release（留待 `T242`）。
- 不修改前端仓库 `Auto-Gaussian-Frontend`。
- 不在开发会话中直接改动 GitHub 线上仓库的 About/Topics 或置顶项。

## 6. 验收与测试要求

1. **链接与格式核查**：
   - 校验所有改动 Markdown 文件中的相对路径链接与文内锚点均真实存在、可解析。
   - 确认精简后的 `README.md` 篇幅显著收敛、结构清晰、无重复堆叠，且未丢失仅存在于旧 `README.md` 的有效使用信息。
2. **代码与文档一致性核查**：
   - 对照隔离环境下的 CLI `--help`（含 `ag --help`、`ag cancel --help`、`ag approve-cancel --help`、`ag autonomy --help`）及源码核对文档中列出的命令与配置键。
   - 若仓库已有文档/技能一致性测试，运行对应 `pytest` 用例并记录命令与结果。
3. **敏感信息与仓库卫生检查**：
   - 运行 `python scripts/scan_public.py --self-test`、对暂存文件运行带本机敏感词表的 `scan_public.py`、以及全仓 `scan_public.py`。
   - 运行 `git diff --check` 与 `git diff --cached --check`，确认无尾随空白、无私有路径、无未跟踪文件被误带入提交。

## 7. 真实环境验证边界

- 本单为纯文档任务，**不需要且禁止**连接真实集群、运行集群查询或操作任何研究 study 目录。

## 8. 停止条件

遇以下任一情况必须立即停止并汇报，等待负责人决定：
1. 发现必须修改第 3 节允许路径之外的文件（例如源码或需同步修改的测试文件）。
2. 核对源码时发现文档描述与实际代码存在无法仅靠文档澄清的真实行为缺陷。
3. 发现历史文档去留存在重大取舍（例如某段内容找不到合适的现有二级文档承接）。
4. 工作树或暂存区出现非本任务产生的改动或未跟踪文件风险。

## 9. 交付物与审阅重点

### 9.1 交付物

- PR（分支 `codex/t241-docs-github-streamline`，首行 `Task: T241`），包含入库工单 `docs/redesign-tasks/T241-docs-github-streamline.md` 及文档改动。
- PR 正文说明：精简前后结构对比、信息下沉清单（确保无损）、已修复的文档漂移清单、GitHub 元数据更新建议，以及实际执行的链接/测试/敏感信息扫描结果。

### 9.2 独立审阅重点

1. 顶层 `README.md` 是否真正做到简洁可读、入口清晰，且未误删无替代来源的有效使用说明。
2. 所有 CLI 命令、配置键及 T238–T240 能力与验证边界（离线/CI vs 真实集群）是否与 `4e93dab4c761ded00b0ac5c8b61d6b92bdcef557` 源码事实完全一致。
3. 所有相对链接与锚点是否有效，是否未引入过时版本号硬编码。
4. 是否严格遵守允许改动路径，且无任何私有信息泄露。