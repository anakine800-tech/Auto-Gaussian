"""Local per-entry accounting; ambiguity never frees reserved cores.

Persist the reservation before remote writes, so a lost sbatch reply cannot
make the same credit available for another job. Callers serialize with the
existing submission lock; reconciliation takes that same lock.
"""
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import date
from enum import Enum, StrEnum
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import BinaryIO

from ag import _autonomy_store as disk, _writer_reads
from ag.config import cluster_name, scheduler_kind, shared_clusters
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


@dataclass
class Pending:
    """One account under submit.lock. The directory marks completed or interrupted initialization."""
    cfg: dict
    rows: dict
    ledgers: set
    coverage: dict

    @property
    def root(self):
        from ag import approval
        return approval.digest(str(Path(self.cfg['local']['studies_root']).absolute()))

    def extend(self, initialize):
        # Adding a peer or using another studies root must neither forget
        # existing holds nor give the new scope an implicit empty inventory.
        peers = shared_clusters(self.cfg)
        known = self.coverage.get(self.root, [])
        missing = peers.keys() - set(known)
        if not missing:
            return False
        initialize(self, {name: peers[name] for name in sorted(missing)})
        self.coverage[self.root] = sorted(peers)
        return True

    @classmethod
    @diagnosing(Issue.PENDING_CORRUPT)
    def open(cls, cfg, *, initialize=None):
        from ag import approval, study
        path = pending_directory(cfg)
        try:
            fd = disk.directory(path)
        except FileNotFoundError:
            if initialize is None:
                raise pending_error() from None
            pending = cls(cfg, {}, set(), {})
            pending.extend(initialize)
            # Never publish an empty substitute if the initial audit failed.
            parent = disk.directory(path.parent)
            try:
                os.mkdir(path.name, 0o700, dir_fd=parent)
                os.fsync(parent)
            finally:
                os.close(parent)
            pending.save()
            return pending
        except TransportError:
            raise
        except OSError as exc:
            raise Issue.LOCAL_IO_FAILED.mark(ValueError(PENDING_ERROR), Scope.TARGET) from exc
        try:
            raw = disk.Store(fd).read('state.json')
            value = disk.decode(raw)
            pending = cls(cfg, value['attempts'], set(value['ledgers']), value['coverage'])
            if raw != disk.encode(pending.payload()) or not isinstance(pending.rows, dict):
                raise ValueError
            peers = shared_clusters(cfg)
            if (not pending.ledgers <= peers.keys() or not isinstance(pending.coverage, dict)
                    or not pending.coverage or any(not re.fullmatch('[0-9a-f]{64}', root)
                    or not names or names != sorted(set(names)) or not set(names) <= peers.keys()
                    for root, names in pending.coverage.items())):
                raise ValueError
            for aid, row in pending.rows.items():
                study.identifier(aid)
                study.identifier(row['study_id'])
                approval.timestamp(row['timestamp'])
                if (set(row) != {'cluster', 'root', 'study_id', 'cores', 'bundle_sha256', 'job_id', 'state', 'timestamp'}
                        or row['cluster'] not in pending.coverage[row['root']]
                        or type(row['cores']) is not int or row['cores'] < 1
                        or not re.fullmatch('[0-9a-f]{64}', row['bundle_sha256'])
                        or row['state'] not in ('dispatching', 'unknown', 'submitted')
                        or (row['job_id'] is not None and not isinstance(row['job_id'], str))
                        or (row['state'] == 'submitted') != (row['job_id'] is not None)):
                    raise ValueError
        except TransportError:
            raise
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            if isinstance(exc, OSError) and not isinstance(exc, FileNotFoundError):
                raise Issue.LOCAL_IO_FAILED.mark(ValueError(PENDING_ERROR), Scope.TARGET) from exc
            raise pending_error() from exc
        finally:
            os.close(fd)
        if initialize is not None and pending.extend(initialize):
            pending.save()
        return pending

    def payload(self):
        from ag import approval
        data = dict(schema='ag-pending/1', account=pending_directory(self.cfg).name,
                    coverage=self.coverage, ledgers=sorted(self.ledgers), attempts=self.rows)
        return dict(data, sha256=approval.digest(data))

    @diagnosing(Issue.PENDING_CORRUPT)
    def save(self):
        fd = disk.directory(pending_directory(self.cfg))
        try:
            disk.Store(fd).publish(self.payload())
        finally:
            os.close(fd)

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
            raise Issue.LEDGER_UNVERIFIED.mark(ValueError(PENDING_ERROR), scope)
        return row

    def add(self, m, *, job_id=None, state='dispatching'):
        from ag import journal
        aid = m['attempt_id']
        if aid in self.rows:
            raise pending_error()
        self.rows[aid] = dict(cluster=m.get('cluster', 'default'), root=self.root, study_id=m['study_id'],
                              cores=m['cores'], bundle_sha256=m['bundle_sha256'], job_id=job_id,
                              state='submitted' if job_id else state, timestamp=journal.now())

    def check(self, m, *, scope=Scope.TARGET):
        row = self.rows.get(m['attempt_id'])
        if (row is None or row['root'] != self.root or row['cluster'] != m.get('cluster', 'default')
                or row['study_id'] != m['study_id']
                or row['cores'] != m['cores'] or row['bundle_sha256'] != m['bundle_sha256']):
            raise pending_error(scope)
        return row

    def remove(self, m, job):
        row = self.check(m)
        if row['job_id'] is not None and row['job_id'] != job:
            raise pending_error()
        del self.rows[m['attempt_id']]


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
        if bound is not None or job_id is not None:
            raise ValueError('Cannot reject a bound budget reservation')
    elif bound is None or job_id not in (bound, submission.qualified(m, bound)):
        raise ValueError('Budget settlement job binding mismatch')
    if row.get('job_id') is not None and row['job_id'] != job_id:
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
            if row != final and row['state'] != 'reserved':
                raise Issue.LEDGER_UNVERIFIED.mark(
                    ValueError('Conflicting budget settlement; human reconciliation required'), Scope.TARGET)
            # Legacy accounts may not have crossed the admission cutover yet.
            pending = Pending.open(cfg) if os.path.lexists(pending_directory(cfg)) else None
            retire = pending is not None and m['attempt_id'] in pending.rows
            if retire:
                pending.remove(m, job_id.split(':')[-1] if job_id else None)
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
