"""Verified output collection and exclusive supplemental fetches."""
from datetime import datetime, timezone
from contextlib import ExitStack, contextmanager, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import re
import sys
import time
import fcntl
import stat
from ag import attempt, journal, state, study, remote, status, submission, slurm, __version__
from ag.config import for_manifest
from ag.transport import TransportError, SSHTransport, bound_transport, require_ok, run_probes
from ag.submit import _file_metadata


# Multiwfn can declare more than a thousand outputs. Keep pinned descriptors
# for ordinary groups, then use per-file revalidation for larger collections.
MAX_STAGED_DESCRIPTORS = 128
_EMPTY_FILE = (0, sha256(b'').hexdigest())


def _facts_reason(exc, path, *, conflict=False):
    """Keep one bounded diagnostic without exposing local absolute paths."""
    message = str(exc).splitlines()[0] if str(exc) else ''
    root = path.parent.parent
    # SSH redaction needs connection configuration; automatic facts is local.
    # Replace study paths first (including quoted paths with spaces), then
    # discard any other absolute path and the remainder of its diagnostic.
    for prefix in sorted({str(root.absolute()), str(root.resolve())}, key=len, reverse=True):
        message = message.replace(prefix + os.sep, '')
        message = message.replace(prefix, '.')
    message = re.sub(r'(?<![\w./])(?:/|[A-Za-z]:[\\/]|\\\\).*', '[path omitted]', message)
    return (message if conflict else f'{type(exc).__name__}: {message}')[:300]


def auto_facts(path, *, skip=None, publication=None):
    """Best-effort local parsing after a successful CLI fetch; never refresh."""
    path = Path(path)
    from ag.autonomy import PublicationRefused
    if skip is not None:
        result = dict(status='skipped', reason=skip)
    else:
        try:
            from ag.facts import FactsConflictError, build_facts
            existed = (path / 'facts.json').exists()
            options = {'publication': publication} if publication is not None else {}
            build_facts(path, refresh=False, **options)
            result = dict(status='unchanged' if existed else 'written')
        except PublicationRefused:
            raise
        except ImportError:
            result = dict(status='skipped', reason='dependency-unavailable')
        except Exception as exc:
            conflict = isinstance(exc, FactsConflictError)
            result = dict(status='conflict' if conflict else 'failed',
                          reason=_facts_reason(exc, path, conflict=conflict))
    try:
        with (publication or nullcontext)():
            if result['status'] == 'conflict':
                print('取回已成功；facts 与已有证据冲突，未覆盖；请人工核对后使用 ag facts --refresh。', file=sys.stderr)
            elif result['status'] == 'failed':
                print('取回已成功；自动 facts 解析失败，请核对 facts.reason 后手动运行 ag facts。', file=sys.stderr)
            journal.append(path.parent.parent, 'facts', path.name, 'auto', result)
    except PublicationRefused:
        raise
    except Exception:
        # A full/unwritable journal must not turn a completed fetch into failure.
        print('取回已成功；自动 facts 的 journal 记录写入失败，请保留本次输出并人工核对。', file=sys.stderr)
    return result


class _IncompleteSSHTransport(SSHTransport):
    """Keep read-only enforcement, but fail T47 on the first connection error.

    A recovered retry must not hide the uncertainty that T47 requires reporting.
    Ordinary fetch/status retain the existing transport and retry behavior.
    """
    def __init__(self, cfg):
        super().__init__(cfg, read_only=True)

    def _perform(self, operation):
        return operation()


def fetch(cfg, path, transport, *, add_missing=False, incomplete=False, publication=None):
    cfg = for_manifest(cfg, attempt.read_manifest(path))
    transport = bound_transport(transport, cfg)
    if incomplete and add_missing:
        raise ValueError('--incomplete and --add-missing are mutually exclusive')
    if list(path.glob('fetch-incomplete-*.json')):
        raise FileExistsError('Incomplete fetch record already exists; outputs cannot be overwritten or supplemented')
    if incomplete:
        if isinstance(transport, SSHTransport):
            transport = _IncompleteSSHTransport(cfg)
        if hasattr(transport, 'record_to'):
            transport.record_to([])
        return _incomplete(cfg, path, transport, publication=publication)
    if add_missing:
        # Supplement records must not rewrite status or the original journal,
        # including the transport's usual SSH failure annotations.
        if hasattr(transport, 'record_to'):
            transport.record_to([])
        return _add_missing(cfg, path, transport, publication=publication)
    if hasattr(transport, 'record_to'):
        # A transport error must not append Attempt evidence after lease loss.
        transport.record_to([] if publication is not None else [path])
    m = attempt.read_manifest(path)
    with (publication or nullcontext)():
        journal.append(path.parent.parent, 'fetch', path.name, 'requested')
    if state.read(path)['state'] != 'finished':
        raise ValueError('Only a finished Attempt can be fetched')
    names = remote.output_names(m)
    output = study.local_path(Path(cfg['local']['studies_root']), path / 'outputs')
    for name in names:
        if (output / name).exists() or (output / name).is_symlink():
            raise FileExistsError('Output already exists; fetch will not overwrite')
    partial = study.local_path(Path(cfg['local']['studies_root']), output / '.partial')
    partial.mkdir(exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='fetch-', dir=partial))
    # Retain partial evidence on error. Do not publish any file until all verify.
    before = _remote_outputs(cfg, m, transport)
    root = Path(cfg['local']['studies_root'])
    with ExitStack() as handles:
        staged = _download_outputs(cfg, m, transport, stage, before, handles,
                                   skip_verified_empty=True)
        _recheck_staged(root, staged, before)
        if _remote_outputs(cfg, m, transport) != before:
            raise ValueError('Downloaded file hash/size mismatch or remote output changed; stop')
        with (publication or nullcontext)():
            if state.read(path)['state'] != 'finished' or attempt.read_manifest(path) != m:
                raise ValueError('Local Attempt changed during fetch')
            if list(path.glob('fetch-incomplete-*.json')):
                raise FileExistsError('Incomplete fetch record appeared during download')
            _publish_outputs(root, output, staged)
            result = state.write(path, 'fetched', exit_status=state.read(path).get('exit_status'))
            journal.append(path.parent.parent, 'fetch', path.name, detail={'files': names})
    reminder = None
    if result.get('scheduler_residue'):
        reminder = (f'结果已取回；最近状态观察仍有 PBS 调度器残留。先用 ag status {path.name} 核查；'
                    f'若仍残留，可以用 ag cancel {path.name} 清理。'
                    '需人明确授权并亲手点击 Mac 系统对话框，只取消 status.json 中记录的确切作业号；不会自动取消。')
    return dict(attempt_id=path.name, files=names, cleanup_hint=reminder, **result)


def _remote_outputs(cfg, manifest, transport, *, incomplete=False):
    names = remote.output_names(manifest)
    directory = remote.attempt_dir(cfg, manifest)
    outputs = {}
    # Keep the SSH argument below its per-argument limit for dynamic output
    # sets (e.g. Multiwfn). Every chunk is local to the same side of the transfer.
    def collect(chunk):
        command = remote.fetch_probes(cfg, manifest, chunk, incomplete=incomplete)
        if len(command.text.encode()) >= 64 * 1024:
            if len(chunk) == 1:
                raise ValueError('Fetch probe exceeds 64 KiB; shorten configured path')
            mid = len(chunk) // 2
            collect(chunk[:mid])
            collect(chunk[mid:])
            return
        try:
            sections = run_probes(transport, command)
        except TransportError as exc:
            raise type(exc)(f'Cannot verify remote outputs (无法核实): {exc}') from exc
        for index, name in enumerate(chunk):
            section = sections[f'file_{index}']
            if incomplete:
                raw = require_ok(section, f'Cannot verify remote output {name} (无法核实)')
                if raw == 'absent\n':
                    outputs[name] = None
                    continue
                stamp, sep, digest = raw.partition('\n')
                match = re.fullmatch(r'(\d+) (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)? [+-]\d{4})', stamp)
                if not sep or not match:
                    raise ValueError(f'Cannot verify remote output {name}: invalid size/mtime')
                size, digest = _file_metadata(match[1] + '\n' + digest, directory + '/' + name)
                outputs[name] = dict(size=size, mtime=match[2], sha256=digest)
            else:
                try:
                    raw = require_ok(section, 'remote file verification')
                    outputs[name] = _file_metadata(raw, directory + '/' + name)
                except (ValueError, TransportError) as exc:
                    raise type(exc)(f'Cannot verify declared remote output {name} '
                                    f'(missing, unreadable or failed verification): {exc}') from exc
    collect(names)
    return outputs


def _download_outputs(cfg, manifest, transport, stage, expected, handles, *, skip_verified_empty=False):
    root = Path(cfg['local']['studies_root'])
    retain = len(expected) <= MAX_STAGED_DESCRIPTORS
    staged = {}
    for name, metadata in expected.items():
        target = stage / name
        # Normal probes require a successful, path-bound response for every
        # declared file. Only replace the transfer, never either verification.
        if skip_verified_empty and metadata == _EMPTY_FILE:
            fd = os.open(study.local_path(root, target),
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        else:
            transport.download(manifest, name, target)
        with nullcontext(handles) if retain else ExitStack() as descriptors:
            try:
                path, handle, identity = _local_matches(root, target, name, metadata, descriptors, sync=True)
            except ValueError as exc:
                raise ValueError(f'Downloaded file hash/size mismatch or remote output changed: {name}; stop') from exc
            staged[name] = path, handle if retain else None, identity
    return staged


def _recheck_staged(root, staged, expected):
    # Re-read actual bytes for proofs whose descriptors were released. Keep
    # this outside the publication guard even for large cube collections.
    for name, proof in staged.items():
        path, handle, identity = proof
        if handle is None:
            with ExitStack() as handles:
                _unchanged_output(root, proof)
                if _local_matches(root, path, name, expected[name], handles)[2] != identity:
                    raise ValueError(f'Local output changed before publication: {name}')


def _output_identity(info):
    # ctime detects writes even when a writer restores the old size and mtime.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _local_matches(root, target, name, expected, handles, *, sync=False):
    """Hash outside publication, retaining the inode until the short commit."""
    target = study.local_path(root, target)
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    handle = handles.enter_context(os.fdopen(fd, 'rb'))
    before = _output_identity(os.fstat(fd))
    if not stat.S_ISREG(before[2]):
        raise ValueError(f'Output is not a regular file: {name}')
    digest, size = sha256(), 0
    while block := handle.read(1024 * 1024):
        digest.update(block)
        size += len(block)
    if sync:
        # The downloaded file is already staged on the destination filesystem;
        # finish its data IO before acquiring the publication guard.
        os.fsync(fd)
    if _output_identity(os.fstat(fd)) != before:
        raise ValueError(f'Local output changed during verification: {name}')
    actual = size, digest.hexdigest()
    if actual != expected:
        raise ValueError(f'Existing output mismatch: {name}; '
                         f'local size={actual[0]} sha256={actual[1]}; '
                         f'remote size={expected[0]} sha256={expected[1]}')
    return target, handle, before


def _unchanged_output(root, proof):
    target, handle, identity = proof
    target = study.local_path(root, target)
    if ((handle is not None and _output_identity(os.fstat(handle.fileno())) != identity)
            or _output_identity(target.stat(follow_symlinks=False)) != identity):
        raise ValueError(f'Local output changed before publication: {target.name}')


@contextmanager
def _pinned_for_publication(root, proof):
    path, handle, identity = proof
    if handle is not None:
        yield proof
    else:
        target = study.local_path(root, path)
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as reopened:
            yield target, reopened, identity


def _verify_link(target, proof):
    linked = _output_identity(target.stat(follow_symlinks=False))
    source = _output_identity(os.fstat(proof[1].fileno()))
    before = proof[2]
    # Only link count and ctime may change after exclusive publication.
    if (linked[:3] != before[:3] or linked[3] != before[3] + 1
            or linked[4:6] != before[4:6] or linked != source):
        raise ValueError(f'Local output changed during publication: {target.name}')


def _publish_outputs(root, output, staged, *, receipt=None):
    for proof in staged.values():
        _unchanged_output(root, proof)
    published = []
    try:
        for name, proof in staged.items():
            target = study.local_path(root, output / name)
            with _pinned_for_publication(root, proof) as pinned:
                _unchanged_output(root, pinned)
                os.link(pinned[0], target, follow_symlinks=False)
                published.append((pinned[0], target))
                _verify_link(target, pinned)
        if receipt is not None:
            os.link(receipt[0], receipt[1], follow_symlinks=False)
    except (OSError, ValueError):
        for source, target in reversed(published):
            if not target.is_symlink() and target.exists() and os.path.samestat(source.stat(), target.stat()):
                target.unlink()
        raise


def _add_missing(cfg, path, transport, *, publication=None):
    current = state.read(path)
    if current['state'] != 'fetched':
        raise ValueError('--add-missing requires a fetched Attempt')
    manifest = attempt.read_manifest(path)
    names = remote.output_names(manifest)
    root = Path(cfg['local']['studies_root'])
    output = study.local_path(root, path / 'outputs')
    # Preflight every remote file and every existing local file before download.
    expected = _remote_outputs(cfg, manifest, transport)
    missing, existing = [], {}
    with ExitStack() as handles:
        for name in names:
            target = study.local_path(root, output / name)
            if target.exists():
                existing[name] = _local_matches(root, target, name, expected[name], handles)
            else:
                missing.append(name)
        if not missing:
            with (publication or nullcontext)():
                if state.read(path) != current or attempt.read_manifest(path) != manifest:
                    raise ValueError('Local Attempt changed during supplemental fetch')
                for proof in existing.values():
                    _unchanged_output(root, proof)
                return dict(attempt_id=path.name, files=[], message='没有可补取的文件', **current)

        partial = study.local_path(root, output / '.partial')
        partial.mkdir(exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix='fetch-add-missing-', dir=partial))
        staged = {}
        for name in missing:
            transport.download(manifest, name, stage / name)
            staged[name] = _local_matches(root, stage / name, name, expected[name], handles, sync=True)
        # Do not publish a supplement against evidence changed during download.
        after = _remote_outputs(cfg, manifest, transport)
        for name in names:
            if after[name] != expected[name]:
                raise ValueError(f'Remote output changed during fetch: {name}; stop')
        for name, proof in existing.items():
            _unchanged_output(root, proof)
            _local_matches(root, output / name, name, expected[name], handles)

        now = datetime.now(timezone.utc)
        record_name = 'fetch-add-missing-' + now.strftime('%Y%m%dT%H%M%S%fZ') + '.json'
        record = dict(attempt_id=path.name, created_at=now.isoformat(), files=missing,
                      outputs={name: dict(size=size, sha256=digest)
                               for name, (size, digest) in expected.items()})
        # Only metadata, exclusive links and the small receipt remain under the
        # guard. Keep pinned descriptors so inode reuse cannot pass this check.
        # A collision or partial IO failure retains evidence, never overwrites.
        with (publication or nullcontext)():
            if state.read(path) != current or attempt.read_manifest(path) != manifest:
                raise ValueError('Local Attempt changed during supplemental fetch')
            if list(path.glob('fetch-incomplete-*.json')):
                raise FileExistsError('Incomplete fetch record appeared during download')
            for proof in (*existing.values(), *staged.values()):
                _unchanged_output(root, proof)
            with study.local_path(root, path / record_name).open('xb') as handle:
                for name in missing:
                    target = study.local_path(root, output / name)
                    _unchanged_output(root, staged[name])
                    os.link(staged[name][0], target, follow_symlinks=False)
                    _verify_link(target, staged[name])
                for proof in existing.values():
                    _unchanged_output(root, proof)
                handle.write((json.dumps(record, ensure_ascii=False, indent=2) + '\n').encode())
                handle.flush()
                os.fsync(handle.fileno())
    return dict(attempt_id=path.name, files=missing, record=record_name, **current)


def _presence(outputs):
    return {name: None if value is None else {key: value[key] for key in ('size', 'mtime')}
            for name, value in outputs.items()}


def gaussian_terminal_tail(data, *, truncated=False):
    # Exclude an initial partial line and require the last Gaussian event to be
    # termination. Gaussian can print timing/file lengths after an error exit.
    lines = data.partition(b'\n')[2].splitlines() if truncated else data.splitlines()
    for line in reversed(lines):
        line = line.strip()
        if not line or line.startswith((b'Job cpu time:', b'Elapsed time:', b'File lengths (MBytes):')):
            continue
        if re.fullmatch(rb'Normal termination of Gaussian(?: [^\r\n]+)?', line):
            return 'normal'
        if re.fullmatch(rb'Error termination(?:[ .].*)?', line):
            return 'error'
        break
    return None


def _end_evidence(cfg, path, manifest, current, transport):
    job = submission.verified_job(path, manifest, current)
    if current['state'] == 'cancelled':
        if status.read_receipt(cfg, manifest, transport, 'ag-exit.json', job) is not None:
            raise ValueError('Exit receipt exists; use ordinary status/fetch')
    if manifest.get('scheduler') == 'slurm':
        username = require_ok(transport.run(remote.identity()), 'identity').strip()
        remote.slurm_token(username)
        result = transport.run(remote.slurm_jobs(job))
        # Match status: a purged exact job may produce this diagnostic instead
        # of an empty queue. Only sacct below can establish terminal evidence.
        if result.returncode and result.returncode != 255 and 'Invalid job id specified' in result.stderr:
            active = []
        else:
            active = slurm.parse_queue(require_ok(result, 'squeue exact job'))
        if active:
            raise ValueError('Job still present in squeue; incomplete fetch refused')
        raw = require_ok(transport.run(remote.slurm_accounting(job)), 'sacct exact job')
        rows = slurm.parse_accounting(raw, job, name=manifest['attempt_id'], username=username)
        if len(rows) != 1 or rows[0]['state'] not in {
                'TIMEOUT', 'CANCELLED', 'FAILED', 'OUT_OF_MEMORY', 'NODE_FAIL', 'COMPLETED'}:
            raise ValueError('Incomplete fetch requires a supported sacct terminal state')
        evidence = dict(scheduler='slurm', at=time.time(), queue_absent=True, accounting=rows[0])
        return evidence
    observations = current.get('incomplete_observations', [])
    from ag.config import incomplete_observe_interval, PBS_SHORT_OBSERVATION_SECONDS
    interval = incomplete_observe_interval(cfg)
    if len(observations) != 2:
        raise ValueError('PBS requires two inactive status observations')
    first, last = observations
    now = time.time()
    if (not all(type(o.get('at')) in (int, float) and 0 <= o['at'] <= now
                and o.get('job_id') == job and o.get('scheduler_state') in (None, 'C')
                and 'exit_receipt' in o and o['exit_receipt'] is None for o in observations)
            or last['at'] - first['at'] < PBS_SHORT_OBSERVATION_SECONDS
            or first.get('outputs') != last.get('outputs')):
        raise ValueError('PBS requires two stable inactive observations at least '
                         f'{PBS_SHORT_OBSERVATION_SECONDS} seconds apart')
    short = last['at'] - first['at'] < interval
    if short:
        from ag.snapshot import _decode
        log = remote.output_names(manifest)[0]
        observed = last['outputs'].get(log)
        if manifest['template'] not in ('gaussian', 'gaussian-cp') or not observed:
            raise ValueError(f'PBS requires stable observations across {interval} seconds')
        limit = 8192
        raw = require_ok(transport.run(remote.log_snapshot(cfg, manifest, limit)), 'Gaussian log tail')
        size, _, tail = _decode(raw, limit)
        if size != observed['size'] or not gaussian_terminal_tail(tail, truncated=size > limit):
            raise ValueError(f'PBS requires a terminal Gaussian log tail or {interval} seconds of stability')
    result = transport.run(remote.jobs(job))
    if result.returncode == 0:
        jobs = status.parse_jobs(result.stdout)
        if (len(jobs) != 1 or jobs[0]['job_id'] != job
                or jobs[0].get('Job_Name') != manifest['pbs_job_name']
                or jobs[0].get('job_state') != 'C'):
            raise ValueError('PBS job active or identity unverified')
    elif not status.scheduler_absent(result):
        require_ok(result, 'qstat exact job')
    if status.read_receipt(cfg, manifest, transport, 'ag-exit.json', job) is not None:
        raise ValueError('PBS exit receipt exists; use ordinary status/fetch')
    return dict(scheduler='pbs', observations=observations, verified_at=now,
                observe_interval_sec=interval, terminal_tail=short)


def incomplete_record(path):
    """Load a completed receipt, binding it to this Attempt and its output bytes.

    A filename alone (or an empty record after interrupted publication) must not
    unlock checkpoint reuse or make unverified local bytes into scientific facts.
    """
    records = list(path.glob('fetch-incomplete-*.json'))
    if not records:
        return None
    if len(records) != 1 or records[0].is_symlink() or not records[0].is_file():
        raise ValueError('Invalid incomplete fetch record')
    record = json.loads(records[0].read_text())
    manifest = attempt.read_manifest(path)
    current = state.read(path)
    job = submission.verified_job(path, manifest, current)
    names = set(remote.output_names(manifest))
    if (record.get('complete') is not True or record.get('attempt_id') != path.name
            or record.get('manifest_sha256') != sha256((path / 'manifest.json').read_bytes()).hexdigest()
            or record.get('job_id') != job or record.get('cluster') != manifest.get('cluster', 'default')
            or record.get('scheduler') != manifest.get('scheduler', 'pbs')
            or not isinstance(record.get('outputs'), dict) or not isinstance(record.get('missing'), list)
            or set(record['outputs']) & set(record['missing'])
            or set(record['outputs']) | set(record['missing']) != names
            or not record.get('end_evidence')):
        raise ValueError('Incomplete fetch record binding mismatch')
    for name in names:
        target = path / 'outputs' / name
        if target.is_symlink() or (path / 'outputs').is_symlink():
            raise ValueError('Incomplete output must not be a symbolic link')
        if name in record['outputs']:
            data = target.read_bytes()
            info = record['outputs'][name]
            if (len(data), sha256(data).hexdigest()) != (info['size'], info['sha256']):
                raise ValueError('Incomplete fetched output differs from record')
        elif target.exists():
            raise ValueError('Recorded missing output now exists; manual review required')
    return records[0].name, record


def _incomplete(cfg, path, transport, *, publication=None):
    current = state.read(path)
    manifest = attempt.read_manifest(path)
    required = 'finished' if manifest.get('scheduler') == 'slurm' else 'interrupted'
    if current['state'] not in (required, 'cancelled'):
        raise ValueError(f'--incomplete requires {required} or verified cancelled; unknown/active Attempts are refused')
    if current['state'] == 'cancelled':
        # A mutable cancelled label alone cannot prove that ag issued the
        # confirmed cancellation for this exact submission.
        submission.verified_job(path, manifest, current)
        claim = study.local_path(path.parent.parent, path / '.cancel-claim')
        if not claim.is_file():
            raise ValueError('Cancelled incomplete fetch requires .cancel-claim')
        log = study.local_path(path.parent.parent, path.parent.parent / 'journal.jsonl')
        succeeded = False
        if log.is_file():
            with log.open() as handle:
                for line in handle:
                    row = json.loads(line)
                    if (row.get('action') == 'cancel' and row.get('attempt_id') == path.name
                            and row.get('result') == 'succeeded' and isinstance(row.get('detail'), dict)
                            and row['detail'].get('job_id') == current['job_id']):
                        succeeded = True
        if not succeeded:
            raise ValueError('Cancelled incomplete fetch requires matching cancel succeeded journal record')
    root = Path(cfg['local']['studies_root'])
    output = study.local_path(root, path / 'outputs')
    names = remote.output_names(manifest)
    # Keep synchronization artifacts with staging, outside Attempt evidence.
    # Do not unlink a shared flock inode while another fetch may be waiting.
    partial = study.local_path(root, output / '.partial')
    partial.mkdir(exist_ok=True)
    lock_path = study.local_path(root, partial / '.fetch-incomplete.lock')
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if list(path.glob('fetch-incomplete-*.json')):
            raise FileExistsError('Incomplete fetch record already exists')
        for name in names:
            if (output / name).exists() or (output / name).is_symlink():
                raise FileExistsError('Output already exists; incomplete fetch will not overwrite')
        stage = Path(tempfile.mkdtemp(prefix='fetch-incomplete-', dir=partial))
        before = _remote_outputs(cfg, manifest, transport, incomplete=True)
        presence = _presence(before)
        # A strict directory/readability check precedes receipt absence checks.
        evidence = _end_evidence(cfg, path, manifest, current, transport)
        if evidence['scheduler'] == 'pbs' and presence != evidence['observations'][-1]['outputs']:
            raise ValueError('Outputs changed since PBS status observations; run status again')
        missing = [name for name, value in presence.items() if value is None]
        if (evidence['scheduler'] == 'slurm' and evidence['accounting']['state'] == 'COMPLETED'
                and not missing):
            raise ValueError('COMPLETED with all declared outputs: use ordinary fetch')
        expected = {name: value for name, value in before.items() if value is not None}
        metadata = {name: (value['size'], value['sha256']) for name, value in expected.items()}
        with ExitStack() as handles:
            staged = _download_outputs(cfg, manifest, transport, stage, metadata, handles)
            _recheck_staged(root, staged, metadata)
            # Verify the entire declared set again, including confirmed absence,
            # after all transfers and local byte checks have completed.
            after = _remote_outputs(cfg, manifest, transport, incomplete=True)
            if _presence(after) != presence:
                raise ValueError('Remote output presence/size/mtime changed during download')
            if after != before:
                raise ValueError('Remote output changed during download')
            final_evidence = _end_evidence(cfg, path, manifest, current, transport)
            if final_evidence.get('terminal_tail'):
                with (stage / names[0]).open('rb') as handle:
                    size = handle.seek(0, os.SEEK_END)
                    handle.seek(max(0, size - 8192))
                    if not gaussian_terminal_tail(handle.read(), truncated=size > 8192):
                        raise ValueError('Fetched Gaussian log lost the terminal marker')
            if final_evidence['scheduler'] == 'slurm' and final_evidence['accounting'] != evidence['accounting']:
                raise ValueError('Slurm accounting changed during download')
            if (state.read(path) != current or attempt.read_manifest(path) != manifest):
                raise ValueError('Local Attempt changed during incomplete fetch')
            now = datetime.now(timezone.utc)
            record_name = 'fetch-incomplete-' + now.strftime('%Y%m%dT%H%M%S%fZ') + '.json'
            record = dict(complete=True, attempt_id=path.name, created_at=now.isoformat(),
                          ag_version=__version__, manifest_sha256=sha256((path / 'manifest.json').read_bytes()).hexdigest(),
                          cluster=manifest.get('cluster', 'default'), scheduler=manifest.get('scheduler', 'pbs'),
                          job_id=submission.verified_job(path, manifest, current),
                          outputs=expected, missing=missing, end_evidence=final_evidence)
            staged_record = stage / record_name
            with staged_record.open('xb') as handle:
                handle.write((json.dumps(record, indent=2, ensure_ascii=False) + '\n').encode())
                handle.flush()
                os.fsync(handle.fileno())
            with (publication or nullcontext)():
                if state.read(path) != current or attempt.read_manifest(path) != manifest:
                    raise ValueError('Local Attempt changed before incomplete publication')
                _publish_outputs(root, output, staged,
                                 receipt=(staged_record, study.local_path(root, path / record_name)))
        return dict(attempt_id=path.name, files=list(expected), missing=missing, record=record_name, **current)
