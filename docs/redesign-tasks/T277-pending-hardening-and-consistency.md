# Task T277: Pending Set Hardening (`ag-pending/2`), Cross-Config Protection, Crash Recovery & Read-Only Audit

* **`AGENTS.md` Modification**: None (this task does not modify `AGENTS.md` or relax any hard resource/submission invariant).

* **Real Environment Verification**: Not required for this PR (0-SSH offline synthetic tests and CI; live cluster validation is deferred to the release/upgrade gate).

* **Independent Review**: Required before merge (via GitHub PR review or 2-file raw diff handoff package bound to exact `base_sha` / `head_sha`).

## 1. Problem & Goal

### Background & Verified Facts

Static audit of `v4.9.1` and independent review of the shared-account reservation pipeline identified five P0 reliability and consistency gaps in the `pending` active-set layer (`budget.py`, `submit.py`, `autonomy_submission.py`):

1. **Directory-loss & multi-config bypass gaps**:
   * `budget.Pending.open()` treats a missing `pending-<account>` directory as a first-time initialization when an initializer is supplied, without an independent marker distinguishing "never initialized" from "entire directory deleted/rolled back".
   * `_initialize_pending()` only scans the current `studies_root`, missing other roots previously covered by the same account.
   * Because `pending-<account>` and `submit.lock` live under `cfg['_config_dir']`, two separate config directories on the same machine targeting the same physical login account can both see `0` local holds before scheduler echo and exceed the shared core cap.
2. **Bare `attempt_id` key collisions & irreversible entry evolution**:
   * `budget.Pending.rows` keys entries by bare `attempt_id`, causing collisions across different studies roots that share an Attempt ID.
   * `budget.py:104–109` requires historical `coverage`/`ledgers` to remain a subset of current `peers`; removing or renaming a drained old entry permanently blocks surviving peers.
3. **Slurm `settle()` / `pending.save()` crash window**:
   * `budget.settle()` atomically writes the ledger (`settled`/`rejected`) and then separately calls `pending.save()`. A crash between the two leaves a `settled` ledger row alongside an active `pending` row, which `Pending.reservation()` (`state == 'reserved'`) permanently rejects on subsequent submissions.
4. **Divergent `UNKNOWN` release and PBS `interrupted` semantics**:
   * `submit._pending_usage()` does not consume verified `unknown_release` / `manual_resolutions` projections (causing manual vs autonomous divergence), while permanently deleting a `pending` row on temporary release would break re-appearance protection (`route.py:516–533`).
   * PBS `interrupted` is reversible (`state.py:7–17` allows returning to `running`), so it must not unconditionally clear `pending`, yet removing it blindly from historical manual exclusion (`autonomy_submission.py:1411`) would break legacy closed records.
5. **Diagnostic blind spot in `audit-reservations`**:
   * `autonomy_submission.audit_reservations()` does not inspect `pending` files, bidirectional coverage, or Slurm ledger alignment.

### Goal

Harden the `pending` active-set layer into a crash-safe, multi-root, cross-config-aware, and read-only auditable subsystem (`ag-pending/2`, backward-compatible with `ag-pending/1`) without mutating historical job originals, core-hour ledgers, approvals, or permanent `.submit-claim` files.

## 2. Baseline, Branch & PR Convention

* **Repository**: `Auto-Gaussian`
* **Baseline**: `ca544f2ffb528e9b70f65f02c0ed43de02d45959` (`main` after PR #457 / `T276` merge)
* **Branch**: `codex/t277-pending-hardening-and-consistency` (created from a clean working tree at `ca544f2ffb528e9b70f65f02c0ed43de02d45959`)
* **PR Description**: First line must be `Task: T277`

## 3. Allowed Paths

Only the following paths may be created or modified in this PR:

* `docs/redesign-tasks/T277-pending-hardening-and-consistency.md` (this task ticket)
* `ag/src/ag/budget.py` (`ag-pending/2` composite keys, v1 migration, independent enablement marker, cross-config witness integration, Slurm crash-window recovery, explicit drained-entry migration, read-only pending decoder/audit helpers)
* `ag/src/ag/submit.py` (multi-root/cross-config pending initialization & usage, unified `UNKNOWN` projection consumption without recursive locking, PBS `interrupted` three-way handling, read-only preview zero-write guarantee)
* `ag/src/ag/autonomy_submission.py` (extend `audit_reservations()` with read-only pending + Slurm ledger bidirectional audit; keep PBS `interrupted` legacy compatibility while tightening active/unverified records)
* `ag/src/ag/cli.py` (wire optional audit flags/outputs if needed for Slurm/pending read-only audit without changing unrelated CLI schemas)
* `ag/src/ag/config.py` (only if small shared helper is needed for unified Slurm/PBS unmerged-alias detection on pending paths)
* `ag/src/ag/locks.py` (only if a short user-level witness lock helper is needed for cross-config-dir in-flight registration)
* `docs/DEVELOPING.md` (document `ag-pending/2`, cross-config witness, Slurm recovery, `UNKNOWN` projection, PBS `interrupted` contract, and `audit-reservations` pending checks)
* `docs/LESSONS.md` (concise record of pending directory-loss, cross-config bypass, and settlement crash-window lessons)
* `ag/tests/test_shared_cluster_caps.py` (only where internal `pending.rows` key lookups must be updated for `ag-pending/2` composite keys; preserve every business assertion)
* `ag/tests/test_t277_pending_hardening_and_consistency.py` (new targeted unit, crash-injection, migration, and audit tests)

Do **not** modify `AGENTS.md`, historical `.submit-claim` semantics, or weaken any existing protective test.

## 4. Implementation Requirements

### 4.1 Independent Read-Only `pending` Audit (`ag autonomy audit-reservations`)

1. **Zero-Write Decoder**:
   * Add a dedicated read-only decoder for `pending` state and enablement markers. `audit-reservations` must **never** invoke `Pending.open(..., initialize=...)`, acquire write locks, rebuild state, or run settlement.
2. **Bidirectional Coverage & Alignment**:
   * Check both directions: every `pending` row against its study root, manifest, `.submit-claim`, and Slurm ledger; and any existing `.submit-claim` or `reserved` Slurm ledger row missing from `pending` (distinguishing echoed, settled, never-dispatched, and unverified).
   * Support both full-machine audit and cluster-scoped audit (extending to Slurm if specified). On any integrity/coverage failure, emit explicit failure categories, never report partial free balance, and keep `action_permitted = false`.

### 4.2 Two-Layer Protection Against Directory Loss & Cross-Config Bypass

1. **Same-Config Directory-Loss Guard**:
   * Store an independent per-account enablement/coverage marker inside `cfg['_config_dir']` *outside* `pending-<account>`, serialized under `submission_lock(cfg)`, binding schema, explicit group, verified account identity, covered roots/entries, and state generation.
   * On "no marker and no pending dir": check for existing ledgers, claims, or registrations before initializing; never silently reset to an empty set when prior evidence exists.
   * If the marker exists but `pending-<account>` is missing, rolled back, or generation-mismatched, fail closed (`Issue.PENDING_CORRUPT`) rather than re-initializing empty.
2. **Same-User Cross-Config In-Flight Witness**:
   * Use user-level registration and a **short** lock (never held across confirmation dialogs or uploads, preserving `test_node_targeting.py:1478–1545`) so two config directories targeting the same physical login account on the same machine see each other's un-echoed in-flight holds before dispatch and cannot exceed the shared cap.
   * Both manual and autonomous dispatches must observe this witness. Keep distinct login accounts and isolated test `HOME` directories cleanly separated.
   * Unmerged SSH aliases expanding to the same physical login account must be rejected consistently across Slurm and PBS pending paths (`Issue.ACCOUNT_IDENTITY_UNMERGED`).

### 4.3 `ag-pending/2` Composite Keys, Smooth Migration & Drained Entry Evolution

1. **Composite Primary Key**:
   * Upgrade `pending` schema to `ag-pending/2` using a deterministic composite key combining stable root identity, `study_id`, and `attempt_id` (while retaining `cluster`, `cores`, `bundle_sha256`, `job_id`, `state`, `timestamp` verification).
   * When reading a valid `ag-pending/1` file: verify its original v1 digest first, map unambiguously in memory, and upgrade on disk only during a locked legal write. Read-only previews and audits must **never** mutate v1 files.
   * If a legacy Slurm ledger cannot losslessly disambiguate colliding `attempt_id`s across roots, fail closed explicitly rather than claiming collision resolution.
2. **Controlled Drained-Entry Removal / Rename**:
   * Do not permanently deadlock surviving peers when an old entry is removed or renamed from config.
   * Provide an explicit, verified migration/pruning path that requires: zero active `pending` rows for the old entry, zero `reserved` rows in its Slurm ledger, verification across all covered roots/bindings/pending consumptions, and preservation of the strictest remaining shared caps and all historical ledgers/proofs.

### 4.4 Deterministic Slurm `settle()` Crash-Window Recovery

* Keep the Slurm ledger as the terminal source of truth (`write` ledger first, then `pending.save()`).
* When a Slurm `pending` row encounters a `settled` or `rejected` ledger row:
  * Allow deterministic recovery (removing the stale `pending` row only on locked write paths) **only** when full binding verification passes via `submission.py:98–119`: matching cluster, normalized `job_id` (never treating `None == None` as proof of non-dispatch), study root, manifest, cores, `bundle_sha256`, terminal state, and publication authority.
  * Cover `settled`, proven `rejected`, late-bound `UNKNOWN`, and crash-reentry idempotency (never double-charging core hours).
  * On any mismatch or missing proof, fail closed (`Issue.LEDGER_UNVERIFIED` / `Issue.PENDING_CORRUPT`) and never preview as `0` cores. Read-only previews and audits must never write back.

### 4.5 Unified `UNKNOWN` Release Projection & PBS `interrupted` Three-Way Contract

1. **`UNKNOWN` Release Projection (Never Permanent Deletion)**:
   * Allow `_pending_usage()` to consume formally verified `unknown_release` / `manual_resolutions` evidence by reusing full ownership, query generation, freshness, same-account snapshot, and `route.py:516–533` name/truncated-name re-appearance guards.
   * Exclude the released cores **only in the current projection**; keep the underlying `pending` row intact so re-appearance immediately restores the hold. Never apply autonomous resolutions to arbitrary manual `UNKNOWN` attempts, and never recursively acquire `machine_lock` when already held by the caller.
2. **PBS `interrupted` Three-Way Semantics**:
   * **Active exact match in live inventory**: count once in live usage; reject on identity/resource contradiction.
   * **Dispatching, un-echoed, unbound, or invalidated reconciliation**: retain the reservation (do **not** add `interrupted` to `pending`'s unconditional exit list).
   * **Legacy compatible closed manual record or independent formal departure evidence**: preserve existing compatibility in `autonomy_submission.py:1411` without breaking legacy tests (`test_autonomy_submission.py:627–661`), while tightening new/active records that still carry unresolved dispatch evidence.

## 5. Non-Goals

This task explicitly does **not** include:

* Replacing full PBS historical accounting (`read_pbs_reservations()`) with `pending` (deferred to future evaluation).
* Narrowing `_EvidenceReads` file fingerprints or deferring permanent `manual-writers` creation (reserved for `PR-3`).
* Modifying `publishing=True` PBS retirement rules, `AGENTS.md`, `monitor`, or historical `.submit-claim` / core-hour ledger records.

## 6. Verification & Targeted Tests (Fast Local Run Only — No Heavy Full Suites)

Follow the strict tiered testing rule: **keep local test runtime under ~1–2 minutes**. Do **not** run the full suite or heavy disk-I/O historical test files (`test_t263*`, `test_t265*`, `test_t266*`) locally; let GitHub CI (`ag-tests`) run the full suite on the pushed `HEAD`.

### 6.1 New Targeted Tests (`ag/tests/test_t277_pending_hardening_and_consistency.py`)

1. **Read-Only Audit**: Verify `audit-reservations` inspects `pending` + Slurm ledger bidirectionally with zero writes, zero lock creation, and `action_permitted=False` on any corruption or missing coverage.
2. **Directory Loss & Cross-Config Protection**:
   * Whole `pending-<account>` directory deletion, rollback, or missing root refuses silent re-initialization.
   * Two separate `_config_dir`s + different roots sharing one physical login account: concurrent un-echoed submissions cannot exceed the shared cap; second config still works sequentially once within cap; isolated `HOME` remains unaffected.
   * Unmerged SSH alias rejected on Slurm and PBS pending paths.
3. **`ag-pending/2` & Entry Evolution**:
   * Same `attempt_id` across two studies roots under one account coexists cleanly without key collision.
   * Valid `ag-pending/1` reads cleanly with zero writes on preview/audit and upgrades on locked write.
   * Legacy Slurm ledger collision fails closed; drained old entry removal/rename migrates cleanly without losing historical ledgers.
4. **Slurm Crash-Window Recovery**:
   * Inject crash after `budget.write()` (`settled` and `rejected`) before `pending.save()`: verify exact-match recovery succeeds on locked write, rejects mismatched `bundle_sha256` / `job_id` / `None == None` ambiguity, never double-charges core hours, and performs zero writes on preview/audit.
5. **`UNKNOWN` Projection & PBS `interrupted`**:
   * Formally released `UNKNOWN` projects to `0` held cores without deleting the `pending` row, and immediately restores the hold when a matching/truncated job name re-appears.
   * Same PBS `interrupted` record tested across ordinary `pending`, full PBS, autonomous, and offline audit (one-shot absence, re-activation to `running`, retained `C`, legacy closed record, and active `dispatching`).

### 6.2 Minimal Local Protective Regressions (Fast Only)

Run only:
* `pytest ag/tests/test_t277_pending_hardening_and_consistency.py ag/tests/test_shared_cluster_caps.py`
* Targeted `-k` subset on `test_autonomy_submission.py` (e.g. `-k "interrupted or unknown_release"`) and `test_t275_submit_diagnostics_slurm_targeting.py`

### 6.3 Pre-Commit Hygiene Checks (Required Locally)

* `python scripts/scan_public.py --staged` (must report 0 hits)
* `git diff --cached --check` (must pass cleanly)

## 7. Stop Conditions & Delivery

### Stop Conditions

Stop and report to the owner before proceeding if:

* Any required change spills outside `Allowed Paths`.
* Cross-config witness locking cannot be implemented without holding a machine-wide lock across dialogs/uploads or breaking `test_node_targeting.py:1478–1545`.
* Fixing the same test/CI failure fails twice consecutively.
* Any real cluster/SSH access appears needed (this task is strictly 0-SSH).

### Delivery Checklist

1. Push branch `codex/t277-pending-hardening-and-consistency` and open a PR against `main` with first line `Task: T277`.
2. Wait for all GitHub CI checks on the final `head_sha` to turn green.
3. Export a redacted 2-file handoff package for independent supervisor review:
   * **File A**: PR title/body, full 40-char `base_sha` (`ca544f2ffb528e9b70f65f02c0ed43de02d45959`) and `head_sha`, per-file `diffstat`, and every Check Run's name, conclusion, URL, and bound `head_sha`.
   * **File B**: Complete raw `git diff <base_sha>..<head_sha>` (no manual truncation).
   * Run public and private wordlist scans (0 hits) on both exported files and report their SHA-256 checksums.