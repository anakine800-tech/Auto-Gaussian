# Task T278: `ag-pending/1` Upgrade Compatibility, Legacy Manual `failed_presubmit` & CI Retirement-Window Fixture

* **`AGENTS.md` Modification**: None (this task does not modify `AGENTS.md` or relax any hard resource/submission invariant).

* **Real Environment Verification**: Not required for this PR (0-SSH offline synthetic tests and CI; real-ledger re-verification runs in the pre-release gate after merge).

* **Independent Review**: Required before merge (via GitHub PR review or 2-file raw diff handoff package bound to exact `base_sha` / `head_sha`).

## 1. Problem & Goal

### Background & Verified Facts

Pre-release Stage 1 verification on `f749a86bed7d084fde470fbe12cb21be3b649abd` (after `T275`–`T277`) uncovered three concrete defects that block safe `v4.9.1` → `v4.9.2` upgrade and stable Linux CI:

1. **`ag-pending/1` → `ag-pending/2` echoed in-flight compatibility gap**:
   * `v4.9.1` (`ag-pending/1`) deletes echoed jobs directly from `state.json['attempts']` and has no `echoed` field.
   * When `T277` decodes a valid `ag-pending/1` file, `pending.coverage` is non-empty while `pending.echoed` is `{}`.
   * Consequently, `budget.audit_pending()` refuses still-running bound PBS jobs (`Unverified dispatch claim missing from pending`) and still-`reserved` bound Slurm jobs (`Unverified Slurm ledger binding` + `Reserved Slurm entry missing from pending or verified echo`).
   * Worse, on the first locked `v1` → `v2` write upgrade, `Pending.extend()` does not backfill `self.echoed` for already-covered roots, so any `reserved` Slurm job echoed under `v4.9.1` triggers `Uncovered Slurm reservation` and blocks submission.

2. **Overly strict audit on legacy pre-summary manual PBS `failed_presubmit`**:
   * A historical manual PBS attempt with `state == 'failed_presubmit'`, `job_id is None`, no `autonomy-reservations`, and no `submission-summary.json` (predating modern summaries) passes `v4.9.1` audit (`autonomy_submission._manual_terminal_accounting`), but fails `budget.py:689–690` because `_verify_terminal_owner()` unconditionally calls `records.audit(path)`, which requires `submission-summary.json`.

3. **Linux CI retirement-window test fixture gap**:
   * `test_t271d_final_retirement_waits_for_ordinary_writer` (in `test_autonomy_submission.py`) and `test_shared_account_still_verifies_retirement` (in `test_pbs_retirement.py`) import the `historical` fixture without inheriting `separate_synthetic_writes` (the non-Darwin 25 ms spacing fixture in `test_t263_pbs_history_review.py:20–33`), causing intermittent `Writer outside original retirement window` failures on Linux CI when wall-clock timestamps and coarse filesystem `st_ctime_ns` collide.

### Goal

1. Add strictly scoped `ag-pending/1` compatibility for verified bound in-flight jobs in both read-only `audit_pending()` and locked `v1` → `v2` upgrade backfill, with **zero** relaxation for `ag-pending/2` or unbound `job_id is None` records.
2. Align `audit_pending()` on legacy pre-summary manual PBS `failed_presubmit` records with `autonomy_submission._manual_terminal_accounting()` while keeping autonomous and Slurm terminal-rejection checks strict.
3. Share `separate_synthetic_writes` and wire it explicitly into `historical` so Linux CI synthetic retirement tests are deterministic without weakening any production time-window assertion.

## 2. Baseline, Branch & PR Convention

* **Repository**: `Auto-Gaussian`
* **Baseline**: `f749a86bed7d084fde470fbe12cb21be3b649abd` (`main` after PR #458 / `T277` merge)
* **Branch**: `codex/t278-v1-pending-compat-and-ci-window` (created from a clean working tree at `f749a86bed7d084fde470fbe12cb21be3b649abd`)
* **PR Description**: First line must be `Task: T278`

## 3. Allowed Paths

Only the following paths may be created or modified in this PR:

* `docs/redesign-tasks/T278-v1-pending-compat-and-ci-window.md` (this task ticket)
* `ag/src/ag/budget.py` (`legacy_v1` marker on `Pending`, `v1` echoed in-flight read-only audit & `v1` → `v2` upgrade backfill, legacy pre-summary manual PBS `failed_presubmit` compatibility)
* `ag/tests/conftest.py` (shared `separate_synthetic_writes` fixture, if placed here)
* `ag/tests/test_t263_pbs_history_review.py` (reuse shared `separate_synthetic_writes` without altering assertions)
* `ag/tests/test_pbs_retirement.py` (have `historical` explicitly depend on shared `separate_synthetic_writes` without altering business/tamper assertions)
* `ag/tests/test_t278_v1_pending_compat_and_ci_window.py` (new targeted unit, migration, and negative tests)
* `docs/DEVELOPING.md` (briefly document `v1` → `v2` echoed in-flight backfill and legacy pre-summary manual `failed_presubmit` compatibility)

Do **not** modify `AGENTS.md`, `_pbs_final_evidence.py`, `_pbs_legacy_directories.py`, or any production retirement time-window assertion.

## 4. Implementation Requirements

### 4.1 `ag-pending/1` Echoed In-Flight Compatibility (Strictly Scoped to `v1`)

1. **Explicit `legacy_v1` Flag**:
   * Track `legacy_v1: bool = False` on `Pending`, set to `True` **only** when `_decode()` successfully verifies and decodes an `ag-pending/1` file (original v1 digest valid, `marker is None`).
   * Any `ag-pending/2` file (`generation >= 1`) must always have `legacy_v1 = False`, preserving 100% strict bidirectional audit and zero silent backfill under `v2`.

2. **Read-Only `audit_pending()` Recognition**:
   * Only when `pending.legacy_v1` is `True` and a claim missing from `pending.entries` / `pending.echoed` has a valid `.submit-claim`, verified manifest, and a **verified non-empty `job_id`**:
     * **Slurm**: if `ledgers[name].get(aid)` has `state == 'reserved'`, passes `pending.reservation()`, and `current['state'] not in ('prepared', 'failed_presubmit', 'unknown')`, mark `(name, aid)` covered and classify as `legacy_v1_echoed` (preventing both `verify_closed` and `pending_reserved_missing` false refusals).
     * **PBS**: if `current['state'] in ('submitted', 'running', 'stalled', 'awaiting_second_observation')`, classify as `legacy_v1_echoed`; if `current['state'] == 'interrupted'` and it is a modern non-closed record with a bound `job_id`, classify as `legacy_v1_interrupted`.
   * **Hard fail-closed rules**:
     * Any missing record with `job_id is None` (unbound `unknown`, `prepared`, `dispatching`), invalid claim/manifest, Slurm ledger mismatch, or **any** missing record under `ag-pending/2` (`legacy_v1 == False`) must continue to be refused.

3. **Locked `Pending.extend()` Backfill on `v1` → `v2` Upgrade**:
   * When `self.legacy_v1` is `True`, before running the Slurm `Uncovered Slurm reservation` check in `Pending.extend()`, scan covered roots for the verified bound in-flight records above:
     * Backfill verified bound in-flight Slurm (`state == 'reserved'`, non-`unknown`/`prepared`/`failed_presubmit`) and PBS (`submitted`/`running`/`stalled`/`awaiting_second_observation`) records into `self.echoed` (with verified `cluster`, `root`, `study_id`, `cores`, `bundle_sha256`, `job_id`, `state='submitted'`, `timestamp`).
     * Backfill modern non-closed PBS `interrupted` records with bound `job_id` conservatively into `self.entries` so reversible reservations remain protected.
   * Respect `preview=True` (in-memory only, zero disk writes). On a locked legal write (`Pending.save()`), the upgraded `ag-pending/2` (`generation = 1`) persists atomically with `self.echoed` populated and `legacy_v1` cleared.

### 4.2 Legacy Pre-Summary Manual PBS `failed_presubmit` Compatibility

* In `budget.py` `audit_pending()`, inside `elif current['state'] == 'failed_presubmit' and job is None:` (PBS branch):
  * If `autonomy-reservations` exists for `path`: keep strict autonomous verification (`_verify_terminal_owner`, requiring `aborted_before_dispatch is not None`, etc.).
  * If `autonomy-reservations` does **not** exist and `submission-summary.json` exists: keep `records.audit(path)`.
  * If `autonomy-reservations` does **not** exist and `submission-summary.json` does **not** exist: record absence of the autonomous reservation (`records._remember_absence(owner)`), and classify as `never_dispatched` **only** if `records._manual_terminal_accounting(path)` succeeds (confirming no `submission.json`, no `job_id`, and valid legacy evidence); otherwise refuse.
* Do **not** relax Slurm `verify_terminal()` rejection requirements.

### 4.3 Shared `separate_synthetic_writes` Fixture for Linux CI

* Move `separate_synthetic_writes` from `ag/tests/test_t263_pbs_history_review.py:20–33` to a shared test location (e.g., `ag/tests/conftest.py`) and have the `historical` fixture in `ag/tests/test_pbs_retirement.py` explicitly depend on it.
* Keep `test_t263_pbs_history_review.py` using the same shared fixture. Do **not** weaken any production time-window check or tamper negative test.

### 4.4 Documentation Update

* Briefly update `docs/DEVELOPING.md` (T277 section) to note `v1` → `v2` backfill of bound echoed in-flight jobs and legacy pre-summary manual PBS `failed_presubmit` audit compatibility.

## 5. Non-Goals

This task explicitly does **not** change:

* Production retirement time-window assertions (`_pbs_final_evidence.py`, `_pbs_legacy_directories.py`).
* `ag-pending/2` strict bidirectional audit or Slurm `verify_terminal()` rejection proofs.
* `AGENTS.md`, `publishing=True` rules, or `PR-3` concurrency/writer refactoring.

## 6. Verification & Targeted Tests (Fast Local Run Only)

Keep local test runtime under ~1–2 minutes; let GitHub CI (`ag-tests`) run the full suite on the pushed `HEAD`.

### 6.1 New Targeted Tests (`ag/tests/test_t278_v1_pending_compat_and_ci_window.py`)

1. **`ag-pending/1` Echoed In-Flight Audit & Upgrade Backfill**:
   * Construct valid `ag-pending/1` files for PBS and Slurm with bound `running` jobs absent from `v1` `attempts` (and Slurm ledger `state == 'reserved'`).
   * Verify zero-write `audit_reservations()` passes (`ok=True`, `coverage.complete=True`, `action_permitted=False`) and classifies them as `legacy_v1_echoed` without mutating `v1` files or creating locks.
   * Verify locked `Pending.open(..., initialize=_initialize_pending)` cleanly upgrades `v1` → `v2` (`generation=1`), backfills `echoed`, does **not** raise `Uncovered Slurm reservation`, and passes subsequent `v2` `audit_reservations()`.
   * Verify modern bound PBS `interrupted` under `v1` is backfilled into `entries` (conservatively held) on upgrade.
2. **Strict Negative Tests (Zero Relaxation)**:
   * Under `v1`: an unbound `unknown` or `prepared` claim (`job_id is None`) missing from `attempts` is **still refused** by both `audit_reservations()` and `Pending.open()`.
   * Under `v2` (`generation >= 1`): a bound `running` PBS or `reserved` Slurm job missing from `entries` and `echoed` is **still refused**.
3. **Legacy Pre-Summary Manual PBS `failed_presubmit`**:
   * Enabled `pending` PBS entry with a legacy manual `failed_presubmit` (`job_id=None`, valid `.submit-claim`, no `submission-summary.json`, no `submission.json`, no `autonomy-reservations`) passes `audit_reservations()` as `never_dispatched`.
   * Same record with a `submission.json` or with `autonomy-reservations` lacking `aborted_before_dispatch` is **still refused**.

### 6.2 Minimal Local Protective Regressions (Fast Only)

Run only:
* `pytest ag/tests/test_t278_v1_pending_compat_and_ci_window.py ag/tests/test_t277_pending_hardening_and_consistency.py ag/tests/test_shared_cluster_caps.py`
* `pytest ag/tests/test_autonomy_submission.py -k test_t271d_final_retirement_waits_for_ordinary_writer`

### 6.3 Pre-Commit Hygiene Checks (Required Locally)

* `python scripts/scan_public.py --staged` (must report 0 hits)
* `git diff --cached --check` (must pass cleanly)

## 7. Stop Conditions & Delivery

### Stop Conditions

Stop and report to the owner before proceeding if:

* Any required change spills outside `Allowed Paths`.
* Fixing `v1` → `v2` backfill reveals any ambiguity that could silently drop an unbound `UNKNOWN` or `reserved` Slurm hold.
* Fixing the same test/CI failure fails twice consecutively.
* Any real cluster/SSH access appears needed (this task is strictly 0-SSH).

### Delivery Checklist

1. Push branch `codex/t278-v1-pending-compat-and-ci-window` and open a PR against `main` with first line `Task: T278`.
2. Wait for all GitHub CI checks on the final `head_sha` to turn green.
3. Export a redacted 2-file handoff package for independent supervisor review:
   * **File A**: PR title/body, full 40-char `base_sha` (`f749a86bed7d084fde470fbe12cb21be3b649abd`) and `head_sha`, per-file `diffstat`, and every Check Run's name, conclusion, URL, and bound `head_sha`.
   * **File B**: Complete raw `git diff <base_sha>..<head_sha>` (no manual truncation).
   * Run public and private wordlist scans (0 hits) on both exported files and report their SHA-256 checksums.