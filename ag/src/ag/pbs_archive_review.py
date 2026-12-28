"""Inspect local PBS archival gaps. No publication, account totals or online probes."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

from ag import _autonomy_store as disk, _pbs_legacy_directories as legacy, _study_directory
from ag import approval, attempt, autonomy, autonomy_submission as records, budget, config
from ag import pbs_history_review as history, pbs_legacy_index as indexer, pbs_retirement as retire
from ag import slurm, state, study, submission
from ag._pbs_archive_evidence import (INDEX, INVALID, Registry, Report, compare, deployment,
                                      inventory, names, read, require)


def _root_event(hints, root, tip, bound, report):
    key = history._key(root)
    if bound and len(hints.lookup.get(key, [])) == 1:
        try:
            found = hints._events(root, [root])
        except legacy._MissingOriginalEvent:
            report.add('events', 'original_root_event_missing', 'missing')
        except INVALID:
            # Darwin folds callback errors (including a conflicting FileID)
            # into stream failure. Never report those as a completed miss.
            report.add('events', 'event_stream_incomplete')
        else:
            with report.check('events', 'root_event_identity_conflict', 'conflict'):
                hints._one(found, root, 0x100)
                report.counts['original_root_birth_matches'] += 1
        return
    report.add('events', 'original_root_query_unverified')
    # The old numbers are unusable. Observe only this generation, bounded
    # by its own tip, for the current path and inode. No old lookup targets.
    with report.check('events', 'event_stream_incomplete'):
        fd = disk.directory(root)
        try:
            hints._same_volume(fd)
            hints.reads.directory(root, fd)
            name, dev = legacy.volume_path(fd)
            require(dev == hints.stream_volume[0])
            inode = os.fstat(fd).st_ino
            rows = hints.system.read_ids(name, dev, 0, tip, {name: inode}, targets=())
        finally:
            os.close(fd)
        births = [i for path, i, flags in rows if path == name and flags & 0x100]
        if not births:
            report.add('events', 'current_root_event_missing', 'missing')
        elif len(births) != 1:
            report.add('events', 'root_event_identity_conflict', 'conflict')
        else:
            report.counts['current_root_birth_matches'] += 1


def _inspect_index(hints, reads, root, current, sealed, report):
    raw = current.index
    key = history._key(root)
    if len(current.lookup.get(key, [])) != 1:
        report.add('index', 'root_index_identity_conflict', 'conflict')
    origin = cutoff = tip = None
    bound = False
    with report.check('events', 'generation_unavailable'):
        origin = indexer._origin(root)
    with report.check('index', 'index_original_unverified'):
        with records._machine_directory() as store:
            with os.fdopen(store.open(INDEX, os.O_RDONLY), 'rb') as stream:
                fd = stream.fileno()
                stamp = records._fingerprint(os.fstat(fd))
                require(stamp == reads.files[history._base() / INDEX] and stream.read() == raw)
                with report.check('index', 'index_binding_unreadable'):
                    match = _study_directory.matches_binding(fd, raw, origin)
                    if match is None:
                        report.add('index', 'index_binding_missing', 'missing')
                    elif not origin:
                        report.add('index', 'index_binding_unverified')
                    elif match is not True:
                        report.add('index', 'index_binding_conflict', 'conflict')
                    else:
                        bound = True
                with report.check('index', 'index_birth_unverified'):
                    require(_study_directory.apfs_object_digest(fd, stamp[1]))
                    birth = history._birth_ns(fd)
                    if 0 < birth <= stamp[-1] and (sealed is None or stamp[-1] < sealed):
                        cutoff = birth  # provisional upper bound, never proof of origin
                    else:
                        report.add('index', 'index_chronology_conflict', 'conflict')
    if not bound or sealed is None:
        report.add('index', 'original_installation_unverified')
    if hints is None:
        report.add('events', 'original_root_query_unverified')
        report.add('events', 'sequence_unavailable')
        return cutoff, origin
    maximum = max(values[-1] for values in current.lookup.values())
    with report.check('events', 'sequence_unavailable'):
        dev = root.stat().st_dev
        event_id = hints.system.get_id(dev, datetime.now(timezone.utc).timestamp())
        require(type(event_id) is int and 0 < event_id < 2**64 - 1)
        tip = event_id
        if tip < maximum:
            report.add('events', 'event_sequence_rollback', 'conflict')
        elif tip == maximum:
            report.add('events', 'sequence_not_advanced')
        if sealed is not None:
            past = hints.system.get_id(dev, sealed / 1e9 + 1)
            require(type(past) is int and 0 <= past <= tip)
            if past:
                report.add('events', 'expiry_not_established')
    if hints.stream_volume is not None and origin and tip:
        with report.check('events', 'generation_changed', 'conflict'):
            require(indexer._origin(root) == origin)
            _root_event(hints, root, tip, bound and tip > maximum, report)
    else:
        report.add('events', 'original_root_query_unverified')
    return cutoff, origin


def _writers(group, leaf, report):
    """Check raw pairing separately from the stricter historical window proof."""
    batches = []
    claims = {p.name[:32] for p in group if p.name.endswith('.claim.json')}
    closed = {p.name[:32] for p in group if p.name.endswith('.complete.json')}
    report.add('registry', 'writer_pair_missing', 'missing', len(claims ^ closed))
    for writer in sorted(claims & closed):
        with report.check('registry', 'writer_pair_conflict', 'conflict'):
            bucket = Path('manual-writers', history._key(leaf))
            source = group[bucket / (writer + '.claim.json')]
            claim = disk.decode(source)
            end = disk.decode(group[bucket / (writer + '.complete.json')])
            require(claim['study_path'] == str(leaf) and claim['study_inode'] == leaf.stat().st_ino
                    and claim['schema'] in ('ag-manual-writer/1', 'ag-manual-writer/2')
                    and end['schema'] == 'ag-manual-writer-complete/1'
                    and end['claim_sha256'] == sha256(source).hexdigest()
                    and autonomy.number(claim['started_at']) <= autonomy.number(end['finished_at']))
            if claim['schema'] == 'ag-manual-writer/2':
                autonomy._manual_action(claim['action'], claim['attempt_ids'])
                if claim['action'] == 'submit':
                    batches.append((claim['attempt_ids'], claim['started_at'], end['finished_at']))
            report.counts['paired_writers'] += 1
    return batches


def _consumption(leaf, group, report):
    owners = {}
    registered = False
    for path, raw in group.items():
        if path.parts[0] == 'autonomy-studies':
            registered = True
        if path.parts[0] == 'autonomy-reservations':
            row = disk.decode(raw)
            with report.check('autonomy', 'reservation_conflict', 'conflict'):
                aid = study.identifier(row['attempt_id'])
                require(aid not in owners and records._record_location(row) == leaf / 'attempts' / aid)
                owners[aid] = (row, sha256(raw).hexdigest())
    with report.check('autonomy', 'state_replay_unverified'):
        current = records._load_state(leaf, {}, readonly=True)
        if current is None and not (registered or owners):
            return owners
        if not registered:
            report.add('autonomy', 'study_registration_missing', 'missing')
        if current is None:
            report.add('autonomy', 'autonomy_state_missing', 'missing')
            return owners
        consumed = current['submissions']
        report.counts['consumptions'] += len(consumed)
        report.add('autonomy', 'consumption_without_reservation', 'conflict', len(consumed.keys() - owners.keys()))
        report.add('autonomy', 'reservation_without_consumption', 'conflict', len(owners.keys() - consumed.keys()))
        for aid in owners.keys() & consumed.keys():
            with report.check('autonomy', 'consumption_conflict', 'conflict'):
                records._check_consumption(*owners[aid], current)
        if current['phase'] != 'ended' or current['lease'] is not None:
            report.add('autonomy', 'autonomy_not_closed')
    return owners


def _errors(leaf, batches, items, report):
    """Explain local propagation only. Even an exact match proves no dispatch boundary."""
    errors = {aid: status['ssh_error'] for aid, status in items.items() if status.get('ssh_error') is not None}
    report.counts['error_records'] += len(errors)
    report.add('batch', 'error_provenance_unverified', count=len(errors))
    with report.check('batch', 'error_journal_unverified'):
        journal = [disk.decode(line) for line in records._read_file(leaf / 'journal.jsonl').splitlines()]
        rows = [row for row in journal if row['action'] == 'ssh_error']
        report.add('batch', 'journal_error_without_status', 'conflict',
                   sum(r['attempt_id'] not in errors for r in rows))
        for aid, error in errors.items():
            with report.check('batch', 'error_record_conflict', 'conflict'):
                require(set(error) == {'at', 'stderr'} and isinstance(error['stderr'], str)
                        and error['stderr'].strip())
                when = approval.timestamp(error['at']).timestamp()
                matching = [r for r in rows if r['attempt_id'] == aid and r['result'] == 'error'
                            and r['detail'] == error]
                require(len(matching) == 1)
                pos = journal.index(matching[0])
                preceding = journal[pos - 1]
                timestamp = approval.timestamp(matching[0]['ts']).timestamp()
                require(pos > 0 and preceding['action'] == 'state' and preceding['attempt_id'] == aid
                        and when <= approval.timestamp(preceding['ts']).timestamp() <= timestamp)
                windows = [(ids, lo, hi) for ids, lo, hi in batches if aid in ids and lo <= when <= timestamp <= hi]
                require(len(windows) == 1)
                ids, lo, hi = windows[0]
                cohort = [r for r in rows if lo <= approval.timestamp(r['ts']).timestamp() <= hi]
                require([r['attempt_id'] for r in cohort] == ids
                        and all(r['detail'] == errors[member] and r['detail']['stderr'] == error['stderr']
                                for member, r in zip(ids, cohort)))
                if items[aid]['state'] in ('prepared', 'failed_presubmit'):
                    require(when <= approval.timestamp(items[aid]['updated_at']).timestamp() <= hi
                            and lo <= records._file_metadata(leaf / 'attempts' / aid / 'status.json')[-1] / 1e9 <= hi)
                report.counts['errors_correlated_locally'] += 1


def _slurm_history(scan, entry, aid, job, record, status):
    archive, reads, dev, report = scan.archive, scan.reads, scan.dev, scan.report
    # Optional raw local export in the existing eleven-field accounting
    # format. It can contradict a claim, never supply an absent Cluster.
    report.add('slurm', 'instance_coverage_unverified')
    path = archive / 'slurm-history' / entry / (job + '.psv')
    try:
        raw = read(path, reads, dev)
    except FileNotFoundError:
        records._remember_absence(path)
        report.add('slurm', 'instance_history_missing', 'missing')
        return
    lines = raw.splitlines()
    if len(lines) > 1:
        report.add('slurm', 'multiple_accounting_instances', 'conflict')
        return
    with report.check('slurm', 'instance_history_incomplete'):
        require(len(lines) == 1 and raw.endswith(b'\n'))
        # Reuse the row parser only for syntax and local job comparisons.
        # The export itself cannot authenticate the owner, time or site.
        report.add('slurm', 'instance_owner_and_times_unverified')
        text = raw.decode()
        owner = text.split('|')[3]
        instance, terminal, _ = slurm.reroute_history(text, job, aid, owner, None)
        with report.check('slurm', 'instance_history_conflict', 'conflict'):
            require(record.get('scheduler_cluster') in (None, instance['cluster'])
                    and status.get('scheduler_cluster') in (None, instance['cluster'])
                    and terminal in slurm.TERMINAL and terminal == status.get('scheduler_state'))
            report.counts['single_unverified_history_rows'] += 1


def _ledger(rows, manifest, status, job):
    aid = manifest['attempt_id']
    if status['state'] == 'prepared':
        require(aid not in rows)
        return
    row = rows[aid]
    require(row['bundle_sha256'] == manifest['bundle_sha256'] and type(row['reserved']) is int
            and row['reserved'] == 0 and type(row['used']) is int)
    if status['state'] == 'failed_presubmit':
        require(row['state'] == 'rejected' and row['job_id'] is None and row['used'] == 0)
    else:
        require(row['state'] == 'settled' and row['job_id'] == submission.qualified(manifest, job)
                and row['used'] == manifest['cores'] * budget.seconds(status['elapsed']))


def _slurm(scan, manifest, status, record, job):
    cfg, reads, backup, report = scan.cfg, scan.reads, scan.backup, scan.report
    if job is not None:
        server = record.get('scheduler_cluster')
        if server is None:
            report.add('slurm', 'scheduler_cluster_unknown', 'missing')
        else:
            with report.check('slurm', 'scheduler_cluster_conflict', 'conflict'):
                require(isinstance(server, str) and status.get('scheduler_cluster', server) == server
                        and slurm.parse_submission(f'{job};{server}') == (job, server))
    entry = config.cluster_name(manifest['cluster'])
    if job is not None:
        with report.check('slurm', 'instance_history_unreadable'):
            _slurm_history(scan, entry, manifest['attempt_id'], job, record, status)
    with report.check('slurm', 'original_site_unverified'):
        config.for_manifest(cfg, manifest)
    with report.check('slurm', 'current_ledger_unverified'):
        # A removed site need not erase its original ledger.
        path = budget.ledger_path(dict(_config_dir=cfg['_config_dir'], _cluster=entry))
        ledger = disk.decode(read(path, reads))
        require(ledger['cluster'] == entry and isinstance(ledger['attempts'], dict))
        _ledger(ledger['attempts'], manifest, status, job)
        report.counts['local_ledger_comparisons'] += 1
    if entry not in backup.budgets:
        report.add('slurm', 'backup_ledger_missing', 'missing')
    else:
        with report.check('slurm', 'backup_ledger_conflict', 'conflict'):
            _ledger(backup.budgets[entry], manifest, status, job)
            report.counts['backup_ledger_comparisons'] += 1


def _used_approvals(scan, leaf):
    """Look for consumption even when a prepared Attempt has no local claim."""
    folder = leaf / 'approvals'
    used = set()
    with scan.report.check('attempt', 'approval_inventory_unverified'):
        for name in names(folder, scan.reads, scan.dev, optional=True):
            with scan.report.check('attempt', 'approval_marker_unverified'):
                if name.endswith('.used'):
                    marker = disk.decode(read(folder / name, scan.reads, scan.dev))
                    if marker['schema'] == 'ag-approval-used/1':
                        require(isinstance(marker['attempts'], list))
                        used.update(study.identifier(aid) for aid in marker['attempts'])
                    else:
                        require(marker['schema'] == 'ag-cancel-approval-used/1')
                        used.add(study.identifier(marker['attempt_id']))
                if name.endswith('.consumed'):
                    for item in names(folder / name, scan.reads, scan.dev):
                        marker = disk.decode(read(folder / name / item, scan.reads, scan.dev))
                        aid = study.identifier(marker['attempt_id'])
                        require(marker['schema'] == 'ag-approval-used/2' and item == aid + '.json')
                        used.add(aid)
    return used


def _attempt(scan, folder, row, statuses, owners, windows, snapshots, limit, retired, used):
    report, hints = scan.report, scan.hints
    aid = study.identifier(folder.name)
    names(folder, scan.reads, scan.dev)
    status = disk.decode(read(folder / 'status.json', scan.reads, scan.dev))
    require(status['state'] in state.TRANSITIONS)
    row['state'] = status['state']
    statuses[aid] = status
    if status['state'] in ('submitting', 'unknown', 'failed_presubmit'):
        report.add('attempt', 'dispatch_unresolved')
    if status['state'] in ('prepared', 'failed_presubmit'):
        if status.get('ssh_error') is not None:
            report.add('batch', 'undispatched_error_unexplained')
        with report.check('attempt', 'undispatched_fields_conflict', 'conflict'):
            history._undispatched(status)
        if status['state'] == 'prepared':
            if aid in used:
                report.add('attempt', 'prepared_approval_consumed', 'conflict')
            with report.check('attempt', 'prepared_evidence_conflict', 'conflict'):
                require(records._manual_unconsumed_accounting(folder) is not None and aid not in owners)
    manifest = disk.decode(read(folder / 'manifest.json', scan.reads, scan.dev))
    require(manifest['attempt_id'] == aid and manifest['study_id'] == folder.parent.parent.name)
    kind = manifest.get('scheduler', 'pbs')
    require(kind in ('pbs', 'slurm'))
    row['scheduler'] = kind
    with report.check('attempt', 'submission_audit_unverified'):
        audit = records._owned_audit(folder, *owners[aid]) if aid in owners else records.audit(folder)
        row.update(classification=audit['classification'], outcome=audit['outcome'])
    record = {}
    if os.path.lexists(folder / 'submission.json'):
        record = disk.decode(read(folder / 'submission.json', scan.reads, scan.dev))
    job = submission.raw_job(manifest, record['job_id']) if record else None
    if kind == 'slurm':
        with report.check('slurm', 'slurm_evidence_unverified'):
            _slurm(scan, manifest, status, record, job)
    with report.check('attempt', 'local_binding_conflict', 'conflict'):
        require(attempt.local_record(folder) == (manifest, status, job))
    if hints and snapshots is not None:
        with report.check('attempt', 'snapshot_window_conflict', 'conflict'):
            history._snapshots(hints, folder, snapshots)
    if job is None and status['state'] == 'prepared':
        return
    if windows is None:
        report.add('attempt', 'writer_window_unverified')
    else:
        with report.check('attempt', 'writer_window_conflict', 'conflict'):
            require((aid in windows) != (aid in owners))
            if job and aid in windows:
                history._manual(hints, folder.parent.parent, folder, record, windows)
            elif not job:
                when = records._file_metadata(folder / '.submit-claim')[-1]
                require(kind == 'slurm' and status['state'] == 'failed_presubmit'
                        and sum(lo <= when <= hi for lo, hi in windows[aid]) == 1)
    if not job:
        return
    # This broader key can detect possible reuse across aliases. A unique
    # result is not an authenticated account or historical job instance.
    report.add('account', 'local_account_unverified')
    with report.check('account', 'job_identity_unverified'):
        server = job.partition('.')[2] if kind == 'pbs' else record.get('scheduler_cluster')
        require(isinstance(server, str) and server)
        identity = (kind, server, job)
        if identity in scan.jobs:
            report.add('account', 'possible_job_identity_reuse', 'conflict')
        scan.jobs.add(identity)
    if limit is None:
        report.add('attempt', 'terminal_window_unverified')
        return
    with report.check('attempt', 'terminal_evidence_unverified'):
        original = retired[aid] if retired is not None else None
        history._local_terminal(folder, manifest, status, record, job,
                                owners[aid][1] if aid in owners else None, original, limit)
        report.counts['local_terminal_records'] += 1


def _study(scan, key, leaf, group, covered):
    report, hints = scan.report, scan.hints
    batches = _writers(group, leaf, report)
    owners = _consumption(leaf, group, report)
    closed = scan.lookup is not None and key in scan.lookup
    if owners or any(p.parts[0] == 'autonomy-studies' for p in group):
        report.add('autonomy', 'original_ownership_events_unverified')
    if closed:
        report.counts['indexed_studies'] += 1
        covered.add(key)
        covered.update(history._key(history._base() / path) for path in group)
    limit = scan.sealed if leaf == scan.anchor else scan.cutoff
    windows = snapshots = None
    if closed and scan.cutoff is not None and hints and hints.stream_volume:
        with report.check('root', 'leaf_identity_conflict', 'conflict'):
            stamp = hints._directory_entry(leaf)
            live = records.study_identity(leaf, apfs=True)
            require(live.get('apfs_directory_sha256') and live['study_key'] == key)
            first = next((raw for path, raw in group.items() if path.name.endswith('.claim.json')), None)
            require(first is not None)
            old = disk.decode(first)['study_device']
            require(type(old) is int and old != live['study_device'])
            with report.check('registry', 'historical_writers_unverified'):
                _, windows, snapshots, _, started = history._pairs(hints, leaf, live, old, scan.cutoff)
                if leaf != scan.anchor and not owners:
                    require(stamp.st_ctime_ns <= started)
            with report.check('autonomy', 'historical_ownership_unverified'):
                _, bound = history._owned(hints, leaf, live, old, scan.cutoff)
                require(bound == {aid: digest for aid, (_, digest) in owners.items()})
                if bound:
                    require(leaf != scan.anchor and stamp.st_ctime_ns <=
                            (leaf / 'autonomy/state.json').stat().st_ctime_ns <= scan.cutoff)
    elif closed:
        report.add('registry', 'historical_writers_unverified')
    else:
        report.counts['unindexed_studies' if scan.lookup is not None else 'membership_unknown_studies'] += 1
        if leaf != scan.anchor:
            limit = None
    if limit is not None:
        with report.check('integrity', 'closed_tree_unverified'):
            history._closed_tree(leaf, scan.reads, scan.dev, limit, scan.lookup or {}, covered)
    statuses = {}
    used = _used_approvals(scan, leaf)
    for name in names(leaf / 'attempts', scan.reads, scan.dev):
        if name.startswith('.'):
            with report.check('attempt', 'invalid_attempt_entry', 'conflict'):
                require(stat.S_ISREG((leaf / 'attempts' / name).lstat().st_mode))
            continue
        before = report.issues.copy()
        row = dict(ordinal=len(report.attempts) + 1)
        report.attempts.append(row)
        with report.check('attempt', 'attempt_unreadable'):
            _attempt(scan, leaf / 'attempts' / name, row, statuses, owners, windows, snapshots,
                     limit, scan.terminal if leaf == scan.anchor else None, used)
        row['findings'] = sorted(code for _, code, _ in report.issues - before)
    expected = set(owners) | {aid for ids, _, _ in batches for aid in ids} | set(snapshots or {})
    report.add('attempt', 'expected_attempt_missing', 'missing', len(expected - statuses.keys()))
    _errors(leaf, batches, statuses, report)


def _siblings(root, reads, report):
    result = {}
    for name in names(root, reads):
        if name.startswith('.'):
            continue
        with report.check('root', 'sibling_unreadable'):
            path = root / name
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                report.add('root', 'redirected_sibling', 'conflict')
            elif stat.S_ISDIR(mode):
                children = names(path, reads, reads.directories[root][0])
                if 'attempts' in children or 'autonomy' in children:
                    study.identifier(name)
                    result[history._key(path)] = path
    return result


def _inspect(cfg, anchor, archive, reads, report):
    root = Path(cfg['local']['studies_root']).absolute()
    siblings, dev = {}, None
    with report.check('root', 'root_unreadable'):
        reads.directory(root)
        dev = reads.directories[root][0]
        siblings = _siblings(root, reads, report)
        report.counts['sibling_studies'] = len(siblings)
    # Observe original configuration bytes only. Never expand an SSH path,
    # including a path previously observed to contain static directives.
    with report.check('account', 'static_config_unverified'):
        for entry in records._entries(cfg).values():
            path = Path(entry['ssh']['config_file']).expanduser().absolute()
            require(not config._DYNAMIC_SSH_CONFIG.search(read(path, reads)))
    leaf = sealed = terminal = None
    with report.check('root', 'retirement_anchor_unverified'):
        require(retire._hex(anchor) and anchor in siblings)
        source = history._base() / retire.REGISTRY / (anchor + '.json')
        scope = disk.decode(read(source, reads, dev))['proposal']['scope']
        require(scope['study_path'] == str(siblings[anchor]))

        def local_scope(path, live, originals, submitted):
            # Same file and tree checks as Verifier, deliberately no _sites:
            # that step reopens the SSH config by name and invokes ssh -G.
            device = scope['identity']['study_device']
            recorded = device if device != live['study_device'] else None
            require(retire._scope(path, live, originals, submitted, recorded_device=recorded,
                                  expected_directory=scope['directory_sha256']) == scope)

        local = SimpleNamespace(retirement=local_scope)
        leaf, sealed, _, terminal = history._anchor(local, root, anchor)
        report.counts['retirement_jobs'] = len(terminal)
        report.add('root', 'retirement_site_unverified')
    current = Registry()
    with report.check('registry', 'current_registry_unreadable'):
        current = inventory(history._base(), reads, report, dev)
    hints = cutoff = origin = None
    if current.lookup is not None:
        with report.check('events', 'native_service_unavailable'):
            hints = legacy.LegacyDirectories(reads, index_bytes=current.index)
            with report.check('root', 'root_identity_conflict', 'conflict'):
                hints._directory_entry(root, root=True)
        cutoff, origin = _inspect_index(hints, reads, root, current, sealed, report)
    else:
        report.add('events', 'original_root_query_unverified')
    with report.check('root', 'existing_review_unverified'):
        target = history._base() / history.REGISTRY / (history._key(root) + '.json')
        if os.path.lexists(target):
            report.add('root', 'existing_review_requires_separate_verification')
            history._published(root)
        else:
            records._remember_absence(target)
    backup = deployment(archive, reads, report, dev, sealed)
    compare(current, backup, siblings, report)
    scan = SimpleNamespace(cfg=cfg, reads=reads, report=report, dev=dev, hints=hints, cutoff=cutoff,
                           archive=archive, backup=backup, anchor=leaf, sealed=sealed, terminal=terminal,
                           lookup=current.lookup, jobs=set())
    covered = {history._key(root)}
    for key, path in siblings.items():
        with report.check('registry', 'study_incomplete'):
            _study(scan, key, path, current.groups.get(key, {}), covered)
    report.counts['attempts'] = len(report.attempts)
    report.counts['distinct_job_keys'] = len(scan.jobs)
    if current.lookup is not None:
        report.add('index', 'indexed_object_unlocated', 'unverified', len(current.lookup.keys() - covered))
    return root, origin


def inspect(cfg, anchor, archive):
    """Collect independent local findings without acquiring even a read lock."""
    report = Report()
    with report.check('integrity', 'read_set_unverified'):
        with records._capture_reads(diagnostic=True) as reads:
            root, origin = _inspect(cfg, anchor, Path(archive).absolute(), reads, report)
        if origin:
            with report.check('events', 'generation_changed', 'conflict'):
                require(indexer._origin(root) == origin)
    return report.result()


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default includes the caller's private argument bytes.
        self.exit(2, 'Invalid inspection arguments. Use --help.\n')


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--inspect', action='store_true', required=True)
    parser.add_argument('--anchor', required=True)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--json', action='store_true', required=True)
    args = parser.parse_args(argv)
    try:
        cfg = config.load_config()
    except INVALID:
        report = Report()
        report.add('root', 'configuration_unavailable')
        with report.check('integrity', 'read_set_unverified'):
            with records._capture_reads(diagnostic=True) as reads:
                deployment(args.archive.absolute(), reads, report, None, None)
        result = report.result()
    else:
        result = inspect(cfg, args.anchor, args.archive)
    print(json.dumps(result, sort_keys=True))
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
