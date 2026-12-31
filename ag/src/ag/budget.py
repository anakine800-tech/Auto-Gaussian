"""Local per-entry accounting; ambiguity never frees reserved cores.

Persist the reservation before remote writes, so a lost sbatch reply cannot
make the same credit available for another job. Callers serialize with the
existing submission lock; reconciliation takes that same lock.
"""
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import date
from enum import Enum, StrEnum
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import BinaryIO

from ag import _autonomy_store as disk, _writer_reads
from ag.config import cluster_name, pending_account, scheduler_kind, shared_clusters
from ag.transport import TransportError, redact_stderr


def seconds(value):
    match = re.fullmatch(r'(?:(\d+)-)?(\d+):([0-5]\d):([0-5]\d)', value)
    if not match:
        raise ValueError('Invalid elapsed/walltime; budget remains reserved')
    days, hours, minutes, sec = (int(v or 0) for v in match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + sec


def requested(m):
    return m['cores'] * seconds(m['walltime'])


def ledger_path(cfg):
    return Path(cfg['_config_dir']) / ('budget-' + cluster_name(cfg['_cluster']) + '.json')


PENDING_ERROR = ('Pending submission state missing, damaged or inconsistent. Stop submitting; '
                 'inspect pending-*/state.json, claims, bindings and budget ledgers read-only, '
                 'use ag status for UNKNOWN and reconcile with the owner. Do not reset the set.')


class Scope(StrEnum):
    TARGET = 'target_account'
    PEER = 'shared_peer'
    OTHER = 'unrelated_site'
    UNMAPPED = 'unmapped'
    UNKNOWN = 'unknown'


class Issue(Enum):
    """Closed vocabulary for admission failures. Never serialize exception arguments."""
    EXTERNAL_ATTRIBUTION_UNVERIFIED = 'pbs_retirement', 'external_attribution_unverified', 'live_census'
    RETIREMENT_CONFLICT = 'pbs_retirement', 'retirement_conflict', 'live_census'
    RETIREMENT_RECEIPT_UNVERIFIED = 'pbs_retirement', 'retirement_receipt_unverified', 'retirement_receipt'
    CENSUS_STALE = 'pbs_retirement', 'census_stale', 'live_census'
    EVIDENCE_CHANGED_CONCURRENTLY = 'reservation_registry', 'evidence_changed_concurrently', 'read_receipt'
    RESERVATION_UNVERIFIED = 'reservation_registry', 'reservation_unverified', 'local_reservation'
    MANUAL_WRITER_UNVERIFIED = 'reservation_registry', 'manual_writer_unverified', 'manual_writer'
    ACCOUNT_IDENTITY_UNMERGED = 'account_identity', 'account_identity_unmerged', 'account_binding'
    ACCOUNT_IDENTITY_UNVERIFIED = 'account_identity', 'account_identity_unverified', 'account_binding'
    SCHEDULER_ACCOUNT_UNVERIFIED = 'scheduler_account', 'scheduler_account_unverified', 'scheduler_inventory'
    SLURM_DENIED = 'node_targeting', 'node_denied', 'denied_nodes'
    TARGET_UNVERIFIED = 'node_targeting', 'target_unverified', 'node_inventory'
    JOB_LIMIT = 'quota', 'quota_exceeded', 'job_limits'
    QUOTA_EXCEEDED = 'quota', 'quota_exceeded', 'scheduler_inventory'
    HELD_QUOTA = 'quota', 'quota_exceeded', 'local_reservation'
    PENDING_CORRUPT = 'pending', 'pending_corrupt', 'pending_state'
    LEDGER_UNVERIFIED = 'budget', 'ledger_unverified', 'budget_ledger'
    LOCAL_IO_FAILED = 'local_io', 'local_io_failed', 'local_file'

    def mark(self, error, scope=Scope.UNKNOWN):
        if not isinstance(error, TransportError) and not isinstance(getattr(error, 'diagnostic', None), Diagnostic):
            error.diagnostic = Diagnostic(self, scope)
        return error


@dataclass(frozen=True)
class Diagnostic:
    issue: Issue
    scope: Scope

    def public(self):
        if type(self.issue) is not Issue or type(self.scope) is not Scope:
            return None
        stage, reason, evidence = self.issue.value
        return dict(stage=stage, reason=reason, scope=self.scope.value, cluster=None, evidence_kind=evidence)


def propagate(error, cause):
    diagnostic = getattr(cause, 'diagnostic', None)
    if isinstance(diagnostic, Diagnostic):
        error.diagnostic = diagnostic
    return error


@contextmanager
def diagnosing(issue, scope=Scope.TARGET):
    """Annotate in place to preserve exception types and recovery decisions."""
    try:
        yield
    except TransportError:
        raise
    except (ValueError, OSError, KeyError) as exc:
        (Issue.LOCAL_IO_FAILED if isinstance(exc, OSError) else issue).mark(exc, scope)
        raise


def pending_error(scope=Scope.TARGET):
    return Issue.PENDING_CORRUPT.mark(ValueError(PENDING_ERROR), scope)


def pending_directory(cfg):
    from ag import approval, config
    scheduler, path, host = config.cluster_identity(cfg)
    account = approval.digest([scheduler, str(path), host])
    return Path(cfg['_config_dir']) / ('pending-' + account)


def _publish(store, name, value):
    from uuid import uuid4
    temporary = '.pending-' + uuid4().hex
    store.exclusive(temporary, disk.encode(value))
    os.replace(temporary, name, src_dir_fd=store.fd, dst_dir_fd=store.fd)
    os.fsync(store.fd)


def _read_optional(path):
    from ag import autonomy_submission as records
    try:
        return records._read_file(path)
    except FileNotFoundError:
        if os.path.lexists(path):
            raise pending_error() from None
        records._remember_absence(path)
        return None


def _sealed(data):
    from ag import approval
    return dict(data, sha256=approval.digest(data))


def _witness(account, group):
    path = Path.home() / '.config/ag/pending-witness' / (account + '.json')
    raw = _read_optional(path)
    if raw is None:
        return {}
    value = disk.decode(raw)
    configs = value['configs']
    if (not isinstance(configs, dict) or not configs or raw != disk.encode(_sealed(dict(
            schema='ag-pending-witness/1', account=account, group=value['group'], configs=configs)))):
        raise pending_error()
    if value['group'] != group:
        raise Issue.ACCOUNT_IDENTITY_UNMERGED.mark(ValueError('Equivalent accounts use unmerged cluster identities'))
    for location, marker in configs.items():
        if (not Path(location).is_absolute() or '..' in Path(location).parts
                or not isinstance(marker, dict) or marker['account'] != account or marker['group'] != group):
            raise pending_error()
    return configs


def _witnessed_roots():
    # Witness ownership is per entry. A single studies root can also
    # contain unseen submissions to a different PBS or Slurm login.
    location = Path.home() / '.config/ag/pending-witness'
    try:
        fd = disk.directory(location)
    except FileNotFoundError:
        return {}
    roots = {}
    try:
        for name in os.listdir(fd):
            if re.fullmatch('[a-f0-9]{64}[.]json', name):
                value = disk.decode(disk.Store(fd).read(name))
                configs = _witness(name[:-5], value['group'])
                for folder, marker in configs.items():
                    for root, entries in marker['coverage'].items():
                        if not re.fullmatch('[a-f0-9]{64}', root) or not isinstance(entries, list):
                            raise pending_error()
                        for entry in entries:
                            roots[root, cluster_name(entry)] = (folder, marker)
    finally:
        os.close(fd)
    return roots


def _witnessed_path(root, folder, marker):
    """Recover a locator when no persistent writer registered this root."""
    group = marker['group']
    if not re.fullmatch('pending-[a-f0-9]{64}', group):
        raise pending_error()
    directory = Path(folder) / group
    raw = _read_optional(directory / 'state.json')
    if (raw is None or sha256(raw).hexdigest() != marker['state_sha256']
            or _read_optional(_marker_path(directory)) != disk.encode(marker)):
        raise pending_error()
    value = disk.decode(raw)
    path = value['roots'][root]
    if (value['schema'] != 'ag-pending/2' or value['account'] != group
            or value['generation'] != marker['generation'] or value['coverage'] != marker['coverage']
            or not Path(path).is_absolute() or '..' in Path(path).parts or _root_id(path) != root):
        raise pending_error()
    return path


def _root_id(root):
    from ag import approval
    return approval.digest(str(Path(root).absolute()))


def _registered_roots(cfg, *, locate=False):
    """Cutover locators only. A registration is never proof of absence."""
    from ag import autonomy_submission as records
    roots = {Path(cfg['local']['studies_root']).absolute()}
    for name, field in (('manual-writers', 'study_path'), ('autonomy-studies', 'study_path'),
                        ('autonomy-reservations', 'studies_root')):
        # A study location can resolve a known v1 root digest, but by itself
        # does not assign a copied foreign study to this config's ledger.
        if name == 'autonomy-studies' and not locate:
            continue
        base = Path.home() / '.config/ag' / name
        try:
            fd = disk.directory(base)
        except FileNotFoundError:
            continue
        try:
            for filename in os.listdir(fd):
                source = base / filename
                if name == 'manual-writers':
                    with disk.manual_writers(filename) as writers:
                        seeds = sorted(s for s in os.listdir(writers.fd) if s.endswith('.claim.json'))
                        if not seeds:
                            raise pending_error()
                        source /= seeds[0]
                value = disk.decode(records._read_file(source))
                path = Path(value[field])
                if not path.is_absolute() or '..' in path.parts:
                    raise pending_error()
                roots.add(path.parent if field == 'study_path' else path)
        finally:
            os.close(fd)
    return {_root_id(root): str(root) for root in roots}


def pending_key(root, study_id, attempt_id):
    from ag import study
    return '/'.join((root, study.identifier(study_id), study.identifier(attempt_id)))


def _marker_path(directory):
    return directory.with_name(directory.name + '.enabled.json')


@dataclass
class Pending:
    """Mutable only under submit.lock. Peers are optimistic read-only snapshots."""
    cfg: dict
    account: str
    configs: dict
    entries: dict = field(default_factory=dict)
    ledgers: set = field(default_factory=set)
    coverage: dict = field(default_factory=dict)
    roots: dict = field(default_factory=dict)
    echoed: dict = field(default_factory=dict)
    retired: dict = field(default_factory=dict)
    generation: int = 0
    legacy_v1: bool = field(default=False, init=False)
    _v1_backfilled: bool = field(default=False, init=False, repr=False)

    @property
    def root(self):
        return _root_id(self.cfg['local']['studies_root'])

    @property
    def location(self):
        return str(Path(self.cfg['_config_dir']).absolute())

    @property
    def rows(self):
        """Compatibility lookup for unambiguous v1 readers only."""
        by_id = {key.split('/')[-1]: row for key, row in self.entries.items()}
        return by_id if len(by_id) == len(self.entries) else self.entries

    def key(self, m, root=None):
        return pending_key(root or self.root, m['study_id'], m['attempt_id'])

    def payload(self):
        return _sealed(dict(schema='ag-pending/2', account=pending_directory(self.cfg).name,
                            generation=self.generation, roots=self.roots, coverage=self.coverage,
                            ledgers=sorted(self.ledgers), attempts=self.entries, echoed=self.echoed,
                            retired=self.retired))

    def marker(self, value, cap, queue):
        return dict(schema='ag-pending-enabled/1', account=self.account, group=value['account'],
                    state_sha256=sha256(disk.encode(value)).hexdigest(), generation=self.generation,
                    coverage={root: list(names) for root, names in self.coverage.items()},
                    cap=cap, queue=queue)

    def _decode(self, directory, raw, marker):
        from ag import approval
        value = disk.decode(raw)
        self.ledgers = set(value['ledgers'])
        self.coverage = value['coverage']
        if value['schema'] == 'ag-pending/1':
            legacy = dict(schema='ag-pending/1', account=directory.name, coverage=self.coverage,
                          ledgers=sorted(self.ledgers), attempts=value['attempts'])
            if marker is not None or raw != disk.encode(_sealed(legacy)):
                raise pending_error()
            roots = _registered_roots(self.cfg, locate=True)
            self.roots = {key: roots[key] for key in self.coverage}
            for aid, row in value['attempts'].items():
                self.entries[pending_key(row['root'], row['study_id'], aid)] = row
        else:
            self.entries, self.roots = value['attempts'], value['roots']
            self.generation, self.echoed, self.retired = value['generation'], value['echoed'], value['retired']
            if (type(self.generation) is not int or self.generation < 1 or not marker
                    or raw != disk.encode(self.payload())
                    or marker != self.marker(value, marker['cap'], marker['queue'])
                    or any(type(n) is not int or n < 1 for n in (marker['cap'],)
                           + (() if marker['queue'] is None else (marker['queue'],)))):
                raise pending_error()
        if (not isinstance(self.roots, dict) or not isinstance(self.retired, dict)
                or not self.coverage or set(self.roots) != set(self.coverage)
                or self.entries.keys() & self.echoed.keys()):
            raise pending_error()
        retired_roots = {root for old in self.retired.values() for root in old['coverage']}
        for root, names in self.coverage.items():
            path = self.roots[root]
            if (not Path(path).is_absolute() or _root_id(path) != root
                    or (not names and root not in retired_roots) or names != sorted(set(names))):
                raise pending_error()
            os.close(disk.directory(path))
            for name in names:
                cluster_name(name)
        for name, retired in self.retired.items():
            cluster_name(name)
            if (not retired['coverage'] or not set(retired['coverage']) <= self.roots.keys()
                    or not re.fullmatch('[a-f0-9]{64}', retired['ledger_sha256'])
                    or type(retired['ledger']) is not bool or name in self.ledgers):
                raise pending_error()
        if not self.ledgers <= set().union(*self.coverage.values()):
            raise pending_error()
        for key, row in (self.entries | self.echoed).items():
            root, _, aid = key.split('/')
            approval.timestamp(row['timestamp'])
            if (key != pending_key(row['root'], row['study_id'], aid)
                    or set(row) != {'cluster', 'root', 'study_id', 'cores', 'bundle_sha256', 'job_id', 'state', 'timestamp'}
                    or row['cluster'] not in self.coverage[root]
                    or type(row['cores']) is not int or row['cores'] < 1
                    or not re.fullmatch('[0-9a-f]{64}', row['bundle_sha256'])
                    or row['state'] not in ('dispatching', 'unknown', 'submitted')
                    or (row['job_id'] is not None and not isinstance(row['job_id'], str))
                    or (row['state'] == 'submitted') != (row['job_id'] is not None)
                    or key in self.echoed and not row['job_id']):
                raise pending_error()

        if scheduler_kind(self.cfg) == 'slurm':
            self.ledger_keys()
        self.legacy_v1 = value['schema'] == 'ag-pending/1'

    @diagnosing(Issue.LEDGER_UNVERIFIED)
    def ledger_keys(self):
        represented = set()
        for key, row in (self.entries | self.echoed).items():
            identity = row['cluster'], key.split('/')[-1]
            if identity in represented:
                raise ValueError('Ambiguous Slurm ledger Attempt across roots')
            represented.add(identity)
        return represented

    @classmethod
    def inspect(cls, cfg, *, account=None, configs=None):
        """Decode only. Never create a directory, register, lock, settle or repair."""
        try:
            directory = pending_directory(cfg)
            account = account or pending_account(cfg)
            configs = _witness(account, directory.name) if configs is None else configs
            pending = cls(cfg, account, configs)
            marker = configs.get(pending.location)
            raw_marker = _read_optional(_marker_path(directory))
            if raw_marker != (disk.encode(marker) if marker is not None else None):
                raise pending_error()
            raw = _read_optional(directory / 'state.json')
            if raw is None:
                if marker is not None or os.path.lexists(directory):
                    raise pending_error()
                return pending
            pending._decode(directory, raw, marker)
            return pending
        except TransportError:
            raise
        except (ValueError, OSError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            if getattr(exc, 'diagnostic', None):
                raise
            if isinstance(exc, OSError) and not isinstance(exc, FileNotFoundError):
                raise Issue.LOCAL_IO_FAILED.mark(ValueError(PENDING_ERROR), Scope.TARGET) from exc
            raise pending_error() from exc

    def peers(self):
        for location in self.configs:
            if location != self.location:
                yield Pending.inspect(dict(self.cfg, _config_dir=location),
                                      account=self.account, configs=self.configs)

    def foreign_bindings(self):
        # Shared PBS roots can be registered under multiple config directories.
        # Only one index owns the hold, every consumer verifies it via peers().
        result = {}
        for peer in self.peers():
            for key, row in (peer.entries | peer.echoed).items():
                if key in result:
                    raise pending_error()
                result[key] = row
        return result

    def limits(self):
        from ag.config import committed_cap, optional_resource_caps
        caps = [committed_cap(self.cfg)]
        queues = [optional_resource_caps(self.cfg).get('max_queued_cores')]
        for location, marker in self.configs.items():
            if location != self.location:
                caps.append(marker['cap'])
                queues.append(marker['queue'])
        return min(caps), min((q for q in queues if q is not None), default=None)

    def _backfill_v1(self):
        """Apply only a complete, verified reverse scan, including already covered roots."""
        if not self.legacy_v1 or self._v1_backfilled:
            return
        from ag import autonomy_submission as records
        with records._capture_reads() if records._CAPTURE_READS.get() is None else nullcontext():
            bindings = audit_pending(self, None)
        for root, manifest, job, interrupted in bindings:
            self.add(manifest, root=root, job_id=job)
            if not interrupted:
                self.remove(manifest, job, root=root, echo=True)
        self._v1_backfilled = True

    def extend(self, initialize):
        peers = shared_clusters(self.cfg)
        known = set().union(*self.coverage.values())
        if known - peers.keys() or self.retired.keys() & peers.keys():
            raise pending_error()
        from ag.config import committed_cap, optional_resource_caps
        marker = self.configs.get(self.location)
        changed = (not self.generation or marker['cap'] != committed_cap(self.cfg)
                   or marker['queue'] != optional_resource_caps(self.cfg).get('max_queued_cores'))
        roots = {self.root: str(Path(self.cfg['local']['studies_root']).absolute()), **self.roots}
        # Adding a peer can make a previously wholly foreign root relevant.
        assigned = None
        if peers.keys() - known:
            roots.update(_registered_roots(self.cfg))
            assigned = _witnessed_roots()
            for (root, _), locator in assigned.items():
                if root not in roots and any((root, name) not in assigned for name in peers):
                    roots[root] = _witnessed_path(root, *locator)
        for root, path in roots.items():
            covered = set(self.coverage.get(root, ()))
            missing = peers.keys() - covered
            if root != self.root and missing:
                if assigned is None:
                    assigned = _witnessed_roots()
                missing = {name for name in missing if (root, name) not in assigned}
            if not missing:
                continue
            if not Path(path).is_dir():
                raise pending_error()
            os.close(disk.directory(path))
            self.roots[root] = path
            self.coverage[root] = sorted(covered | missing)
            initialize(self, {name: peers[name] for name in sorted(missing)}, root=root)
            changed = True
        self._backfill_v1()
        if changed and scheduler_kind(self.cfg) == 'slurm':
            represented = self.ledger_keys()
            for name in self.ledgers:
                for aid, row in self.ledger(peers[name])['attempts'].items():
                    if row['state'] == 'reserved' and (name, aid) not in represented:
                        raise Issue.LEDGER_UNVERIFIED.mark(ValueError('Uncovered Slurm reservation'))
        return changed

    @classmethod
    @diagnosing(Issue.PENDING_CORRUPT)
    def open(cls, cfg, *, initialize=None, preview=False):
        pending = cls.inspect(cfg)
        if initialize is None:
            if (not pending.coverage or set().union(*pending.coverage.values()) - shared_clusters(cfg).keys()
                    or pending.retired.keys() & shared_clusters(cfg).keys()):
                raise pending_error()
            pending._backfill_v1()
        elif pending.extend(initialize) and not preview:
            pending.save()
        return pending

    @diagnosing(Issue.PENDING_CORRUPT)
    def save(self, *, dispatch=False):
        from ag.config import committed_cap, optional_resource_caps
        from ag.locks import pending_witness_lock
        # Settlement can save an inspected index without going through extend().
        self._backfill_v1()
        directory = pending_directory(self.cfg)
        with pending_witness_lock(self.account) as store:
            configs = _witness(self.account, directory.name)
            # A peer raced the final admission snapshot. Refuse before dispatch.
            previous = configs.get(self.location)
            if (previous != self.configs.get(self.location) or dispatch and configs != self.configs
                    or _read_optional(_marker_path(directory)) != (disk.encode(previous) if previous else None)):
                raise pending_error()
            if previous:
                raw = _read_optional(directory / 'state.json')
                if raw is None or sha256(raw).hexdigest() != previous['state_sha256']:
                    raise pending_error()
            with ExitStack() as stack:
                parent = disk.directory(directory.parent)
                stack.callback(os.close, parent)
                if not self.generation and not os.path.lexists(directory):
                    os.mkdir(directory.name, 0o700, dir_fd=parent)
                    os.fsync(parent)
                fd = disk.directory(directory)
                stack.callback(os.close, fd)
                self.generation += 1
                value = self.payload()
                marker = self.marker(value, committed_cap(self.cfg),
                                     optional_resource_caps(self.cfg).get('max_queued_cores'))
                disk.Store(fd).publish(value)
                _publish(disk.Store(parent), _marker_path(directory).name, marker)
                configs[self.location] = marker
                _publish(store, self.account + '.json', _sealed(dict(schema='ag-pending-witness/1',
                         account=self.account, group=directory.name, configs=configs)))
                self.configs = configs
                self.legacy_v1 = False

    def ledger(self, entry):
        name = entry['_cluster']
        scope = Scope.TARGET if name == self.cfg['_cluster'] else Scope.PEER
        with diagnosing(Issue.LEDGER_UNVERIFIED, scope):
            try:
                return _load(entry, ledger_path(entry))
            except FileNotFoundError:
                if name in self.ledgers:
                    raise ValueError(PENDING_ERROR) from None
                return dict(cluster=name, attempts={})

    @staticmethod
    def reservation(ledger, m, *, scope=Scope.TARGET):
        row = ledger['attempts'].get(m['attempt_id'])
        if (not row or row.get('bundle_sha256') != m['bundle_sha256'] or row['state'] != 'reserved'
                or row['reserved'] != requested(m) or row['used'] != 0):
            raise Issue.LEDGER_UNVERIFIED.mark(ValueError('Pending and core ledger identity differ'), scope)
        return row

    def add(self, m, *, job_id=None, state='dispatching', root=None):
        from ag import journal
        key = self.key(m, root)
        if key in self.entries or key in self.echoed:
            raise pending_error()
        self.entries[key] = dict(cluster=m.get('cluster', 'default'), root=root or self.root,
                                 study_id=m['study_id'], cores=m['cores'], bundle_sha256=m['bundle_sha256'],
                                 job_id=job_id, state='submitted' if job_id else state, timestamp=journal.now())

    def check(self, m, *, scope=Scope.TARGET, root=None):
        row = self.entries.get(self.key(m, root))
        if (row is None or row['cluster'] != m.get('cluster', 'default')
                or row['cores'] != m['cores'] or row['bundle_sha256'] != m['bundle_sha256']):
            raise pending_error(scope)
        return row

    def remove(self, m, job, *, root=None, echo=False):
        row = self.check(m, root=root)
        if row['job_id'] is not None and row['job_id'] != job:
            raise pending_error()
        key = self.key(m, root)
        if echo:
            self.echoed[key] = dict(row, state='submitted', job_id=job)
        del self.entries[key]


def claim_paths(root, *, audit=False):
    """No glob error suppression: an unreadable directory is not empty."""
    from ag import autonomy_submission as records, study
    found = set()
    evidence = {'.submit-claim', 'submission-summary.json'}
    if audit:
        evidence.add('submission.json')
    for parent in records._study_paths(root):
        attempts = parent / 'attempts'
        fd = disk.directory(attempts)
        try:
            if reads := records._CAPTURE_READS.get():
                reads.directory(attempts, fd)
            names = os.listdir(fd)
        finally:
            os.close(fd)
        for aid in names:
            if aid.startswith('.'):
                continue
            path = study.local_path(root, attempts / aid)
            fd = disk.directory(path)
            try:
                if reads:
                    reads.directory(path, fd)
                if evidence.intersection(os.listdir(fd)):
                    found.add(path)
            finally:
                os.close(fd)
    return sorted(found)


def _audit_ledger(pending, name):
    entry = dict(pending.cfg, _cluster=name)
    raw = _read_optional(ledger_path(entry))
    if raw is None:
        if name in pending.ledgers:
            raise ValueError('Missing covered Slurm ledger')
        return {}
    return _decode_ledger(entry, raw.decode('utf-8'))['attempts']


def _v1_binding(path, m, current, job, ledger):
    """v1 dropped exact echoes. Never infer one from a claim or a reservation alone."""
    from ag import autonomy_submission as records, submission
    if not job or not current.get('job_id'):
        return None
    state = current['state']
    if ledger is not None:
        item = ledger.get(path.name)
        if not item or item['state'] != 'reserved' or state in ('prepared', 'failed_presubmit', 'unknown'):
            return None
        Pending.reservation(dict(attempts=ledger), m)
        if (item.get('cluster', m['cluster']) != m['cluster']
                or item.get('job_id') is not None and _raw_slurm(m, item['job_id']) != job):
            raise ValueError('Unverified Slurm ledger binding')
    elif state == 'interrupted':
        if records._manual_terminal_accounting(path):
            return None
    elif state not in ('submitted', 'running', 'stalled', 'awaiting_second_observation'):
        return None
    # Recheck the binding against the files tracked by this read receipt.
    if (type(m['cores']) is not int or m['cores'] < 1
            or records._json(records._read_file(path / 'status.json')) != current):
        raise pending_error()
    binding = _read_optional(path / 'submission.json')
    if binding is not None:
        records._json(binding)
    if submission.verified_job(path, m, current) != job:
        raise pending_error()
    return 'legacy_v1_interrupted' if ledger is None and state == 'interrupted' else 'legacy_v1_echoed'


def audit_pending(pending, diagnostic, *, names=None, draining=None):
    """Audit both directions without mutation. Return verified v1 bindings for upgrade."""
    from ag import attempt, autonomy_submission as records
    slurm = scheduler_kind(pending.cfg) == 'slurm'
    local = names is not None
    names = set().union(*pending.coverage.values()) if names is None else set(names)
    names.update(pending.retired)
    ledgers, covered, claims = {}, set(), {}
    bindings = []
    elsewhere = {} if slurm else pending.foreign_bindings()
    for name in sorted(names if slurm else ()):
        with records._reservation_check(diagnostic, 'pending_ledger', coverage=True, cluster=name):
            ledgers[name] = _audit_ledger(pending, name)
            if name in pending.retired:
                from ag import approval
                old = pending.retired[name]
                if (old['ledger_sha256'] != approval.digest(ledgers[name])
                        or old['ledger'] and not ledger_path(dict(pending.cfg, _cluster=name)).exists()):
                    raise ValueError('Retired Slurm ledger changed')
            if draining == name and any(row['state'] == 'reserved' for row in ledgers[name].values()):
                raise ValueError('Retiring entry still has core-hour reservations')
    for key, row in (pending.entries | pending.echoed).items():
        name = row['cluster']
        with records._reservation_check(diagnostic, 'pending_binding', coverage=True, cluster=name,
                attempt_id=key.split('/')[-1], study_id=row['study_id']) as result:
            path, m, current, job = pending_record(pending, key, row, strict=True)
            result['classification'] = 'echoed' if key in pending.echoed else 'pending'
            if slurm:
                ledger = ledgers[name]
                item = ledger[m['attempt_id']]
                if item['state'] == 'reserved':
                    pending.reservation(dict(attempts=ledger), m)
                elif key in pending.entries:
                    verify_terminal(pending, key, path, m, current, job, item)
                    result['classification'] = 'terminal_recoverable'
                else:
                    verify_closed(m, current, job, item)
                if (name, path.name) in covered:
                    raise ValueError('Ambiguous Slurm ledger Attempt across roots')
                covered.add((name, path.name))
            if draining == name and (key in pending.entries or current['state'] not in CLOSED):
                raise ValueError('Entry still has active or reversible submissions')
    roots = dict(pending.roots)
    if local:
        roots[pending.root] = pending.cfg['local']['studies_root']
    assigned = None
    for root, location in roots.items():
        with records._reservation_check(diagnostic, 'pending_coverage', coverage=True):
            for path in claim_paths(location, audit=True):
                m = attempt.read_manifest(path)
                name = m.get('cluster', 'default')
                if name not in names:
                    continue
                # Preserve reverse checks for missing coverage. Only a witness
                # for this exact pair can exclude another login's history.
                if (name not in pending.coverage.get(root, ())
                        and root not in pending.retired.get(name, {}).get('coverage', ())):
                    if assigned is None:
                        assigned = _witnessed_roots()
                    if (root, name) in assigned:
                        continue
                key = pending.key(m, root)
                if slurm and (name, path.name) in claims:
                    raise ValueError('Ambiguous Slurm claim across roots')
                claims[name, path.name] = key
                if key in pending.entries or key in pending.echoed or key in elsewhere:
                    continue
                with records._reservation_check(diagnostic, 'pending_claim', path, coverage=True,
                        cluster=name, study_id=m['study_id'], attempt_id=path.name) as result:
                    manifest, current, job = attempt.local_record(path, name, scheduler_kind(pending.cfg))
                    if (manifest != m or records._read_file(path / '.submit-claim') != records._CLAIM
                            or records._manifest_bytes(path)[1] != m):
                        raise ValueError('Invalid permanent claim')
                    if pending.legacy_v1 and name in pending.coverage.get(root, ()):
                        kind = _v1_binding(path, m, current, job, ledgers[name] if slurm else None)
                        if kind:
                            if slurm:
                                covered.add((name, path.name))
                            result['classification'] = kind
                            bindings.append((root, m, job, kind == 'legacy_v1_interrupted'))
                            continue
                    if slurm:
                        item = ledgers[name].get(path.name)
                        if item is None:
                            raise ValueError('Claim missing from Slurm ledger')
                        if not pending.coverage and item['state'] == 'reserved':
                            # No enablement in any layer. Report the verified
                            # pre-cutover debt explicitly, never as free cores.
                            pending.reservation(dict(attempts=ledgers[name]), m)
                            covered.add((name, path.name))
                            result['classification'] = 'legacy_reserved'
                        else:
                            verify_closed(m, current, job, item)
                            result['classification'] = item['state']
                    elif current['state'] in CLOSED and job:
                        result['classification'] = 'terminal'
                    elif current['state'] == 'failed_presubmit' and job is None:
                        _verify_terminal_owner(pending, path, job, legacy_manual_pbs=True)
                        result['classification'] = 'never_dispatched'
                    elif current['state'] == 'interrupted' and records._manual_terminal_accounting(path):
                        result['classification'] = 'legacy_closed'
                    else:
                        raise ValueError('Unverified dispatch claim missing from pending')
    for name, ledger in ledgers.items():
        for aid, item in ledger.items():
            if item['state'] == 'reserved' and (name, aid) not in covered:
                with records._reservation_check(diagnostic, 'pending_reserved_missing', coverage=True,
                                                cluster=name, attempt_id=aid):
                    raise ValueError('Reserved Slurm entry missing from pending or verified echo')
            if draining == name and (name, aid) not in claims:
                raise ValueError('Retiring ledger has no matching claim')
    return bindings


CLOSED = ('finished', 'fetched', 'cancelled')


def verify_closed(m, current, job, item):
    if (item['bundle_sha256'] != m['bundle_sha256'] or item.get('cluster', m['cluster']) != m['cluster']
            or item['state'] == 'reserved'):
        raise ValueError('Unverified Slurm ledger binding')
    if item['state'] == 'settled':
        if job is None or job != _raw_slurm(m, item['job_id']):
            raise ValueError('Settled Slurm job mismatch')
    elif (job is not None or item['job_id'] is not None or item['used']
          or current['state'] != 'failed_presubmit'):
        raise ValueError('Unverified presubmit rejection')


def prune_pending_entry(cfg, name):
    """Explicit cutover before removing/renaming a drained peer. No ledger rewrite."""
    from ag import autonomy_submission as records, submit
    from ag.locks import submission_lock
    if name == cfg['_cluster'] or name not in shared_clusters(cfg):
        raise ValueError('Select a surviving peer and the old configured entry')
    with submission_lock(cfg), records.machine_lock():
        pending = Pending.open(cfg, initialize=submit._initialize_pending)
        with records._capture_reads():
            audit_pending(pending, None, draining=name)
            usage = records._scan_reservations(cfg, readonly=True)
            if any(item['cluster'] == name and item['state'] != 'finished' for item in usage['placements']):
                raise pending_error()
            if any(item['cluster'] == name for peer in pending.peers() for item in peer.entries.values()):
                raise pending_error()
            from ag import approval
            historical = _audit_ledger(pending, name) if scheduler_kind(cfg) == 'slurm' else {}
            covered = sorted(root for root, names in pending.coverage.items() if name in names)
            pending.retired[name] = dict(coverage=covered, ledger=name in pending.ledgers,
                                         ledger_sha256=approval.digest(historical))
            for root in covered:
                pending.coverage[root].remove(name)
            pending.ledgers.discard(name)
            pending.echoed = {key: row for key, row in pending.echoed.items() if row['cluster'] != name}
        pending.save(dispatch=True)


def _raw_slurm(m, job_id):
    from ag import submission
    if job_id is None:
        return None
    if not isinstance(job_id, str):
        raise ValueError('Invalid Slurm job identity')
    qualified = job_id if ':' in job_id else submission.qualified(m, job_id)
    return submission.raw_job(m, qualified)


def _terminal_receipt(pending, key, m, final):
    from ag import approval
    path = pending_directory(pending.cfg) / ('terminal-' + approval.digest(key) + '.json')
    data = _sealed(dict(schema='ag-pending-terminal/1', account=pending.account, key=key,
                        manifest=approval.digest(m), reservation=pending.entries[key], terminal=final))
    return path, data


def _stage_terminal(pending, m, final):
    # status publishes its terminal status *after* settle. Persist the authorized
    # intent under the caller's publication guard. It grants no release by itself.
    path, data = _terminal_receipt(pending, pending.key(m), m, final)
    fd = disk.directory(path.parent)
    try:
        store = disk.Store(fd)
        try:
            store.exclusive(path.name, disk.encode(data))
        except FileExistsError:
            if store.read(path.name) != disk.encode(data):
                raise pending_error() from None
    finally:
        os.close(fd)


def pending_record(pending, key, row, *, strict=False):
    """Resolve an exact composite key, never search by bare Attempt ID."""
    from ag import attempt, autonomy_submission as records, study
    root, study_id, aid = key.split('/')
    base = Path(pending.roots[root])
    path = study.local_path(base, base / study_id / 'attempts' / aid)
    record = attempt.local_record(path, row['cluster'], scheduler_kind(pending.cfg))
    if record is None:
        raise pending_error()
    m, current, job = record
    if (pending.key(m, root) != key or type(m['cores']) is not int or row['cores'] != m['cores']
            or row['bundle_sha256'] != m['bundle_sha256']
            or row['job_id'] is not None and row['job_id'] != job):
        raise pending_error()
    claim = _read_optional(path / '.submit-claim')
    if claim is None:
        raise pending_error()
    if strict:
        if (claim != records._CLAIM or records._manifest_bytes(path)[1] != m
                or disk.decode(records._read_file(path / 'status.json')) != current):
            raise pending_error()
        if job is not None:
            raw = _read_optional(path / 'submission.json')
            if raw is not None:
                disk.decode(raw)
    return path, m, current, job


@diagnosing(Issue.LEDGER_UNVERIFIED)
def verify_terminal(pending, key, path, m, current, bound, final):
    """Ledger first, index second. Never infer rejection from two absent IDs."""
    from ag import autonomy_submission as records
    receipt, expected = _terminal_receipt(pending, key, m, final)
    if (final['state'] not in ('settled', 'rejected') or final['reserved']
            or final['bundle_sha256'] != m['bundle_sha256']
            or final.get('cluster', m['cluster']) != m['cluster']
            or _read_optional(receipt) != disk.encode(expected)
            or records._read_file(path / '.submit-claim') != records._CLAIM):
        raise ValueError('Unverified terminal ledger publication')
    if final['state'] == 'settled':
        if (bound is None or _raw_slurm(m, final['job_id']) != bound
                or current['state'] in ('prepared', 'failed_presubmit')):
            raise ValueError('Unverified terminal job binding')
    elif (bound is not None or final['job_id'] is not None or final['used']
          or current['state'] != 'failed_presubmit' or os.path.lexists(path / 'submission.json')):
        raise ValueError('Unverified rejection')
    _verify_terminal_owner(pending, path, bound)


def _verify_terminal_owner(pending, path, bound, *, legacy_manual_pbs=False):
    """Use the existing audit read set, or verify a standalone settlement read."""
    from ag import autonomy_submission as records
    with records._capture_reads() if records._CAPTURE_READS.get() is None else nullcontext():
        owner = Path.home() / '.config/ag/autonomy-reservations' / records._filename(path)
        if os.path.lexists(owner):
            record, digest = records._scientific_reservation(path)
            state = records._load_state(path.parent.parent, {}, readonly=True)
            consumed = records._check_consumption(record, digest, state)
            records._owned_audit(path, record, digest)
            if (record['account_sha256'] != pending.account
                    or (consumed['dispatch_started'] is not None) != (bound is not None)
                    or bound is None and consumed['aborted_before_dispatch'] is None):
                raise ValueError('Terminal ownership mismatch')
        else:
            records._remember_absence(owner)
            if legacy_manual_pbs and not os.path.lexists(path / 'submission-summary.json'):
                records._remember_absence(path / 'submission-summary.json')
                current = records._json(records._read_file(path / 'status.json'))
                if (current['state'] != 'failed_presubmit' or current.get('job_id') is not None
                        or os.path.lexists(path / 'submission.json') or not records._manual_terminal_accounting(path)):
                    raise ValueError('Unverified historical PBS presubmit failure')
                records._remember_absence(path / 'submission.json')
            else:
                records.audit(path)


class ReadConflict(ValueError):
    """Only the monitor may retry a proved local publication race."""


@dataclass
class _Generation:
    directory: int
    source: BinaryIO
    info: os.stat_result
    raw: bytes
    value: dict

    @classmethod
    def open(cls, cfg, path, stack):
        # Keep the already-read inode alive until coverage has been checked.
        # A normal budget.write replaces it without modifying the original.
        fd = disk.directory(path.parent)
        stack.callback(os.close, fd)
        source = stack.enter_context(os.fdopen(disk.Store(fd).open(path.name, os.O_RDONLY), 'rb'))
        info = os.fstat(source.fileno())
        raw = source.read()
        if _version(info) != _version(os.fstat(source.fileno())):
            raise ValueError('Budget ledger changed while reading')
        # json.loads(bytes) auto-detects BOM/UTF-16/UTF-32, unlike the
        # original text reader. Never broaden accepted ledger encodings.
        return cls(fd, source, info, raw, _decode_ledger(cfg, raw.decode('utf-8')))

    def published(self, cfg, path, manifest):
        from ag import attempt, autonomy_submission as records
        ledger = ledger_path(cfg)
        old = self.info
        # Unlink changes link count and ctime. The old data and permissions
        # must still be exactly the ones used to check this generation.
        held = os.fstat(self.source.fileno())
        if (held.st_nlink != 0 or held.st_mode != old.st_mode or held.st_mtime_ns != old.st_mtime_ns
                or held.st_uid != old.st_uid or held.st_gid != old.st_gid):
            return False
        self.source.seek(0)
        if self.source.read() != self.raw:
            return False
        with ExitStack() as stack:
            new = _Generation.open(cfg, ledger, stack)
            if (not os.path.samestat(os.fstat(self.directory), os.fstat(new.directory))
                    or new.info.st_dev != old.st_dev or new.info.st_ino == old.st_ino
                    or new.info.st_uid != old.st_uid or stat.S_IMODE(new.info.st_mode) != 0o600
                    or new.info.st_nlink != 1 or new.info.st_mtime_ns < old.st_mtime_ns):
                return False
            # Only reserve()'s exact extension, with no removed, settled or
            # otherwise changed old rows, can explain this particular omission.
            if new.raw != json.dumps(new.value, indent=2).encode():
                return False
            previous, current = self.value['attempts'], new.value['attempts']
            if (path.name not in current or dict(new.value, attempts=previous) != self.value
                    or any(current.get(aid) != row for aid, row in previous.items())):
                return False
            with records._capture_reads():
                for aid in current.keys() - previous.keys():
                    row = current[aid]
                    if row.get('state') != 'reserved' or row.get('used') != 0 or set(row) != {
                            'state', 'used', 'reserved', 'bundle_sha256'}:
                        return False
                    target, frozen, _, _ = _reservation(cfg, aid, row)
                    if aid == path.name and (target != path or manifest != frozen):
                        return False
                    if (records._read_file(target / '.submit-claim') != records._CLAIM
                            or disk.decode(records._read_file(target / 'manifest.json')) != frozen):
                        return False
                    attempt.verified_files(cfg, target, frozen)
            return _version(new.info) == _version(ledger.lstat()) == _version(os.fstat(new.source.fileno()))


def _version(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _require_covered(path, manifest, current, job, rows, *, generation=None, cfg=None):
    from ag import study
    if manifest['attempt_id'] in rows:
        return
    claim = study.local_path(path.parent.parent, path / '.submit-claim')
    claimed = claim.exists()
    if claimed:
        reason = 'claimed Attempt'
    elif job is not None or current['state'] != 'prepared':
        reason = 'submission trace'
    else:
        return
    message = (f'Attempt {path.name} (study {manifest["study_id"]}): '
               f'{reason} missing from budget ledger; human reconciliation required')
    if generation is not None and claimed and generation.published(cfg, path, manifest):
        raise ReadConflict(message)
    raise ValueError(message)


def _check_history(cfg, rows):
    from ag import attempt
    for path, m, current, job in attempt.local_records(cfg['local']['studies_root'], cfg['_cluster'], scheduler_kind(cfg)):
        if rows is not None:
            _require_covered(path, m, current, job, rows)


def _load(cfg, path):
    if path.is_symlink():
        raise ValueError('Budget ledger must not be a symbolic link')
    return _decode_ledger(cfg, path.read_text())


def _decode_ledger(cfg, raw):
    value = disk.decode(raw)
    if not isinstance(value, dict) or value.get('cluster') != cfg['_cluster'] or not isinstance(value.get('attempts'), dict):
        raise ValueError('Invalid cluster budget ledger')
    for aid, row in value['attempts'].items():
        if (not isinstance(row, dict) or row.get('state') not in ('reserved', 'settled', 'rejected')
                or any(type(row.get(k)) is not int or row[k] < 0 for k in ('used', 'reserved'))
                or (row['state'] != 'reserved' and row['reserved'] != 0)
                or (row['state'] == 'reserved' and
                    (not isinstance(row.get('bundle_sha256'), str)
                     or not re.fullmatch(r'[0-9a-f]{64}', row['bundle_sha256'])))):
            raise ValueError(f'Attempt {aid}: invalid budget ledger entry; cannot infer available credit')
    return value


def _reservation(cfg, aid, row):
    from ag import attempt
    path = attempt.find(cfg, aid)
    record = attempt.local_record(path, cfg['_cluster'], scheduler_kind(cfg))
    if record is None:
        raise ValueError(f'Attempt {aid}: budget/core reservation cluster mismatch')
    manifest = record[0]
    if (manifest['bundle_sha256'] != row['bundle_sha256'] or type(manifest['cores']) is not int
            or manifest['cores'] < 1 or row['reserved'] != requested(manifest)):
        raise ValueError(f'Attempt {aid}: budget/core reservation identity differs from the frozen manifest')
    return path, *record


def _owned_submission_paths(cfg, rows):
    from ag import attempt, study, autonomy_submission as accounting

    root = str(Path(cfg['local']['studies_root']).absolute())
    location = Path.home() / '.config/ag/autonomy-reservations'
    candidates = set()
    with accounting._capture_reads() as reads:
        with ExitStack() as stack:
            try:
                store = stack.enter_context(accounting._registry(location.name))
            except FileNotFoundError:
                return candidates
            reads.directory(location, store.fd)
            for name in os.listdir(store.fd):
                raw = accounting._read_file(location / name)
                record = disk.decode(raw)
                if (not isinstance(record, dict) or record.get('schema') != accounting.RESERVATION_SCHEMA
                        or not isinstance(record.get('studies_root'), str)
                        or not isinstance(record.get('attempt_id'), str)):
                    raise ValueError('Invalid autonomous reservation index evidence')
                if record['studies_root'] != root or record['attempt_id'] in rows:
                    continue
                path = study.local_path(root, Path(root) / study.identifier(record['study_id']) /
                                        'attempts' / study.identifier(record['attempt_id']))
                if name != accounting._filename(path) or raw != disk.encode(record):
                    raise ValueError('Invalid autonomous reservation index identity')
                # A named sibling can be historical PBS data on an older
                # APFS mount. Only recheck directory binding for this ledger.
                if attempt.read_manifest(path).get('cluster', 'default') == cfg['_cluster']:
                    candidates.add(accounting._record_path(record))
    return candidates


def read(cfg, *, full=False, monitor=False):
    with ExitStack() as stack:
        return _read(cfg, full, stack if monitor and not full else None)


def _read(cfg, full, monitor_stack):
    from ag import attempt, autonomy_submission
    generation = None
    try:
        if monitor_stack is None:
            value = _load(cfg, ledger_path(cfg))
        else:
            generation = _Generation.open(cfg, ledger_path(cfg), monitor_stack)
            value = generation.value
    except FileNotFoundError:
        # An absent ledger is empty only when no submission evidence exists.
        try:
            _check_history(cfg, {})
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
            raise ValueError(f'Cluster {cfg["_cluster"]}: budget ledger missing; {redact_stderr(exc, cfg)}；'
                             '从备份或原配置目录找回该入口的台账；找不到则停止并交给负责人核对') from None
        return dict(cluster=cfg['_cluster'], attempts={})
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
        # Diagnose against all available local records, but never use them to
        # synthesize a valid or empty ledger when the on-disk ledger is damaged.
        try:
            _check_history(cfg, None)
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as history:
            raise exc from history
        raise

    rows = value['attempts']
    if full:
        _check_history(cfg, rows)
    try:
        for aid, row in rows.items():
            if row['state'] == 'reserved':
                _reservation(cfg, aid, row)
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
        if not full:
            try:
                _check_history(cfg, rows)
            except (OSError, ValueError, KeyError, AttributeError, TypeError) as history:
                raise exc from history
        raise
    if not full:
        candidates = autonomy_submission.registered_submission_paths(cfg, known=rows, monitor=generation is not None)
        candidates.update(_owned_submission_paths(cfg, rows))
        for path in sorted(candidates):
            record = attempt.local_record(path, cfg['_cluster'], scheduler_kind(cfg))
            if record is not None:
                _require_covered(path, *record, rows, generation=generation, cfg=cfg)
    return value


def totals(cfg, *, ledger=None):
    ledger = read(cfg) if ledger is None else ledger
    return (sum(v['used'] for v in ledger['attempts'].values()),
            sum(v['reserved'] for v in ledger['attempts'].values()))


def public_summary(cfg):
    """The local estimate is not a platform balance; stop publishing a budget."""
    return None


def check(cfg, amount, *, ledger=None):
    """Retained for callers; budget_core_hours no longer gates submission."""
    return None


def summary(cfg, amount):
    return f'本次最多消耗 {amount / 3600:g} 核时（核数 × walltime；实际以平台计费为准）'


@diagnosing(Issue.LEDGER_UNVERIFIED)
def write(cfg, ledger):
    path = ledger_path(cfg)
    fd, temporary = tempfile.mkstemp(prefix='.budget-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as handle:
            json.dump(ledger, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@diagnosing(Issue.LEDGER_UNVERIFIED)
def reserve(cfg, m, ledger):
    if m['attempt_id'] in ledger['attempts']:
        raise ValueError('Attempt budget reservation already exists; do not resubmit')
    check(cfg, requested(m), ledger=ledger)
    ledger['attempts'][m['attempt_id']] = dict(state='reserved', used=0, reserved=requested(m),
                                             bundle_sha256=m['bundle_sha256'])
    write(cfg, ledger)


@diagnosing(Issue.LEDGER_UNVERIFIED)
def _settlement_ledger(cfg, m, job_id, rejected):
    """Check one existing reservation without discovering other submissions."""
    from ag import attempt, study, submission
    try:
        ledger = _load(cfg, ledger_path(cfg))
    except FileNotFoundError as exc:
        raise ValueError('Budget ledger missing; cannot settle reservation') from exc
    aid = study.identifier(m['attempt_id'])
    row = ledger['attempts'].get(aid)
    if (row is None or row.get('bundle_sha256') != m['bundle_sha256']
            or m.get('cluster') != cfg['_cluster'] or row.get('cluster', cfg['_cluster']) != cfg['_cluster']):
        raise ValueError('Budget reservation missing or mismatched')

    # reserve() precedes sbatch, so the binding normally lives in submission.json,
    # not in the reserved row. Recheck it without searching other studies.
    root = study.locate(cfg, m['study_id'])
    path = study.local_path(root, root / 'attempts' / aid)
    record = attempt.local_record(path, cfg['_cluster'], scheduler_kind(cfg))
    if (record is None or record[0] != m or type(m['cores']) is not int or m['cores'] < 1
            or (row['state'] == 'reserved' and (row['used'] or row['reserved'] != requested(m)))):
        raise ValueError('Budget reservation differs from the frozen manifest')
    bound = record[2]
    if rejected:
        if bound is not None or job_id is not None or record[1]['state'] != 'failed_presubmit':
            raise ValueError('Cannot reject without positive presubmit failure evidence')
    elif bound is None or job_id not in (bound, submission.qualified(m, bound)):
        raise ValueError('Budget settlement job binding mismatch')
    if row.get('job_id') is not None and _raw_slurm(m, row['job_id']) != _raw_slurm(m, job_id):
        raise ValueError('Conflicting budget settlement job')
    return ledger, row


def settle(cfg, m, elapsed=None, *, rejected=False, job_id=None, publication=None):
    from ag.locks import submission_lock
    with submission_lock(cfg):
        # Recheck after waiting for the config mutex, before any local write.
        # The optional guard takes machine -> study locks; no remote IO occurs.
        with publication() if publication is not None else nullcontext():
            ledger, row = _settlement_ledger(cfg, m, job_id, rejected)
            final = dict(state='rejected' if rejected else 'settled', reserved=0,
                         used=0 if rejected else m['cores'] * seconds(elapsed),
                         bundle_sha256=m['bundle_sha256'], job_id=job_id)
            if row['state'] == 'settled' and not rejected and row.get('job_id') is not None:
                final['job_id'] = row['job_id']  # Same verified raw or qualified ID.
            if row != final and row['state'] != 'reserved':
                raise Issue.LEDGER_UNVERIFIED.mark(
                    ValueError('Conflicting budget settlement; human reconciliation required'), Scope.TARGET)
            # Legacy accounts may not have crossed the admission cutover yet.
            pending = Pending.inspect(cfg)
            key = pending.key(m)
            if any(other != key and other.split('/')[-1] == m['attempt_id'] and item['cluster'] == m['cluster']
                   for other, item in (pending.entries | pending.echoed).items()):
                raise Issue.LEDGER_UNVERIFIED.mark(ValueError('Ambiguous Slurm settlement across roots'))
            retire = key in pending.entries
            if retire:
                pending.check(m)
                job = _raw_slurm(m, job_id)
                if pending.entries[key]['job_id'] not in (None, job):
                    raise pending_error()
                if row != final:
                    _stage_terminal(pending, m, final)
                    if rejected:
                        verify_terminal(pending, key, *pending_record(pending, key, pending.entries[key]), final)
                else:
                    verify_terminal(pending, key, *pending_record(pending, key, pending.entries[key]), final)
                pending.remove(m, job)
            if row != final:
                ledger['attempts'][m['attempt_id']] = final
                write(cfg, ledger)
            if retire:
                pending.save()


def expiry_warning(cfg, today=None):
    if not cfg.get('expires'):
        return None
    remaining = (date.fromisoformat(cfg['expires']) - (today or date.today())).days
    if remaining <= 14:
        return '资源即将到期，请先 fetch 全部结果' if remaining >= 0 else '资源已到期，请先 fetch 全部结果'
    return None


@diagnosing(Issue.LEDGER_UNVERIFIED)
def reject(cfg, m, ledger):
    """Caller already holds submission_lock; only certain presubmit failure."""
    row = ledger['attempts'][m['attempt_id']]
    if row['state'] != 'reserved':
        raise ValueError('Cannot release an unreserved Attempt')
    ledger['attempts'][m['attempt_id']] = dict(state='rejected', reserved=0, used=0,
                                             bundle_sha256=m['bundle_sha256'], job_id=None)
    pending = Pending.inspect(cfg)
    if pending.key(m) in pending.entries:
        pending.check(m)
        _stage_terminal(pending, m, ledger['attempts'][m['attempt_id']])
    write(cfg, ledger)


def unobserved_cores(cfg, jobs, ledger, *, exclude=None):
    """squeue readback may lag across separate submit invocations, not just a batch.

    Reserve still-unsettled local jobs absent from the queue. An UNKNOWN job
    without a bound ID is conservatively counted until read-only reconciliation.
    """
    from ag import autonomy_submission, submission
    study_states = {}
    visible = {job['job_id']: job for job in jobs}
    cores = 0
    for aid, row in ledger['attempts'].items():
        if row['state'] != 'reserved' or aid == exclude:
            continue
        path, m, local, job = _reservation(cfg, aid, row)
        observed = visible.get(job)
        if observed is not None and observed.get('name') != m['attempt_id']:
            raise ValueError(f'Attempt {aid}: scheduler/core reservation identity mismatch')
        if observed is None:
            if job is not None and local.get('queue_handoff') == 'departed':
                root = path.parent.parent
                with autonomy_submission._capture_reads():
                    if root not in study_states:
                        study_states[root] = autonomy_submission._load_state(root, {}, readonly=True)
                    handoff = (study_states[root] or {}).get('queue_handoffs', {}).get(aid)
                    if handoff and autonomy_submission.verified_departure(path, submission.qualified(m, job),
                            study_states[root], account_sha256=autonomy_submission.account_identity(cfg)):
                        continue
            cores += m['cores']
    return cores


def shared_ledgers(cfg, *, full=False, monitor=False):
    """Read peers only, under submit's existing config-directory lock.

    A missing ledger may start empty only without any local submission trace.
    Reading never creates peer ledgers; reserve() writes only the target entry.
    """
    ledgers = {}
    for name, entry in shared_clusters(cfg).items():
        try:
            ledgers[name] = read(entry, full=full, monitor=monitor)
        except (_writer_reads.WriterAppend, ReadConflict) as exc:
            message = f'Cluster {name}: cannot read budget-{name}.json ({redact_stderr(exc, entry)})'
            raise ReadConflict(message) from exc
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
            raise ValueError(f'Cluster {name}: cannot read budget-{name}.json ({redact_stderr(exc, entry)})') from None
    return ledgers


def shared_unobserved_cores(cfg, jobs, ledgers, *, exclude=None):
    cores = 0
    for name, entry in shared_clusters(cfg).items():
        try:
            cores += unobserved_cores(entry, jobs, ledgers[name],
                                     exclude=exclude if name == cfg['_cluster'] else None)
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
            raise ValueError(f'Cluster {name}: cannot account for budget-{name}.json ({redact_stderr(exc, entry)})') from None
    return cores
