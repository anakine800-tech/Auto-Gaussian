# T242 后端 v4.8.3 发版与双机收尾核对

## 1. 基线、目标与分支

2026-12-04，T241（PR #419）已合并。合并提交与核对时的后端 `origin/main` 同为
`128013610a70f3e22bc3a78676066d7aeec9c2e5`。T242 以此为后端功能基线。[T241 #419](https://github.com/anakine800-tech/Auto-Gaussian/pull/419)

| 仓库 | 当前正式版本 | 已核实的 tag 提交 | 发布记录 |
| --- | --- | --- | --- |
| Auto-Gaussian | `v4.8.2` | `7d4774b01b038bf7f074ae5b5392e1d7049d2254` | [后端 Release](https://github.com/anakine800-tech/Auto-Gaussian/releases/tag/v4.8.2) |
| Auto-Gaussian-Frontend | `v4.8.2` | `aa53c4dea4a736042775c84af22a6732d28fc069`，亦为核对时的前端 `main` | [前端 Release](https://github.com/anakine800-tech/Auto-Gaussian-Frontend/releases/tag/v4.8.2) |

- 准备后端 `v4.8.3` 发布 PR、发布说明与配对记录。发布后按各自实际证据核对开发机和研究机的运行版本、两层配置与服务。
- 开工先读 [AGENTS.md](../../AGENTS.md)、本工单、[开发手册](../DEVELOPING.md)和[经验记录](../LESSONS.md)。同步远端后，从上述完整 SHA 新建独立工作树与 `codex/t242-release-v4.8.3-dual-mac-closeout` 分支。如果远端基线已变，先报告新增差异及其对发布范围的影响，由负责人确认目标。
- 本工单以 `docs/redesign-tasks/T242-release-v4.8.3-dual-mac-closeout.md` 随后端 PR 入库。PR 正文首行写 `Task: T242`。
- **单发后端与配对决定（负责人已确认）**：前端 `Auto-Gaussian-Frontend` 自 `v4.8.2` 起无新增提交或联动接口改动，本批**仅发布后端 `v4.8.3`**，不另发前端 `v4.8.3`，明确与现行前端 `v4.8.2`（`aa53c4dea4a736042775c84af22a6732d28fc069`）配对。开发与发版前使用前端 `v4.8.2` 做离线兼容验证；双机升级时前端保持 `v4.8.2`，仅核对前端绑定的后端 `ag` 已指向 `4.8.3`。[发布与部署口径](../OPERATIONS.md#部署目标与授权适用表)

## 2. 允许改动的路径

| 路径 | 允许改动 |
| --- | --- |
| `docs/redesign-tasks/T242-release-v4.8.3-dual-mac-closeout.md` | 入库本工单。 |
| `ag/pyproject.toml`、`ag/src/ag/__init__.py` | 仅同步产品版本为 `4.8.3`。 |
| `ag/tests/test_smoke.py` | 仅同步既有版本断言。 |
| `CHANGELOG.md` | 新增 `v4.8.3`，记录变更、与前端 `v4.8.2` 的配对关系、兼容性、验证证据和待验证项。保留既有版本条目。 |
| `docs/OPERATIONS.md`、`docs/handoff-v4.md` | 补充后端 `v4.8.3` 配套前端 `v4.8.2` 的待发布配对、双机核对及回退入口。当前通用说明如仍绑定上一版，按获准检出更新。历次 tag、验收和部署记录按原版本保留。 |
| `skills-next/auto-g16-study/SKILL.md`、`skills-next/auto-g16-study/references/autonomous-run.md`、`skills-next/auto-g16-study/references/autonomous-plan-template.md` | 按需对齐这三个现行入口的发布版本表述，保持工作流、机器可读计划示例和授权规则。历史离线演练继续归入原版本。 |

改动范围以表内逐项限定为准。版本断言以外的测试或范围外文件若确需修改，先报告实际依赖与理由，等负责人确认范围。

## 3. 发布准备

### 3.1 版本说明

按后端 `v4.8.2` tag 至 T242 基线的已合并 PR 写变更。GitHub 已核对下列 PR 为 `MERGED`，各自 PR head 的 CI 汇总通过。发布候选仍需自己的 CI 和独立审阅。

| 工作 | 本版说明重点 | 来源 |
| --- | --- | --- |
| WO02 | SSH 对确定性失败的重试处理、过期 mux socket 恢复、批量只读探针。 | [#413](https://github.com/anakine800-tech/Auto-Gaussian/pull/413) |
| T236 | 入口的单作业、总核数和排队核数上限，以及同集群多入口共用额度。 | [#414](https://github.com/anakine800-tech/Auto-Gaussian/pull/414) |
| T237 | 单对象故障隔离、跨唤醒 UNKNOWN 只读核清，以及 PBS 不完整取回窗口。保留旧 Attempt 的声明和消费。 | [#416](https://github.com/anakine800-tech/Auto-Gaussian/pull/416) |
| T238 | 手动提交规则的 `allowed_nodes` 按入口匹配，`allow_relaxed` 是规则级显式例外。 | [#415](https://github.com/anakine800-tech/Auto-Gaussian/pull/415) |
| T239 | 计划和自主规则共同启用的轻量排队改投。取得新 Attempt 确切绑定后才处理旧作业，交接期间新旧占用叠加核算。 | [#417](https://github.com/anakine800-tech/Auto-Gaussian/pull/417) |
| T240 | 默认 Mac 人工确认的手动取消，另支持 `ag approve-cancel` 的一次性批准及独立的 `approval.cancel_policies.<name>`。保留确切绑定和永久 `.cancel-claim`。 | [#418](https://github.com/anakine800-tech/Auto-Gaussian/pull/418) |
| T241 | 首页、CLI 手册和角色索引对齐。 | [#419](https://github.com/anakine800-tech/Auto-Gaussian/pull/419) |

- 说明已有 Attempt 和旧 PBS 绑定的兼容边界，以及后端 `v4.8.3` 配套前端 `v4.8.2` 的兼容范围。核对授权、配置和命令说明与实际源码，特别是 T238–T240 的适用范围、手动和自主入口、显式授权失败及不确定派发。前端实际可用的参数和动作以 `v4.8.2` 前端代码与配套验证为准。[CLI](../../ag/README.md) · [开发手册](../DEVELOPING.md)
- 发布说明分别写已合并实现、离线测试与 CI、实际集群证据和部署状态。明确标注 T239 与 T240 当前仅有离线测试与 CI 证据，真实验证顺延至部署后按单独授权执行；在完成真实验证前，生产自主规则默认关闭 `reroute`。
- 发布交接保留功能基线、最终审阅并通过 CI 的候选 head，以及负责人批准用于创建 tag 的发布 PR 合并提交。多人并发合并时，逐项核对目标提交和受测树。树有差异须核实差异并重验证受影响项目。

### 3.2 离线测试与审阅

1. 从候选完整 Git 检出建立独立安装环境。按[安装说明](../../README.md#安装)使用受支持的 Python 和锁定的 RDKit，核对依赖、`ag.__file__`、包元数据、`ag.__version__`、`ag --version` 和 CLI 帮助。包、导入和 CLI 均为 `4.8.3`，实际导入来自候选环境。核对同提交的模板、Skills 和 Git 来源。用现有打包工具构建 wheel/sdist，隔离安装核对版本。正式运行来源为完整 Git 检出的 editable 安装。
2. 先跑 `python -m pytest ag/tests/test_smoke.py -q -rs`。按后端发布约定，用候选环境运行 `PYTHONPATH=ag/src python -m pytest ag/tests skills-next -q -rs`，确保 `ag` 命令同样来自候选环境。核对新相对链接、版本引用和命令参数。使用现行前端 `v4.8.2`（`aa53c4dea4a736042775c84af22a6732d28fc069`）与合成数据核对基本兼容，记录实际结果。
3. 运行 `python scripts/scan_public.py --self-test`、全仓 `python scripts/scan_public.py`、带有效本机词表的 `--staged` 扫描和 `git diff --check`、`git diff --cached --check`。仅暂存第 2 节文件，另人工核查 PR 内容和 Git 公开身份。具体本机值、配置原文、研究数据和运行原始输出留在本机。
4. 提交 PR 后核对 GitHub 检查实际 head、结论及链接，报告测试命令、环境和实际通过、失败、跳过项。本次 PR 完成独立审阅后由负责人合并。离线审阅须提供绑定完整 head 的 GitHub PR 元数据/Check Runs 文件与基线到 head 的完整原始 `git diff`，连同实际字节扫描结果及 SHA-256。[开发与发布流程](../DEVELOPING.md#pr-与发布)

## 4. 正式发布与真实验证时点

T242 的开发、包装和 CI 验收使用离线环境与合成数据。真实环境步骤走既有单独授权，记录具体对象、版本、次数、负责人确认及停止条件。

| 对象 | 时点与范围 | 已核对的证据与待办 |
| --- | --- | --- |
| T237 | 合并后、部署前或部署后可在获准非研究窗口补做 PBS 短窗口取回与落点补查。 | 发布准备保留离线结果，现场只登记实际补证。[T237 §7](../historical/redesign-tasks/T237-autonomy-fault-isolation-and-pbs-incomplete-window.md#7-真实环境验证) |
| T238 | 部署后按原工单单独授权一条非研究具名节点作业，核对策略和绑定回执。 | 当前记录为离线与 CI。实际验证另记。[T238 §7](../historical/redesign-tasks/T238-policy-approval-node-targeting-and-relaxed.md#7-真实环境验证) |
| T239 | **经负责人明确批示顺延至 `v4.8.3` 部署后**，与 T240 一并按单独授权的非研究窗口补测（核对旧作业未启动、叠加占用、先取得新作业确切绑定、再取消旧作业，以及旧实例离队和相应核算证据）；不再作为 `v4.8.3` 发版前阻塞项。 | 当前记录为离线与 CI。**完成实测前，双机自主规则默认关闭 `reroute`**，不得视为已获生产改投授权。[T239 §7](T239-lightweight-reroute-submit-new-then-cancel-old.md#7-真实环境验证) |
| T240 | `v4.8.3` 部署后另获授权，对指定非研究作业执行原工单范围内的取消核验。两类授权均核对其适用边界，单次远程取消绑定确切 Attempt。 | 当前记录为离线与 CI。真实取消验收待部署和授权。[T240 §7](../historical/redesign-tasks/T240-manual-cancel-auth.md#7-真实环境验证边界) |

后端发布 PR 审阅并由负责人合并后，核对被批准的发布提交与前端 `v4.8.2` 兼容验证记录。负责人在 GitHub 网页为 `Auto-Gaussian` 创建 `v4.8.3` tag 和 Release。读取发布结果，核对 `v4.8.3^{commit}`、完整 SHA、Release 链接和公开状态，写入交接。运行机器按获准的固定发布目标（后端 `v4.8.3` + 前端 `v4.8.2`）维护。[发布规则](../DEVELOPING.md#pr-与发布)

## 5. 双机收尾核对

负责人分别确认开发机与研究机的目标版本、获准操作和维护窗口。开发机完成首轮核对及指定观察后，再安排研究机。配置只读对照可先按已有权限收集，实际安装、配置更新、服务加载和集群查询按具体维护授权执行。[维护顺序与回退](../OPERATIONS.md)

| 核对项 | 每台机器各自保存的私用证据 | 可公开结论 |
| --- | --- | --- |
| 运行版本与来源 | 维护前后两仓完整 HEAD、tag 指向与工作区状态（后端 `v4.8.3`、前端保持 `v4.8.2`）。后端实际 CLI、包元数据、Python 导入、模板和 Skills 链接来源。前端 Python/网页版本、构建来源及实际调用的 `ag`（确认已指向 `4.8.3`）。 | 两仓公开提交及配对结果。 |
| 客户端审批层 (`~/.codex/config.toml`) | 核对 `approval_policy`、`approvals_reviewer`、`sandbox_mode` 等行为控制键是否存在、两端取值是否符合预期；说明应用工具审批的适用范围，注明按机器保留的项目、工具服务、通知及获准模型/推理设置。记录差异项、同步后读回值及保留差异原因。 | 仅报核对结论及运维手册允许公开的差异类别。 |
| `ag` 策略与运行层 (`~/.config/ag/config.toml`) | 按入口核对单作业、运行加排队及排队核数上限、监控采样间隔、路由及提交/取消/自主策略开关与启用范围（确认未实测前 `reroute` 关闭，核对是否启用 `approval.cancel_policies`）。记录离线校验结果。 | 仅报核对结论及运维手册允许公开的差异类别。 |
| 前端与监控 | 核对获准服务的实际进程和版本，记录后台监控重启时间；重启后逐入口查询实测快照，核对采样时间、状态和实际间隔，并按范围核对前端卡片。完整部署时按运维手册执行获准的 `ag doctor`、加载监控后的 **180 秒**首轮与 **90 秒**心跳核对，以及指定观察。 | 服务及入口核对的脱敏结论，单独注明未观察项。 |
| 仓库保护 | 两个运行检出的有效 hook、词表是否启用和实际扫描结果，按各仓现行命令核对。 | 扫描结论和命中数。 |
| 回退来源 | 原 tag/提交（后端 `v4.8.2`）、依赖、前端 `v4.8.2` 状态、相容配置及服务方式。保留原数据、登记与状态。若需操作，按本次维护授权和运维步骤执行。 | 是否已备齐，以及实际执行情况。 |

- 两台机器分别汇报核对日期、实际版本、通过项、待核项及原因。任一侧缺少当前证据时，该侧保持待核对。双机差异按现行运维口径核对。需要同步的值、目标机和服务范围由负责人确认。
- 原始配置、绝对路径、账号、作业号、SSH 和服务输出、研究文件及备份只留在私用交接。公开材料使用机器角色和项目允许的脱敏字段。[双机差异](../OPERATIONS.md#8-两台电脑的差异) · [首轮与观察](../OPERATIONS.md#4-首轮核对与观察)

## 6. 停止条件与交付

- 基线、tag、导入来源或配对版本漂移，工作树存在不属于本次的改动，或需要改动第 2 节以外的文件时，保留现状并报告差异。
- 真实核对遇到连接错误、源文件或绑定哈希不一致、UNKNOWN、服务异常或快照超出运维停止条件时，保留证据，按现行规则停止该阶段。
- 发布准备交付后端 PR、已核实基线与 head、实际 CI 和敏感扫描证据、与前端 `v4.8.2` 的兼容验证状态，以及各项真实验证的适用时点。
- 发布后交付实际 `v4.8.3` tag/Release 复核与两台机器各自的两层配置与监控核对结果。结论按已有证据记录，包括因授权、可达性或窗口未到而待核的项目。