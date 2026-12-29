# Task T270: Fix `_sample_round` Dropping Not-Yet-Due Entries Until Slow Samples Finish

## 1. Problem & Goal

### Problem
In `ag/src/ag/monitor.py`, `_sample_round()` (lines 1119–1171) discards every entry from `remaining` (line 1144) before calling `control.begin()` (line 1146). When an entry is not yet due (`time.monotonic() < schedule.due`), `control.begin()` returns `None` (line 1043) and the entry is neither kept in `remaining` nor added to `sampled`. Because the in-round due recheck (line 1126) only inspects `sampled`, any entry that becomes due while another slow entry is still running is skipped for the entire remainder of the round—even when worker slots are idle.

This has been reproduced on `fd7cdc50bb52527c960e1ef31f801f5d66da5ed3` with a fake clock and observed in production runs (e.g., a 60 s base interval delayed to 128 s while a slow entry occupied a single worker).

### Goal
Ensure entries that are not yet due at initial check are reconsidered and dispatched promptly once they become due while other samples in the same round are still in flight, without introducing busy-waiting, re-entrancy, starvation, unbounded rounds, paused-entry leaks, or delayed config reloads.

## 2. Baseline, Branch & PR Convention

- **Repository**: `Auto-Gaussian`
- **Baseline**: `fd7cdc50bb52527c960e1ef31f801f5d66da5ed3` (or latest `origin/main` if fast-forwarded cleanly before branching; record exact `base_sha`)
- **Branch**: `codex/t270-monitor-dispatch-due` (from a clean worktree)
- **PR Description**: First line must be `Task: T270`

## 3. Allowed Paths

- `ag/src/ag/monitor.py`
- `ag/tests/test_t254_workflow.py`
- `ag/tests/test_monitor_resilience.py`
- `ag/tests/test_monitor.py` (only if needed for unit coverage)
- `docs/redesign-tasks/T270-monitor-dispatch-due.md` (include this task file in the PR)

Do not modify unrelated modules (`budget.py`, `autonomy_submission.py`, `node_targeting.py`, `config.py`, etc.).

## 4. Implementation Requirements

1. **Track deferred not-yet-due entries**:
   - Introduce an in-round set (e.g., `waiting_due = set()`) for entries from `remaining` that have not yet started in this round, are not `paused`, have no `pending` manual request, and have `time.monotonic() < schedule.due`.
   - When an entry meets this deferral condition, move it from `remaining` to `waiting_due` **without calling `control.begin()`** (avoiding unnecessary `control_lock` acquisition).
   - Entries that are `paused` and have a `pending` manual request must still go through `control.begin()` so `auth_confirmation_required` discard semantics remain intact.
2. **In-round reconsideration**:
   - Compute `ready_waiting` from `waiting_due` for entries with `schedules[name] is not None`, `schedules[name].state != 'paused'`, and `time.monotonic() >= schedules[name].due`.
   - Only merge `ready_waiting` into `candidates` when `running` is non-empty and `not draining`.
   - Include `ready_waiting` in the `config_changed()` drain trigger condition; clear `waiting_due` when entering `draining = True`.
   - When a `waiting_due` entry is dispatched, remove it from `waiting_due` and treat it as a first-pass dispatch (`first = True` / eligible for `first_in_flight` at most once per round) so rounds remain bounded and cannot loop indefinitely on short-interval entries.
3. **Bounded wait & anti-busy-loop guards**:
   - When `running` is empty, **do not wait on `waiting_due`**—return `sampled` immediately so the outer loop handles accurate sleeping and config reload.
   - When `running` is non-empty:
     - If `len(running) == MAX_PARALLEL_SAMPLES` (all worker slots full), **do not** use a zero timeout wait just because a due entry is waiting; use the normal bounded wait (`2` s when `control` is set, `None` otherwise) until a worker completes.
     - If worker capacity is available (`len(running) < MAX_PARALLEL_SAMPLES`) and `waiting_due` is non-empty (and `not draining`), compute `earliest_due = min(schedules[n].due for n in waiting_due)` and clamp the `wait()` timeout to `min(2.0 if control else float('inf'), max(0.0, earliest_due - time.monotonic()))` so due entries wake promptly even when `control is None`.
4. **Preserve all existing invariants**:
   - `MAX_PARALLEL_SAMPLES = 4` cap unchanged.
   - Same entry cannot run concurrently (`name not in running.values()` and `active_samples`).
   - Manual `pending` requests keep priority over scheduled entries.
   - `control is None` (single-shot / `schedule is None`) path continues to work cleanly without `AttributeError`.

## 5. Non-Goals

- Do not alter PBS/Slurm probe content, `budget.shared_ledgers`, `machine_lock`, or backoff/pause formulas.
- Do not change `watch.json` or `latest.json` schema.

## 6. Verification & Targeted Tests (No Full Suite Locally)

Run **only** targeted regression tests locally (do **not** run the full 15–20 minute test suite locally; CI will run it):

1. Targeted pytest:
   - `pytest ag/tests/test_t254_workflow.py ag/tests/test_monitor_resilience.py`
2. Add/verify unit tests covering:
   - Fast entry not yet due at `t=0`, becomes due at `t=2` while a slow entry runs until `t=69.325` with idle workers → fast entry starts promptly at `t=2`.
   - All 4 worker slots full while a `waiting_due` entry is already due → no zero-timeout busy-spin; dispatches as soon as a slot frees.
   - `running` empty while `waiting_due` has future entries → `_sample_round` returns immediately without spinning.
   - `paused` entry with manual retry (without `--auth-fixed`) → still discarded as `auth_confirmation_required`, never retried automatically.
   - `config_changed()` returning `True` while `running` is non-empty and `waiting_due` has ready entries → enters `draining`, clears `waiting_due`, finishes only in-flight samples.
   - `control=None` / `schedule=None` single-shot path succeeds cleanly.
   - Bounded round termination: `first_in_flight` empties and round finishes without infinite re-dispatch.
3. Hygiene checks before commit:
   - `python scripts/scan_public.py --staged` (0 hits)
   - `git diff --cached --check`

## 7. Stop Conditions & Delivery

- Stop and report if any required change falls outside Allowed Paths, or if an existing invariant conflicts with the requirements.
- No live SSH, no cluster access, no LaunchAgent restart in this task.
- After pushing the PR, export the standard 2-file review handoff bundle (File A: PR metadata, 40-char `base_sha`/`head_sha`, `diffstat`, Check Run statuses; File B: complete `git diff <base_sha>..<head_sha>` with 0-hit public scan and SHA-256 checksums) for independent review.