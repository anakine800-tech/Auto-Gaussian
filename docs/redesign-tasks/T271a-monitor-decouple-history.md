# Task T271a: Decouple PBS and Slurm `ag monitor` from Local Historical Ledger and Reservation Scans

## 1. Problem & Goal

### Problem
1. **Slurm monitor**: `ag/src/ag/monitor.py` calls `_monitor_ledgers()` → `budget.shared_ledgers()` on every Slurm sample. On shared-account Slurm entries, concurrent monitor threads each traverse all `manual-writers` groups multiple times per round, causing severe cold-start latency and frequent read-race failures (`ValueError` / `ReadConflict`) that trigger 120 s backoff.
2. **PBS monitor**: On named-node PBS entries, `monitor.py` calls `observe_occupied_account()` → `node_targeting._unobserved_cores()`, which runs `pbs_retirement.live_verifier()` (extra remote probes) and acquires the global `machine_lock` to run `read_pbs_reservations()` (including T265/T266 and full `manual-writers` verification). Holding the global lock for tens of seconds stalls both monitor rounds and foreground CLI commands (`status`, `fetch`, `submit`).

### Goal
Make `ag monitor` a fast, read-only scheduler observation sampler by removing local historical ledger, `manual-writers`, and PBS retirement/reservation scans from the monitor sampling path, while preserving:
- Scheduler-observed account usage and node/queue hardware data.
- Local attempt correlation (`local_attempts`), `absent-from-scheduler`, `scheduler-residue`, and `account_sha256`.
- Full compatibility with `Auto-Gaussian-Frontend` (`Frontend-A`, PR #69) and strict separation between scheduler-only monitor observations (`source: "scheduler"`) and full local-reservation admission accounting (`source: "full"`).

## 2. Baseline, Branch & PR Convention

- **Repository**: `Auto-Gaussian`
- **Baseline**: `4fcc2bb83b3398cf1933a5f82f4fdeeeb69cf124` (fast-forward local `main` to `origin/main` before branching; record exact `base_sha`)
- **Branch**: `codex/t271a-monitor-decouple-history` (from a clean worktree)
- **PR Description**: First line must be `Task: T271a`
- **Frontend Coordination**: Aligns with merged `Auto-Gaussian-Frontend` PR #69 (`Frontend-A`).

## 3. Allowed Paths

- `ag/src/ag/monitor.py`
- `ag/src/ag/node_targeting.py`
- `ag/src/ag/route.py` (only if needed to consume `source: "scheduler"` cleanly)
- `ag/src/ag/submit.py` (only to ensure `_pbs_confirmation_usage()` / admission distinguishes `"scheduler"` from `"full"` and never treats `"scheduler"` as verified zero local reservations)
- `ag/tests/test_monitor.py`
- `ag/tests/test_monitor_all_jobs.py`
- `ag/tests/test_t267_monitor_reads.py`
- `ag/tests/test_t267_writer_scan.py`
- `ag/tests/test_node_targeting.py`
- `ag/tests/test_routing_ladder.py`
- `docs/redesign-tasks/T271a-monitor-decouple-history.md` (include this task file in the PR)

Do **not** modify `ag/src/ag/budget.py` (reserved for `T271b`), `pbs_retirement.py`, `pbs_final_retirement.py`, or `pbs_cutover_origin.py`.

## 4. Implementation Requirements

1. **Slurm monitor (`monitor.py`)**:
   - Remove `_monitor_ledgers()` / `budget.shared_ledgers()` / `budget.shared_unobserved_cores()` from `slurm_observation()`.
   - Do not scan `manual-writers` or read `budget-*.json` during Slurm monitor sampling.
   - Set `cluster['budget'] = None` (or omit it, matching `Frontend-A`).
   - Keep scheduler-observed `own` breakdown (`cores_running`, `cores_queued`, `cores_in_use`, `committed_cap`), `budget.expiry_warning(cfg)` (lightweight config check), `local_attempts(...)` correlation, `absent-from-scheduler`, `scheduler-residue`, and `account_sha256`.
2. **PBS monitor (`monitor.py`, `node_targeting.py`)**:
   - During `monitor.sample()`, do **not** call `pbs_retirement.live_verifier()`, do **not** acquire `machine_lock`, and do **not** call `read_pbs_reservations()` or T265/T266 verification.
   - Populate `occupied_queue_account` from scheduler-observed own jobs and tag it with `"source": "scheduler"` (e.g., `{"server": ..., "committed": ..., "queued": ..., "source": "scheduler"}`).
   - **Frontend-A strict schema alignment**: When PBS scheduler account observation fails or is unavailable, **omit** the `occupied_queue_account` key rather than emitting `null` (because `Frontend-A` requires `isinstance(account, dict)` whenever the key is present), populate `occupied_queue_error` / `occupied_queue_diagnostic`, and ensure affected nodes report explicit `selectable: false`.
3. **Consumer distinction (`node_targeting.py`, `route.py`, `submit.py`)**:
   - Cached read-only views (`ag nodes` default cached mode, `ag route`, `ag capacity`) must accept `occupied_queue_account.source == "scheduler"` (as well as `"full"` or omitted for legacy snapshots) for advisory display and routing.
   - Formal admission and live checks (`submit.py` including `_pbs_confirmation_usage()`, `ag nodes --live`, `ag autonomy audit-reservations`) must **not** treat `source == "scheduler"` as having verified local unobserved reservations as `0`; they keep their existing full accounting path until `T271c`.
4. **Preserve local attempt correlation**:
   - Keep `local_attempts(...)` binding in both PBS and Slurm monitor snapshots so `study`/`attempt` bindings, `absent-from-scheduler`, `scheduler-residue`, and `monitor_view` exact matching continue to work unchanged.

## 5. Non-Goals

- Do not modify `budget.py` or Slurm terminal settlement (`T271b`).
- Do not change formal submission admission (`T271c`), `machine_lock` refactoring (`T271d`), or APFS remount handling (`T274`).
- Do not delete T265/T266 proof files or offline audit commands.

## 6. Verification & Targeted Tests (No Full Suite Locally)

Run **only** targeted regression tests locally (do **not** run the full test suite locally):

1. Targeted pytest:
   - `pytest ag/tests/test_monitor.py ag/tests/test_monitor_all_jobs.py ag/tests/test_t267_monitor_reads.py ag/tests/test_t267_writer_scan.py ag/tests/test_node_targeting.py ag/tests/test_routing_ladder.py`
2. Add/update unit tests covering:
   - Slurm `monitor.sample()` never calls `budget.shared_ledgers` or `registered_submission_paths`, sets `cluster.budget` to `None` (or omitted), and preserves `own` scheduler cores and `local_attempts` correlation.
   - PBS `monitor.sample()` never calls `pbs_retirement.live_verifier`, `read_pbs_reservations`, or `machine_lock`, emits `occupied_queue_account` with `"source": "scheduler"`, and omits `occupied_queue_account` (with `selectable: false` and diagnostics) when scheduler account observation fails.
   - Cached `ag nodes` / `ag route` / `ag capacity` work with `"source": "scheduler"`, while `_pbs_confirmation_usage()` / live admission does not mistake `"scheduler"` for full local-reservation verification.
   - Migrate any old monitor-only test assertions that explicitly expected monitor snapshots to include local `manual-writers` / `budget` unobserved cores, keeping the underlying accounting coverage intact in non-monitor tests.
3. Hygiene checks before commit:
   - `python scripts/scan_public.py --staged` (0 hits)
   - `git diff --cached --check`

## 7. Stop Conditions & Delivery

- Stop and report if any required change falls outside Allowed Paths or forces a change to `budget.py`.
- No live SSH, no cluster access, no LaunchAgent restart.
- Export the standard 2-file review handoff bundle (File A: PR metadata, 40-char `base_sha`/`head_sha`, `diffstat`, Check Run statuses; File B: complete `git diff <base_sha>..<head_sha>` with 0-hit public scan and SHA-256 checksums) for independent review.