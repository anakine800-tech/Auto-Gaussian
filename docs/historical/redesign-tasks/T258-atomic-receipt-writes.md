# T258：远端启动/退出回执原子发布（消除非原子重定向竞态）

## 分支与目标

- 仓库：`Auto-Gaussian`
- 分支：`codex/t258-atomic-receipt-writes`；基于 `main` 最新 HEAD（`ca1b60f835cf04601b01e42d6d0371b500884dcd`），独立工作树，一张任务单一个草稿 PR。
- 目标：
  1. 全面排查仓库中生成或写入 `ag-start.json`、`ag-exit.json` 的所有脚本与模板（含 `_guard.sh`、`templates/*.pbs`、`templates/*.slurm` 及相关生成代码），将直接重定向写入最终文件改为**同目录临时文件写完后原子替换**（`mv -f`），彻底消除 `ag status` 在写入瞬间读到 0 字节或半截 JSON 触发 `Invalid or incomplete completion receipt` 的竞态。
  2. 保持读端（`status.py:_receipt()`）严格校验不变，保持冻结脚本结构、回执 JSON 字段、文件权限与既有安全契约完全兼容。

## 允许改动的路径

- `ag/templates/`（含 `_guard.sh` 及全部写回执的 PBS/Slurm 模板）、按需涉及生成脚本的 `ag/src/ag/` 对应模块（不放宽 `status.py` 解析校验）。
- `docs/DEVELOPING.md`、`docs/redesign-tasks/T258-atomic-receipt-writes.md`。
- `ag/tests/`：新增 `ag/tests/test_t258_atomic_receipt_writes.py` 并按需补充既有模板/脚本回归测试，严禁删除或放宽既有断言。

## 要做的

1. **全量排查回执写入点**：
   - 盘点 `ag-start.json` 与 `ag-exit.json` 的每一处远端写入语句（`ag/templates/_guard.sh:29,37` 及其他 `.pbs`/`.slurm`/Python 渲染路径），确保 PBS（含普通、具名、`formchk`、`multiwfn` 等）与 Slurm 无遗漏。
2. **同目录临时文件 + 原子替换**：
   - 将直接重定向 `> ag-start.json` / `> ag-exit.json` 改为先写入同目录下的独立临时文件（如 `.ag-start.json.tmp.$$` / `.ag-exit.json.tmp.$$`），写入成功后立刻执行同文件系统原子 `mv -f "$tmp" "$dst"`；若写入阶段失败则清理临时文件且**不留下半截最终文件**，确保最终文件名要么尚不存在、要么字节完整。
   - 核对临时文件名不会干扰 `status_probes`、`fetch`、`unknown_directory_idle`、`_pbs_legacy_directories` 或 `pbs_retirement` 的文件匹配与目录核验规则（正常写完并 `mv -f` 后不残留任何 `.tmp` 文件）。
   - 核对 POSIX `sh` / `bash` 兼容性（满足 PBS 与 Slurm 节点默认 shell 语法）。
3. **保留严格读端与文档说明**：
   - 不放宽 `status.py:_receipt()` 对损坏或半截回执的拒绝逻辑。
   - 在 `docs/DEVELOPING.md` 简明补充远端启动/退出回执采用同目录临时文件原子发布的契约。

## 不允许

- 不放宽 `status.py` 回执解析校验或静默忽略半截 JSON。
- 不修改 `AGENTS.md`、前端仓库、本机配置或研究数据；零真实 SSH/SCP。

## 测试

- 新增 `ag/tests/test_t258_atomic_receipt_writes.py`，覆盖：
  1. 静态检查所有渲染出的 PBS/Slurm 脚本与模板，确认不存在直接重定向至 `ag-start.json` / `ag-exit.json` 的语句，且均采用同目录临时文件 + 原子 `mv`。
  2. 在真实本地临时目录执行提取出的回执写入片段（含正常路径与模拟写满/失败中断路径）：正常路径产出完整 `ag-start.json` / `ag-exit.json` 且无残留临时文件；中断路径不产生半截目标回执且清理临时文件。
  3. 验证 `status.py:_receipt()` 对人为截断的 JSON 仍严格抛出 `Invalid or incomplete completion receipt`。
- 同步运行受影响既有定向测试（如 `test_core.py`、`test_slurm.py`、`test_node_targeting.py`、`test_pbs_named_unknown_account.py`、`test_unknown_start_binding.py`、`test_pbs_retirement.py`、`test_t254_workflow.py` 等模板与状态用例）。
- 精确暂存后运行 `--staged` 敏感扫描与 `git diff --cached --check`，全量交同 HEAD GitHub CI。

## 停止条件与交付

- 发现必须改动允许路径外核心模块或同一问题修 2 轮仍不通过时立即停步报告。
- PR 首行：`Task: T258`，保持草稿等待独立终审及负责人合并。

## 实施记录

- 最终文件用同文件系统的独占硬链接原子发布，沿用远端输入发布的 GNU ln -PT。它在目标已存在时拒绝，保护冻结回执。暂存与最终文件处于同一个 Attempt 目录。
- 历史回执 guard 是冻结脚本逐字复核的内部对照，只用于验证升级前的包。新的 prepare 一律渲染原子发布 guard。
