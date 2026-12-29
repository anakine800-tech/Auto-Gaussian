# Task T272: Refine Static SSH Config Check for `CanonicalizeHostname no` and Expose Unverified Status in `ag list --with-monitor`

## 1. Problem & Goal

### Problem
1. In `ag/src/ag/config.py` (line 688), `_DYNAMIC_SSH_CONFIG` matches the directive name `canonicalizehostname` regardless of its value. Any SSH config containing `CanonicalizeHostname no` (even in an unrelated stanza) is classified as non-cacheable (`cacheable = False`), causing `ag/src/ag/monitor_view.py` (lines 50–53) to abort with `account_unverified` and preventing read-only monitor snapshot reuse.
2. In `ag/src/ag/monitor_view.py` (lines 158–188, 226–228), when a cluster entry fails account verification (`account_unverified`, `account_mismatch`, stale/unavailable snapshot), active attempts retain `needs_status = False` and `status_ids` can be `[]`. Callers cannot distinguish "all attempts verified against fresh monitor snapshot, no `ag status` needed" from "account could not be verified".

### Goal
1. Safely allow SSH config files that contain zero `Include`/`Match` directives and whose `CanonicalizeHostname` directives are all strictly disabled (`no` / `"no"`), while keeping strict fail-closed rejection for any dynamic or ambiguous directive.
2. Expose explicit verification status in `ag list --with-monitor --json` without flooding `status_ids` with unverified attempts.

## 2. Baseline, Branch & PR Convention

- **Repository**: `Auto-Gaussian`
- **Baseline**: `fd7cdc50bb52527c960e1ef31f801f5d66da5ed3` (or latest `origin/main` if fast-forwarded cleanly before branching; record exact `base_sha`)
- **Branch**: `codex/t272-ssh-static-monitor-view` (from a clean worktree)
- **PR Description**: First line must be `Task: T272`

## 3. Allowed Paths

- `ag/src/ag/config.py`
- `ag/src/ag/monitor_view.py`
- `ag/tests/test_t267_monitor_view.py`
- `ag/tests/test_link_health.py`
- `ag/tests/test_shared_cluster_caps.py` (identity/static-config test cases only)
- `docs/redesign-tasks/T272-ssh-static-and-monitor-view.md` (include this task file in the PR)

## 4. Implementation Requirements

1. **Fail-closed static SSH config check (`config.py`)**:
   - Keep `ssh -G -F <config_file> <host>` unchanged.
   - Reject (`cacheable = False`) whenever any non-comment line contains `Include`, `Match`, or any `Canonicalize*` directive other than strictly disabled `CanonicalizeHostname` (e.g., `CanonicalDomains`, `CanonicalizeFallbackLocal`, `CanonicalizeMaxDots`, `CanonicalizePermittedCNAMEs` if present—or verify whether `CanonicalizeHostname no` alone guarantees they are inert; safest fail-closed rule: reject if any `Include`/`Match` exists, and every `CanonicalizeHostname` line must strictly match `^[ \t]*canonicalizehostname(?:[ \t]*=[ \t]*|[ \t]+)(?:no|"no")[ \t]*\r?$` case-insensitively; any `yes`, `always`, token/variable, trailing garbage, or unknown value returns `False`).
   - **Separation / dual-coverage safeguard**: Note that `_ssh_config_snapshot()` is shared by both `monitor_view` and `cached_ssh_identity` (used in submission identity checks). Either separate the monitor-view static-expansion predicate from submission identity caching, or explicitly verify and unit-test that both consumers remain strictly fail-closed under all dynamic/ambiguous inputs.
2. **Explicit verification contract in `ag list --with-monitor --json` (`monitor_view.py`)**:
   - Keep existing `attempts` and `status_ids` fields backward-compatible.
   - **Do NOT** dump `account_unverified` attempts into `status_ids` (avoiding per-attempt SSH storms).
   - Add top-level fields to the `progress()` return dict:
     - `unverified_ids`: list of non-terminal `attempt_id`s whose monitor projection could not be verified (e.g., `account_unverified`, `account_mismatch`, stale/missing/unusable monitor snapshot) and are not already in `status_ids`.
     - `monitor_clusters`: mapping of referenced cluster names to `{ "verification_state": ..., "reason": ..., "sampled_at": ... }` (e.g., `verified`, `account_unverified`, `account_mismatch`, `stale`, `unavailable`).
     - `all_verified`: boolean (`True` iff `not unverified_ids` and no referenced active cluster is unverified).
   - Preserve existing `needs_status = True` rules for `unknown`, `submitting`, `cancelled` / `.cancel-claim`, `stalled`, `interrupted`, `awaiting_second_observation`, `identity_conflict`, and `scheduler_residue`.

## 5. Non-Goals

- Do not modify `monitor.py` sampling, `budget.py`, `machine_lock`, or `pbs_retirement.py`.
- Do not change SSH config files on disk or migrate `known_hosts` paths.

## 6. Verification & Targeted Tests (No Full Suite Locally)

Run **only** targeted regression tests locally (do **not** run the full test suite locally):

1. Targeted pytest:
   - `pytest ag/tests/test_t267_monitor_view.py ag/tests/test_link_health.py`
   - Identity-related cases in `ag/tests/test_shared_cluster_caps.py` (using `-k`)
2. Add/verify unit tests covering:
   - `CanonicalizeHostname no`, `CanonicalizeHostname = no`, `CanonicalizeHostname "no"`, mixed case, in target stanza and unrelated stanza → `cacheable = True` and monitor projection succeeds (`R`).
   - `CanonicalizeHostname yes`, `CanonicalizeHostname always`, `CanonicalizeHostname no extra`, `Include ...`, `Match ...` → fail-closed (`cacheable = False`, `account_unverified`).
   - `ag list --with-monitor --json` output when unverified: `status_ids == []` for ordinary running attempt, `unverified_ids == [<attempt_id>]`, `all_verified == False`, and `monitor_clusters[<cluster>]["verification_state"] == "account_unverified"`.
   - `unknown`, `cancelled`, `identity_conflict` still appear in `status_ids` even when cluster snapshot is unverified.
3. Hygiene checks before commit:
   - `python scripts/scan_public.py --staged` (0 hits)
   - `git diff --cached --check`

## 7. Stop Conditions & Delivery

- Stop and report if any required change falls outside Allowed Paths or conflicts with existing submission identity guarantees.
- No live SSH, no cluster access, no LaunchAgent restart.
- Export the standard 2-file review handoff bundle (File A: PR metadata, `base_sha`/`head_sha`, `diffstat`, Check Run statuses; File B: complete `git diff <base_sha>..<head_sha>` with 0-hit public scan and SHA-256 checksums) for independent review.