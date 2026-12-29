# Task T273: Reduce `facts` Cold-Start Parsing Overhead and Optimize Zero-Byte File `fetch`

## 1. Problem & Goal

### Problem
1. **Gaussian `facts` cold-start latency**: In `ag/src/ag/_parse_outputs.py` (lines 600–613), `_parse_gaussian_section()` imports `from cclib.io import ccread`, which transitively pulls in heavy scientific dependencies (`scipy.spatial`, `pandas`, etc.). On a 22 KB Gaussian log, cold import takes ~1.03–2.84 s per CLI invocation while actual parsing takes only ~29–39 ms. This adds ~2.74 s inside `ag fetch` (auto-facts) and ~2.14 s on standalone `ag facts`.
2. **Zero-byte file SCP overhead**: In `ag/src/ag/fetch.py` (lines 190–203), `fetch` invokes a separate `scp` round-trip for every output file—even when pre-download `fetch_probes` has already confirmed that a file (such as an empty `job.slurm.out` or `job.slurm.err`) exists with size `0` and the empty SHA-256 digest (`e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`). Two empty files add ~1.74 s of pure SSH/SCP fixed overhead per `fetch`.

### Goal
1. Significantly reduce `facts` cold-start overhead (and avoid redundant parsing where safe) while preserving byte-for-byte compatible `facts.json` semantics, SHA-256 verification, geometry consistency, conflict refusal, and parser provenance/version reporting.
2. Skip unnecessary `scp` transfers for verified zero-byte output files during normal `fetch`, while keeping pre-download probes, exclusive staging creation, post-download remote metadata re-verification, local SHA-256 verification, and atomic publication 100% intact.

## 2. Baseline, Branch & PR Convention

- **Repository**: `Auto-Gaussian`
- **Baseline**: `e35b545e435b8044060a6a1681529e4d1f28b01b` (same base as parallel `T274`; record exact `base_sha`)
- **Branch**: `codex/t273-facts-and-zero-byte-fetch` (from a clean worktree)
- **PR Description**: First line must be `Task: T273`

## 3. Allowed Paths (Strict Isolation from Parallel `T274`)

- `ag/src/ag/_parse_outputs.py`
- `ag/src/ag/fetch.py`
- `ag/src/ag/facts.py` (only parsing/reparse-avoidance logic if needed; **do NOT modify `manual_write_guard` config construction around line 425**, which is owned by parallel `T274`)
- `ag/tests/test_facts.py`
- `ag/tests/test_facts_preservation.py`
- `ag/tests/test_facts_reparse.py`
- `ag/tests/test_fetch_facts.py`
- `ag/tests/test_fetch.py`
- `ag/tests/test_incomplete_fetch.py`
- `docs/redesign-tasks/T273-facts-and-zero-byte-fetch.md` (include this task file in the PR)

Do **not** modify `autonomy.py`, `autonomy_submission.py`, `overview.py`, `monitor.py`, `budget.py`, or `submit.py`.

## 4. Implementation Requirements

1. **Reduce `facts` cold-start overhead (`_parse_outputs.py`, `facts.py`)**:
   - Eliminate unnecessary heavy dependency imports on the Gaussian parsing path (e.g., avoid the broad `cclib.io` umbrella import that pulls in `scipy`/`pandas` if a direct targeted `cclib.parser.gaussianparser` / lightweight import path works cleanly without altering output). Note: simply moving `import cclib` to module top-level does **not** solve CLI cold-start latency.
   - Preserve exact parsing outputs, warnings, units, geometry consistency checks, log SHA-256 provenance, conflict refusal, and parser version metadata.
   - Where multiple attempts are parsed in one process, keep parser imports reused across attempts. If standalone `facts` skips or short-circuits redundant work when an up-to-date `facts.json` already exists, ensure it still verifies log/provenance integrity and respects explicit reparse flags.
2. **Zero-byte file `fetch` optimization (`fetch.py`)**:
   - In the normal `fetch` download loop (`fetch.py:190–203`), skip invoking `scp` for a file **only when all of the following hold**:
     - Pre-download remote probe explicitly confirms the file exists.
     - Remote size is strictly `0`.
     - Remote SHA-256 strictly equals the empty-file digest `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`.
   - Materialize the empty file via exclusive creation (`O_CREAT | O_EXCL`) inside the existing staging directory.
   - Keep **all** existing post-download checks unchanged: post-download `fetch_probes` remote metadata comparison (detecting if the remote file grew or changed during fetch), local file size/SHA-256 verification, and atomic publication.
   - Keep missing-file handling, remote-change refusal, `--incomplete`, and supplemental fetch paths strictly unchanged.

## 5. Non-Goals

- Do not touch `manual_write_guard` config plumbing in `facts.py` (handled by `T274`).
- Do not refactor `machine_lock` or per-study locks (`T271d`).
- Do not implement tarball/archive bundling for non-empty files in this task.

## 6. Verification & Targeted Tests (No Full Suite Locally)

Run **only** targeted regression tests locally (do **not** run the full test suite locally):

1. Targeted pytest:
   - `pytest ag/tests/test_facts.py ag/tests/test_facts_preservation.py ag/tests/test_facts_reparse.py ag/tests/test_fetch_facts.py ag/tests/test_fetch.py ag/tests/test_incomplete_fetch.py`
2. Add/verify unit tests covering:
   - Gaussian parsing produces identical `facts.json` fields and does not import `pandas` / `scipy` (or assert cold-import modules stay minimal).
   - Normal `fetch` with a verified 0-byte file skips `scp` for that file, creates the staged empty file exclusively, runs post-download metadata & SHA-256 verification, and publishes cleanly.
   - If the remote 0-byte file changes (grows or hash mismatches) before post-download verification, `fetch` still fails closed and refuses publication.
   - Non-zero files, `--incomplete`, and mismatched-hash 0-byte metadata still follow existing strict paths.
3. Hygiene checks before commit:
   - `python scripts/scan_public.py --staged` (0 hits)
   - `git diff --cached --check`

## 7. Stop Conditions & Delivery

- Stop and report if removing `cclib.io` changes any parsed numerical/structural output on existing Gaussian fixtures, or if any required change conflicts with `T274` in `facts.py`.
- No live SSH, no cluster access, no LaunchAgent restart.
- Export the standard 2-file review handoff bundle (File A: PR metadata, 40-char `base_sha`/`head_sha`, `diffstat`, Check Run statuses; File B: complete `git diff <base_sha>..<head_sha>` with 0-hit public scan and SHA-256 checksums) for independent review.