# Task T274: APFS Remount Compatibility for Study Overview, Local Guards, and Autonomous Identity

## 1. Problem & Goal

### Problem
When macOS APFS remounts a volume, the numeric `st_dev` changes while the study directory path and `st_ino` remain unchanged. While `T257` and `T262` added remount recognition for PBS retirement receipts and `prepare`, three real gaps remain:

1. **Study overview (`overview.py` / `autonomy.py`)**: `overview._study_summary()` calls `autonomy.manual_writers()` → `_manual_writer_records(allow_stale=True)` with `remount_eligible=None`. Any study with historical `st_dev` drift raises `ValueError` and collapses `manual_writers` to `null`—even when all historical records are closed with matching `.complete.json` receipts and valid original seal/proof evidence.
2. **Incomplete config in `facts.py` (and legacy local-write callers)**: `facts.py:425` builds a minimal config `{'local': {'studies_root': str(root.parent)}}`, omitting cluster entries needed by `for_manifest()` during remount-eligibility checks in `manual_write_guard`. On named-cluster attempts, remount verification fails due to missing cluster definitions. Similar local-write callers (`review.py`, `mode_review.py`, `_review_manifest.py`) that lack full config or attempt context face the same gap.
3. **Autonomous directory registration (`autonomy_submission.py`)**: `_require_no_manual_writer()`, `_registration_matches()`, and `_record_path()` (around lines 661–664 and 901–911) still enforce raw `st_dev` equality, blocking autonomous startup or general reservation checks on studies whose `st_dev` drifted across an APFS remount even though path, `st_ino`, and proof bindings remain intact.

### Goal
Cleanly separate **study visibility**, **active operation occupancy**, and **historical evidence trustworthiness** across APFS remounts—preserving all `T257`/`T265`/`T266` original seals, origin proofs, and fail-closed guarantees—while fixing the `facts.py` config gap and autonomous registration remount compatibility.

## 2. Baseline, Branch & PR Convention

- **Repository**: `Auto-Gaussian`
- **Baseline**: `e35b545e435b8044060a6a1681529e4d1f28b01b` (fast-forward local `main` to `origin/main` before branching; record exact `base_sha`)
- **Branch**: `codex/t274-apfs-remount-compat` (from a clean worktree)
- **PR Description**: First line must be `Task: T274`

## 3. Allowed Paths

- `ag/src/ag/overview.py`
- `ag/src/ag/autonomy.py`
- `ag/src/ag/autonomy_submission.py`
- `ag/src/ag/facts.py`
- `ag/src/ag/review.py` (only if minimal config plumbing is needed for remount checks)
- `ag/src/ag/mode_review.py` (only if minimal config plumbing is needed for remount checks)
- `ag/src/ag/_review_manifest.py` (only if minimal config plumbing is needed for remount checks)
- `ag/tests/test_t229_directory_identity.py`
- `ag/tests/test_t230_legacy_directories.py`
- `ag/tests/test_t256_remount_lease_timeout.py`
- `ag/tests/test_t257_pbs_remount_retirement.py`
- `ag/tests/test_t262_prepare_remount.py`
- `ag/tests/test_facts.py`
- `docs/redesign-tasks/T274-apfs-remount-compat.md` (include this task file in the PR)

Do **not** modify `monitor.py`, `budget.py`, `submit.py`, `pbs_retirement.py`, `pbs_final_retirement.py`, or `_pbs_cutover_evidence.py`, and do **not** implement per-study lock refactoring here (reserved for `T271d`).

## 4. Implementation Requirements

1. **Separate three semantics in overview & manual-writer inspection (`overview.py`, `autonomy.py`)**:
   - **Study visibility**: Readable study directories and metadata remain visible regardless of historical `st_dev` drift.
   - **Verified remounted history**: When historical closed records have matching path, `st_ino`, `.complete.json`, and valid original seal / `T257` remount proof, allow overview inspection to verify them cleanly instead of collapsing to `null`.
   - **Unverified historical origin (fail-closed, never spoof empty)**: When historical records lack per-record original seals (e.g., `T266` cutover-origin scope or unsealed drift), **never** mask them as an empty verified list `[]` claiming "no active writers verified". Keep explicit diagnostic/unverified status (e.g., distinguishing closed historical records whose original volume identity is unverified from active writers or corrupt records).
   - **Hard fail-closed boundary**: A `.complete.json` receipt alone is **never** sufficient to prove directory/origin identity; any `st_ino` change, path mismatch, missing receipt, or tampered record must still be rejected.
2. **Fix incomplete config in `facts.py` and legacy local-write callers**:
   - Pass the loaded full `ag` configuration (containing cluster entries needed by `for_manifest()`) into `manual_write_guard` from `facts.py` (and `review.py` / `mode_review.py` / `_review_manifest.py` where applicable), eliminating the named-cluster resolution failure during remount checks.
3. **Autonomous directory registration remount compatibility (`autonomy_submission.py`)**:
   - In `_require_no_manual_writer()`, `_registration_matches()`, and `_record_path()`, allow verified APFS remount continuity (same canonical path + same `st_ino` + valid seal/proof under existing remount rules) without relaxing checks against directory replacement, inode change, or unverified drift.
4. **Preserve existing proofs & lease rules**:
   - Keep all `T230`/`T233`/`T263`/`T265`/`T266` proof chains, archive records, and offline audit behavior intact.
   - Do **not** alter the 90-minute autonomous lease `kern.bootsessionuuid` / `boot_id` early-recovery refusal rules (deferred out of `v4.9.1`).

## 5. Non-Goals

- Do not refactor global `machine_lock` into per-study operation locks (`T271d`).
- Do not optimize `cclib` cold import or zero-byte `fetch` (`T273`).
- Do not add cross-reboot automatic lease recovery.
- Do not modify historical proof files on disk.

## 6. Verification & Targeted Tests (No Full Suite Locally)

Run **only** targeted regression tests locally (do **not** run the full test suite locally):

1. Targeted APFS & remount pytest:
   - `pytest ag/tests/test_t229_directory_identity.py ag/tests/test_t230_legacy_directories.py ag/tests/test_t256_remount_lease_timeout.py ag/tests/test_t257_pbs_remount_retirement.py ag/tests/test_t262_prepare_remount.py ag/tests/test_facts.py`
2. Protective PBS proof regression:
   - `pytest ag/tests/test_t233_pbs_audit.py ag/tests/test_t263_pbs_history_review.py ag/tests/test_t265_pbs_final_retirement.py ag/tests/test_t265_pbs_final_accounting.py ag/tests/test_t266_pbs_cutover.py`
3. Add/verify unit tests covering:
   - Overview on a study with `st_dev` drift + same `st_ino` + valid original seals verifies cleanly; unsealed `st_dev` drift reports explicit unverified/unknown status and never spoofs an empty verified list.
   - `st_ino` change or path replacement with `.complete.json` still fails closed.
   - Standalone `facts` (and `review`/`mode-review` if updated) on a named-cluster attempt with `st_dev` drift resolves cluster config cleanly via `for_manifest()` instead of failing on minimal config.
   - Autonomous registration / `_require_no_manual_writer()` accepts verified APFS remount (`st_dev` drift, same `st_ino`, valid proof) and rejects `st_ino` mismatch or unverified drift.
4. Hygiene checks before commit:
   - `python scripts/scan_public.py --staged` (0 hits)
   - `git diff --cached --check`

## 7. Stop Conditions & Delivery

- Stop and report if any required change falls outside Allowed Paths, weakens `st_ino` / origin-proof verification, or breaks any `T233`/`T263`/`T265`/`T266` protective test.
- No live SSH, no cluster access, no LaunchAgent restart.
- Export the standard 2-file review handoff bundle (File A: PR metadata, 40-char `base_sha`/`head_sha`, `diffstat`, Check Run statuses; File B: complete `git diff <base_sha>..<head_sha>` with 0-hit public scan and SHA-256 checksums) for independent review.