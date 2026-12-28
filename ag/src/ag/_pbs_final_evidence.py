"""Local proof for one closed, already authenticated manual PBS retirement."""
from hashlib import sha256
import os
from pathlib import Path

from ag import _autonomy_store as disk, _study_directory, approval, attempt, autonomy, study
from ag import autonomy_submission as records, pbs_history_review as history, pbs_retirement as retire
from ag._pbs_legacy_directories import LegacyDirectories
from ag.pbs_retirement import _require


def _writers(path, identity, cutoff, dev):
    """T245 binds every pair by hash. Pin the actual files, chronology and writer windows too."""
    key = identity['study_key']
    bucket = history._base() / 'manual-writers' / key
    submissions, snapshots, stamps = {}, {}, []
    with disk.manual_writers(key) as store:
        _require(store is not None, 'Missing final retirement writer group')
        rows = autonomy._manual_writer_records(store, path, records.study_identity(path),
                                              pbs_dirs=records._WriterLocations(key), diagnostic_only=True)
        for writer, row in rows.items():
            with os.fdopen(store.open(writer + '.claim.json', os.O_RDONLY), 'rb') as source:
                _require(_study_directory.matches_binding(source.fileno(), row['raw'],
                                                          identity['apfs_directory_sha256']) is None,
                         'T245 requires the original legacy writer, without a new binding')
    for writer, row in sorted(rows.items()):
        claim, end = row['claim'], row['complete']
        _require(end is not None and claim['study_inode'] == identity['study_inode'],
                 'Final retirement requires original, completed writers')
        source = bucket / (writer + '.claim.json')
        first = history._stamp(source, dev, cutoff)
        last = history._stamp(bucket / (writer + '.complete.json'), dev, cutoff)
        start, finish = int(claim['started_at'] * 1e9), int(end['finished_at'] * 1e9)
        _require(start <= first[-1] <= finish <= last[-1], 'Writer outside original retirement window')
        stamps.extend([[source.name, first], [writer + '.complete.json', last]])
        if claim.get('action') in ('submit', 'snapshot'):
            windows = submissions if claim['action'] == 'submit' else snapshots
            _require(claim['attempt_ids'], 'Missing historical writer targets')
            for aid in claim['attempt_ids']:
                windows.setdefault(aid, []).append((start, finish))
    return submissions, snapshots, approval.digest(sorted(stamps))


def recheck_metadata(group, scope):
    """One no-follow walk of the retired tree only, after the account read set was checked."""
    path = Path(group['study_path'])
    live = records.study_identity(path, apfs=True)
    old = scope['identity']['study_device']
    device = old if old != live['study_device'] else None
    with disk.manual_writers(group['group']) as store:
        _require(store is not None, 'Missing final retirement writers')
        _, files = records._writer_group_stamp(store.fd)
        stamps = [[name, stamp[1:]] for name, stamp in files]
        dev = path.stat().st_dev
        _require(all(stamp[0] == dev for _, stamp in files)
                 and approval.digest(stamps) == group['writers_sha256'],
                 'Final retirement writer evidence changed during accounting')
    tree = retire._directory_hash(path, records._EvidenceReads(), live, device)
    _require(tree == scope['directory_sha256'], 'Final retirement tree changed during accounting')


def _window(windows, files, *, at=None, directory=None):
    times = [records._file_metadata(p)[-1] for p in files]
    if directory is not None:
        times.append(directory.stat().st_ctime_ns)
    if at is not None:
        times.append(at)
    _require(sum(lo <= min(times) <= max(times) <= hi for lo, hi in windows) == 1,
             'Missing or ambiguous original manual writer window')


def _snapshots(folder, windows, reads):
    base = folder / 'snapshots'
    if not os.path.lexists(base):
        return
    for name in history._entries(base, reads):
        target = base / name
        meta = target / 'snapshot.json'
        when = LegacyDirectories.check_snapshot(target, meta, folder.name, records._read_file)
        payload = target / disk.decode(records._read_file(meta))['file']
        _window(windows, [meta, payload], at=int(when * 1e9), directory=target)


def _approval(path, folder, manifest, authorization, windows):
    # T245 only admitted dispatches attributed to the original /1 approval producer.
    _require(authorization['method'] == 'approval', 'Missing historical manual approval')
    aid = study.identifier(authorization['approval_id'])
    source = path / 'approvals' / (aid + '.json')
    marker = source.with_suffix('.used')
    used = disk.decode(records._read_file(marker))
    records._fields(used, {'schema', 'id', 'used_at', 'attempts', 'record_sha256'}, 'historical consumption')
    when = approval.timestamp(used['used_at'])
    value = approval.validate_record(disk.decode(records._read_file(source)), aid, now=when)
    _require(value['schema'] == 'ag-approval/1' and value['quote'] == authorization['quote']
             and used['id'] == aid and used['schema'] == 'ag-approval-used/1'
             and used['record_sha256'] == authorization['record_sha256'] == approval.digest(value)
             and isinstance(used['attempts'], list) and folder.name in used['attempts']
             and len(set(used['attempts'])) == len(used['attempts']), 'Historical approval consumption differs')
    approval.check_record(path, value, [(folder, manifest, None)])
    _window(windows, [marker, folder / '.submit-claim', folder / 'submission.json',
                      folder / 'submission-summary.json'], at=int(when.timestamp() * 1e9))
    return aid, set(used['attempts'])


def _attempts(cfg, path, terminals, submissions, snapshots, cutoff, reads):
    jobs, prepared, consumed = [], [], {}
    base = path / 'attempts'
    for name in history._entries(base, reads):
        folder = base / name
        if name.startswith('.') and not folder.is_dir():
            continue
        aid = study.identifier(name)
        manifest, status, job = attempt.local_record(folder, scheduler='pbs')
        _require(manifest['pbs_job_name'] == 'ag' + sha256(aid.encode()).hexdigest()[:12]
                 and manifest['remote_dir'] == f'{path.name}/{aid}' and not records._has_cancellation(folder),
                 'Unresolved cancellation or conflicting historical PBS identity')
        _snapshots(folder, snapshots.get(aid, []), reads)
        if job is None:
            history._undispatched(status)
            _require(status['state'] == 'prepared' and aid not in terminals
                     and records.audit(folder)['classification'] == 'unconsumed',
                     'Unresolved or previously claimed historical Attempt')
            prepared.append(aid)
            continue
        _require(aid in terminals and status['state'] in ('finished', 'fetched'),
                 'Unproven or active historical Attempt')
        record = disk.decode(records._read_file(folder / 'submission.json'))
        binding = history._terminal(cfg, folder, manifest, status, record, job, None, terminals[aid], cutoff)
        approval_id, members = _approval(path, folder, manifest, record['authorization'], submissions.get(aid, []))
        expected, actual = consumed.setdefault(approval_id, (members, set()))
        _require(members == expected, 'Inconsistent consumption across historical batch')
        actual.add(aid)
        jobs.append(dict(attempt=aid, binding=binding, job_name=manifest['pbs_job_name'],
                         cluster=manifest['cluster'], approval_id=approval_id, state=status['state']))
    for name in history._entries(path / 'approvals', reads):
        if name.endswith(('.used', '.consumed')):
            _require(name.endswith('.used') and name.removesuffix('.used') in consumed,
                     'Unmatched historical approval consumption')
    _require(jobs and {j['attempt'] for j in jobs} == set(terminals)
             and all(expected == actual for expected, actual in consumed.values())
             and (set(submissions) | set(snapshots)) <= (set(terminals) | set(prepared)),
             'Incomplete dispatch, snapshot or approval coverage')
    return jobs, prepared


def inspect(cfg, key, verifier):
    """Recompute the entire group on each use, including every non-dispatched Attempt."""
    record, raw = retire._load(key)
    original = record['proposal']
    path = Path(original['scope']['study_path'])
    study.identifier(path.name)
    _require(path.is_absolute() and history._key(path) == key,
             'Invalid final retirement path')
    _, cutoff, anchor, terminals = history.verify_anchor(verifier, path.parent, key)
    _require(sha256(raw).hexdigest() == anchor and not os.path.lexists(path / 'autonomy'),
             'Final retirement cannot cover changed or autonomous studies')
    reads = records._CAPTURE_READS.get()
    reads.directory(path.parent)
    dev = path.parent.stat().st_dev
    identity = records.study_identity(path, apfs=True)
    source = history._base() / retire.REGISTRY / (key + '.json')
    stamp = records._file_metadata(source)
    submissions, snapshots, writers = _writers(path, identity, cutoff, dev)
    tree = history._closed_tree(path, reads, dev, cutoff)
    jobs, prepared = _attempts(cfg, path, terminals, submissions, snapshots, cutoff, reads)
    root = history._identity(records.study_identity(path.parent, apfs=True))
    _require(root.get('apfs_directory_sha256') and identity.get('apfs_directory_sha256'),
             'Final retirement requires the original APFS root and study')
    return dict(group=key, root=root,
                study_path=str(path), identity=history._identity(identity),
                retirement_sha256=anchor, retirement_file=list(stamp[1:]), writers_sha256=writers,
                tree_sha256=tree, sites=original['sites'], jobs=jobs, prepared=prepared,
                historical_dispatch='unknown'), original


def _registry_files(name, reads):
    base = history._base() / name
    try:
        names = history._entries(base, reads)
    except FileNotFoundError:
        records._remember_absence(base)
        return []
    return [base / item for item in names]


def _other_binding(folder, accounts, owners):
    """Check aliases and even terminal manual records skipped by ordinary placement accounting."""
    def existing(filename):
        source = folder / filename
        if not os.path.lexists(source):
            return {}
        value = disk.decode(records._read_file(source))
        _require(isinstance(value, dict), 'Invalid PBS ownership evidence')
        return value

    # This overlap check grants no exemption to other tasks. The ordinary
    # account reader still decides how to handle missing historical evidence.
    manifest = existing('manifest.json')
    if manifest.get('scheduler', 'pbs') != 'pbs':
        return
    entry = manifest.get('cluster', 'default') if manifest else None
    status = existing('status.json')
    sources = [status, existing('submission.json'), status.get('observation'),
               *(status.get('receipts') or {}).values()]
    ids = {raw.split(':')[-1] for source in sources if source for raw in
           (source.get('job_id'), source.get('PBS_JOBID')) if isinstance(raw, str)}
    for owner, job, name in owners:
        same_job = job in ids or job.split('.')[0] in ids
        same_name = name == manifest.get('pbs_job_name') and (ids or os.path.lexists(folder / '.submit-claim'))
        if same_job or same_name:
            _require(entry in accounts and records.account_identity(accounts[entry]) != owner,
                     'Conflicting final PBS job ownership across studies or entries')


def inventory(cfg, groups, *, publishing=False):
    """A lower bound on existing locations, never an endorsement of sibling evidence.

    Detect simultaneous omissions (e.g. both a writer bucket and its study).
    New siblings and appends outside the closed scope remain normal scan inputs.
    """
    reads = records._CAPTURE_READS.get()
    roots = {Path(cfg['local']['studies_root']).absolute()}
    paths = {Path(group['study_path']) for group in groups.values()}
    owners, witnesses = [], set()
    for group in groups.values():
        for job in group['jobs']:
            binding = job['binding']
            owner, number, name = binding['account_sha256'], binding['job_id'], job['job_name']
            _require(all(other != owner or (number != n and name != label)
                         for other, n, label in owners), 'Duplicate final PBS job ownership')
            owners.append((owner, number, name))

    def remember(path, *, directory=False):
        if directory:
            reads.directory(path)
            stamp = [reads.directories[path][1]]
        else:
            stamp = records._file_metadata(path)
            reads.remember(path, stamp, stamp)
            stamp = stamp[1:]
        witnesses.add(approval.digest([history._key(path), stamp]))

    for bucket in _registry_files('manual-writers', reads):
        names = history._entries(bucket, reads)
        claims = [name for name in names if name.endswith('.claim.json')]
        _require(claims and retire._hex(bucket.name), 'Missing manual writer inventory')
        path = records._claimed_study_path(records._read_file(bucket / claims[0]))
        _require(history._key(path) == bucket.name, 'Writer inventory location differs')
        roots.add(path.parent)
        if publishing and path not in paths:
            # A different group need not have its old events available, but
            # publication cannot overlap an open or abandoned writer.
            with disk.manual_writers(bucket.name) as store:
                _require(store is not None, 'Missing manual writer group')
                binding = records._WriterLocations(bucket.name)
                autonomy._manual_writer_records(store, path, binding.identity(path),
                                                pbs_dirs=binding, diagnostic_only=True)
        remember(bucket, directory=True)
        for name in names:
            remember(bucket / name)
    for kind in ('autonomy-studies', 'autonomy-reservations'):
        for source in _registry_files(kind, reads):
            original = disk.decode(records._read_file(source))
            path = (Path(original['study_path']) if kind == 'autonomy-studies' else
                    Path(original['studies_root']) / study.identifier(original['study_id']))
            _require(path.is_absolute() and '..' not in path.parts and original['study_key'] == history._key(path)
                     and path not in paths, 'Conflicting autonomous ownership of a final retirement')
            roots.add(path.parent)
            remember(source)
    for source in _registry_files(retire.REGISTRY, reads):
        remember(source)
    accounts = records._entries(cfg)
    found = set()
    for root in sorted(roots):
        if not os.path.lexists(root):
            records._remember_absence(root)
            continue
        remember(root, directory=True)
        for path in records._study_paths(root, pbs=True):
            found.add(path)
            remember(path, directory=True)
            if not os.path.lexists(path / 'attempts'):
                continue
            for name in history._entries(path / 'attempts', reads):
                if name.startswith('.'):
                    continue
                folder = path / 'attempts' / name
                remember(folder, directory=True)
                for filename in ('manifest.json', '.submit-claim', 'submission.json'):
                    target = folder / filename
                    if os.path.lexists(target):
                        remember(target)
                if path not in paths:
                    _other_binding(folder, accounts, owners)
    _require(paths <= found, 'Missing final retirement in studies root inventory')
    return sorted(witnesses)
