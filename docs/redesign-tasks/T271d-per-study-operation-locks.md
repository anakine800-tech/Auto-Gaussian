# Task T271d: Per-Study Operation Locks and Stopping Non-Submit `manual-writers` Growth

## 1. Problem & Goal

### Problem
1. **Global `machine_lock` contention across unrelated studies**: Currently, ordinary single-study operations (`status`, `snapshot`, `fetch`, `facts`, `prepare`, `review`, `mode_review`, `_review_manifest`) enter `manual_write_guard()`, which acquires the global `autonomy-submit.lock` (`machine_lock`) on both entry and exit. A slow operation on Study A blocks foreground `status` or `fetch` on unrelated Study B for tens of seconds.
2. **Unbounded `manual-writers` history growth**: Every ordinary `status`, `snapshot`, `fetch`, `facts`, `prepare`, and local review appends permanent `.claim.json`/`.complete.json` pairs into `~/.config/ag/manual-writers/` (accounting for >80% of ~13,000+ historical files). In addition, if an ordinary read/fetch command is interrupted by a crash or system shutdown, its unclosed record remains on disk and requires manual writer release.

### Goal
Replace global `machine_lock` entry/exit and permanent `manual-writers` appends for ordinary non-submit operations with **OS-backed per-study operation locks** stored under the user config directory, while preserving:
- Strict mutual exclusion across manual operations, autonomous lifecycle transitions, `cancel`, result publication, and `T265`/`T266` retirement issuance.
- Deadlock-free batch/nested locking and strict one-way lock ordering.
- Zero modifications inside study directories (preserving `T230`/`T263`/`T265`/`T266` directory integrity proofs).
- Full backward compatibility with existing unclosed legacy `manual-writers` records and `T274` APFS historical diagnostics.

## 2. Baseline, Branch & PR Convention

- **Repository**: `Auto-Gaussian`
- **Baseline**: `2438e70e2c11185bc05eeb9fa76363c202c45ffb` (fast-forward local `main` to `origin/main` before branching; record exact `base_sha`)
- **Branch**: `codex/t271d-per-study-operation-locks` (from a clean worktree)
- **PR Description**: First line must be `Task: T271d`

## 3. Allowed Paths

- `ag/src/ag/autonomy.py`
- `ag/src/ag/autonomy_submission.py`
- `ag/src/ag/_autonomy_store.py` (if lock storage helpers are needed)
- `ag/src/ag/locks.py` (if shared lock helpers are needed)
- `ag/src/ag/cli.py`
- `ag/src/ag/attempt.py`
- `ag/src/ag/facts.py`
- `ag/src/ag/review.py`
- `ag/src/ag/mode_review.py`
- `ag/src/ag/_review_manifest.py`
- `ag/src/ag/cancel.py`
- `ag/src/ag/overview.py`
- `ag/src/ag/status.py` (only if needed to replace active-writer checks)
- `ag/src/ag/pbs_final_retirement.py` / `ag/src/ag/pbs_cutover_origin.py` (only if minimal lock integration is needed for retirement issuance; do not weaken proof rules)
- `ag/tests/test_t251_manual_workflow.py`
- `ag/tests/test_autonomy.py`
- `ag/tests/test_autonomy_submission.py`
- `ag/tests/test_cancel.py`
- `ag/tests/test_local_review_writes.py`
- `ag/tests/test_fetch_facts.py`
- `docs/redesign-tasks/T271d-per-study-operation-locks.md` (include this task file in the PR)

Do **not** modify `monitor.py`, `budget.py` (`T271b`/`T271c`), `_parse_outputs.py`, or `fetch.py` (`T273`).

## 4. Implementation Requirements

1. **Per-study operation lock design (outside study directories)**:
   - Store per-study operation lock files under `~/.config/ag/` (e.g., `~/.config/ag/study-locks/<study_key>.lock`), keyed by canonicalized study identity. **NEVER** create lock files inside study directories (which would alter directory mtime/contents and break `T230`/`T263`/`T265`/`T266` proofs).
   - Use OS-level `fcntl.flock` so locks are automatically released by the OS when a process exits or crashes.
   - **Never** release a lock by unlinking and recreating the lock file; retain existing `O_NOFOLLOW` and file-identity checks.
   - Automatically releasing an OS lock after a crash only proves no process holds the lock; existing partial-download, publication, and state-file integrity checks remain mandatory.
2. **Strict lock ordering & deadlock prevention**:
   - Enforce a single global lock hierarchy:
     1. **Per-study operation lock(s)** (outermost)
     2. **`submission_lock`** (only for `submit` / `cancel` / settlement as needed)
     3. **Short `machine_lock` transaction** (never held across slow network I/O)
     4. **Short `autonomy/store.lock`** (only for brief state checks and publication; never held across slow network I/O)
   - **Forbidden**: Never wait for a per-study operation lock while holding `machine_lock`.
   - **Batch & nested deduplication**: Multi-attempt / multi-study operations (such as `cli.py:200–206` batch `status` using `ExitStack`) must deduplicate by canonical study identity, sort deterministically before acquiring, acquire each study lock once, and support safe re-entrant reuse in nested calls within the same process—preventing both same-study self-deadlock and AB-BA cross-process deadlock.
   - `pause` must remain able to run without waiting for slow network operations to finish; preserve `observation_publication_guard` ownership/version/plan/log re-verification before publication.
3. **Full mutual-exclusion integration**:
   - Wire the per-study operation lock into:
     - Ordinary operations: `status`, `snapshot`, `fetch`, `facts`, `prepare`, `review`, `mode_review`, `_review_manifest`.
     - Autonomous lifecycle: `initialize`, `begin`, `start`, `resume`.
     - Manual takeover and `cancel` (`_cancel_lock` → `submission_lock` → `manual_publication_guard`).
     - Result publication and `T265`/`T266` retirement issuance (preserving `guard_writer` ban on retired studies, including interrupted retirements).
4. **Stop non-submit `manual-writers` growth & preserve legacy compatibility**:
   - Ordinary non-submit operations (`status`, `snapshot`, `fetch`, `facts`, `prepare`, `review`, `mode_review`, `_review_manifest`) must **no longer** append permanent `.claim.json`/`.complete.json` files to `manual-writers`.
   - Keep `submit` persistent evidence intact.
   - **Legacy unclosed records**: Existing unclosed legacy `manual-writers` records on disk must still be detected and respected after upgrade (never silently ignored), and `manual-writers` / `release-writer` recovery commands must remain functional.
   - **`overview.py` separation**: Report active per-study operation lock occupancy separately from (or cleanly integrated with) historical `manual-writers` / `T274` `origin_unverified` / `invalid_evidence` diagnostics without spoofing empty verified history.

## 5. Non-Goals

- Do not remove `T265`/`T266` proof artifacts or offline audit commands.
- Do not modify `monitor.py`, `budget.py`, `_parse_outputs.py`, or `fetch.py`.
- Do not alter the 90-minute autonomous lease `kern.bootsessionuuid` / `boot_id` early-recovery refusal rules.

## 6. Verification & Targeted Tests (No Full Suite Locally)

Run **only** targeted regression tests locally (do **not** run the full test suite locally):

1. Targeted pytest:
   - `pytest ag/tests/test_t251_manual_workflow.py ag/tests/test_autonomy.py ag/tests/test_autonomy_submission.py ag/tests/test_cancel.py ag/tests/test_local_review_writes.py ag/tests/test_fetch_facts.py`
2. Protective PBS proof regression:
   - `pytest ag/tests/test_t233_pbs_audit.py ag/tests/test_t263_pbs_history_review.py ag/tests/test_t265_pbs_final_retirement.py ag/tests/test_t265_pbs_final_accounting.py ag/tests/test_t266_pbs_cutover.py`
3. **Mandatory real local multi-process synthetic tests** covering:
   - Same-study mutual exclusion (two processes targeting the same study serialize cleanly).
   - Different-study parallelism (two processes targeting Study A and Study B proceed concurrently without blocking each other).
   - Batch reverse-order acquisition (Process 1 acquires `[A, B]` while Process 2 acquires `[B, A]` → deterministic sorting prevents AB-BA deadlock; same-study multi-attempt batch does not self-deadlock).
   - Abnormal process termination (`SIGKILL` / crash) automatically releases the OS study lock without requiring manual writer release.
   - Publication refusal during `pause` (and `pause` does not hang waiting for a slow operation).
   - `T265` retirement issuance contending with an ordinary write on the same study remains strictly serialized and respects `guard_writer`.
   - Ordinary `status`/`fetch`/`facts`/`prepare`/`review` runs create zero new files in `manual-writers`, while existing unclosed legacy `manual-writers` records still block autonomous progression.
4. Hygiene checks before commit:
   - `python scripts/scan_public.py --staged` (0 hits)
   - `git diff --cached --check`

## 7. Stop Conditions & Delivery

- Stop and report if any required change falls outside Allowed Paths, violates the one-way lock hierarchy, writes lock files inside a study directory, or breaks any `T233`/`T263`/`T265`/`T266` protective test.
- No live SSH, no cluster access, no LaunchAgent restart.
- Export the standard 2-file review handoff bundle (File A: PR metadata, 40-char `base_sha`/`head_sha`, `diffstat`, Check Run statuses; File B: complete `git diff <base_sha>..<head_sha>` with 0-hit public scan and SHA-256 checksums) for independent review.