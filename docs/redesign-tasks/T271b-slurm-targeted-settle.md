# Task T271b: Add Targeted Single-Attempt Settlement Path for Slurm `budget.settle()`

## 1. Problem & Goal

### Problem
When `ag status` observes a terminal Slurm state (`sacct` evidence), `ag/src/ag/status.py` (lines 894–917) calls `budget.settle()`. In `ag/src/ag/budget.py` (lines 311–327), `settle()` acquires `submission_lock` and calls `read(cfg)`, which triggers `autonomy_submission.registered_submission_paths()` and scans all historical `manual-writers` groups across the entire workspace just to transition a single attempt row from `reserved` to `settled`. On a workspace with ~13,000 historical files, settling a single 4-core test job consumed ~14.15 s (~10.87 s local CPU).

### Goal
Introduce a targeted single-attempt read/update path for `budget.settle()` that reads and updates only the target entry's `budget-<cluster>.json` without scanning `manual-writers` or peer ledgers, while preserving the `budget-*.json` file format and all historical rows (required by T266 cross-scheduler proof chains).

## 2. Baseline, Branch & PR Convention

- **Repository**: `Auto-Gaussian`
- **Baseline**: `4fcc2bb83b3398cf1933a5f82f4fdeeeb69cf124` (fast-forward local `main` to `origin/main` before branching; record exact `base_sha`)
- **Branch**: `codex/t271b-slurm-targeted-settle` (from a clean worktree)
- **PR Description**: First line must be `Task: T271b`

## 3. Allowed Paths

- `ag/src/ag/budget.py`
- `ag/src/ag/status.py` (only if minimal plumbing is needed to pass target identity/bundle details)
- `ag/tests/test_slurm.py`
- `ag/tests/test_shared_cluster_caps.py`
- `docs/redesign-tasks/T271b-slurm-targeted-settle.md` (include this task file in the PR)

Do **not** modify `monitor.py` (reserved for `T271a`), `submit.py` (reserved for `T271c`), or `_pbs_cutover_evidence.py`.

## 4. Implementation Requirements

1. **Preserve file format & historical rows**:
   - Keep `budget-<cluster>.json` schema and all existing historical rows intact so T266 cross-scheduler evidence checks continue to pass without migration.
2. **Targeted single-attempt settlement (`budget.py`)**:
   - Inside the existing `submission_lock` and publication guard, re-read the latest `budget-<cluster>.json` directly using a targeted reader that:
     - Reads **only** the target cluster's ledger file.
     - Makes **zero** calls to `registered_submission_paths()`, performs **zero** `manual-writers` directory scans, and does **not** read peer cluster ledgers.
   - Verify target row integrity before mutating:
     - Ledger file must exist and decode as a valid ledger structure (fail-closed if missing or corrupt; **never** auto-initialize an empty ledger).
     - Target `attempt_id` row must exist and match the expected `bundle_sha256`, cluster, and `job_id` (where bound).
   - **Idempotency & conflict rejection**:
     - Replaying an identical settlement for an already-`settled` row succeeds idempotently without corrupting the file.
     - Conflicting settlement parameters (e.g., mismatched `bundle_sha256`, mismatched `job_id`, conflicting `used` core-seconds on an already-settled row, or unexpected state) must raise an error and leave the ledger untouched.
   - **Concurrency safety**:
     - Because the latest ledger is re-read inside the write lock before modifying only the target row and atomically writing back, concurrent `reserve()` additions to other attempts are preserved and never overwritten.
3. **Preserve cold/full paths**:
   - Keep `budget.read()` and `budget.shared_ledgers()` behavior unchanged for `ag doctor` and existing submission paths (submission admission is addressed separately in `T271c`).

## 5. Non-Goals

- Do not remove `budget-*.json` files or rewrite historical entries.
- Do not change `submit.py` admission (`T271c`), `monitor.py` (`T271a`), or `machine_lock` (`T271d`).

## 6. Verification & Targeted Tests (No Full Suite Locally)

Run **only** targeted regression tests locally (do **not** run the full test suite locally):

1. Targeted pytest:
   - `pytest ag/tests/test_slurm.py ag/tests/test_shared_cluster_caps.py ag/tests/test_t266_pbs_cutover.py`
2. Add/verify unit tests covering:
   - `budget.settle()` succeeds without calling `autonomy_submission.registered_submission_paths` (assert call count == 0) and without reading peer ledgers.
   - Idempotent replay of an already-settled attempt succeeds and preserves all other rows.
   - Conflicting settlement (`used` mismatch, wrong `bundle_sha256`, wrong `job_id`), missing target row, missing ledger file, and malformed JSON all fail-closed without modifying or creating the ledger.
   - Concurrent `reserve()` row added before `settle()` acquires the lock is preserved after atomic write-back.
   - Protective regression `test_t266_pbs_cutover.py` passes unchanged.
3. Hygiene checks before commit:
   - `python scripts/scan_public.py --staged` (0 hits)
   - `git diff --cached --check`

## 7. Stop Conditions & Delivery

- Stop and report if any required change falls outside Allowed Paths or breaks `test_t266_pbs_cutover.py`.
- No live SSH, no cluster access, no LaunchAgent restart.
- Export the standard 2-file review handoff bundle (File A: PR metadata, 40-char `base_sha`/`head_sha`, `diffstat`, Check Run statuses; File B: complete `git diff <base_sha>..<head_sha>` with 0-hit public scan and SHA-256 checksums) for independent review.