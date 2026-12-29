"""Read-only scheduler observations and conservative unknown reconciliation."""
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
import os
import re
import json
import time
from datetime import datetime, timezone
from uuid import uuid4
from ag import attempt, journal, remote, state, slurm, submission, budget, study
from ag.config import for_manifest, scheduler_kind, incomplete_observe_interval, PBS_SHORT_OBSERVATION_SECONDS
from ag.transport import bound_transport
from ag.transport import (Result, require_ok, run_probes, TransportError,
                          StatusDeadlineExceeded, flush_status_errors, status_budget, status_remaining)


def parse_jobs(text):
    jobs = []
    current = None
    last_key = None
    for line in text.splitlines():
        if not line.strip():
            continue
        if line.startswith('Job Id:'):
            job_id = line.split(':', 1)[1].strip()
            # Queue observations may contain other users' arrays. Keep this
            # separate from the exact ordinary IDs allowed in remote commands.
            if re.fullmatch(r'\d+\[\d*\](?:\.[A-Za-z0-9][A-Za-z0-9_.-]*)?', job_id):
                current = {'job_id': job_id, 'array': True}
            else:
                current = {'job_id': remote.job_id(job_id)}
            jobs.append(current)
            last_key = None
        elif current is not None and re.match(r'^\s+[^\s=]+\s+=\s*', line):
            key, value = line.strip().split(' = ', 1)
            if key in current:
                raise ValueError('Duplicate scheduler attribute')
            current[key] = value
            last_key = key
        elif current is not None and line[:1].isspace() and last_key:
            current[last_key] += line.strip()
        else:
            raise ValueError('Unrecognized qstat output; cannot determine scheduler state')
    return jobs


def occupied(jobs, username):
    total = 0
    for job in jobs:
        if not job.get('Job_Owner') or not job.get('job_state'):
            raise ValueError('Scheduler record lacks owner/state; cannot count cores')
        if job['Job_Owner'].split('@')[0] != username:
            continue
        # A parent request does not establish the resources of all children.
        # Reject even retained C records so unknown reconciliation cannot bind
        # an array to an Attempt through inventory.
        if job.get('array'):
            raise ValueError(
                '本人有 PBS 数组作业，无法可靠统计已占用核数，拒绝提交；'
                '已完成但仍保留在 qstat 中的本人数组记录也会导致拒绝，请等记录消失后再提交')
        if job['job_state'] == 'C':
            continue
        # Include E/T/W/S as well: these may still occupy or reserve resources.
        nodes = job.get('Resource_List.nodes')
        if not nodes:
            raise ValueError('Missing node/ppn resource request; cannot count cores')
        for chunk in nodes.split('+'):
            fields = chunk.split(':')
            count = int(fields[0]) if fields[0].isdigit() else 1
            ppn = [field[4:] for field in fields[1:] if field.startswith('ppn=')]
            if len(ppn) != 1 or not ppn[0].isdigit() or int(ppn[0]) < 1 or count < 1:
                raise ValueError('Unrecognized ppn resource request; cannot count cores')
            total += count * int(ppn[0])
    return total


def core_breakdown(jobs, username):
    """Use occupied's accounting; every non-C state outside R/E is queued."""
    total = occupied(jobs, username)
    running = occupied([job for job in jobs if job.get('job_state') in ('R', 'E')], username)
    return running, total - running


def check_local_inventory(cfg, *, paths=None):
    name = cfg.get('_cluster', 'default')
    scheduler = scheduler_kind(cfg)
    if paths is None:
        # doctor and explicit callers keep the complete local examination.
        if scheduler == 'slurm':
            budget.shared_ledgers(cfg, full=True)
        else:
            for _ in attempt.local_records(cfg['local']['studies_root'], name, scheduler):
                pass
        return
    # Reserved Slurm entries and live PBS account holds are checked by their
    # respective accounting paths; do not scan unrelated historical Attempts.
    for path in paths:
        if attempt.local_record(path, name, scheduler) is None:
            raise ValueError(f'Attempt {path.name}: local inventory cluster mismatch')
    if scheduler == 'pbs':
        from ag import autonomy_submission, node_targeting
        if node_targeting.account_servers(cfg):
            return  # The complete PBS proof covers active and historical writers.
        # An open manual submit can have reached its permanent local claim
        # before the scheduler sees it. Check that exact record as well.
        active = autonomy_submission.registered_submission_paths(cfg, writing_only=True)
        for path in sorted(active.difference(paths)):
            claim = study.local_path(path.parent.parent, path / '.submit-claim')
            if claim.exists():
                attempt.local_record(path, name, scheduler)


def inventory(transport, cfg=None, *, paths=None):
    if cfg is not None:
        check_local_inventory(cfg, paths=paths)
    if cfg is not None and scheduler_kind(cfg) == 'slurm':
        username = require_ok(transport.run(remote.identity()), 'identity').strip()
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', username):
            raise ValueError('Cannot identify remote user')
        jobs = slurm.parse_queue(require_ok(transport.run(remote.slurm_jobs(user=username)), 'squeue'))
        return username, jobs, sum(slurm.core_breakdown(jobs, username))
    sections = run_probes(transport, remote.pbs_inventory())
    return pbs_inventory(sections)


def pbs_inventory(sections, *, jobs_operation='qstat'):
    username = require_ok(sections['identity'], 'identity').removesuffix('\n')
    if not re.fullmatch(r'[A-Za-z0-9_.][A-Za-z0-9_.-]*', username):
        raise ValueError('Cannot identify remote user')
    jobs = parse_jobs(require_ok(sections['jobs'], jobs_operation))
    return username, jobs, occupied(jobs, username)


def read_receipt(cfg, manifest, transport, name, job_id=None):
    return _receipt(manifest, name, job_id, transport.run(remote.receipt(cfg, manifest, name)))


def _receipt(manifest, name, job_id, result):
    raw = require_ok(result, 'completion receipt')
    if raw == 'absent\n':
        return None
    if len(raw.encode()) > 4096:
        raise ValueError('Completion receipt exceeds 4 KB')

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('Duplicate receipt field')
            result[key] = value
        return result

    try:
        if job_id is None and not raw.isascii():
            raise ValueError('Invalid start receipt bytes')
        value = json.loads(raw, object_pairs_hook=pairs)
        key = 'started_at' if name == 'ag-start.json' else 'finished_at'
        job_key = 'job_id' if manifest.get('scheduler') == 'slurm' else 'PBS_JOBID'
        validate = remote.slurm_job_id if job_key == 'job_id' else remote.job_id
        recorded_job = validate(value[job_key])
        if not recorded_job.isascii():
            raise ValueError('Invalid receipt job ID bytes')
        if job_id is None and (name != 'ag-start.json' or set(value) != {key, job_key}):
            raise ValueError('Start recovery requires unambiguous scheduler receipt fields')
        stamp = datetime.fromisoformat(value[key].replace('Z', '+00:00'))
        if stamp.tzinfo is None or (job_id is not None and recorded_job != job_id):
            raise ValueError('Receipt time/job identity mismatch')
        if name == 'ag-exit.json' and (type(value['returncode']) is not int or not 0 <= value['returncode'] <= 255):
            raise ValueError('Invalid program return code')
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError('Invalid or incomplete completion receipt; do not infer completion') from exc
    return value


def outputs(cfg, manifest, transport):
    return _outputs(manifest, transport.run(remote.output_observation(cfg, manifest)))


def _outputs(manifest, response):
    text = require_ok(response, 'output observation')
    result = {}
    names = remote.output_names(manifest)
    for line in text.splitlines():
        name, sep, rest = line.partition(' ')
        if not sep or name not in names or name in result:
            raise ValueError('Invalid output observation')
        if rest == 'absent':
            result[name] = None
        else:
            size, sep, mtime = rest.partition(' ')
            if not sep or not size.isdigit() or not re.fullmatch(
                    r'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)? [+-]\d{4}', mtime):
                raise ValueError('Invalid output size/mtime')
            result[name] = {'size': int(size), 'mtime': mtime}
    if set(result) != set(names):
        raise ValueError('Missing declared output observations')
    return result


def processes(transport, session):
    result = transport.run(remote.session_processes(session))
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        return {'session_id': session, 'absent': True, 'rows': []}
    text = require_ok(result, 'PBS session processes')
    rows = []
    for line in text.splitlines():
        parts = line.split(maxsplit=3)
        if len(parts) != 4 or not parts[0].isdigit() or parts[1] != session or not re.fullmatch(r'[A-Za-z<+]+', parts[2]):
            raise ValueError('Invalid ps session output; do not infer process absence')
        rows.append(dict(pid=int(parts[0]), session_id=parts[1], state=parts[2], command=parts[3]))
    if not rows:
        raise ValueError('Empty successful ps output; process absence unverified')
    return {'session_id': session, 'absent': False, 'rows': rows}


def scheduler_absent(result):
    """Normalize Torque's missing-job status without treating SSH failure as absence.

    The live Torque response included ``Unknown Job Id Error`` and exit 153;
    the old one-token suffix matcher rejected that valid missing-job result.
    """
    if result.returncode <= 0 or result.returncode == 255:
        return False
    return result.returncode == 153 or bool(re.fullmatch(
        r'(?:qstat:\s*)?Unknown Job Id(?:\s+Error)?(?:\s+\S+)?',
        result.stderr.strip() or result.stdout.strip(), flags=re.IGNORECASE))


def _publication_scope(path, current, publication, on_failure):
    """Defer autonomous local writes until a fresh publication qualification."""
    pending_query = publication is not None
    pending_unknown = current['state'] == 'submitting'
    queried_state = current['state']
    expected = current
    note = 'Interrupted submission; read-only reconciliation required'
    if publication is None:
        journal.append(path.parent.parent, 'status', path.name, 'query', queried_state)
    if pending_unknown:
        current = {**current, 'state': 'unknown', 'note': note}
        if publication is None:
            on_failure.append(lambda: _publish_pending_unknown(publish))

    @contextmanager
    def publish(verify=None, *, check_deadline=True):
        nonlocal pending_query, pending_unknown, expected
        with publication() if publication is not None else nullcontext() as autonomy_state:
            if check_deadline:
                status_remaining(0)
            if state.read(path) != expected:
                raise ValueError('Attempt state changed during observation; refresh required')
            if verify is not None:
                verify()
            flush_status_errors()
            on_failure.clear()
            if pending_query:
                journal.append(path.parent.parent, 'status', path.name, 'query', queried_state)
                pending_query = False
            if pending_unknown:
                state.write(path, 'unknown', note=note)
                pending_unknown = False
            yield autonomy_state
            expected = state.read(path)
    return current, publish


def _publish_pending_unknown(publish):
    with publish():
        pass


def _start_unknown_query(path, current, publication, publish, on_failure):
    # Preserve status.json on deadline while revoking older negative evidence
    # before remote I/O. The resolver checks the newest journal generation.
    query_id = uuid4().hex
    with publication() if publication is not None else nullcontext():
        if state.read(path) != current:
            raise ValueError('Attempt state changed during observation; refresh required')
        journal.append(path.parent.parent, 'unknown_status', path.name, 'started', query_id)

    def invalidate():
        with publish():
            state.write(path, 'unknown', unknown_reconciliation=None, unknown_directory_idle=None,
                        note='Read-only UNKNOWN reconciliation in progress')

    on_failure.append(invalidate)
    return query_id


def _defer_binding(publish, path, manifest, current, job, publication, *, source=None, verify=None):
    note = 'Read-only start receipt reconciliation' if source else 'Read-only scheduler reconciliation'
    fields = dict(job_id=submission.qualified(manifest, job), note=note)
    if current.get('unknown_outcome'):
        fields['unknown_outcome'] = 'tracking'
    if source:
        fields.update(start_reconciliation=source, unknown_reconciliation=None)

    bound = False

    @contextmanager
    def publish_bound(*, check_deadline=True):
        nonlocal bound
        with publish(None if bound else verify, check_deadline=check_deadline and not bound) as autonomy_state:
            if not bound:
                binding = {} if publication is None else {'autonomy_state': autonomy_state}
                submission.record(path, manifest, job, **binding)
                state.write(path, 'submitted', **fields)
                bound = True
            yield autonomy_state

    return dict(current, state='submitted', **fields), publish_bound


def _collect_unknown_absence(path):
    """Request existing receipt reads only for the new autonomous workflow.

    This marker grants no resolution authority: the local resolver separately
    verifies immutable ownership, consumption and the recorded observation.
    """
    target = study.local_path(path.parent.parent, path / 'submission-summary.json')
    if not target.exists():
        return False
    value = json.loads(target.read_text())
    return isinstance(value, dict) and isinstance(value.get('authorization'), dict) and (
        value['authorization'].get('method') == 'autonomy-policy')


def _unknown_account(cfg):
    from ag.config import ssh_identity
    # Independently expand the identity on both sides of the observation.
    identity = ssh_identity(cfg)
    if identity is None:
        raise ValueError('Cannot identify UNKNOWN observation scheduler/account')
    return identity


def _unknown_absence(cfg, manifest, matches, username, identity, start):
    from ag import approval
    if matches:
        return None
    if identity[2] != username:
        raise ValueError('UNKNOWN observation scheduler/account identity differs')
    if start is not None:
        return None
    if _unknown_account(cfg) != identity:
        raise ValueError('UNKNOWN observation scheduler/account changed during query')
    scheduler = manifest.get('scheduler', 'pbs')
    return dict(schema='ag-unknown-observation/1', observed_at=time.time(),
                scheduler=scheduler, job_name=(manifest['attempt_id'] if scheduler == 'slurm'
                                               else manifest['pbs_job_name']),
                matches=[], start_absent=True,
                account_sha256=approval.digest({'scheduler': scheduler, 'ssh': list(identity)}))


def _check_unknown_candidate(cfg, manifest, current, transport, job_id, names):
    if current.get('unknown_outcome') != 'unknown_pending_reconcile':
        return
    from ag.route import _possible_unknown_name
    expected = manifest['attempt_id'] if manifest.get('scheduler') == 'slurm' else manifest['pbs_job_name']
    if any(other != job_id and _possible_unknown_name(expected, name) for other, name in names):
        raise ValueError('Ambiguous live job names during UNKNOWN reconciliation')
    for name in ('ag-start.json', 'ag-exit.json'):
        read_receipt(cfg, manifest, transport, name, job_id)


def _unknown_directory(cfg, manifest, current, evidence, transport, live_names):
    """Additional evidence only for dispatches covered by the isolation rule."""
    if current.get('unknown_outcome') != 'unknown_pending_reconcile' or evidence is None:
        return None
    from ag import approval, route
    if (not manifest.get('completion_receipts') or
            any(route._possible_unknown_name(evidence['job_name'], name) for name in live_names)):
        return None
    from ag.submit import metadata
    for item in manifest['inputs']:
        if metadata(transport, cfg, manifest, item['name']) != (item['size'], item['sha256']):
            raise ValueError('UNKNOWN directory inputs differ from the frozen dispatch')
    if read_receipt(cfg, manifest, transport, 'ag-exit.json') is not None:
        return None
    if any(value is not None for value in outputs(cfg, manifest, transport).values()):
        return None
    identity = _unknown_account(cfg)
    if approval.digest({'scheduler': evidence['scheduler'], 'ssh': list(identity)}) != evidence['account_sha256']:
        raise ValueError('UNKNOWN directory account changed during query')
    return approval.digest(evidence)


@dataclass(frozen=True)
class StatusProbe:
    observed_at: float
    queue: Result
    start: Result
    exit: Result
    output: Result
    identity: Result | None = None
    accounting: Result | None = None


class StatusQueueTransport:
    """Deliver one raw batch result through T251's exact-command observer."""

    def __init__(self, transport):
        self.transport = transport
        self.delivery = None

    def __getattr__(self, name):
        return getattr(self.transport, name)

    def for_cluster(self, cfg):
        self.transport = bound_transport(self.transport, cfg)
        return self

    def deliver_status_queue(self, command, result, observe):
        self.delivery = (command, result)
        try:
            return observe(command)
        finally:
            self.delivery = None

    def run(self, command):
        if self.delivery is not None and self.delivery[0] == command:
            _, result = self.delivery
            self.delivery = None
            return result
        return self.transport.run(command)


def can_share(current, kind):
    if kind == 'slurm':
        return current['state'] in ('submitted', 'running', 'interrupted', 'finished', 'fetched', 'cancelled')
    return current['state'] in ('submitted', 'running', 'stalled', 'interrupted',
                                'awaiting_second_observation', 'finished', 'fetched', 'cancelled')


def _shared_queue(cfg, entries, result):
    """Split a successful multi-selector view. Ambiguity requires exact probes."""
    ids = [job for _, job in entries]
    if len(ids) == 1:
        return {ids[0]: result}
    if result.returncode or (result.stderr and not result.openssh_kex_notice):
        return {}
    is_slurm = scheduler_kind(cfg) == 'slurm'
    rows = {}
    if is_slurm:
        blocks = result.stdout.splitlines(keepends=True)
        row_id = lambda raw: raw.partition('|')[0].strip()
    else:
        blocks = re.split(r'(?m)(?=^Job Id:)', result.stdout)
        row_id = lambda raw: raw.partition('\n')[0].partition(':')[2].strip()
    for raw in blocks:
        if not raw.strip():
            continue
        job = row_id(raw)
        if job not in ids:
            return {}
        rows[job] = rows.get(job, '') + raw
    # A Slurm mixed response is sufficient for exact active rows. Probe
    # unobserved IDs individually unless the shared result is proven empty.
    return {job: Result(stdout=rows.get(job, '')) for job in ids
            if job in rows or (is_slurm and result.stdout == '')}


def probe_status(cfg, entries, transport):
    """One fixed remote batch, yielding independent observations by exact ID."""
    command = remote.status_probes(cfg, entries)
    if len(command.text.encode()) >= 64 * 1024:
        if len(entries) == 1:
            raise ValueError('Status probe exceeds 64 KiB; shorten configured path')
        middle = len(entries) // 2
        return {**probe_status(cfg, entries[:middle], transport), **probe_status(cfg, entries[middle:], transport)}
    status_remaining(0)
    raw = run_probes(transport, command)
    status_remaining(0)
    observed_at = time.time()
    queues = _shared_queue(cfg, entries, raw['queue'])
    return {job: StatusProbe(observed_at, queues[job], raw[f'start_{i}'], raw[f'exit_{i}'], raw[f'output_{i}'],
                             raw.get('identity'), raw.get(f'accounting_{i}'))
            for i, (_, job) in enumerate(entries) if job in queues}


def _known_probe(cfg, manifest, current, job, path, transport, prefetched):
    if prefetched is not None:
        expected_manifest, expected_current, shared = prefetched
        if (not os.path.lexists(path / '.cancel-claim')
                and (manifest, current) == (expected_manifest, expected_current)):
            return shared
    return probe_status(cfg, [(manifest, job)], transport)[job]


def check(cfg, path, transport, *, publication=None, reconcile_unknown=False, prefetched=None):
    on_failure = []
    with status_budget(), ExitStack() as reads:
        try:
            return _check(cfg, path, transport, publication, reconcile_unknown, prefetched, reads, on_failure)
        except StatusDeadlineExceeded:
            raise
        except (ValueError, OSError, KeyError):
            for invalidate in tuple(on_failure):
                invalidate()
            raise


def _check(cfg, path, transport, publication, reconcile_unknown, prefetched, reads, on_failure):
    m = attempt.read_manifest(path)
    cfg = for_manifest(cfg, m)
    attempt.local_record(path, cfg['_cluster'], scheduler_kind(cfg))
    transport = bound_transport(transport, cfg)
    if m.get('scheduler') == 'slurm':
        return check_slurm(cfg, path, transport, m, publication=publication,
                           reconcile_unknown=reconcile_unknown, prefetched=prefetched, reads=reads,
                           on_failure=on_failure)
    if hasattr(transport, 'record_to'):
        transport.record_to([path] if publication is None else [])
    m, current = attempt.read_manifest(path), state.read(path)
    if current.get('node_placement', {}).get('state') == 'mismatch':
        raise ValueError('Recorded target-node mismatch; human review required before further operations')
    original = current
    current, publish = _publication_scope(path, current, publication, on_failure)
    reconciled_job = None
    if current['state'] == 'unknown':
        collect = _collect_unknown_absence(path)
        query_id = _start_unknown_query(path, original, publication, publish, on_failure) if collect else None
        identity = _unknown_account(cfg) if collect else None
        if current.get('unknown_outcome') == 'unknown_pending_reconcile':
            from ag.autonomy_submission import check_unknown_identity
            check_unknown_identity(cfg, path, m)
        username, jobs, _ = inventory(transport)
        if collect and identity[2] != username:
            raise ValueError('UNKNOWN live account differs from the configured identity')
        owned_jobs = [row for row in jobs if row.get('Job_Owner', '').split('@')[0] == username]
        matches = [row for row in owned_jobs if row.get('Job_Name') == m['pbs_job_name']]
        if len(matches) == 1:
            job = matches[0]['job_id']
            if collect and matches[0].get('queue') not in (None, cfg['scheduler']['queue']):
                raise ValueError('UNKNOWN live job entry differs')
            _check_unknown_candidate(cfg, m, current, transport, job,
                [(row['job_id'], row.get('Job_Name')) for row in owned_jobs])
            with publish() as autonomy_state:
                if 'cluster' in m:
                    binding = {} if publication is None else {'autonomy_state': autonomy_state}
                    submission.record(path, m, job, **binding)
                    job = submission.qualified(m, job)
                reconciled = state.write(path, 'submitted', job_id=job, note='Read-only scheduler reconciliation',
                    **({'unknown_outcome': 'tracking'} if current.get('unknown_outcome') else {}))
                if 'node_target' in m:
                    from ag.node_targeting import retain_placement
                    return retain_placement(path, m, matches[0])
                return reconciled
        require_ok(transport.run(remote.listing(cfg, m)), 'unknown directory inspection')
        start = read_receipt(cfg, m, transport, 'ag-start.json') if not matches else None
        if start is not None:
            identity = identity or _unknown_account(cfg)
            candidate = start['PBS_JOBID']
            # A vanished inventory row is expected. A contradictory exact row
            # is not: it must never be replaced by the receipt's provenance.
            result = transport.run(remote.jobs(candidate))
            if not result.returncode:
                exact = parse_jobs(result.stdout)
                if (len(exact) != 1 or exact[0]['job_id'] != candidate
                        or exact[0].get('Job_Name') != m['pbs_job_name']
                        or exact[0].get('Job_Owner', '').split('@')[0] != username
                        or exact[0].get('queue') not in (None, cfg['scheduler']['queue'])):
                    raise ValueError('Start receipt exact-job identity/entry mismatch')
            elif not scheduler_absent(result):
                require_ok(result, 'start receipt exact qstat')
            source, verify = reads.enter_context(
                submission.start_receipt_binding(cfg, path, m, transport, start, username, identity))
            if read_receipt(cfg, m, transport, 'ag-start.json') != start:
                raise ValueError('Start receipt changed during reconciliation')
            reconciled_job = candidate
            current, publish = _defer_binding(publish, path, m, current, candidate, publication,
                                              source=source, verify=verify)
        else:
            evidence = _unknown_absence(cfg, m, matches, username, identity, start) if collect else None
            idle = None
            if reconcile_unknown:
                names = [row.get('Job_Name') for row in owned_jobs]
                idle = _unknown_directory(cfg, m, current, evidence, transport, names)
            with publish():
                journal.append(path.parent.parent, 'status', path.name, 'unknown', 'No unique scheduler evidence; human review required')
                if collect:
                    return state.write(path, 'unknown', unknown_reconciliation=evidence, unknown_directory_idle=idle,
                                       unknown_query_id=query_id, note='No unique scheduler evidence; human review required')
                return {**current, 'note': 'No unique scheduler evidence; remains unknown. Human review required.'}
    if not can_share(current, 'pbs'):
        with publish():
            return current
    job_id = reconciled_job or submission.verified_job(path, m, current)
    probe = _known_probe(cfg, m, current, job_id, path, transport, prefetched)
    start = _receipt(m, 'ag-start.json', job_id, probe.start)
    end = _receipt(m, 'ag-exit.json', job_id, probe.exit)
    result = probe.queue
    job = None
    if not result.returncode:
        jobs = parse_jobs(result.stdout)
        if len(jobs) != 1 or jobs[0]['job_id'] != job_id or jobs[0].get('Job_Name') != m['pbs_job_name']:
            raise ValueError('Scheduler identity mismatch; stop')
        job = jobs[0]
        if not job.get('job_state'):
            raise ValueError('Scheduler state missing')
    elif not scheduler_absent(result):
        require_ok(result, 'qstat')
    def save_observation(target, **fields):
        # Placement also writes status.json. Defer it until every required
        # receipt/output observation (including the legacy recheck) succeeds.
        from ag.node_targeting import retain_placement, start_placement
        proof = (start_placement(cfg, path, m, current, job, start)
                 if 'node_target' in m else nullcontext((None, lambda: None)))
        with ExitStack() as final:
            # A recovered binding must exist before the node-start proof can
            # pin it. All remote reads are already finished at this point.
            if reconciled_job is not None:
                final.enter_context(publish())
            start_evidence, verify = final.enter_context(proof)
            if reconciled_job is None:
                final.enter_context(publish())
            verify()
            if 'node_target' in m:
                evidence_job = job
                if job is None and (start is not None or end is not None) and current.get('node_placement', {}).get('state') != 'verified':
                    evidence_job = {'job_state': 'C'}
                retain_placement(path, m, evidence_job, start_evidence=start_evidence)
            return state.write(path, target, **fields)
    scheduler = job.get('job_state') if job else None
    details = {'scheduler_state': scheduler, 'scheduler_residue': False,
               'receipts': {'start': start, 'exit': end}, 'cput': job.get('resources_used.cput') if job else None}
    observed = _outputs(m, probe.output)
    now = probe.observed_at
    # T47: retain the first and latest inactive observations, without changing
    # lifecycle classification or the existing 60-second legacy completion rule.
    # A queue reappearance, receipt, or output change resets the stable
    # evidence needed by the explicit incomplete-fetch path.
    inactive = {'at': now, 'job_id': job_id, 'scheduler_state': scheduler,
                'outputs': observed, 'exit_receipt': end}
    previous_inactive = current.get('incomplete_observations', [])
    if scheduler in (None, 'C') and end is None:
        first = previous_inactive[0] if previous_inactive else inactive
        if (first['job_id'] != job_id or first['outputs'] != observed
                or first['at'] > now or first['scheduler_state'] not in (None, 'C')
                or first['exit_receipt'] is not None):
            first = inactive
        details['incomplete_observations'] = [first, inactive] if first['at'] < now else [inactive]
    else:
        details['incomplete_observations'] = []
    previous = current.get('observation') or {}
    session = job.get('session_id') if job else previous.get('session_id')
    if session is not None:
        remote.session_processes(session)  # validate before retaining or executing
    details.update(scheduler_observed_at=now,
                   observation={'at': now, 'outputs': observed, 'session_id': session, 'job_id': job_id},
                   wait_seconds=None, next_observation_at=None)
    if end is not None or current['state'] in ('finished', 'fetched'):
        # These fields describe the latest observation, not historical completion evidence.
        details.update(unchanged_since=None, outputs_unchanged_60s=None, session_processes=None)
    if end is not None:
        details['scheduler_residue'] = scheduler == 'R'
        note = 'Program exited; 调度器残留 (PBS R)' if scheduler == 'R' else 'Program exit receipt verified'
        target = 'fetched' if current['state'] == 'fetched' else 'finished'
        return save_observation(target, exit_status=end['returncode'], note=note,
                           completion_source='ag-exit.json', **details)
    # Do not rewind a previously evidenced/fetched result after scheduler cleanup.
    if current['state'] in ('finished', 'fetched'):
        details['scheduler_residue'] = scheduler == 'R'
        return save_observation(current['state'], exit_status=current.get('exit_status'),
                           note=('调度器残留 (PBS R); previous completion evidence retained'
                                 if scheduler == 'R' else 'Previous completion evidence retained; no PBS R residue'),
                           **details)
    pair = details['incomplete_observations']
    window = incomplete_observe_interval(cfg)
    if current['state'] == 'cancelled':
        # Cancellation acceptance is not proof the writer has stopped. Reuse
        # the inactive observations without rewinding lifecycle.
        if pair and now - pair[0]['at'] < window:
            details.update(wait_seconds=now - pair[0]['at'], next_observation_at=pair[0]['at'] + window)
        note = f'Cancelled; stable incomplete-fetch observation window: {window} seconds'
        return save_observation('cancelled', exit_status=current.get('exit_status'), note=note, **details)
    same = (previous.get('outputs') == observed and previous.get('session_id') == session
            and previous.get('job_id') == job_id and previous.get('at', now + 1) <= now)
    since = current.get('unchanged_since', previous.get('at', now)) if same else now
    stable = same and now - since >= 60
    details.update(observation={'at': now, 'outputs': observed, 'session_id': session, 'job_id': job_id},
                   unchanged_since=since, outputs_unchanged_60s=stable, session_processes=None)
    target = 'running' if scheduler == 'R' else ('interrupted' if scheduler in (None, 'C') else 'submitted')
    note = 'No exit receipt; awaiting program evidence'
    scheduler_failed = (scheduler == 'C' and
                        job.get('Exit_status', job.get('exit_status')) not in (None, '0'))
    eligible_after = (PBS_SHORT_OBSERVATION_SECONDS if m['template'] in ('gaussian', 'gaussian-cp')
                      and m.get('completion_receipts') else window)
    if scheduler in (None, 'C'):
        note = 'No exit receipt; job absent from active scheduler (interrupted)'
        eligible = len(pair) == 2 and pair[-1]['at'] - pair[0]['at'] >= eligible_after
        if not stable and not scheduler_failed and not eligible:
            target = 'awaiting_second_observation'
            first_at = pair[0]['at']
            details.update(wait_seconds=now - first_at, next_observation_at=first_at + min(eligible_after, 60))
            note = '等待第二次观察；输出必须保持稳定'
        elif scheduler_failed:
            note = 'Scheduler reports nonzero exit status; program exit receipt unavailable (interrupted)'

    if stable and scheduler == 'R':
        target, note = 'stalled', 'Declared outputs unchanged for at least 60 seconds; human review required'
    # When Torque no longer has the job, its session ID may be unavailable.
    # T1d permits legacy completion from a marker plus two stable observations
    # in that case. A remaining PBS R/C record still uses T1c's process check.
    legacy_candidate = stable and scheduler is None
    if stable and session is not None and scheduler in ('R', 'C'):
        ps = processes(transport, session)
        details['session_processes'] = ps
        legacy_candidate = ps['absent']
    elif stable and scheduler == 'R':
        note += '; PBS session ID unavailable, process absence cannot be checked'
    if legacy_candidate and not scheduler_failed and not m.get('completion_receipts') and start is None:
        marker = require_ok(transport.run(remote.completion_marker(cfg, m)), 'program completion marker')
        if marker not in ('present\n', 'absent\n'):
            raise ValueError('Invalid completion-marker observation')
        if marker == 'present\n':
            # Recheck after reading the marker: a resumed writer must not pass
            # using a stale size/mtime observation.
            after = outputs(cfg, m, transport)
            if after == observed:
                details['scheduler_residue'] = scheduler == 'R'
                source = ('legacy-marker-stable-scheduler-absent' if scheduler is None
                          else 'legacy-marker-stable-session-absent')
                return save_observation('finished', note='Legacy completion evidence verified' +
                                   ('; 调度器残留 (PBS R)' if scheduler == 'R' else ''),
                                   completion_source=source, **details)
            changed_at = time.time()
            details.update(observation={'at': changed_at, 'outputs': after,
                                        'session_id': session, 'job_id': job_id},
                           unchanged_since=changed_at, outputs_unchanged_60s=False)
            target = 'running' if scheduler == 'R' else 'awaiting_second_observation'
            if target == 'awaiting_second_observation':
                details.update(wait_seconds=0, next_observation_at=changed_at + min(eligible_after, 60))
            note = 'Outputs changed during legacy completion check; 等待第二次观察，completion unverified'
    return save_observation(target, note=note, **details)


def format_status(results):
    """Human report with observation times; missing CPU time is never zero."""
    def stamp(value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else '未知'

    lines = []
    for result in results:
        if 'error' in result:
            lines.append(f"{result['attempt_id']}: {result['error']}")
            continue
        lines.append(f"{result['attempt_id']}: {result['state']}")
        if result.get('note'):
            lines.append(f"  {result['note']}")
        lines.append(f"  {result.get('scheduler', 'pbs').upper()}: {result.get('scheduler_state') or '未知/无记录'}; "
                     f"resources_used.cput: {result.get('cput') or '未知'} "
                     f"(查询时间 {stamp(result.get('scheduler_observed_at'))})")
        if result.get('scheduler') == 'slurm':
            lines.append(f"  Cluster: {result.get('cluster')} | Job: {result.get('job_id')} | "
                         f"ExitCode: {result.get('exit_code')}:{result.get('exit_signal')} | Elapsed: {result.get('elapsed')}")
            continue
        observation = result.get('observation') or {}
        at = observation.get('at')
        age = f"{max(0, time.time() - at):.0f} 秒前" if at is not None else '未知'
        lines.append(f"  输出观察时间: {stamp(at)} ({age})")
        for name, info in observation.get('outputs', {}).items():
            lines.append(f"    {name}: size={info['size']} bytes; mtime={info['mtime']}"
                         if info is not None else f"    {name}: 未发现；size/mtime 未知")
        if result.get('next_observation_at') is not None:
            lines.append(f"  已等待 {result['wait_seconds']:.0f} 秒；最早再次观察: "
                         f"{stamp(result['next_observation_at'])}")
    return '\n'.join(lines)


def _slurm_exact_queue(transport, job):
    return _slurm_queue_result(transport.run(remote.slurm_jobs(job)))


def _slurm_queue_result(result):
    # Supported missing-job diagnostic is absence, never completion. SSH
    # failure and every other error still fail closed before any binding.
    if result.returncode and result.returncode != 255 and 'Invalid job id specified' in result.stderr:
        return []
    return slurm.parse_queue(require_ok(result, 'squeue exact job'))


def check_slurm(cfg, path, transport, m, *, publication, reconcile_unknown, prefetched, reads, on_failure):
    username = None
    if hasattr(transport, 'record_to'):
        transport.record_to([path] if publication is None else [])
    current = state.read(path)
    original = current
    current, publish = _publication_scope(path, current, publication, on_failure)
    reconciled_job = None
    if current['state'] == 'unknown' and not current.get('job_id'):
        collect = _collect_unknown_absence(path)
        query_id = _start_unknown_query(path, original, publication, publish, on_failure) if collect else None
        identity = _unknown_account(cfg) if collect else None
        if current.get('unknown_outcome') == 'unknown_pending_reconcile':
            from ag.autonomy_submission import check_unknown_identity
            check_unknown_identity(cfg, path, m)
        username, jobs, _ = inventory(transport, cfg, paths=(path,))
        if collect and identity[2] != username:
            raise ValueError('UNKNOWN live account differs from the configured identity')
        matches = {j['job_id'] for j in jobs if j['name'] == m['attempt_id'] and j['owner'] == username}
        # Explicit start date avoids sacct's default midnight window hiding a
        # submission whose reply was lost before the next day's reconciliation.
        text = require_ok(transport.run(remote.slurm_find(username, m['attempt_id'], m['created_at'][:10])), 'sacct name reconciliation')
        for row in slurm.parse_accounting(text, name=m['attempt_id'], username=username):
            matches.add(row['job_id'])
        start = read_receipt(cfg, m, transport, 'ag-start.json') if not matches else None
        if start is not None:
            identity = identity or _unknown_account(cfg)
            candidate = start['job_id']
            exact = _slurm_exact_queue(transport, candidate)
            if (len(exact) > 1 or any(j['job_id'] != candidate or j['name'] != m['attempt_id']
                    or j['owner'] != username or j['partition'] != cfg['partition'] for j in exact)):
                raise ValueError('Start receipt exact-job identity/entry mismatch')
            slurm.parse_accounting(require_ok(transport.run(remote.slurm_accounting(candidate)), 'start receipt exact sacct'),
                                   candidate, name=m['attempt_id'], username=username)
            source, verify = reads.enter_context(
                submission.start_receipt_binding(cfg, path, m, transport, start, username, identity))
            if read_receipt(cfg, m, transport, 'ag-start.json') != start:
                raise ValueError('Start receipt changed during reconciliation')
            reconciled_job = candidate
            current, publish = _defer_binding(publish, path, m, current, candidate, publication,
                                              source=source, verify=verify)
        elif len(matches) != 1:
            evidence = _unknown_absence(cfg, m, matches, username, identity, start) if collect else None
            idle = None
            if reconcile_unknown:
                names = [row.get('name') for row in jobs if row['owner'] == username]
                idle = _unknown_directory(cfg, m, current, evidence, transport, names)
            with publish():
                return state.write(path, 'unknown', note='No unique Slurm job evidence; human review required',
                                   **({'unknown_reconciliation': evidence, 'unknown_directory_idle': idle,
                                       'unknown_query_id': query_id} if collect else {}))
        else:
            job = next(iter(matches))
            _check_unknown_candidate(cfg, m, current, transport, job,
                [(row['job_id'], row.get('name')) for row in jobs if row['owner'] == username])
            reconciled_job = job
            current, publish = _defer_binding(publish, path, m, current, job, publication)
    if current['state'] not in ('submitted', 'running', 'unknown', 'interrupted', 'finished', 'fetched', 'cancelled'):
        with publish():
            return current
    job = reconciled_job or submission.verified_job(path, m, current)
    probe = _known_probe(cfg, m, current, job, path, transport, prefetched)
    observed_user = require_ok(probe.identity, 'identity').strip()
    remote.slurm_token(observed_user)
    if username is not None and username != observed_user:
        raise ValueError('Slurm account changed during reconciliation')
    username = observed_user
    queue, accounting = probe.queue, probe.accounting
    now = probe.observed_at
    delivery = getattr(transport, 'deliver_status_queue', None)
    if delivery is not None:
        queue = delivery(remote.slurm_jobs(job), queue, transport.run)
    else:
        # Direct Python callers of cancel.observe_status can supply a plain
        # transport. Preserve exact live retry evidence for those callers too.
        from ag.cancel import _QueueObservation
        if isinstance(transport, _QueueObservation):
            queue = transport.run(remote.slurm_jobs(job))
            now = time.time()
            if not _slurm_queue_result(queue):
                accounting = transport.run(remote.slurm_accounting(job))
    active = _slurm_queue_result(queue)
    if len(active) > 1 or any(j['job_id'] != job or j['name'] != m['attempt_id']
                              or j['owner'] != username for j in active):
        raise ValueError('squeue exact-job identity mismatch')
    details = dict(scheduler='slurm', cluster=m['cluster'], scheduler_residue=False, scheduler_observed_at=now)
    # A Slurm job remains classified by squeue/sacct. Each remote file
    # observation can be unknown independently, including on legacy jobs.
    receipts, errors = {}, []
    for label, name, result in (('start', 'ag-start.json', probe.start), ('exit', 'ag-exit.json', probe.exit)):
        try:
            receipts[label] = _receipt(m, name, job, result)
        except (ValueError, TransportError):
            receipts[label] = None
            errors.append(name)
    try:
        observed = _outputs(m, probe.output)
    except (ValueError, TransportError):
        details['observation'] = None
        errors.append('outputs')
    else:
        details['observation'] = dict(at=now, outputs=observed, job_id=job)
    details.update(receipts=receipts, file_observation_errors=errors)
    if active:
        scheduler = active[0]['state']
        target = 'running' if scheduler == 'RUNNING' else 'submitted'
        if current['state'] in ('finished', 'fetched', 'cancelled'):
            target = current['state']
            details['scheduler_residue'] = True
        with publish():
            return state.write(path, target, exit_status=current.get('exit_status'),
                               scheduler_state=scheduler, note='Active Slurm scheduler observation', **details)
    rows = slurm.parse_accounting(require_ok(accounting, 'sacct exact job'),
                                  job, name=m['attempt_id'], username=username)
    if not rows:
        with publish():
            if current['state'] in ('finished', 'fetched', 'cancelled'):
                return state.write(path, current['state'], exit_status=current.get('exit_status'),
                                   note='Previous terminal status retained; no new accounting evidence', **details)
            return state.write(path, current['state'], scheduler_state=None,
                               note='Job not observed in squeue or sacct; previous state retained; never resubmit', **details)
    row = rows[0]
    details.update(scheduler_state=row['state'], exit_code=row['exit_code'], exit_signal=row['exit_signal'],
                   elapsed=row['elapsed'], allocated_cpus=row['allocated_cpus'])
    # Completion is scheduler completion only, never scientific acceptance.
    if row['state'] in slurm.TERMINAL:
        status_remaining(0)
        if reconciled_job is not None:
            # The exact binding must precede settlement. No remote reads follow.
            with publish():
                pass
        # Direct owner/reconciliation callers also need the operation lock
        # before settlement takes submission_lock and calls the publication guard.
        from ag.locks import study_operation
        with study_operation(cfg, path.parent.parent.name):
            budget.settle(cfg, m, row['elapsed'], job_id=submission.qualified(m, job), publication=publication)
        target = 'fetched' if current['state'] == 'fetched' else 'finished'
        with publish(check_deadline=False):
            return state.write(path, target, exit_status=row['exit_code'], completion_source='sacct',
                               note='Slurm terminal state; inspect program outputs before scientific acceptance', **details)
    with publish():
        return state.write(path, 'running' if row['state'] == 'RUNNING' else 'submitted',
                           note='Accounting has no terminal state yet', **details)
