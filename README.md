# Auto-Gaussian

## 项目简介与核心能力

Auto-Gaussian 是面向 Gaussian 16 的计算化学工作流。CLI `ag` 管理 PBS/Torque 和 Slurm 上的作业，并记录输入、授权、作业绑定与结果来源。研究者确定目标并签字，LLM 按 Skills 选择方法、审阅结果并提出下一步。

- 科学支持范围为主族闭壳层体系，包括结构准备、RDKit 或 CREST/xTB 构象初筛、Opt+Freq、单点与热化学分析。
- TS 工作从已审阅的初猜或 QST2/QST3 结构出发。验证要求恰好一个虚频、振动方向符合目标反应坐标，并完成双向 IRC 与端点识别。双分子采样按已审阅的约束原子对进行。
- 研究状态保存在仓库外的 study 目录。一个主会话推进，负责人签署结构、代表构象集合和最终结果，结论写入 `study.md`。

[TS 工作流](skills-next/auto-g16-recipes/cards/ts.md) · [定向复合物采样](skills-next/auto-g16-recipes/cards/complex.md) · [方法与适用范围](skills-next/auto-g16-study/references/acceptance-methods.md)

## 安全内核

- **单次提交。** 每个 Attempt 以 `O_EXCL` 独占创建 `.submit-claim`，只向新建的远程目录提交。远端文件禁止覆盖、删除或截断，父 checkpoint 的复用走专用的哈希校验与独占复制。
- **字节冻结。** 授权绑定提交摘要及输入包哈希，上传后再次校验。远端操作限定在配置根目录内，使用已审阅的模板和白名单参数。
- **不确定结果。** 提交进入 `UNKNOWN` 时只读核对，保留原声明和占用。核清后若需再算，重新准备并授权新 Attempt。
- **确切作业取消。** `ag cancel` 核对 Attempt 的集群、作业号、当前状态与取消授权，再独占创建永久 `.cancel-claim`。响应不明时保留声明，用 `ag status` 核对。
- **授权独立。** 手动提交、手动取消和自主运行分别核验权限。自主动作绑定逐轮确认的计划及有效规则。提交实时核对目标集群的全账号作业与预留。

[完整硬内核与启用条件](AGENTS.md#3-硬内核任何情况下都不能违反)

## 安装与配置

### 安装

从 [GitHub Releases](https://github.com/anakine800-tech/Auto-Gaussian/releases) 选定发布 tag，使用完整 Git 检出，以便保留同提交的模板、Skills 和版本追溯所需的 Git 元数据。下方命令从检出根目录运行，示例使用预先准备的 Python 3.11+ `chem` 环境。

```bash
conda activate chem
python -m venv --system-site-packages .venv
source .venv/bin/activate
python -m pip install -e 'ag[chem]' 'rdkit==2026.3.3'
python -m pip check
ag --version
ag --help
```

每个检出使用独立的 `.venv`。RDKit 平台要求、测试依赖及外部程序见 [CLI 安装说明](ag/README.md#安装与依赖)。

### 配置

参照 [多集群样例](ag/config.clusters.example.toml) 核对 `~/.config/ag/config.toml`。在本机填写仓库外的 study 根目录、受控远程根、SSH、程序路径和各入口的资源上限。已有配置先核对再调整。

[集群配置与路由](ag/README.md#集群配置与路由) · [部署和双机运维](docs/OPERATIONS.md)

### Skills 部署

将所选运行检出的 `skills-next/` 链接到本机 Codex Skills 目录，并在新会话核对来源。

[Skills 部署步骤](ag/README.md#部署-skills)

## 核心工作流与命令速查

从开题和结构确认开始，筛选并签署代表构象集合，再按卡片准备作业。取回后核对事实、完成科学审阅，最后生成证据清单并由负责人签字。续接研究时先读 `study.md` 和已有 Attempt。

| 操作 | CLI 入口 |
| --- | --- |
| 开题、查看本地 Attempt | `ag init '<STUDY_ID>'`、`ag list --study '<STUDY_ID>'` |
| 查集群与档位、准备输入 | `ag clusters --json`、`ag route`、`ag prepare` |
| 记录一次性提交批准、提交 | `ag approve`、`ag submit '<ATTEMPT_ID>'` |
| 查询状态、保存运行日志快照 | `ag status '<ATTEMPT_ID>'`、`ag snapshot '<ATTEMPT_ID>'` |
| 取回、解析日志事实 | `ag fetch '<ATTEMPT_ID>'`、`ag facts '<ATTEMPT_ID>'` |
| 创建审阅、核对判据、生成签字证据 | `ag review init`、`ag review check`、`ag review manifest` |
| 记录一次性取消批准、取消 | `ag approve-cancel`、`ag cancel '<ATTEMPT_ID>'` |
| 监控、检查连接与程序 | `ag monitor --watch 30`、`ag doctor --cluster '<CLUSTER>'` |

手动提交或取消默认由负责人在 Mac 系统对话框确认。提交可显式选择 `--approval` 或 `--policy`。手动取消的 `--approval` 使用 `ag approve-cancel` 为单个 Attempt 保存的逐字批准，`--policy` 选择 `approval.cancel_policies.<name>` 中的独立本机规则。显式授权校验失败即拒绝。

已合并的自主轻量排队改投通过 `ag autonomy reroute` 或 `ag autonomy reroute-sweep` 执行。已确认计划和有效自主规则须共同放行，取得新 Attempt 的确切作业绑定后才处理旧作业的取消。自主取消限于这条交接路径。排队改投和手动取消的显式授权路径已通过离线测试和 CI，真实集群验证待另行授权。

[准备与提交示例](ag/README.md#准备与手动提交) · [手动取消用法](ag/README.md#手动取消) · [改投条件与用法](ag/README.md#长期排队改投)

## 文档导航

| 入口 | 内容 |
| --- | --- |
| [文档索引](docs/README.md) | 负责人、研究会话、开发与审阅入口 |
| [CLI 手册](ag/README.md) | 配置、输入模式、命令示例及本地分析 |
| [运维文档](docs/OPERATIONS.md) | 安装配对、监控服务、备份与回退 |
| [AGENTS.md](AGENTS.md) | 安全硬内核、科学工作与开发规则 |
| [开发手册](docs/DEVELOPING.md) | 模块、实现边界、测试与 PR 流程 |
| [研究 Skills](skills-next/) | 研究流程、结构、文献与计算卡片 |
| [CHANGELOG](CHANGELOG.md) · [GitHub Releases](https://github.com/anakine800-tech/Auto-Gaussian/releases) | 版本变更、兼容性与验证记录 |

<a id="验收状态"></a>

[历史验收记录](docs/handoff-v4.md#验收与验证状态)列出流程签字、真实验证及各自的覆盖范围。

## 前端与许可

### 前端

[Auto-Gaussian-Frontend](https://github.com/anakine800-tech/Auto-Gaussian-Frontend) 是可选的本地界面，用于查看 study、结构、结果及监控快照。操作模式须显式启用，经所选后端 `ag` 执行并核验作业操作。配对版本和运行来源以部署记录为准。

[部署与版本配对](docs/OPERATIONS.md#部署目标与授权适用表) · [监控与容量字段](ag/README.md#监控与容量快照)

```text
<STUDY_DIR>/
  study.md · journal.jsonl
  structures/ · analyses/ · lessons/
  attempts/<ATTEMPT_ID>/
    manifest.json · submission.json · status.json
    inputs/ · outputs/ · facts.json · review.md
```

### 许可

Copyright (c) 2026 Deli Sun. All rights reserved.

仓库公开供查看和评估。其他使用须事先取得版权人的书面许可。早期版本适用其各自的发布许可。详见 [LICENSE](LICENSE)。
