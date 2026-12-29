# Task T271c: Lightweight Submission Admission with Active Pending-Submission Set

## 1. Problem & Goal

### Problem
On workspaces with thousands of historical `manual-writers` records (e.g., ~6,530 pairs / 13,060 files), submission admission and pre-submit checks in `ag/src/ag/submit.py` trigger repeated full-workspace ledger scans (`budget.shared_ledgers()` / `registered_submission_paths()`), adding ~15.7 s before the first SSH call on `ag submit` and amplifying lock contention with background monitoring and other foreground commands.

At the same time, completely removing local pending-submission accounting would violate existing safety guarantees in `AGENTS.md` (retaining `UNKNOWN` reservations, protecting in-flight/unconfirmed submissions against concurrent over-commitment across shared-account entries, and keeping `T265`/`T266` proof chains intact).

### Goal
Replace repeated full-workspace `manual-writers` scans in submission admission with a lightweight, persistent **active pending-submission set** (tracking only unconfirmed in-flight submissions and `UNKNOWN` entries—never scanning settled history or `status`/`snapshot`/`fetch` records), while preserving:
- Single-attempt `.submit-claim` idempotency and bundle hash verification.
- Shared-account admission caps and `UNKNOWN` reservation protection.
- Strict distinction between `"scheduler"` monitor observations and `"full"` local-reservation verification (aligned with `T271a` and `Frontend-A` PR #69).
- Non-destructive handling of missing/corrupt active-set state (fail-closed / explicit reconciliation rather than silent empty-set bypass).

## 2. Baseline, Branch & PR Convention

- **Repository**: `Auto-Gaussian`
- **Baseline**: `e221d2baaace0979e0427e9d877db42e72a6d2f1` (local and remote `main` aligned, clean worktree; record exact `base_sha`)
- **Branch**: `codex/t271c-submit-admission-pending-set` (from a clean worktree)
- **PR Description**: First line must be `Task: T271c`

## 3. Allowed Paths

- `ag/src/ag/submit.py`
- `ag/src/ag/budget.py` (only minimal helpers needed by active pending-set reads/updates; keep `budget-*.json` schema and historical rows intact)
- `ag/tests/test_shared_cluster_caps.py`
- `ag/tests/test_pbs_remaining_nodes.py`
- `ag/tests/test_queue_reroute.py`
- `ag/tests/test_autonomy_submission.py`
- `docs/redesign-tasks/T271c-submit-admission-pending-set.md` (include this task file in the PR)

Do **not** modify `monitor.py` (already decoupled in `T271a`), `pbs_retirement.py`, `pbs_final_retirement.py`, `_pbs_cutover_evidence.py`, or `config.py` (`T272`).

## 4. Implementation Requirements

1. **Active pending-submission set (replaces full `manual-writers` scan on submit admission)**:
   - Maintain a compact, atomically written, persistent set under the user config directory (outside study directories; never tied to volatile APFS `st_dev`).
   - Only record submissions that are **dispatched but unconfirmed** or in **`UNKNOWN`** state (keyed by canonicalized account/cluster identity + `attempt_id`, with `cores`, `bundle_sha256`, `job_id`/state, and timestamp).
   - Settled entries, `status`/`snapshot`/`fetch`/`facts` observations, and closed history must **not** enter this set.
   - **Fail-closed on corruption/missing state**: If the active-set file is unreadable or malformed when prior unconfirmed/trace evidence exists, refuse/block rather than silently treating it as empty; provide a clear, read-only reconciliation diagnostic/path so operators can resolve stale records explicitly.
2. **Admission & confirmation checks (`submit.py`)**:
   - Keep `budget.shared_ledgers()` / full historical scans out of normal manual/autonomous submit admission loops where the active pending-set + live scheduler query suffices.
   - Preserve `_pbs_confirmation_usage()` and live-check separation so `"scheduler"`-only monitor snapshots are never misreported as verified zero local reservations.
   - Keep peer-entry shared cap aggregation (most restrictive cap across shared entries) and `UNKNOWN` reservation accounting intact.
3. **Preserve `T265`/`T266` and autonomous safety**:
   - Do not delete or rewrite historical `budget-*.json` rows or `T265`/`T266` proof artifacts.
   - Keep autonomous `submit.py` ownership/failure/rollback paths intact until `T271d` unifies study-level locks.

## 5. Non-Goals

- Do not refactor study-level operation locks across `autonomy.py` / `cancel.py` / `cli.py` (reserved for `T271d`).
- Do not change APFS `st_dev` overview/remount handling (`T274`).
- Do not alter `cclib` / `facts` cold import or zero-byte `fetch` handling (`T273`).
- Do not migrate SSH `known_hosts` paths (`T268`).

## 6. Verification & Targeted Tests (No Full Suite Locally)

Run **only** targeted regression tests locally (do **not** run the full test suite locally):

1. Targeted pytest:
   - `pytest ag/tests/test_shared_cluster_caps.py ag/tests/test_pbs_remaining_nodes.py ag/tests/test_queue_reroute.py ag/tests/test_autonomy_submission.py ag/tests/test_t250_submit_speed.py ag/tests/test_pbs_named_unknown_account.py`
2. Add/verify unit tests covering:
   - Admission does not traverse full `manual-writers` history on steady-state submissions.
   - `UNKNOWN` and unconfirmed in-flight submissions still count toward shared-account caps and block over-cap concurrent submissions.
   - Exact scheduler match / terminal settlement removes the entry from the active pending set without rewriting historical ledger rows.
   - Corrupt/unreadable active-set state fails closed with actionable diagnostics (never silently treated as 0).
   - Existing peer/unknown/confirmation tests remain green.
3. Hygiene checks before commit:
   - `python scripts/scan_public.py --staged` (0 hits)
   - `git diff --cached --check`

## 7. Stop Conditions & Delivery

- Stop and report if implementing T271c requires altering `AGENTS.md` safety guarantees or modifying `monitor.py` / `pbs_cutover_evidence.py`.
- No live SSH, no cluster access, no LaunchAgent restart.
- Export the standard 2-file review handoff bundle (File A: PR metadata, 40-char `base_sha`/`head_sha`, `diffstat`, Check Run statuses; File B: complete `git diff <base_sha>..<head_sha>` with 0-hit public scan and SHA-256 checksums) for independent review.