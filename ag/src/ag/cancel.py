"""Authorized cancellation of a recorded exact job ID."""
from datetime import datetime, timezone
from contextlib import contextmanager, nullcontext
from hashlib import sha256
from pathlib import Path
import fcntl
import json
import math
import os
import re
import stat
import time

from ag import approval, attempt, autonomy, confirm, journal, remote, state, study, submission
from ag.config import for_manifest, scheduler_kind
from ag.transport import bound_transport
from ag.locks import claim, study_operation, submission_lock
from ag.submit import UserCancelled
from ag.transport import require_ok


CANCEL_CLAIMED = 'Exact-job cancellation already attempted; no retry without a fresh active ag status observation'
_PBS_ACTIVE = frozenset('EQHRTWBS')


@contextmanager
def _cancel_lock(path):
    target = study.local_path(path.parent.parent, path)
    fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # All configurations share the Attempt inode. Acquiring this mutex
        # leaves historical Attempt directories untouched before authorization.
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not os.path.samestat(os.fstat(fd), target.lstat()):
            raise ValueError('Invalid cancellation lock')
        yield
    finally:
        os.close(fd)


def _last_claim(path):
    first = path / '.cancel-claim'
    retries = {}
    for file in path.glob('.cancel-claim-*'):
        number = re.fullmatch(r'\.cancel-claim-([1-9][0-9]{0,15})', file.name)
        if not number or not stat.S_ISREG(file.lstat().st_mode):
            raise ValueError('Invalid cancellation retry claim')
        retries[int(number[1])] = file
    if not os.path.lexists(first) and not retries:
        return None
    if (not os.path.lexists(first) or not stat.S_ISREG(first.lstat().st_mode)
            or (retries and max(retries) != len(retries))):
        raise ValueError('Incomplete cancellation claim history')
    return retries[len(retries)] if retries else first


def _retry_observation(path, current, binding, last_claim, scheduler):
    proof = None
    last_outcome = 0
    log = study.local_path(path.parent.parent, path.parent.parent / 'journal.jsonl')
    with log.open() as handle:
        for row in map(json.loads, handle):
            if row['attempt_id'] != path.name:
                continue
            if row['action'] == 'cancel' and row['result'] in ('succeeded', 'failed_or_unknown'):
                last_outcome = approval.timestamp(row['ts']).timestamp()
                proof = None
            if row['action'] == 'cancel_status':
                proof = row['detail'] if row['result'] == 'active' else None
    if (not isinstance(proof, dict) or proof.get('claim') != last_claim.name
            or proof.get('binding') != binding or proof.get('scheduler') != scheduler
            or type(proof.get('query_started_at')) is not float
            or not math.isfinite(proof['query_started_at'])
            or proof['query_started_at'] <= max(last_claim.stat().st_mtime, last_outcome)
            or type(proof.get('scheduler_observed_at')) not in (int, float)
            or not math.isfinite(proof['scheduler_observed_at'])
            or proof['scheduler_observed_at'] < proof['query_started_at']
            or proof.get('scheduler_observed_at') != current.get('scheduler_observed_at')
            or not isinstance(proof.get('scheduler_state'), str)
            or proof.get('scheduler_state') != current.get('scheduler_state')):
        raise ValueError(CANCEL_CLAIMED)
    from ag.slurm import ACTIVE
    if proof['scheduler_state'] not in (ACTIVE if scheduler == 'slurm' else _PBS_ACTIVE):
        raise ValueError(CANCEL_CLAIMED)
    return proof


class _QueueObservation:
    """Retain live squeue evidence; active sacct data alone cannot prove queue presence."""

    def __init__(self, transport, job, manifest, partition):
        self.transport = transport
        self.command = remote.slurm_jobs(job)
        self.job, self.name, self.partition = job, manifest['attempt_id'], partition
        self.scheduler_state = None

    def __getattr__(self, name):
        return getattr(self.transport, name)

    def for_cluster(self, cfg):
        self.transport = bound_transport(self.transport, cfg)
        return self

    def run(self, command):
        from ag import slurm

        result = self.transport.run(command)
        if command == self.command:
            self.scheduler_state = None
            rows = slurm.parse_queue(result.stdout) if result.returncode == 0 else []
            if len(rows) == 1:
                row = rows[0]
                if ((row['job_id'], row['name']) == (self.job, self.name)
                        and (self.partition is None or row['partition'] == self.partition)
                        and row['state'] in slurm.ACTIVE):
                    self.scheduler_state = row['state']
        return result


def observe_status(cfg, path, transport, **options):
    """Attach retry evidence only to an upgraded, completed CLI status query."""
    from ag import status

    if not os.path.lexists(path / '.cancel-claim'):
        return status.check(cfg, path, transport, **options)
    publication = options.get('publication') or nullcontext
    with study_operation(cfg, path.parent.parent.name), _cancel_lock(path):
        last = _last_claim(path)
        if last is None:
            raise ValueError('Cancellation claim changed before status query')
        with publication():
            # Invalidate earlier evidence before any IO, including when the
            # transport fails or leaves a previously active status unchanged.
            journal.append(path.parent.parent, 'cancel_status', path.name, 'started')
        current = state.read(path)
        manifest = attempt.read_manifest(path)
        job, binding = _job_binding(path, manifest, current)
        started = time.time()
        slurm = scheduler_kind(cfg) == 'slurm'
        if slurm:
            transport = _QueueObservation(transport, job, manifest, cfg.get('partition'))
        result = status.check(cfg, path, transport, **options)
        scheduler_state = result.get('scheduler_state')
        observed_at = result.get('scheduler_observed_at')
        exact_active = (transport.scheduler_state is not None and transport.scheduler_state == scheduler_state
                        if slurm else scheduler_state in _PBS_ACTIVE
                        and (result.get('observation') or {}).get('job_id') == job)
        if (exact_active and type(observed_at) in (int, float) and math.isfinite(observed_at)
                and observed_at >= started and _job_binding(path, manifest, result) == (job, binding)):
            with publication():
                if state.read(path) != result:
                    raise ValueError('Attempt state changed during observation; refresh required')
                journal.append(path.parent.parent, 'cancel_status', path.name, 'active', dict(
                    claim=last.name, binding=binding, query_started_at=started,
                    scheduler='slurm' if slurm else 'pbs', scheduler_state=scheduler_state,
                    scheduler_observed_at=observed_at))
        return result


def _job_binding(path, manifest, current):
    try:
        job = submission.verified_job(path, manifest, current)
    except AttributeError as exc:
        raise ValueError('Invalid submission binding record') from exc
    binding = dict(study=manifest['study_id'], attempt_id=manifest['attempt_id'],
                   cluster=manifest.get('cluster', 'default'))
    if 'cluster' not in manifest and not (path / 'submission.json').exists():
        if manifest.get('scheduler', 'pbs') != 'pbs':
            raise ValueError('A status-only cancellation binding requires legacy default PBS')
        binding.update(binding_source='status.json', job_id=job)
    else:
        binding.update(binding_source='submission.json', job_id=submission.qualified(manifest, job),
                       manifest_sha256=sha256((path / 'manifest.json').read_bytes()).hexdigest())
    return job, binding


def cancellation_target(path, manifest, current):
    last_claim = _last_claim(path)
    lifecycle = current['state']
    terminal = lifecycle in ('finished', 'fetched', 'cancelled')
    residue = (lifecycle in ('finished', 'fetched') and current.get('scheduler_residue') is True
               or terminal and last_claim is not None)
    if lifecycle not in approval.ACTIVE_CANCEL_STATES and not residue:
        raise ValueError('Cancellation requires an active job or scheduler residue and recorded job ID')
    if current.get('queue_handoff') == 'departed' or not current.get('job_id'):
        raise ValueError('Cancellation requires an active job or scheduler residue and recorded job ID')
    job, binding = _job_binding(path, manifest, current)
    proof = (_retry_observation(path, current, binding, last_claim, manifest.get('scheduler', 'pbs'))
             if last_claim else None)
    return job, binding, 'scheduler_residue' if residue else lifecycle, proof


def cancel(cfg, path, transport, *, approval_id=None, policy_name=None):
    m = attempt.read_manifest(path)
    cfg = for_manifest(cfg, m)
    root = path.parent.parent
    transport = bound_transport(transport, cfg)
    is_slurm = scheduler_kind(cfg) == 'slurm'
    if hasattr(transport, 'record_to'):
        # Transport callbacks must not publish status/journal during network IO.
        transport.record_to([])

    def publication():
        return autonomy.manual_publication_guard(cfg, root.name, cancel=True)

    def bound_status():
        current = state.read(path)
        if attempt.read_manifest(path) != m or _job_binding(path, m, current) != (job, binding):
            raise ValueError('Submission binding changed during cancellation')
        return current

    with study_operation(cfg, root.name), _cancel_lock(path), submission_lock(cfg):
        autonomy._require_no_manual_writer(cfg, root.name)
        with publication():
            current = state.read(path)
            if attempt.read_manifest(path) != m:
                raise ValueError('Submission binding changed before cancellation')
            target = cancellation_target(path, m, current)
            job, binding, canonical_state, proof = target
        command = remote.slurm_cancel(job) if is_slurm else remote.cancel(job)
        if approval_id is None and policy_name is None:
            text = (f"{path.name}\nCluster: {cfg['_cluster']}\nJob: {current['job_id']}\n{m['template']} | {m['tier']} {m['cores']} cores | "
                    f"{m['walltime']} | SHA256 {m['bundle_sha256'][:12]}\n"
                    f"点「终止作业」将停止 {cfg['_cluster']}:{job}，不会自动重提；"
                    "点「保留作业」或按回车保持运行。")
            if not confirm.confirm(text, '取消作业'):
                with publication():
                    bound_status()
                    journal.append(root, 'cancel', path.name, 'user_cancelled')
                raise UserCancelled('Cancellation declined')
        with publication():
            if bound_status() != current:
                raise ValueError('Status changed during confirmation or authorization; no cancellation issued')
            if cancellation_target(path, m, current) != target:
                raise ValueError('Cancellation evidence changed; no cancellation issued')
            scope = dict(binding, retry_after=proof['claim']) if proof else binding
            authorization = approval.authorize_cancel(cfg, root, scope, canonical_state,
                                                     approval_id=approval_id, policy_name=policy_name)
            audit = dict(scope, job_id=current['job_id'], canonical_state=canonical_state,
                         authorization=authorization)
            approval.consume_cancel(root, scope, authorization)
            # qdel may succeed before SSH drops. Serialize the permanent claim
            # with owner observations, but release short locks before dispatch.
            try:
                if proof is None:
                    claim(path / '.cancel-claim')
                else:
                    number = int(proof['claim'].removeprefix('.cancel-claim-')) if proof['claim'] != '.cancel-claim' else 0
                    audit['cancel_claim'] = f'.cancel-claim-{number + 1}'
                    approval.exclusive_write(root, path / audit['cancel_claim'], approval.json_bytes(dict(
                        audit, schema='ag-cancel-claim/1', previous_observation=proof, claimed_at=journal.now())))
            except FileExistsError as exc:
                raise ValueError(CANCEL_CLAIMED) from exc
        try:
            result = transport.run(command)
            require_ok(result, 'scancel' if is_slurm else 'qdel')
        except BaseException as exc:
            audit['outcome'] = 'failed_or_unknown'
            with publication():
                bound_status()
                journal.append(root, 'cancel', path.name, 'failed_or_unknown', audit)
            exc.cancellation = audit
            raise
        with publication():
            current = bound_status()
            # Incomplete fetch compares the journal with the exact status ID.
            audit.update(outcome='cancelled', job_id=current['job_id'])
            journal.append(root, 'cancel', path.name, 'succeeded', audit)
            if current['state'] not in approval.ACTIVE_CANCEL_STATES:
                # A status/fetch publication can complete while qdel/scancel is
                # in flight. Keep that newer observation and its exit status.
                result = state.write(path, current['state'], exit_status=current.get('exit_status'),
                                     note=('Confirmed exact-job scancel accepted' if is_slurm else
                                           'Scheduler cleanup qdel accepted; removal not yet verified'),
                                     cleanup_status='scancel_accepted' if is_slurm else 'qdel_accepted')
            else:
                result = state.write(path, 'cancelled', note=('Confirmed exact-job scancel accepted' if is_slurm else
                                                             'Confirmed exact-job qdel succeeded'))
            return dict(result, cancellation=audit)


def _checkpoint_free_route(route, multiplicity):
    """Positive syntax proof, not a blacklist of known checkpoint readers.

    Unknown options (including abbreviated readers and IOp) cannot establish
    absence of a dependency. This only narrows automatic reroute eligibility;
    prepare and scientific method selection keep their existing behavior.
    """
    from ag._profile_sources import protocol
    compact = re.sub(r'\s*([=,/])\s*', r'\1', route.lower())
    compact = re.sub(r'\(\s*', '(', compact)
    compact = re.sub(r'\s*\)', ')', compact)
    method = protocol(compact, multiplicity)
    if not re.fullmatch(
            r'(?:sto-[36]g|[346]-[23]11?\+{0,2}g(?:\*{1,2}|\([0-9dpf,]+\))?'
            r'|def2(?:svp|svpd|tzvp|tzvpp|tzvpd|tzvppd|qzvp|qzvpp|qzvpd|qzvppd)'
            r'|(?:aug-)?cc-pv[dtq]z)', method['basis']):
        raise ValueError('Unknown basis syntax cannot prove absence of a checkpoint dependency')
    body = re.sub(r'^#[pnt]?\s*', '', compact)
    matches = list(re.finditer(r'(?:[^()\s]+|\([^()]*\))+', body))
    end = 0
    tokens = []
    for match in matches:
        if body[end:match.start()].strip():
            raise ValueError('Unrecognized Gaussian route syntax')
        tokens.append(match[0])
        end = match.end()
    if body[end:].strip() or sum('/' in token for token in tokens) != 1:
        raise ValueError('Unrecognized Gaussian route syntax')
    bare = {'sp', 'opt', 'freq', 'nosymm', 'nosymmetry', '5d', '6d', '7f', '10f'}
    options = {
        'opt': {'ts', 'qst2', 'qst3', 'tight', 'verytight', 'calcfc', 'calcall',
                'noeigentest', 'cartesian', 'modredundant'},
        'freq': {'noraman', 'raman', 'hpmodes'},
        'scf': {'tight', 'verytight', 'xqc', 'qc', 'novaracc', 'fermi', 'diis', 'nodiis'},
        'int': {'ultrafine', 'superfinegrid', 'finegrid', 'sg1grid'},
        'empiricaldispersion': {'gd2', 'gd3', 'gd3bj'},
    }
    numeric = {'opt': r'(?:maxcycles|maxstep)=[1-9][0-9]*',
               'scf': r'(?:maxcycle|maxcycles|conver)=[1-9][0-9]*'}
    seen = set()
    for token in tokens:
        if '/' in token:
            continue  # protocol() already requires one recognized method/basis.
        if token in bare:
            key = token
        else:
            match = re.fullmatch(r'([a-z]+)(?:=([^()]+)|=?\(([^()]+)\))', token)
            if not match:
                raise ValueError('Unknown Gaussian option cannot prove checkpoint independence')
            key = {'integral': 'int', 'em': 'empiricaldispersion'}.get(match[1], match[1])
            values = (match[2] or match[3]).split(',')
            if key == 'scrf':
                # protocol() extracts a comparison label; it is not a complete
                # lexer and may retain whitespace inside a solvent value.
                models = {'smd', 'pcm', 'iefpcm', 'cpcm', 'dipole', 'ipcm', 'scipcm'}
                solvents = {'water', 'methanol', 'ethanol', 'acetone', 'acetonitrile',
                            'benzene', 'toluene', 'dichloromethane', 'chloroform',
                            'tetrahydrofuran', 'dimethylsulfoxide', 'diethylether',
                            'n-hexane', 'cyclohexane'}
                if (len(values) != 2 or sum(value in models for value in values) != 1
                        or sum(value in {'solvent=' + s for s in solvents} for value in values) != 1):
                    raise ValueError('Unrecognized SCRF options')
            elif key == 'counterpoise' and values == ['2']:
                pass
            elif key not in options or any(
                    value not in options[key] and not re.fullmatch(numeric.get(key, r'(?!)'), value)
                    for value in values):
                raise ValueError('Unknown or checkpoint-reading Gaussian option; reroute refused')
        if key in seen:
            raise ValueError('Duplicate Gaussian option cannot prove checkpoint independence')
        seen.add(key)


def _read(result, purpose):
    from ag import pbs
    text = require_ok(result, purpose)
    if not pbs.query_stderr_ok(result):
        raise autonomy.ObjectRefused('Unexpected diagnostic reading ' + purpose)
    return text


def _observe(cfg, manifest, binding, reader, *, pending, origin=None, expected=None):
    """Return an instance identity and state; only an exact queue read proves departure."""
    from ag import approval, pbs, slurm, status
    from ag.config import ssh_identity
    proof = None
    job = submission.raw_job(manifest, binding['job_id'])
    owner = _read(reader.run(remote.identity()), 'account identity').strip()
    account = ssh_identity(cfg)
    if not account or owner != account[2] or not re.fullmatch(r'[A-Za-z0-9_.-]+', owner):
        raise ValueError('Invalid scheduler account')
    if scheduler_kind(cfg) == 'pbs':
        full_job = pbs.full_job_id(job)
        answer = reader.run(remote.pbs_evidence_job(full_job))
        if (getattr(answer, 'absent_pbs_job', None) == full_job
                or pbs.evidence_job_absent(answer.stdout, answer.stderr, answer.returncode, job_id=full_job)):
            return None, 'departed', None
        record = pbs.parse_evidence_job(_read(answer, 'exact PBS job'), job_id=job,
                                        name=manifest['pbs_job_name'], username=owner)
        attrs = record['attributes']
        queued = pbs.evidence_time(attrs.get('qtime'), field='qtime', tz=timezone.utc)
        created = pbs.evidence_time(attrs.get('ctime'), field='ctime', tz=timezone.utc)
        instance = dict(job_id=job, owner=record['owner'], name=record['name'], created=created,
                        submit=datetime.fromisoformat(queued).timestamp())
        state_name = record['state']
        if pending:
            if state_name != 'Q':
                raise autonomy.ObjectRefused('The original PBS job is no longer queued')
            client = reader.run(remote.pbs_evidence_version())
            version = pbs.parse_evidence_version(client.stdout, client.stderr, client.returncode)
            server = pbs.parse_evidence_server(_read(reader.run(remote.pbs_evidence_server()), 'PBS server'))
            if server['version'] != version['version'] or server['server'] != record['server']:
                raise autonomy.ObjectRefused('PBS version/server evidence differs from original job')
            dialect = ('torque-' if version['format'] == 'version_commit' else 'openpbs-') + server['version']
            reviewed = pbs.review_never_started(record, origin=origin or record, observed_at=autonomy.now(),
                                                dialect=dialect, tz=timezone.utc)
            proof = dict(dialect=dialect, counter=reviewed['counter_field'], launches=0,
                         observation_sha256=approval.digest(record))
        if state_name == 'C':
            state_name = 'departed'
    else:
        # One complete account inventory also works when the exact job has
        # disappeared. A successful empty exact accounting query alone cannot.
        cluster = expected['cluster'] if expected else binding.get('scheduler_cluster')
        command = remote.reroute_slurm_queue(owner, cluster)
        queue = slurm.parse_queue(_read(reader.run(command), 'local Slurm queue'))
        if any(row['owner'] != owner for row in queue):
            raise ValueError('Slurm account inventory owner differs')
        active = next((row for row in queue if row['job_id'] == job), None)
        if active is None:
            return None, 'departed', None
        if active['name'] != manifest['attempt_id']:
            raise autonomy.ObjectRefused('Slurm job number now belongs to a different instance')
        raw = _read(reader.run(remote.reroute_slurm_history(job)), 'exact Slurm history')
        instance, accounting_state, never = slurm.reroute_history(
            raw, job, manifest['attempt_id'], owner, binding.get('scheduler_cluster'))
        state_name, record = active['state'], None
        if pending and (state_name != 'PENDING' or not never or active['elapsed'] not in ('0:00', '00:00', '00:00:00')):
            raise autonomy.ObjectRefused('Missing positive evidence of a never-started Slurm job')
        if state_name in slurm.TERMINAL and accounting_state != state_name:
            raise autonomy.ObjectRefused('Slurm terminal observations disagree')
        if pending:
            proof = dict(state=accounting_state, elapsed=0, restarts=0, observation_sha256=approval.digest(raw))
    if pending:
        for name in ('ag-start.json', 'ag-exit.json'):
            if _read(reader.run(remote.receipt(cfg, manifest, name)), name) != 'absent\n':
                raise autonomy.ObjectRefused('Original Attempt already has a program receipt')
        if any(v is not None for v in status.outputs(cfg, manifest, reader).values()):
            raise autonomy.ObjectRefused('Original Attempt already has program outputs')
        proof.update(observed_at=autonomy.now(), output_absent=True, receipts_absent=True)
    return instance, state_name, (record, proof)


def _owned(cfg, path, current):
    from ag import autonomy_submission as evidence
    record, digest = evidence._scientific_reservation(path)
    row = evidence._check_consumption(record, digest, current)
    report = evidence._owned_audit(path, record, digest)
    manifest = attempt.read_manifest(path)
    selected = for_manifest(cfg, manifest)
    if (record['account_sha256'] != evidence.account_identity(selected)
            or row['round_id'] != current['current_round'] or row['dispatch_started'] is None):
        raise ValueError('Queue handoff source account/round/dispatch differs')
    job = submission.verified_job(path, manifest, state.read(path))
    if not report['job_id'] or report['job_id'] != submission.qualified(manifest, job):
        raise ValueError('Queue handoff source has no verified exact binding')
    if scheduler_kind(selected) == 'pbs':
        from ag.pbs import full_job_id
        full_job_id(job)
    binding = evidence._json(evidence._read_file(path / 'submission.json'))
    return record, digest, manifest, binding, selected


class QueueSource:
    """Created from an owned queued Attempt; the selector only sees a copy of its evidence."""
    def __init__(self, cfg, path, current, context, factory):
        from ag import autonomy_policy, submit
        self.path = path
        record, digest, self.manifest, self.binding, self.selected = _owned(cfg, path, current)
        policy, rule = submit.bound_policy(cfg, current, context)
        self.rule_digest = rule
        self.limits = autonomy_policy.reroute_limits(policy)
        if (not self.limits or record['rule_sha256'] != rule or record['object_id'] != context['object_id']
                or self.selected['_cluster'] not in self.limits['entries']):
            raise autonomy.ObjectRefused('Source is outside the enabled queue reroute policy')
        self.reader = factory(self.selected, read_only=True)
        self.reference = dict(placement=dict(study_key=record['study_key'], attempt_id=path.name, record_sha256=digest),
                              entries=self.limits['entries'], job_id=self.binding['job_id'])
        self.origin = None
        # A recycled job number and a repeated name cannot move the source's
        # scheduler submission time outside its original dispatch/binding window.
        from ag import approval, autonomy_submission as evidence
        events = [evidence._json(line) for line in evidence._read_file(path.parent.parent / 'journal.jsonl').splitlines()]
        bound = next((e for e in events if e['attempt_id'] == path.name and e['action'] == 'state'
                      and e['result'] in ('submitted', 'running', 'finished')), None)
        if bound is None:
            raise autonomy.ObjectRefused('No original local binding time for the queued job')
        self.dispatched_at = int(current['submissions'][path.name]['dispatch_started']['at'])
        self.bound_at = int(approval.timestamp(bound['ts']).timestamp())

    def refresh(self):
        try:
            instance, scheduler_state, sample = _observe(self.selected, self.manifest, self.binding,
                self.reader, pending=True, origin=self.origin, expected=self.reference.get('instance'))
        except ValueError as exc:
            raise autonomy.ObjectRefused('Unverified queue evidence: ' + str(exc)) from exc
        if (not instance or not self.dispatched_at <= instance['submit'] <= self.bound_at
                or autonomy.now() - instance['submit'] < self.limits['min_queue_minutes'] * 60
                or self.reference.get('instance', instance) != instance):
            raise autonomy.ObjectRefused('Queue instance changed, departed, or has insufficient queue age')
        self.reference['instance'] = instance
        record, proof = sample
        self.origin = self.origin or record
        self.reference.setdefault('never_started', proof)

    def verify(self, cfg, current, context, rule_digest, *, path=None, exclude=None):
        from ag import autonomy_submission as evidence
        record, digest, old, binding, selected = _owned(cfg, self.path, current)
        if rule_digest != self.rule_digest or rule_digest != record['rule_sha256']:
            raise ValueError('Reroute requires the original plan-bound rule')
        if (digest != self.reference['placement']['record_sha256'] or old != self.manifest
                or binding != self.binding or self.selected != selected):
            raise ValueError('Immutable reroute source identity changed')
        item = current['submissions'][self.path.name]
        rows = [v for v in current['submissions'].values() if v['attempt_id'] != exclude]
        if (record['object_id'] != context['object_id'] or record['plan_sha256'] != context['plan_sha256']
                or state.read(self.path)['state'] != 'submitted' or self.path.name in current.get('queue_handoffs', {})
                or evidence._has_cancellation(self.path, current)
                or any(v['round_id'] == item['round_id'] and v['object_id'] == item['object_id']
                       and v['attempt_id'] != self.path.name and v['at'] >= item['at']
                       and not v['aborted_before_dispatch'] for v in rows)):
            raise autonomy.ObjectRefused('Original Attempt is no longer the eligible queued object')
        autonomy.check_reroute_count(rows, dict(item, run_id=context['run_id']), self.limits)
        if path is not None:
            from ag.config import unmerged_clusters
            replacement = attempt.read_manifest(path)
            if unmerged_clusters(for_manifest(cfg, replacement)):
                raise autonomy.ObjectRefused('Target has unmerged login aliases; combined quota cannot be verified')
            if (replacement['cluster'] not in self.limits['entries'] or replacement['template'] != old['template']
                    or replacement['walltime'] != old['walltime'] or replacement.get('parent_chk')
                    or replacement.get('input_validation')):
                raise autonomy.ObjectRefused('Replacement is outside the source or entry scope')
            if _program_identity(cfg, self.path, old) != _program_identity(cfg, path, replacement):
                raise ValueError('The replacement changed the frozen scientific inputs')


def _program_identity(cfg, path, manifest):
    if ('parent_chk' in manifest or 'input_validation' in manifest
            or manifest['template'] not in ('gaussian', 'gaussian-cp', 'xtb', 'crest')):
        raise autonomy.ObjectRefused('A checkpoint-independent frozen input is required')
    files = dict(attempt.verified_files(for_manifest(cfg, manifest), path, manifest))
    del files['job.slurm' if manifest['scheduler'] == 'slurm' else 'job.pbs']
    if manifest['template'].startswith('gaussian'):
        name = attempt.program_input_name(manifest)
        _checkpoint_free_route(manifest['science']['route'], manifest['science']['multiplicity'])
        # Only scheduler resource directives may be regenerated for the target tier.
        lines = files[name].splitlines(keepends=True)
        header = []
        while lines and lines[0].startswith(b'%'):
            line = lines.pop(0)
            if not re.match(rb'%(?:nprocshared|mem)=', line, re.IGNORECASE):
                header.append(line)
        files[name] = b''.join(header + lines)
    return files, manifest['template_params'], manifest['parents'], manifest['science']['method_basis'], manifest['card']


def _replacement_options(cfg, source, directory):
    m, path = source.manifest, source.path
    files, params, parents, basis, card = _program_identity(cfg, path, m)
    options = dict(template=m['template'], walltime=m['walltime'], tier=m['tier'], label=m['label'],
                   method_basis=basis, parents=parents, params=dict(params), card=card['name'] if card else None)
    if m['template'].startswith('gaussian'):
        name = attempt.program_input_name(m)
        data = files[name]
        if m['template'] == 'gaussian-cp':
            fragment = m['science']['counterpoise']['file']
            options['fragments'] = path / 'inputs' / fragment
            # _prepare builds Counterpoise fragment labels from the frozen CSV.
            header, title, geometry = data.decode().strip().split('\n\n')
            rows = geometry.splitlines()
            rows[0] = ' '.join(rows[0].split()[:2])
            rows[1:] = [re.sub(r'\(Fragment=[12]\)', '', row, count=1) for row in rows[1:]]
            data = ('\n\n'.join((header, title, '\n'.join(rows))) + '\n\n').encode()
        target = Path(directory) / name
        target.write_bytes(data)
        options['input_path'] = target
    else:
        names = set(files)
        if 'constraints.inp' in names:
            names.remove('constraints.inp')
            options['constraints'] = path / 'inputs' / 'constraints.inp'
            options['params'].pop('--cinp' if m['template'] == 'crest' else '--input')
        if len(names) != 1:
            raise autonomy.ObjectRefused('Unknown source input attachments')
        options['input_path'] = path / 'inputs' / names.pop()
    return options


def _handoff_pair(cfg, study_name, successor, guard, context):
    from ag import autonomy_policy, autonomy_submission as evidence, submit, study
    cfg = submit.autonomous_configuration(cfg)
    current = guard.check_current('cancel')
    root = study.locate(cfg, study_name) / 'attempts'
    record, _, manifest, binding, target = _owned(cfg, root / successor, current)
    policy, digest = submit.bound_policy(cfg, current, context)
    limits = autonomy_policy.reroute_limits(policy)
    ref = record['selection']['input']['request']['reroute_from']
    old_id = ref['placement']['attempt_id']
    old_record, old_digest, old, old_binding, selected = _owned(cfg, root / old_id, current)
    if (not limits or record['rule_sha256'] != digest or old_record['rule_sha256'] != digest
            or selected['_cluster'] not in limits['entries'] or target['_cluster'] not in limits['entries']
            or old_digest != ref['placement']['record_sha256'] or old_binding['job_id'] != ref['job_id']
            or old_record['object_id'] != record['object_id'] or current['submissions'][successor]['queue_source'] != old_id
            or record['account_sha256'] == old_record['account_sha256'] and
                submission.raw_job(manifest, binding['job_id']) == submission.raw_job(old, old_binding['job_id'])):
        raise ValueError('Queue handoff ownership, rule or distinct scheduler binding changed')
    if evidence._has_cancellation(root / old_id, current):
        raise autonomy.ObjectRefused('Manual cancellation evidence exists for the old job; read-only review required')
    obj = current['objects'].get(record['object_id'])
    if isinstance(obj, dict) and obj.get('status') == 'unknown_pending_reconcile':
        raise autonomy.ObjectRefused('Object awaits read-only UNKNOWN reconciliation')
    guard.check_link(cfg, cluster=selected['_cluster'])
    return selected, old, old_binding, ref['instance'], binding['job_id']


def _mark_old(path, successor, stage):
    previous = state.read(path)
    if (previous.get('superseded_by'), previous.get('queue_handoff')) != (successor, stage):
        # Scheduler lifecycle and billing evidence continue through ordinary status.
        state.write(path, previous['state'], exit_status=previous.get('exit_status'), note=previous.get('note'),
                    superseded_by=successor, queue_handoff=stage)


def cleanup_successor(cfg, name, successor, context, factory):
    """Retry at most once per wake after re-observing the exact old instance."""
    from ag import study, submit

    @contextmanager
    def checked():
        with submit.autonomous_transaction(cfg), autonomy.submission_guard(cfg, name, context['run_id'],
                context['token'], plan_sha256=context['plan_sha256']) as guard:
            yield guard, _handoff_pair(cfg, name, successor, guard, context)

    with checked() as (guard, pair):
        selected, old, binding, instance, new_job = pair
        old_id, old_job = old['attempt_id'], binding['job_id']
        old_path = study.locate(cfg, name) / 'attempts' / old_id
        saved = guard.snapshot.get('queue_handoffs', {}).get(old_id)
        if saved is None:
            guard.handoff('superseded_cancel_pending', successor, new_job, old_job)
        elif saved['successor'] != successor:
            raise ValueError('Conflicting superseding Attempt')
        elif saved['stage'] == 'departed':
            _mark_old(old_path, successor, 'departed')
            return 'departed'
        _mark_old(old_path, successor, 'superseded_cancel_pending')
    reader = factory(selected, read_only=True)
    for dispatch in (True, False):
        try:
            seen, phase, _ = _observe(selected, old, binding, reader, pending=False, expected=instance)
        except (ValueError, OSError):
            return 'superseded_cancel_pending'
        if seen is not None and seen != instance:
            return 'identity_changed'
        with checked() as (guard, fresh):
            if fresh != pair:
                raise ValueError('Queue handoff binding changed during observation')
            saved = guard.snapshot['queue_handoffs'][old_id]
            if saved['stage'] == 'departed':
                return 'departed'
            if phase == 'departed':
                guard.handoff('departed', successor, new_job, old_job, observation=phase)
                _mark_old(old_path, successor, 'departed')
                return 'departed'
            if not dispatch or any(v['run_id'] == context['run_id'] for v in saved['attempts']):
                return 'superseded_cancel_pending'
            if phase not in ('Q', 'PENDING', 'R', 'E', 'RUNNING', 'COMPLETING', 'CONFIGURING'):
                return 'superseded_cancel_pending'
            stage = 'cancel_dispatch' if phase in ('Q', 'PENDING') else 'superseded_started_before_cancel'
            guard.handoff(stage, successor, new_job, old_job, observation=phase)
        job = submission.raw_job(old, old_job)
        command = (remote.reroute_slurm_cancel(job, instance) if old['scheduler'] == 'slurm' else remote.cancel(job))
        try:
            result = factory(selected, read_only=False).run(command)
            response = ('acknowledged' if result.returncode == 0 else
                        'response_lost' if result.returncode == 255 else 'scheduler_error')
        except OSError:
            response = 'response_lost'
        with checked() as (guard, fresh):
            if fresh != pair:
                raise ValueError('Queue handoff binding changed after cancellation')
            if guard.snapshot['queue_handoffs'][old_id]['stage'] == 'departed':
                return 'departed'
            guard.handoff('cancel_response', successor, new_job, old_job, observation=response)
        if response == 'response_lost':
            return 'superseded_cancel_pending'
        # Acknowledgement, nonzero missing-job and ambiguous responses all
        # require the next exact observation before releasing concurrent cores.
    return 'superseded_cancel_pending'


def reroute_queue(cfg, name, context, *, source_id=None, factory=None):
    """Run under an existing wake. Cleanup also discovers post-crash and T237 late bindings."""
    import tempfile
    from ag import autonomy_submission as evidence, study, submit
    from ag.transport import SSHTransport
    factory = factory or SSHTransport
    cfg = submit.autonomous_configuration(cfg)
    current = autonomy.check(cfg, name, context['run_id'], context['token'], action='reroute',
                             plan_sha256=context['plan_sha256'])['state']
    root = study.locate(cfg, name) / 'attempts'
    if source_id is None:
        results = {}
        for successor, row in current.get('submissions', {}).items():
            if ('queue_source' not in row or row['round_id'] != current['current_round']
                    or row['plan_sha256'] != context['plan_sha256'] or row['aborted_before_dispatch']):
                continue
            if (current.get('queue_handoffs', {}).get(row['queue_source'], {}).get('stage') == 'departed'
                    and state.read(root / row['queue_source']).get('queue_handoff') == 'departed'):
                continue
            record, _ = evidence._scientific_reservation(root / successor)
            if record['policy_name'] != context['policy_name']:
                continue
            if evidence.confirmed_successor(root / successor, current):
                try:
                    results[successor] = cleanup_successor(cfg, name, successor, context, factory)
                except (autonomy.ObjectRefused, autonomy.LinkDeferred) as exc:
                    results[successor] = str(exc)
        return results
    source_path = root / study.identifier(source_id)
    record, _ = evidence._scientific_reservation(source_path)
    c = dict(context, object_id=record['object_id'], job_class=record['selection']['input']['request']['job_class'])
    source = QueueSource(cfg, source_path, current, c, factory)
    with autonomy.submission_guard(cfg, name, c['run_id'], c['token'], plan_sha256=c['plan_sha256']) as guard:
        guard.check_link(cfg, cluster=source.selected['_cluster'])
        _, rule_digest = submit.bound_policy(cfg, guard.snapshot, c)
        source.verify(cfg, guard.snapshot, c, rule_digest)
    try:
        source.refresh()
    except (autonomy.ObjectRefused, OSError) as exc:
        with autonomy.submission_guard(cfg, name, c['run_id'], c['token'], plan_sha256=c['plan_sha256']) as guard:
            guard.check_current('reroute')
            journal.append(root.parent, 'reroute', source_id, 'deferred', str(exc))
        raise
    c = {k: v for k, v in c.items() if k != 'study_id'}
    c['reroute_source'] = source
    with tempfile.TemporaryDirectory(prefix='ag-reroute-') as temp:
        options = _replacement_options(cfg, source, temp)
        replacement = attempt.prepare(cfg, study_name=name, autonomous=c, **options)
    path = root / replacement['attempt_id']
    result = submit.submit(cfg, [path.name], factory(for_manifest(cfg, replacement), read_only=False), autonomous=c)
    return dict(successor=path.name, result=result, cleanup=cleanup_successor(cfg, name, path.name, context, factory))
