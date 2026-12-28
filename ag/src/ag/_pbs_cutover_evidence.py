"""Derive directory identity from independent originals, never a placement or a release."""
from hashlib import sha256
import os
from pathlib import Path

from ag import _autonomy_store as disk, _pbs_cutover_archive as archive, _study_directory
from ag import approval, attempt, config, slurm, study
from ag import autonomy_submission as records, pbs_history_review as history, pbs_retirement as retire
from ag._pbs_final_evidence import _approval, _other_binding
from ag._pbs_legacy_directories import LegacyDirectories
from ag.pbs_retirement import _hex, _require


class _Originals(LegacyDirectories):
    """Use the old producer's descriptor-bound reads, without opening an event stream."""

    def __init__(self, root, reads, verifier):
        self.reads, self.retirement = reads, verifier
        self.dev = self._directory_entry(root, root=True).st_dev
        self.budgets = {}
        self.owners = []
        self.sources = {}
        self.identities = {}

    def index(self, root, sealed):
        path = history._base() / 'pbs-legacy-event-index.json'
        raw = self._read_original(path)
        data = disk.decode(raw)
        self.lookup = data['events']
        _require(isinstance(self.lookup, dict) and raw == disk.encode(dict(
            schema='ag-pbs-directory-event-index/1', events=self.lookup))
            and history._key(root) in self.lookup and all(
                _hex(key) and isinstance(ids, list) and ids and ids == sorted(set(ids))
                and all(type(i) is int and 1 < i < 2**64 - 1 for i in ids)
                for key, ids in self.lookup.items()), 'Invalid original index')
        stamp = history._stamp(path, self.dev, sealed - 1)
        with records._machine_directory() as store:
            with os.fdopen(store.open(path.name, os.O_RDONLY), 'rb') as handle:
                fd = handle.fileno()
                _require(records._fingerprint(os.fstat(fd)) == (self.dev, *stamp) and handle.read() == raw
                         and _study_directory.matches_binding(fd, raw, None) is None,
                         'Expected the original pre-binding index')
                self.birth = history._birth_ns(fd)
                identity = _study_directory.apfs_object_digest(fd, stamp[0])
                _require(identity, 'Missing original APFS index identity')
        self.changed = stamp[-1]
        return raw, dict(sha256=sha256(raw).hexdigest(), identity=identity, file=list(stamp),
                         indexed_objects=len(self.lookup))

    def _other_scheduler(self, folder, manifest, status, job, windows):
        # Preserve the independent Slurm accounting, including unresolved claims.
        # A batch transport failure can be logged on several different states.
        aid = folder.name
        site = config.for_manifest(self.retirement.cfg, manifest)
        cluster = manifest['cluster']
        _require(config.scheduler_kind(site) == 'slurm' and site['_cluster'] == cluster
                 and Path(site['_config_dir']).absolute() == history._base()
                 and status.get('scheduler', 'slurm') == 'slurm' and status.get('cluster', cluster) == cluster
                 and not status.get('scheduler_residue'), 'Non-PBS scheduler or account differs')
        report = records.audit(folder)
        script = self._read_original(folder / 'inputs/job.slurm')
        _require(script.startswith(f'#!/bin/sh\n#SBATCH --job-name={aid}\n'.encode())
                 and b'#PBS ' not in script and not os.path.lexists(folder / 'inputs/job.pbs'),
                 'Non-PBS script identity differs')
        if cluster not in self.budgets:
            self.budgets[cluster] = archive.budget_rows(self.cutover, self, cluster, self.dev,
                                                        self.changed, self.sealed)
        saved, current, budget_sha = self.budgets[cluster]
        row = saved.get(aid)
        _require((aid in saved) == (aid in current) and disk.encode(row) == disk.encode(current.get(aid)),
                 'Historical budget record changed')
        error = status.get('ssh_error')
        if error is not None:
            records._fields(error, {'at', 'stderr'}, 'batch observation')
            journal = self._read_original(folder.parent.parent / 'journal.jsonl')
            matches = [event for event in map(disk.decode, journal.splitlines())
                       if event['attempt_id'] == aid and event['action'] == 'ssh_error'
                       and event['result'] == 'error' and event['detail'] == error]
            _require(len(matches) == 1 and isinstance(error['stderr'], str) and error['stderr']
                     and sum(lo <= archive._ns(error['at']) <= archive._ns(matches[0]['ts']) <= hi
                             for lo, hi in windows.get(aid, [])) == 1, 'Unmatched batch observation')
        if job is None:
            history._undispatched({k: v for k, v in status.items() if k != 'ssh_error'})
        if status['state'] == 'prepared':
            _require(report['classification'] == 'unconsumed' and aid not in saved and job is None,
                     'Conflicting unclaimed Slurm evidence')
        else:
            records._fields(row, {'state', 'reserved', 'used', 'bundle_sha256', 'job_id'}, 'budget entry')
            _require(report['authorization']['method'] == 'dialog'
                     and row['bundle_sha256'] == manifest['bundle_sha256']
                     and row['job_id'] == report['job_id'] and type(row['reserved']) is int and row['reserved'] == 0
                     and type(row['used']) is int and row['used'] >= 0, 'Slurm budget or authorization mismatch')
            if job is None:
                _require(status['state'] == 'failed_presubmit' and row['state'] == 'rejected'
                         and report['classification'] == 'reserved' and report['outcome'] == 'unresolved'
                         and not os.path.lexists(folder / 'submission.json'), 'Unproven Slurm claim')
            else:
                _require(status['state'] in ('finished', 'fetched') and row['state'] == 'settled'
                         and report['outcome'] == 'submitted', 'Unexpected Slurm history')
                submission = disk.decode(self._read_original(folder / 'submission.json'))
                history._manual(self, folder.parent.parent, folder, submission, windows)
                service = submission.get('scheduler_cluster')
                _require(status.get('scheduler_cluster', service) == service and
                         (service is None or slurm.parse_submission(f'{job};{service}') == (job, service)),
                         'Conflicting Slurm cluster record')
                completion, _ = records._completion(folder, manifest, report)
                history._observation(folder, status, job, completion['observed_at'], self.birth)
                history._slurm_receipts(status.get('receipts', {}), job)
        if error is not None or row is not None:
            targets = [folder / f for f in ('.submit-claim', 'submission-summary.json')] if row else []
            if job is None:
                targets.append(folder / 'status.json')
            _require(sum(all(lo <= records._file_metadata(p)[-1] <= hi for p in targets)
                         for lo, hi in windows[aid]) == 1, 'Missing original Slurm writer window')
        return dict(attempt=aid, state=status['state'], scheduler='slurm', accounting='unchanged',
                    authorization_or_release=False, job_id=job, account_sha256=records.account_identity(site),
                    budget_sha256=budget_sha, outcome=report['outcome'])

    def _attempts(self, path, windows, snapshots, bound, limit, retired):
        jobs, present, consumed = [], set(), {}
        for name in history._entries(path / 'attempts', self.reads):
            folder = path / 'attempts' / name
            if name.startswith('.') and not folder.is_dir():
                continue
            aid = study.identifier(name)
            manifest, status, job = attempt.local_record(folder)
            history._snapshots(self, folder, snapshots)
            if manifest.get('scheduler', 'pbs') == 'slurm':
                _require(retired is None and aid not in bound, 'Unexpected Slurm ownership')
                row = self._other_scheduler(folder, manifest, status, job, windows)
            else:
                row = history._job(self, path, folder, manifest, status, job, windows, bound, limit, retired)
                if row is None:
                    row = dict(attempt=aid, state='prepared', binding=None)
                else:
                    binding = row['binding']
                    self.owners.append((binding['account_sha256'], binding['job_id'], manifest['pbs_job_name']))
                    if aid not in bound:
                        auth = disk.decode(self._read_original(folder / 'submission.json'))['authorization']
                        if auth['method'] == 'approval':
                            approval_id, members = _approval(path, folder, manifest, auth, windows.get(aid, []))
                            expected, actual = consumed.setdefault(approval_id, (members, set()))
                            _require(members == expected, 'Conflicting historical approval')
                            actual.add(aid)
            jobs.append(row)
            present.add(aid)
        if os.path.lexists(path / 'approvals'):
            for filename in history._entries(path / 'approvals', self.reads):
                if filename.endswith(('.used', '.consumed')):
                    _require(filename.endswith('.used') and filename.removesuffix('.used') in consumed,
                             'Unmatched historical approval')
        _require(all(expected == actual for expected, actual in consumed.values()), 'Unclosed historical approval')
        submitted = {item['attempt'] for item in jobs if item.get('binding')}
        _require(submitted and set(bound) <= submitted and set(windows) | set(snapshots) <= present
                 and (retired is None or submitted == set(retired)), 'Incomplete historical attempt coverage')
        return jobs

    def check_overlap(self, target, entries):
        if target.parent.parent not in self.sources:
            try:
                _other_binding(target, entries, self.owners)
            except (KeyError, TypeError, AttributeError, OverflowError, IndexError) as exc:
                raise ValueError('Malformed PBS job ownership evidence') from exc

    def groups(self, root, anchor, terminal):
        covered, rows, owners = {history._key(root)}, [], set()
        registry = history._base() / 'manual-writers'
        for key in history._entries(registry, self.reads):
            if key not in self.lookup:
                continue
            bucket = registry / key
            names = history._entries(bucket, self.reads)
            claims = [n for n in names if n.endswith('.claim.json')]
            _require(claims, 'Historical group lost its claims')
            seed = disk.decode(self._read_original(bucket / claims[0]))
            path = Path(seed['study_path'])
            _require(path.parent == root and history._key(path) == key and path.name == study.identifier(path.name),
                     'Invalid historical group location')
            leaf = self._directory_entry(path)
            live = records.study_identity(path, apfs=True)
            old = seed['study_device']
            _require(live.get('apfs_directory_sha256') and leaf.st_dev == self.dev and type(old) is int,
                     'Missing APFS evidence')
            writers, windows, snaps, pair_digest, started = history._pairs(self, path, live, old, self.birth)
            originals, bound = history._owned(self, path, live, old, self.birth)
            if path == anchor:
                _require(not originals, 'Retirement cannot cover autonomous ownership')
            elif not bound:
                _require(leaf.st_ctime_ns <= started, 'Historical directory changed after last writer')
            else:
                _require(leaf.st_ctime_ns <= (path / 'autonomy/state.json').stat().st_ctime_ns <= self.birth,
                         'Original publication changed')
            limit = self.sealed if path == anchor else self.birth
            tree = history._closed_tree(path, self.reads, self.dev, limit, self.lookup, covered)
            jobs = self._attempts(path, windows, snaps, bound, limit, terminal if path == anchor else None)
            for item in jobs:
                binding = item.get('binding')
                if binding is not None:
                    identity = disk.encode(binding)
                elif item.get('job_id'):
                    identity = disk.encode(['slurm', item['account_sha256'], item['job_id']])
                else:
                    continue
                _require(identity not in owners, 'Duplicate historical job identity')
                owners.add(identity)
            sources = {**writers, **originals}
            self.sources[path] = sources
            self.identities[path] = live
            covered.update(history._key(p) for p in [path, *(bucket / n for n in names), *originals])
            rows.append(dict(identity=history._identity(live), original_device=old,
                             pairs=len(writers), writers_sha256=pair_digest, tree_sha256=tree, jobs=jobs,
                             autonomous=len(bound), records_sha256=approval.digest(
                                 sorted([history._key(p), digest] for p, (digest, _) in sources.items()))))
        _require(covered == self.lookup.keys() and anchor in self.sources, 'Incomplete original index coverage')
        return rows


def assemble(cfg, verifier, key, installation, cutover, *, saved=None):
    root = Path(cfg['local']['studies_root']).absolute()
    evidence = _Originals(root, records._CAPTURE_READS.get(), verifier)
    anchor, sealed, anchor_digest, terminal = history._anchor(evidence, root, key)
    origin, _ = retire._load(key)
    evidence.sealed, evidence.cutover = sealed, cutover
    raw, index = evidence.index(root, sealed)
    install = archive.installation(installation, evidence, index['sha256'], len(evidence.lookup),
                                   evidence.birth, evidence.changed, sealed, saved)
    deployed = archive.cutover(cutover, evidence, root, raw, evidence.changed, sealed,
                               origin['proposal']['sites'])
    groups = evidence.groups(root, anchor, terminal)
    directory = records.study_identity(root, apfs=True)
    _require(directory.get('apfs_directory_sha256'), 'Missing original root identity')
    return dict(root=history._identity(directory), anchor=key, anchor_sha256=anchor_digest, index=index,
                installation=install, cutover=deployed, groups=groups), evidence
