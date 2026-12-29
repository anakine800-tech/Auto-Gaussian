"""Study-scoped progress from existing watch samples. Never publish an observation."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path
import time

from ag import _autonomy_store as disk, approval, attempt, config, link_health, slurm, study, submission


@dataclass
class _Entry:
    sampled_at: str | None = None
    reason: str | None = None
    account: str | None = None
    owner: str | None = None
    jobs: dict = field(default_factory=lambda: defaultdict(list))
    attempts: dict = field(default_factory=lambda: defaultdict(list))


def _entry(cfg, name, now):
    result = _Entry()
    try:
        selected = config.select_cluster(cfg, name)
    except ValueError:
        return _Entry(reason='not_configured')
    try:
        value = link_health.latest(cfg, name)
        health = link_health._entry(name, selected, value, now)
        result.sampled_at = health['sampled_at']
        result.reason = health['reason']
        if health['status'] != 'success':
            return result
        scheduler = config.scheduler_kind(selected)
        # PBS publishes the entry in the cache location and job prefix. The
        # cluster block in existing PBS samples need not carry a name.
        cluster = value['cluster']
        if (cluster['scheduler'] != scheduler or scheduler == 'slurm' and cluster['name'] != name
                or value['error'] is not None or value['config_removed'] is not False
                or value['config_warning'] is not None
                or any(w['kind'] == 'config-reload-failed' for w in value['warnings'])
                or selected.get('monitor_interval_seconds', health['interval_seconds']) != health['interval_seconds']):
            result.reason = 'configuration'
            return result

        # Only expand static local aliases. Include/Match/canonicalization can
        # execute external instructions or resolve a host even with ssh -G.
        path = Path(selected['ssh']['config_file']).expanduser()
        snapshot = config._ssh_config_snapshot(path)
        if not snapshot[2]:
            result.reason = 'account_unverified'
            return result
        identity = config.ssh_identity(selected)
        if not identity or config._ssh_config_snapshot(path) != snapshot:
            result.reason = 'account_unverified'
            return result
        account = approval.digest(dict(scheduler=scheduler, ssh=list(identity)))
        if value.get('account_sha256') != account:
            result.reason = 'account_mismatch'
            return result
        result.account = account
        result.owner = identity[2]
        for job in value['own']['jobs']:
            # Include all possible collisions in the index. Only an exact
            # qualified ID (or legacy PBS ID) can positively match below.
            result.jobs[job['job_id'].rpartition(':')[2]].append(job)
            if job.get('attempt') is not None:
                result.attempts[job['attempt']].append(job)
    except link_health.AmbiguousCache:
        result.reason = 'ambiguous_cache'
    except FileNotFoundError:
        result.reason = 'missing'
    except (OSError, ValueError, KeyError, AttributeError, TypeError, OverflowError, RecursionError):
        result.reason = 'invalid'
    return result


def _local_record(path):
    """Bound and strictly decode the inputs to the normal local binding checks."""
    manifest, current = (disk.decode(link_health._bounded_bytes(path / name))
                         for name in ('manifest.json', 'status.json'))
    try:
        binding = disk.decode(link_health._bounded_bytes(path / 'submission.json'))
    except FileNotFoundError:
        binding = None
    record = attempt.local_record(path)
    if record[:2] != (manifest, current) or (binding is not None and (
            not record[2] or binding['job_id'] != submission.qualified(manifest, record[2]))):
        raise ValueError('Local Attempt changed during inspection')
    return *record, binding


def _account_matches(path, manifest, current, binding, account):
    """Use only this Attempt's evidence, including a bound autonomous reservation."""
    from ag import autonomy_submission as records
    evidence = [manifest, current]
    for key in ('start_reconciliation', 'unknown_reconciliation'):
        source = current.get(key)
        if source is not None and (source['account_sha256'] != account
                                   or source['scheduler'] != manifest.get('scheduler', 'pbs')):
            return False
    start = current.get('start_reconciliation')
    if start is not None and (start['cluster'] != manifest['cluster'] or start['job_id'] != current['job_id']
                              or start['bundle_sha256'] != manifest['bundle_sha256']):
        return False
    if binding is None:
        if 'cluster' in manifest:
            return False
    else:
        auth = binding.get('authorization') or {}
        evidence.extend((binding, auth))
        if auth.get('method') == 'autonomy-policy':
            source = Path.home() / '.config/ag/autonomy-reservations' / records._filename(path)
            raw = link_health._bounded_bytes(source)
            owned = disk.decode(raw)
            if (sha256(raw).hexdigest() != auth['ownership_sha256'] or raw != disk.encode(owned)
                    or owned['schema'] != records.RESERVATION_SCHEMA
                    or owned['studies_root'] != str(path.parent.parent.parent)
                    or owned['study_id'] != manifest['study_id'] or owned['attempt_id'] != path.name
                    or records._record_path(owned) != path or owned['manifest_sha256'] != binding['manifest_sha256']
                    or owned['account_sha256'] != account):
                return False
    return all(record.get('account_sha256', account) == account for record in evidence)


def _match(path, record, entry, legacy):
    manifest, current, job, binding = record
    scheduler = manifest.get('scheduler', 'pbs')
    expected = (manifest['attempt_id'] if scheduler == 'slurm' else manifest.get('pbs_job_name'))
    key = job if legacy else submission.qualified(manifest, job)
    candidates = entry.jobs.get(job, [])
    linked = entry.attempts.get(path.name, [])
    if not _account_matches(path, manifest, current, binding, entry.account):
        return None, 'account_mismatch'
    if not candidates and not linked:
        return None, 'absent'
    if (not expected or len(candidates) != 1 or len(linked) != 1 or linked[0] is not candidates[0]
            or candidates[0]['job_id'] != key or candidates[0].get('study') != manifest['study_id']
            or candidates[0].get('name') != expected):
        return None, 'identity_conflict'
    candidate = candidates[0]
    if (candidate.get('mine') is not True or candidate.get('user') != entry.owner
            or candidate.get('account_sha256', entry.account) != entry.account):
        return None, 'ownership_conflict'
    state = candidate.get('state')
    if state in (slurm.TERMINAL if scheduler == 'slurm' else {'C', 'E'}):
        return None, 'possible_terminal'
    ordinary = {'RUNNING': 'running', 'PENDING': 'submitted'} if scheduler == 'slurm' else {
        'R': 'running', 'Q': 'submitted'}
    if state not in ordinary:
        return None, 'abnormal_state'
    if ordinary[state] != current['state'] or current.get('scheduler_state', state) != state:
        return state, 'state_changed'
    return state, None


def _project(cfg, path, record, entry, duplicate):
    manifest, current, job, _ = record
    state = current['state']
    name = manifest.get('cluster', 'default')
    scheduler = manifest.get('scheduler', 'pbs')
    view = dict(source='ag-monitor/1', sampled_at=entry.sampled_at, scheduler_state=None,
                reason=entry.reason, needs_status=False)
    result = dict(attempt_id=path.name, cluster=name, scheduler=scheduler,
                  local_state=state, job_id=submission.qualified(manifest, job) if job else None, monitor=view)
    if state in ('prepared', 'failed_presubmit') and job is None:
        view['reason'] = 'not_submitted'
    elif state == 'cancelled' or os.path.lexists(path / '.cancel-claim'):
        view.update(reason='check_cancellation', needs_status=True)
    elif state in ('unknown', 'submitting'):
        view.update(reason='unresolved', needs_status=True)
    elif state in ('stalled', 'interrupted', 'awaiting_second_observation'):
        view.update(reason='local_exception', needs_status=True)
    elif job is None or current.get('job_id') is None or duplicate:
        view.update(reason='identity_conflict', needs_status=True)
    elif state in ('finished', 'fetched'):
        if not entry.reason:
            present = bool(entry.attempts.get(path.name) or entry.jobs.get(job))
            view.update(reason='scheduler_residue' if present else 'local_terminal', needs_status=present)
    elif not entry.reason:
        try:
            legacy = 'clusters' not in cfg and '_cluster_entries' not in cfg and not cfg.get('_cluster')
            observed, reason = _match(path, record, entry, legacy)
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
            observed, reason = None, 'invalid_binding'
        view.update(scheduler_state=observed, reason=reason, needs_status=reason is not None)
    return result


def _verification(reason, sampled_at):
    if reason is None:
        state = 'verified'
    elif reason in ('account_unverified', 'account_mismatch', 'stale'):
        state = reason
    else:
        state = 'unavailable'
    return dict(verification_state=state, reason=reason, sampled_at=sampled_at)


def progress(cfg, name):
    """Read each relevant entry once. A missing cache alone never queues the whole study."""
    root = study.locate(cfg, name)
    folder = study.local_path(root, root / 'attempts')
    paths = sorted(folder.iterdir(), key=lambda p: study.attempt_order(root.name, p.name))
    local = {}
    counts = Counter()
    for path in paths:
        study.local_path(root, path)
        if not path.is_dir():
            continue
        study.identifier(path.name)
        try:
            record = _local_record(path)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            local[path] = None
            continue
        local[path] = record
        if record[2]:
            counts[record[2]] += 1

    now, entries, rows = time.time(), {}, []
    unverified_ids, unverified_clusters = [], {}
    for path, record in local.items():
        if record is None:
            # Neither a terminal state nor a cluster can be inferred safely.
            unverified_ids.append(path.name)
            rows.append(dict(attempt_id=path.name, local_state=None, job_id=None,
                             monitor=dict(source=None, sampled_at=None, scheduler_state=None,
                                          reason='invalid_local_record', needs_status=False)))
            continue
        manifest, _, job, _ = record
        cluster = manifest.get('cluster', 'default')
        if cluster not in entries:
            entries[cluster] = _entry(cfg, cluster, now)
        entry = entries[cluster]
        if config.scheduler_kind(link_health._entries(cfg).get(cluster, {})) != manifest.get('scheduler', 'pbs'):
            entry = _Entry(reason='configuration')
        row = _project(cfg, path, record, entry, counts[job] > 1)
        rows.append(row)
        view = row['monitor']
        if row['local_state'] in ('finished', 'fetched') or view['reason'] == 'not_submitted':
            continue
        if entry.reason:
            # A local exception can require status even when the cluster
            # cannot be verified. Keep those IDs out of the second list.
            unverified_clusters[cluster] = entries[cluster].reason or entry.reason
            if not view['needs_status']:
                unverified_ids.append(path.name)

    clusters = {name: _verification(unverified_clusters.get(name, entry.reason), entry.sampled_at)
                for name, entry in entries.items()}
    return dict(study_id=root.name, attempts=rows,
                status_ids=[row['attempt_id'] for row in rows if row['monitor']['needs_status']],
                unverified_ids=unverified_ids, monitor_clusters=clusters,
                all_verified=not unverified_ids and not unverified_clusters)
