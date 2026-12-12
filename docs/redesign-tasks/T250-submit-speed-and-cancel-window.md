# T250：提交流程零降级提速与取消后观察窗口缩短

## 分支与目标

- 仓库：`Auto-Gaussian`
- 分支：`codex/t250-submit-speed-and-cancel-window`；基于最新 `main`（核查基线 `3f75a5b560637b4b7054a9474ee664ef40d07a4d`），一张任务单一个 PR。
- 目标：
  1. **大幅缩短 `ag submit` 端到端耗时（零降级硬内核）**：消除提交链路中的冗余串行 SSH/SCP 往返（当前具名 PBS 单作业约 17–19 次连接）与重复本地全盘扫盘，使单次提交在保持全部硬内核核验等价的前提下显著提速。
  2. **缩短 PBS 取消/异常后不完整取回观察窗口**：将 PBS 两次稳定观察的最小间隔从 30 秒降至 **10 秒**、默认间隔从 60 秒降至 **15 秒**，并清理仓库内残留的旧 `300 秒 / 5 分钟` 观察指引文案。
- 资料：`ag/src/ag/remote.py`、`ag/src/ag/transport.py`、`ag/src/ag/node_targeting.py`、`ag/src/ag/submit.py`、`ag/src/ag/attempt.py`、`ag/src/ag/config.py`、`ag/src/ag/status.py`、`ag/src/ag/fetch.py`、`docs/DEVELOPING.md`、`docs/LESSONS.md`。
- 不新增额外抽象层或门控，仅复用既有 `ProbeBatch` / `run_probes` 机制做等价合并。

## 允许改动的路径

- `ag/src/ag/remote.py`：新增固定只读批量探针（如 PBS 节点/作业/队列合并 `ProbeBatch`、多文件上传前检查与上传后 `metadata` 批量校验命令）。
- `ag/src/ag/transport.py`：将新增只读批量操作加入 `READ_OPERATIONS`；支持一次 `scp` 上传多文件（保留单文件 `upload()` 兼容与 `O_NOFOLLOW`/非覆盖语义）。
- `ag/src/ag/node_targeting.py`：在 `_live_account_rows()` / `fresh_check()` 中复用合并 `ProbeBatch`，减少单次复查的 SSH 往返次数。
- `ag/src/ag/submit.py`：合并非弹窗路径下紧邻的重复 `qstat` 核验、批量上传与批量远端哈希校验、消除单次提交内对 `verified_files()` / `resource_references()` 的重复热路径开销。
- `ag/src/ag/attempt.py`：优化 `resource_summary()` / `resource_references()`，避免在 `submit` 热路径中无条件全盘遍历 `studies_root/*/attempts/*` 并解析全部 `facts.json`。
- `ag/src/ag/config.py`：为 `ssh_identity()` 增加按 `(config_file, host, mtime_ns, size)` 校验的进程内缓存；将 `PBS_SHORT_OBSERVATION_SECONDS` 调整为 `10`、`incomplete_observe_interval()` 默认值调整为 `15`（允许配置 `>= 10`）。
- `ag/src/ag/status.py`、`ag/src/ag/fetch.py`：同步使用更新后的观察窗口常量与提示文案（保留高斯尾标短窗口与两次稳定观察语义）。
- `skills-next/` 中引用旧 `300 秒` / `5 分钟` 取消观察等待的卡片或参考文档（开工前先在工作树内精确检索定位）。
- `docs/DEVELOPING.md`、`ag/README.md`：同步更新默认观察窗口说明。
- `ag/tests/`、`skills-next/tests/`：更新白名单测试、提交/传输/监控/不完整取回单元测试与卡片一致性测试。
- `docs/redesign-tasks/T250-submit-speed-and-cancel-window.md`：纳入本任务单。

## 要做的

1. **合并具名 PBS 实时复查为单次 `ProbeBatch`**：
   - 在 `remote.py` 新增固定只读批量探针（复用 `_probe_batch`），一次 SSH 返回 `qstat -f`、`pbsnodes -a`，以及按需包含的 `pbs_own_jobs`（`qselect -u`）与 `qstat -Q`。
   - `node_targeting._live_account_rows()` 与 `fresh_check()` 改为调用该合并探针，保留既有 OpenSSH KEX 通告识别、stderr 严格检查、错误分类与所有节点/账号一致性校验。
2. **批量文件上传与批量远端哈希校验**：
   - 上传前对本 Attempt 全部待上传文件做一次批量存在性/符号链接检查（不覆盖任何已存在远端文件）；通过一次 `scp` 批量上传全部文件至新创建的远程 Attempt 目录；再用一次 `ProbeBatch` 批量核对全部上传文件的 `size` 与 `sha256sum`，任一文件不匹配立即报错停止。
   - 自主模式仍保留各动作边界（`create-directory`、`copy-parent-checkpoint`、`upload`、`dispatch`）的租约与规则复核，不放宽任何自主安全边界。
3. **消除提交热路径的冗余查询与全盘扫盘**：
   - **非弹窗模式（`--approval` / `--policy`）**：确认阶段无人工交互等待，消除“确认前 `inventory` → 确认后 `fresh_check` → claim 后再次全量 `qstat`”之间的毫秒级重复全量 `qstat`，合并为**声明消费前 1 次实时全量核验 + 上传完成/`qsub` 前 1 次实时全量核验**；弹窗模式（`dialog`）仍严格保留弹窗前展示与弹窗后重验。
   - **`ssh_identity()` 进程内缓存**：按 `(resolved_config_file, host, st_mtime_ns, st_size)` 缓存 `ssh -G` 解析结果，配置文件变化即自动失效。
   - **`resource_references()` 移出 `submit` 热路径**：`ag prepare` 摘要可保留或轻量展示，`ag submit` 生成确认/存档摘要时不再全盘扫描 `studies_root/*/attempts/*` 读取所有历史 `facts.json`。
   - 消除单次 `submit()` 中对 `attempt.verified_files()` 的无意义重复调用（弹窗等待后仍必须重验本地文件未在确认期间被篡改）。
4. **缩短 PBS 不完整取回观察窗口并清理旧文案**：
   - `config.py`：`PBS_SHORT_OBSERVATION_SECONDS = 10`；`incomplete_observe_interval()` 默认返回 `15`，允许配置 `>= 10` 秒的整数。
   - `status.py` 与 `fetch.py`：同步更新错误提示与 `next_observation_at` 计算；保持“两次不活跃观察输出一致 + 实时核对作业不在活跃队列 + 无退出回执”的证据结构不变。
   - 检索并清理 `skills-next/` 中残留的旧 `300 秒` / `5 分钟` 取消观察说明（若无残留则在 PR 中注明已核查无残留）。
5. **保持硬内核与渲染兼容性**：
   - 严格保持 `AGENTS.md` §3 全部硬内核：`.submit-claim` 单次声明、远端零覆盖、字节冻结与上传后 SHA-256 校验、`UNKNOWN` 只读核对、全账号核数上限与共享入口合并统计。
   - 既有 PBS/Slurm 模板渲染字节保持完全不变。

## 不允许

- 不弱化或跳过任何授权核验、字节哈希校验、两次容量/节点准入检查或符号链接检查。
- 不把写操作加入 `transport.READ_OPERATIONS`，不给 `submit` / `upload` / `create_attempt` 增加自动重试。
- 不修改冻结目录或已有 Attempt；不提交真实主机、用户名、作业号、绝对路径、凭据、日志或研究数据。
- 本单不改动批准粒度（留给 `T251`）和自定义核数/内存/节点（留给 `T252`）。

## 测试

- 白名单与传输测试：更新 `test_core.py::test_remote_allowlist_and_paths` 及 `test_batched_probes.py`，断言新增 `ProbeBatch` 的完整命令、操作集合归属、坏参数拒绝及异常解析失败。
- 提交与提速回归：使用假 `Transport` 统计单次具名 PBS（非弹窗）提交的 `run()` + `upload()` 总调用次数，断言显著下降（目标 ≤ 6 次），并覆盖上传任一文件哈希不符、远端文件已存在、两次准入间余量变化、弹窗后本地文件被篡改等全部失败路径。
- `ssh_identity` 缓存测试：同配置多次调用只派生一次 `ssh -G`，修改配置文件后自动失效重读。
- 观察窗口测试：覆盖 `10` 秒最小配置、默认 `15` 秒窗口、不足 `10` 秒拒绝、`status.py` 与 `fetch.py` 的两次观察边界。
- 推送前本地运行一次：`PYTHONPATH=ag/src python -m pytest ag/tests skills-next -q -rs`，之后以当前 head 的既有 CI 为准。
- 核对 `ag.__file__` 指向当前工作树；记录解释器版本、完整 head、退出码与实际通过/跳过统计。
- 精确暂存后运行 `python scripts/scan_public.py --staged --terms-file ~/.config/auto-gaussian/sensitive-terms.txt` 与 `git diff --cached --check`，人工核对 PR 文本与 noreply 提交身份。

## 真实环境验证

- 本单涉及 `remote.py`、`transport.py`、`submit.py`、`status.py`、`fetch.py`，按开发手册**必须在合并前于开发机非研究 study 完成真实验证**（严禁使用研究 study）。

| 验证对象与范围 | 执行提交 | 固定命令及次数 | 预期结果 | 授权状态/更窄要求 | 实际结果与证据 | 停止条件 |
| --- | --- | --- | --- | --- | --- | --- |
| 开发机非研究小分子合成作业（具名 PBS 入口，对比改前/改后提交耗时） | `<待审分支完整 SHA>` | `ag prepare` 1 次 + `ag submit` 1 次（记录分阶段耗时与 SSH 调用次数） | 批量探针、批量上传与远端 SHA-256 核验通过，作业正常进入 `submitted`；耗时较基线显著下降 | 待负责人批准非研究验证窗口；提交须按现行授权/亲手点击执行 | 待验证 | 出现 `UNKNOWN`、哈希不符、SSH 255、探针解析报错或远端异常即停止报告，不自动重试 |
| 开发机非研究已取消 PBS 作业（验证 15 秒默认观察窗口与 `fetch --incomplete`） | `<待审分支完整 SHA>` | `ag cancel` 1 次 + 间隔 ≥ 15 秒 `ag status` 2 次 + `ag fetch --incomplete` 1 次 | 两次稳定观察后成功不完整取回并生成绑定回执 | 同上，须负责人明确批准 | 待验证 | 任意步骤报错或状态异常即停止报告 |

- 发布后部署验收：合并发版后按 `docs/OPERATIONS.md` 在双机分别验收，并提醒负责人核对本机 `~/.config/ag/config.toml` 中是否残留旧的 `incomplete_observe_interval_sec = 300`。

## 停止条件

- 发现需要修改范围外文件；新合并探针导致目标集群 `sh`/PBS 兼容性异常；同一问题修两次仍未解决。
- 真实环境出现 `UNKNOWN`、哈希不一致、SSH 报错或异常退出时立即停止并报告，绝不自动重试写操作。

## 合并前审阅与交付

- 需要监督方审阅：是（涉及 `remote`、`submit`、`status`、`fetch`）。
- 修改 `AGENTS.md`：无。
- PR 描述第一行：`Task: T250`；写明改动、SSH 调用次数对比、离线测试结果、合并前真实验证耗时与结论、敏感扫描结果。
- 用 `gh pr view <编号> --comments` 读取 `<!-- ag-review head=... -->` 评论，逐条处理并回复；合并由负责人操作。