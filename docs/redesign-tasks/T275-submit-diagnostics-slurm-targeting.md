# Task T275: Structured Submit Admission Diagnostics & Cross-Scheduler Slurm Targeting Compatibility

- **`AGENTS.md` Modification**: None (this task does not modify `AGENTS.md`).
- **Real Environment Verification**: Not required (0-SSH, pure local logic and diagnostic propagation fix).
- **Independent Review**: Required before merge (via GitHub PR review or 2-file raw diff handoff package bound to exact `base_sha` / `head_sha`).

---

## 1. Problem & Goal

### Background & Verified Facts
Static audit of `v4.9.1` (`6e20e296c59b8d225ca712f859ef23b1c8afc8c3`) identified two independent, self-contained defects that block clear troubleshooting and safe cross-scheduler operation:

1. **Multi-layer error folding hides submission refusal root causes**:
   - Origin failures (e.g., `pbs_retirement.py:163`, `autonomy_submission.py:422`) carry no structured context.
   - `node_targeting.py` (`223–241`, `257–270`, `350–376`, `423–457`, `743–778`) collapses diverse reservation/retirement/evidence errors into the generic string `Shared-account local reservations could not be verified`, truncates `__cause__`, and drops `occupied_queue_diagnostic` before raising to `submit.py`.
   - `cli.py:625–644` outputs only `{"error": ..., "exit_code": ...}`, leaving `submit --json` receipts unable to distinguish between actual quota exhaustion, local pending/unknown reservations, retirement conflicts, concurrent evidence changes, or pending/ledger corruption.
2. **Cross-scheduler collision on Slurm named `node_target`**:
   - `node_targeting.py:625–636, 690–698` and `attempt.py:436–437` allow Slurm attempts to freeze `node_target = {"name": ...}`, and `autonomy_submission.py:2388–2397` projects same-root manual Slurm records with a scalar `target_node`.
   - However, `route._placement_records()` (`route.py:412–444`) unconditionally rejects any non-PBS placement with `target_node is not None` (`Only PBS reservations can have a named target`).
   - Because `node_targeting.py:282–285` and `autonomy_submission.py:3000` invoke `route._placement_records()` *before* filtering to target PBS peers, a non-terminal manual Slurm named-node job in the same studies root can falsely block an independent PBS submission or reservation audit.

### Goal
1. Propagate typed, strictly redacted structured diagnostics from reservation/retirement/pending/targeting failure origins all the way to `submit --json` error receipts without altering any existing node-candidate or other CLI contracts.
2. Make `route._placement_records()`, PBS reservation projection, and reservation audit safely compatible with same-root Slurm named-node records while keeping all existing quota, denied-node, and ownership invariants intact.

---

## 2. Baseline, Branch & PR Convention

- **Repository**: `Auto-Gaussian`
- **Baseline**: `6e20e296c59b8d225ca712f859ef23b1c8afc8c3` (official tag `v4.9.1`; do **not** branch from an older local `main` HEAD)
- **Branch**: `codex/t275-submit-diagnostics-slurm-targeting` (created from a clean working tree at `v4.9.1`)
- **PR Description**: First line must be `Task: T275`

---

## 3. Allowed Paths

Only the following paths may be created or modified in this PR:

- `docs/redesign-tasks/T275-submit-diagnostics-slurm-targeting.md` (this task ticket)
- `ag/src/ag/pbs_retirement.py` (attach typed internal diagnostic context on failure origins)
- `ag/src/ag/autonomy_submission.py` (attach typed internal diagnostic context on evidence/registry failures; ensure audit path handles Slurm named placements safely)
- `ag/src/ag/node_targeting.py` (preserve typed diagnostic through `observe_occupied_account` / `admission` / `fresh_check` without changing existing `occupied_queue_diagnostic` dict shape; safely handle/filter Slurm placements in `_unobserved_cores`)
- `ag/src/ag/budget.py` (attach typed internal diagnostic context on `Pending` open/validation/settlement failures)
- `ag/src/ag/submit.py` (preserve typed diagnostic across `submit` refusal wrappers for named PBS, non-named PBS, regular submit, and `pending` failures)
- `ag/src/ag/cli.py` (emit optional allowlisted `diagnostic` object in `submit --json` error output)
- `ag/src/ag/route.py` (allow valid scalar `target_node` for Slurm in `_placement_records()` while preserving existing validation for PBS and invalid values)
- `ag/tests/test_t275_submit_diagnostics_slurm_targeting.py` (new targeted unit, regression, and redaction tests)

Do **not** modify any existing test files unless an explicit contradiction is discovered and approved by the owner (see Stop Conditions).

---

## 4. Implementation Requirements

### 4.1 Structured, Redacted `submit --json` Diagnostics
1. **Typed Internal Propagation (No English-String Parsing in CLI)**:
   - Carry structured diagnostic metadata on internal exceptions (or exception attributes) from the failure origin through `node_targeting.py` / `budget.py` / `submit.py` to `cli.py`.
   - `cli.py` must read the typed diagnostic attribute directly; **never** infer `stage` or `reason` by parsing English error messages.
2. **Allowlisted `submit --json` Output Schema**:
   - On `submit --json` failures that carry a structured diagnostic, append an optional `"diagnostic"` field alongside existing `"error"` and `"exit_code"`:
     ```json
     {
       "error": "...",
       "exit_code": 1,
       "diagnostic": {
         "stage": "<allowlisted stage>",
         "reason": "<allowlisted reason>",
         "scope": "target_account | shared_peer | unrelated_site | unmapped | unknown",
         "cluster": null,
         "evidence_kind": "<allowlisted evidence kind>"
       }
     }
     ```
   - `stage` / `reason` / `evidence_kind` must come strictly from fixed allowlisted enum values (e.g., distinguishing `retirement_conflict`, `external_attribution_unverified`, `retirement_receipt_unverified`, `census_stale`, `evidence_changed_concurrently`, `pending_corrupt`, `account_identity_unmerged`, `quota_exceeded`, `scheduler_account_unverified`, `local_io_failed`, etc.).
   - `cluster` must default to `null` (or be omitted) so arbitrary user-configured logical cluster names cannot leak host aliases or usernames into redacted diagnostics.
   - **Zero-leak redaction**: `diagnostic` (and stderr/failure logs) must never include raw file paths, hostnames, usernames, job IDs, raw digests, remote command output, or raw nested exception strings.
3. **Strict Backward Compatibility**:
   - Existing `occupied_queue_diagnostic` on node/monitor rows must keep its exact two-field shape (`stage`, `reason`) and existing values so exact-dict assertions in `test_t256*`, `test_t257*`, `test_t263*`, and `test_t265*` remain untouched and green.
   - `TransportError` must continue propagating independently without being swallowed into reservation diagnostics.
   - Existing error message key substrings, autonomous object-level refusal behavior, post-dispatch unknown exit codes/recovery semantics, and other CLI command JSON schemas (`clusters`, `route`, `cancel`, `nodes`, `autonomy audit-reservations`) must remain unchanged.
   - Cover all relevant submit refusal paths: named PBS, non-named PBS with `account_servers`, ordinary PBS/Slurm submit, and `pending` open/validation/settlement failures.

### 4.2 Cross-Scheduler Slurm Named `node_target` Compatibility
1. **Scalar Placement Normalization in `route._placement_records()`**:
   - Input/manifest validation continues to enforce immutable `{"name": "<node>"}` for Slurm `node_target`.
   - In `route._placement_records()` (`route.py:412–444`), accept a valid non-empty scalar string `target_node` for `scheduler_kind(entry) == 'slurm'` as well as `'pbs'`; reject non-string/dict or invalid values so downstream node-name comparison (`route.py:893–905`) cannot silently miss reservations.
2. **Safe Projection & Filtering in PBS Accounting and Audit**:
   - In `node_targeting._unobserved_cores()` (`node_targeting.py:282–285`) and `autonomy_submission.py:3000`, ensure same-root non-terminal manual Slurm named-node attempts do not raise `Only PBS reservations can have a named target` and do not block independent PBS submissions or reservation audits.
   - Preserve existing ownership checks, `unmapped_manual_account` conservative handling, and full-group `denied_nodes` enforcement on new dispatches.

---

## 5. Non-Goals

This task explicitly does **not** change any of the following (reserved for `T276` / `T277` and later):

- PBS retirement cross-site census scope (still handled in `T276`).
- External PBS job attribution rules or `Live PBS job has no verified attribution` trigger semantics (still handled in `T276`).
- Shared-account quota calculation, `cluster_identity` vs `account_identity` unification, or `pending` schema (`ag-pending/2`) / settlement crash recovery (still handled in `T277`).
- `manual-writers` lifecycle, approval consumption, `.submit-claim` semantics, or `monitor` behavior.
- `docs/DEVELOPING.md`, `docs/LESSONS.md`, or `AGENTS.md`.

---

## 6. Verification & Targeted Tests (No Full Suite Locally)

Follow the tiered testing rule: **do not run the full 15–20 minute test suite locally**. Run only targeted regressions, hygiene checks, and let GitHub CI (`ag-tests`) run the full suite on the pushed `HEAD`.

### 6.1 New Targeted Tests (`ag/tests/test_t275_submit_diagnostics_slurm_targeting.py`)
1. **Submit JSON Diagnostic Coverage**:
   - Verify `submit --json` emits accurate allowlisted `diagnostic` (`stage`, `reason`, `scope`, `cluster is None`, `evidence_kind`) across:
     - PBS retirement external attribution failure (`external_attribution_unverified`),
     - PBS retirement conflict (`retirement_conflict`),
     - Concurrent evidence change (`evidence_changed_concurrently`),
     - `pending` corruption / validation refusal (`pending_corrupt`),
     - Non-named PBS / Slurm submit refusal paths.
   - Verify `TransportError` still propagates independently.
2. **Redaction & Privacy Negative Tests**:
   - Deliberately configure a synthetic logical cluster name equal to a secret marker (simulating username/host alias) and inject secret markers into paths, job IDs, and nested exceptions.
   - Assert that `submit --json` output (`diagnostic` and `error`), stderr, and failure logs contain **zero** occurrences of the secret markers and only allowlisted enum values in `diagnostic`.
3. **Cross-Scheduler Slurm Named-Node Compatibility**:
   - Same studies root containing a non-terminal manual Slurm attempt with immutable `node_target = {"name": "..."}` alongside an independent PBS submission (and reservation audit): verify PBS submission and audit are not blocked by `Only PBS reservations can have a named target`.
   - Verify invalid non-scalar `target_node` (e.g., dict passed directly into placement) is still rejected, and Slurm `denied_nodes` remains enforced.

### 6.2 Mandatory Existing Protective Regressions (Run Locally, Unmodified)
Run targeted `pytest` covering:
- `ag/tests/test_t275_submit_diagnostics_slurm_targeting.py`
- `ag/tests/test_t256_remount_lease_timeout.py`
- `ag/tests/test_t257_pbs_remount_retirement.py`
- `ag/tests/test_t263_pbs_history_review.py`
- `ag/tests/test_t265_pbs_final_accounting.py`
- `ag/tests/test_resource_flexibility.py`
- `ag/tests/test_shared_cluster_caps.py`
- `ag/tests/test_clusters.py`
- `ag/tests/test_route.py`
- `ag/tests/test_cancel_authorization.py`

### 6.3 Pre-Commit Hygiene Checks (Required Locally)
- `python scripts/scan_public.py --staged` (must report 0 hits)
- `git diff --cached --check` (must pass cleanly)

---

## 7. Stop Conditions & Delivery

### Stop Conditions
Stop and report to the owner before proceeding if:
- Any required change spills outside `Allowed Paths`.
- Any existing protective test in Section 6.2 fails and appears to require changing an existing assertion.
- Fixing the same test/CI failure fails twice consecutively.
- Any real cluster/SSH access appears needed (this task is strictly 0-SSH).

### Delivery Checklist
1. Push branch `codex/t275-submit-diagnostics-slurm-targeting` and open a PR against `main` with first line `Task: T275`.
2. Wait for all GitHub CI checks on the final `head_sha` to turn green.
3. Export a redacted 2-file handoff package for independent supervisor review:
   - **File A**: PR title/body, full 40-char `base_sha` and `head_sha`, per-file `diffstat`, and every Check Run's name, conclusion, URL, and bound `head_sha`.
   - **File B**: Complete raw `git diff <base_sha>..<head_sha>` (no manual truncation).
   - Run private-wordlist scan (0 hits) on both exported files and report their SHA-256 checksums.