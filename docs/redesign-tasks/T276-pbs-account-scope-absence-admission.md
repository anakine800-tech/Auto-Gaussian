# Task T276: PBS Account-Group Scope Isolation & Routine External-Job Absence Admission

* **`AGENTS.md` Modification**: None (this task does not modify `AGENTS.md` or relax any hard resource/submission invariant).

* **Real Environment Verification**: Not required for this PR (0-SSH offline synthetic tests and CI; live cluster validation is deferred to the release/upgrade gate).

* **Independent Review**: Required before merge (via GitHub PR review or 2-file raw diff handoff package bound to exact `base_sha` / `head_sha`).

## 1. Problem & Goal

### Background & Verified Facts

Static audit of `v4.9.1` and live incident reproduction on `site-A` / `site-B` established two structural defects in routine PBS admission:

1. **Cross-site blocking across independent PBS accounts**:

   * `node_targeting._unobserved_cores()` computes target `peers = shared_clusters(cfg)`, but passes the full machine configuration `source` into `pbs_retirement.live_verifier()`.

   * `pbs_retirement._live_verifier()` iterates over every sealed retirement receipt in `pbs-retirements` and runs remote `_observe()` + `_classify()` against every non-matching site in those receipts, even when that site belongs to a completely independent PBS login account.

   * As a result, an unrelated external job on one PBS site (e.g., `site-B`) blocks submissions to an independent PBS site (e.g., `site-A`), and slow unrelated sites can also exhaust the `CENSUS_SECONDS = 60` freshness window.

2. **Routine admission conflates full-account core accounting with per-job external attribution**:

   * On routine admission (`publishing=False`), `pbs_retirement._classify()` rejects any live non-`C` job outside `ag_root` with `Live PBS job has no verified attribution` unless it matches a pre-sealed per-job `manual` assertion—even when local unobserved reservations and `UNKNOWN` counts are zero.

   * Only the narrow T246 path (`shared_account = manual and target in manual_account_nodes(cfg)` matching `observed_account[:2]`) uses absence-based checking (`_check_shared_account_absence()`). Other routine paths (non-named peers with `account_servers`, non-`manual_account_nodes`, autonomous routine checks, or other sites) remain structurally blocked whenever colleagues share a PBS login account or the owner runs manual jobs outside `ag_root`.

### Goal

1. Unify account-group resolution and enforce strict **target-account scope isolation** during routine PBS admission so provably independent PBS sites never trigger remote queries or block each other, while ensuring scoped routine proofs can never be misused by global/publishing consumers.

2. Generalize routine PBS admission (`publishing=False`) to an **absence-proof model** across all eligible routine paths: count 100% of live login-account cores, strictly block any retirement conflict or malformed `ag_root` job, and allow ordinary non-conflicting external jobs outside `ag_root` without requiring per-job manual attribution declarations.

3. Preserve all `AGENTS.md` invariants, global/publishing (`publishing=True`) strictness, unmapped foreign manual reservation conservatism, and T275 structured redacted diagnostics.

## 2. Baseline, Branch & PR Convention

* **Repository**: `Auto-Gaussian`

* **Baseline**: `fecdc500ade3573afd374e5a544939e3cb885168` (`main` after PR #456 / `T275` merge)

* **Branch**: `codex/t276-pbs-account-scope-absence-admission` (created from a clean working tree at `fecdc500ade3573afd374e5a544939e3cb885168`)

* **PR Description**: First line must be `Task: T276`

## 3. Allowed Paths

Only the following paths may be created or modified in this PR:

* `docs/redesign-tasks/T276-pbs-account-scope-absence-admission.md` (this task ticket)

* `ag/src/ag/config.py` (unified account-group resolution helper distinguishing explicit cluster group vs expanded SSH login identity)

* `ag/src/ag/pbs_retirement.py` (explicit routine target-scoped verifier, provably-independent site skipping, unified routine absence-proof checking, and strict separation from global/publishing verification)

* `ag/src/ag/node_targeting.py` (wire unified account resolution, pass target scope and real upstream census start timestamp, preserve unmapped conservatism and T275 diagnostics)

* `ag/src/ag/autonomy_submission.py` (consume scoped routine verifier safely; reject scoped proofs in global/publishing contexts)

* `ag/src/ag/pbs_final_retirement.py` (enforce scope binding and real census start timestamp; reject partial/scoped proofs for global final-retirement publishing or uncovered sites)

* `ag/src/ag/pbs_cutover_origin.py` (enforce scope binding and real census start timestamp consistently with `pbs_final_retirement.py`)

* `ag/src/ag/submit.py` (ensure all routine PBS admission paths—named, non-named sibling with `account_servers`, explicit approval, confirmation dialog, batch, and autonomous—use the consistent scoped routine proof without upgrading preview-only estimates into live proofs)

* `docs/DEVELOPING.md` (document the updated routine target-account scope and external-job absence-proof contract, explicitly superseding the routine cross-site census requirement in `T265`)

* `docs/LESSONS.md` (record the cross-site blocking and external-job attribution lessons)

* `ag/tests/test_pbs_retirement.py` (only if needed to separate routine-scoped assertions from global/publishing assertions; keep all global and publishing strictness assertions intact)

* `ag/tests/test_t276_pbs_account_scope_absence_admission.py` (new targeted unit, counterexample, and regression tests)

Do **not** modify `AGENTS.md` or weaken any existing protective test in `test_t256*`, `test_t257*`, `test_t263*`, `test_t265*`, `test_t266*`, `test_t275*`, or `test_shared_cluster_caps.py`.

## 4. Implementation Requirements

### 4.1 Unified Account-Group Resolution & Anti-Bypass Guards

1. **Unified Resolution**:

   * Provide a shared resolution helper distinguishing: explicit quota group (`cluster_identity` / `shared_clusters`), expanded SSH login identity (`account_identity`), configured PBS `account_servers`, and verification purpose (`routine_target` vs `global_audit` vs `publishing`).

   * Reject configurations where two entries expand to the same physical login identity (`account_identity`) under different explicit `cluster_identity` groups (`Issue.ACCOUNT_IDENTITY_UNMERGED`), consistently across routine PBS admission.

   * Never merge different login accounts merely because they share a PBS server suffix.

2. **Empty-Inventory & Endpoint-Drift Guard**:

   * An empty live job list (`own == {}`) never proves that the PBS server endpoint matches the historical binding. Always verify historical vs live `(account_sha256, server)` bindings; if server identity drifted, historical entry disappeared, or SSH identity cannot be expanded, fail closed (or perform the bounded read-only server check) rather than treating the site as an unrelated site B.

### 4.2 Scoped Routine Proof vs Global / Publishing Proof

1. **Explicit Proof Separation**:

   * Keep global/publishing verification (`publishing=True` and global maintenance audits) strictly checking all sites in every relevant receipt.

   * Introduce an explicit **routine target-scoped proof** (`publishing=False`) bound to:

     * Verified receipt digests per covered `(account_sha256, server)` scope,

     * Exact covered `(account_sha256, server)` identities and covered site/member set,

     * The **real upstream sampling start timestamp** (captured when the live PBS inventory was actually fetched, *not* reset when entering `_live_verifier()`), so slow local work cannot bypass `CENSUS_SECONDS = 60`.

   * **Hard fail-closed rule on empty or mismatched scope**: Passing an empty target set must never yield an empty/passing reservation result.

2. **Mixed-Receipt Anti-Pollution Rule**:

   * During routine admission for target account A, skip remote `_observe()` for site B **only when B is provably independent** (verified distinct `(account_sha256, server)` not belonging to A's group).

   * If a single mixed retirement receipt covers both A and B and only A was checked during routine admission:

     * Record verification strictly for A's scope—**never** mark the whole receipt as globally verified, never allow that scoped proof to exclude B's members, and never allow global consumers (`pbs_final_retirement`, `pbs_cutover_origin`, or `publishing=True`) to accept a scoped proof for uncovered sites.

     * Where a downstream consumer cannot verify scope coverage cleanly, fail closed.

3. **Reuse Live Target Inventory**:

   * When target account A's live inventory has already been fetched and verified by `_own_cores()` at the current admission boundary, reuse that inventory for A's routine absence check instead of issuing redundant SSH queries.

### 4.3 Unified Routine Absence-Proof Model (`publishing=False`)

For all eligible routine PBS admission paths (manual named, manual non-named with `account_servers`, explicit approval, confirmation dialog, batch, and autonomous routine checks—never upgrading confirmation preview estimates into live proofs):

1. **Complete Login-Account Core Accounting**:

   * Continue enforcing `_own_cores()`, login-account job list vs visible owner detail reconciliation, node-allocation consistency, and the strictest shared-group committed/queued caps.

   * Count 100% of live non-`C` jobs under the login account (including colleagues' jobs, other queues, and owner manual jobs outside `ag_root`). Observing an external job must **not** create a local `pending` entry.

2. **Strict Retirement Conflict & `ag_root` Structure Checks**:

   * Reject any live job matching a retired `job_id`, declared `departed` `job_id`, retired `job_name`, or whose visible working directory / output path contains a retired study directory name component (checking all historical records belonging to the same account across entries, not just the current entry label).

   * For live jobs whose working directory is verified to lie inside a configured `ag_root`, continue validating the expected `ag` two-level directory structure, `job.pbs.out` output path, and `ag<sha256[:12]>` job name.

3. **Ordinary External Jobs Exempt from Per-Job Attribution**:

   * Live jobs outside `ag_root` with no retirement conflict are counted toward login-account cores and allowed through routine admission without triggering `Live PBS job has no verified attribution`.

4. **Missing Working Directory Compatibility (Owner Decision Q2 = A)**:

   * Retain existing compatibility for jobs lacking `PBS_O_WORKDIR` / `init_work_dir` (preserving `test_t265_pbs_final_accounting.py:90–106`): when there is no path conflict and cores are verifiable, count their cores and allow admission.

   * Still reject contradictory working-directory sources, malformed `ag_root` structure, or suspected retirement conflicts lacking required disambiguating fields.

5. **Unmapped Foreign Manual Reservations**:

   * Keep conservative core holding and same-job-ID ambiguity rejection (`node_targeting.py:273–281`) for `unmapped_manual_account` records; never skip them before proving account ownership.

### 4.4 Documentation Updates

* Update `docs/DEVELOPING.md` (`83–91`, `436–457`, `616–630` as applicable) to state the routine target-account scope and external-job absence-proof contract, explicitly noting that it supersedes the routine cross-site full-attribution requirement in `T265` while preserving global/publishing strictness.

* Update `docs/LESSONS.md` concisely with the cross-site blocking and shared-account external-job lessons.

## 5. Non-Goals

This task explicitly does **not** change any of the following:

* `publishing=True` rules (including T245 initial sealing and T265 final-retirement re-verification of departed old `manual` external assertions; owner decision Q2 = A).

* `pending` schema (`ag-pending/2`), composite keys, directory-loss detection, cross-config-dir locking, Slurm `settle()` crash recovery, `UNKNOWN` release consumption in `_pending_usage()`, PBS `interrupted` semantics, or `audit-reservations` pending audit (all reserved for `T277` / `PR-2`).

* Replacing full PBS historical accounting with `pending`, narrowing `_EvidenceReads` concurrency fingerprints, or deferring `manual-writers` creation (reserved for `PR-3`).

* `AGENTS.md`, `occupied_queue_diagnostic` two-field node-row contract, or `monitor` behavior.

## 6. Verification & Targeted Tests (No Full Suite Locally)

Follow the tiered testing rule: **do not run the full 15–20 minute test suite locally**. Run only targeted regressions and hygiene checks; let GitHub CI (`ag-tests`) run the full suite on the pushed `HEAD`.

### 6.1 New Targeted & Counterexample Tests (`ag/tests/test_t276_pbs_account_scope_absence_admission.py`)

1. **True Site Isolation (A vs B)**:

   * Independent PBS site B has an unattributed external job (or remote query failure); routine submission to site A succeeds without issuing any remote call to B. Swap A and B and re-verify.

   * Verify same-server-suffix different accounts are not merged; server drift on an empty account inventory (`own == {}`) is rejected rather than skipped; empty target scope fails closed.

2. **Mixed-Receipt Anti-Pollution**:

   * A single retirement receipt references both A and B. Routine admission on A verifies A only and does not query B; verify that the resulting scoped proof is **rejected** if passed to global/publishing consumers or used to exclude B's retired members.

3. **Real Sampling Start Timestamp**:

   * Verify `CENSUS_SECONDS = 60` is measured from the real upstream inventory fetch timestamp rather than reset inside `_live_verifier()`.

4. **Shared-Account External Jobs & Quota Accuracy**:

   * Repeated external jobs (running, queued, held, other queue, outside `ag_root`, and missing `init_work_dir`) under the same login account: counted accurately in live committed/queued cores, create **0** new local `pending` entries, and do not trigger `Live PBS job has no verified attribution` across named, non-named sibling (`account_servers`), explicit-approval, dialog, and autonomous routine paths.

   * Combine external jobs with an existing local `UNKNOWN` reservation: verify total = live + `UNKNOWN` + requested, allowed when within strictest shared cap and refused when exceeding cap.

   * Verify retirement `job_id`, `departed` `job_id`, retired `job_name`, retired study path component, contradictory working dirs, and malformed `ag_root` job structure are still strictly rejected.

   * Verify unmerged SSH alias for the same physical account is still blocked (`account_identity_unmerged`), and `unmapped_manual_account` holds remain conservatively counted.

### 6.2 Mandatory Existing Protective Regressions (Run Locally, Unmodified Except Where Explicitly Split in `test_pbs_retirement.py`)

Run targeted `pytest` covering:

* `ag/tests/test_t276_pbs_account_scope_absence_admission.py`

* `ag/tests/test_pbs_retirement.py`

* `ag/tests/test_t265_pbs_final_retirement.py`

* `ag/tests/test_t265_pbs_final_accounting.py`

* `ag/tests/test_t266_pbs_cutover.py`

* `ag/tests/test_t263_pbs_history_review.py`

* `ag/tests/test_t257_pbs_remount_retirement.py`

* `ag/tests/test_t275_submit_diagnostics_slurm_targeting.py`

* `ag/tests/test_node_targeting.py`

* `ag/tests/test_pbs_named_unknown_account.py`

* `ag/tests/test_shared_cluster_caps.py`

### 6.3 Pre-Commit Hygiene Checks (Required Locally)

* `python scripts/scan_public.py --staged` (must report 0 hits)

* `git diff --cached --check` (must pass cleanly)

## 7. Stop Conditions & Delivery

### Stop Conditions

Stop and report to the owner before proceeding if:

* Any required change spills outside `Allowed Paths`.

* Implementing mixed-receipt scoping cannot cleanly prevent partial proofs from reaching global consumers without larger refactoring.

* Any protective test outside `test_pbs_retirement.py` fails and appears to require weakening an existing assertion.

* Fixing the same test/CI failure fails twice consecutively.

* Any real cluster/SSH access appears needed (this task is strictly 0-SSH).

### Delivery Checklist

1. Push branch `codex/t276-pbs-account-scope-absence-admission` and open a PR against `main` with first line `Task: T276`.

2. Wait for all GitHub CI checks on the final `head_sha` to turn green.

3. Export a redacted 2-file handoff package for independent supervisor review:

   * **File A**: PR title/body, full 40-char `base_sha` (`fecdc500ade3573afd374e5a544939e3cb885168`) and `head_sha`, per-file `diffstat`, and every Check Run's name, conclusion, URL, and bound `head_sha`.

   * **File B**: Complete raw `git diff <base_sha>..<head_sha>` (no manual truncation).

   * Run public and private wordlist scans (0 hits) on both exported files and report their SHA-256 checksums.