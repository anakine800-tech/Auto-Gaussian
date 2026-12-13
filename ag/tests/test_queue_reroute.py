"""Queue handoffs with real ownership, preparation, ledger and lease, and synthetic schedulers."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from ag import attempt, autonomy, autonomy_policy, autonomy_submission, budget, cancel, config, confirm
from ag import journal, remote, route, state, status, study, submit
from ag.transport import Result, SSHConnectionError
from test_autonomy import VERSIONS, spec
from test_autonomy_policy import ROUTE, rule
from test_core import Fake, INPUT, cfg
from test_pbs_version_fixtures import capture
from test_routing_ladder import node, snapshot


def science_owner(directory, current, history):
    bindings = autonomy_submission._successor_bindings(directory, current, history)
    return autonomy_submission._scientific_owner(history, bindings)


class Site(Fake):
    def __init__(self, selected, log):
        super().__init__(selected)
        self.log = log
        self.jobs = {}
        self.departed_manifests = {}
        self.mode = 'Q'
        self.drop_cancel = False
        self.before_cancel = None
        self.counter = '    start_count = 0\n'

    def run(self, command):
        op = command.operation
        self.log.append((self.cfg['_cluster'], op, command.text))
        active = next(iter(self.jobs.values()), None)
        if op == 'cancel':
            if self.before_cancel:
                self.before_cancel()
            if self.drop_cancel:
                self.drop_cancel = False
                raise SSHConnectionError('synthetic timeout')
            self.departed_manifests.update(self.jobs)
            self.jobs.clear()
            return Result()
        if op == 'pbs_evidence_version' or op == 'pbs_evidence_server':
            item = capture('6.1.2', 'client' if op == 'pbs_evidence_version' else 'server')
            return Result(item['returncode'], item['stdout'], item['stderr'])
        if op == 'pbs_evidence_job':
            job = command.text.split()[-1]
            if not active:
                return Result(153, '', f'qstat: Unknown Job Id Error {job}\n')
            return Result(stdout=f"Job Id: {job}\n    Job_Name = {active['pbs_job_name']}\n"
                          f"    Job_Owner = fixture@fixture\n    job_state = {self.mode}\n"
                          f"    ctime = {self.queued_at}\n    qtime = {self.queued_at}\n{self.counter}")
        if op == 'output_observation':
            manifests = self.departed_manifests | self.jobs
            matches = [manifest for manifest in manifests.values()
                       if command == remote.output_observation(self.cfg, manifest)]
            assert len(matches) == 1, 'File observation must identify one simulated Attempt'
            return Result(stdout=''.join(name + ' absent\n' for name in remote.output_names(matches[0])))
        if op == 'slurm_jobs':
            if not active:
                return Result()
            return Result(stdout=f"123|{active['attempt_id']}|fixture|{self.mode}|8|0:00|fixture\n")
        if op == 'slurm_accounting':
            if '--duplicates' not in command.text:
                return Result(stdout=self.final_accounting)
            stamp = datetime.fromtimestamp(self.queued_at, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')
            return Result(stdout=f"fixture|123|{active['attempt_id']}|fixture|456|{stamp}|Unknown|Unknown|{self.mode}|0|0\n")
        return super().run(command)


@pytest.fixture
def queue_case(tmp_path, cfg, monkeypatch):
    def create(scheduler='pbs', *, shared_limit=None, queue_source_cell=False, allowed=None):
        at = [datetime(2026, 10, 29, tzinfo=timezone.utc).timestamp()]
        monkeypatch.setattr(autonomy, 'now', lambda: at[0])
        monkeypatch.setattr(journal, 'now', lambda: datetime.fromtimestamp(at[0], timezone.utc).isoformat())
        monkeypatch.setattr(autonomy, 'versions', lambda: deepcopy(VERSIONS))
        monkeypatch.setattr(config, 'ssh_identity', lambda c: (c['ssh']['host'], 22, 'fixture'))
        monkeypatch.setattr(confirm, 'confirm', lambda *a: pytest.fail('unexpected manual confirmation'))
        entries, cells, log = {}, [], []
        for name in ('fast', 'default'):
            entry = deepcopy(cfg)
            entry['ssh']['host'] = 'fixture-' + name
            entry['resources'].update(max_committed_cores=64, max_queued_cores=32)
            if shared_limit:
                entry['ssh']['host'] = 'shared-fixture'
                entry['scheduler'] = {'queue': 'queue-' + name}
                entry['resources']['max_cores'] = 8
                entry['resources']['tiers'] = {'simple': entry['resources']['tiers']['simple']}
                entry['resources'][shared_limit] = 8
            if scheduler == 'slurm':
                entry.update(scheduler='slurm', partition='fixture')
            entries[name] = entry
            cells.append(dict(id='free-' + name, cluster=name, tier='simple', classes=['main'],
                              condition='free', min_free_cores=8, max_placements=2))
        if queue_source_cell:
            cells[-1].update(condition='queue', max_placements=1)
            del cells[-1]['min_free_cores']
        local = dict(local=cfg['local'], _config_dir=cfg['_config_dir'], clusters=entries,
                     routing=dict(gaussian=list(entries), ladder=cells))
        file = tmp_path / 'local.toml'
        file.write_text('Synthetic loader\n')
        local['_config_path'] = str(file)
        monkeypatch.setattr(config, 'load_config', lambda *a, **kw: deepcopy(local))
        root = Path(local['local']['studies_root'])
        study.init(local, 'smoke')
        opts = dict(study_name='smoke', template='gaussian', tier='simple', walltime='00:30:00', label='water',
                    method_basis='Synthetic water fixture', input_path=tmp_path / 'water.gjf')
        opts['input_path'].write_text(INPUT.replace('# B3LYP/6-31G(d) SP', ROUTE))
        manifest = attempt.prepare(local, **opts)
        path = attempt.find(local, manifest['attempt_id'])
        policy = rule(local)
        policy.update(study_key=autonomy_submission.study_identity(path.parent.parent)['study_key'],
                      routing_sha256=route.ladder_config_identity(local), reroute=dict(entries=allowed or list(entries), min_queue_minutes=5))
        policy['clusters']['fast'] = deepcopy(policy['clusters']['default'])
        bounds = {k: deepcopy(policy[k]) for k in autonomy_policy.PLAN_BOUND_KEYS | {'reroute'}}
        autonomy.initialize(local, 'smoke')
        plan = autonomy.create_plan(local, 'smoke', spec(valid_until=at[0]+86400, submission_policy=bounds))
        autonomy.confirm(local, 'smoke', plan['plan_id'], plan['sha256'], 'Synthetic approval')
        begun = autonomy.begin(local, 'smoke', plan['plan_id'], 'Synthetic round')
        wake = autonomy.start(local, 'smoke', plan['plan_id'], 'fixture')
        policy.update(plan_sha256=plan['sha256'], round_id=begun['state']['current_round'])
        local['approval'] = {'autonomous_policies': {'bounded': policy}}
        c = dict(run_id=wake['run_id'], token=wake['token'], policy_name='bounded', plan_sha256=plan['sha256'])
        sites = {name: Site(config.select_cluster(local, name), log) for name in entries}
        def cache(fast_ready):
            for name in entries:
                n = node('fixture-node', total=32, used=32 if name == 'fast' and not fast_ready else 0)
                if scheduler == 'slurm':
                    n.update(state='idle' if not n['cores_used'] else 'allocated', partition='fixture', partition_state='up')
                raw = snapshot(name, [n], scheduler)
                raw['sampled_at'] = datetime.fromtimestamp(at[0], timezone.utc).isoformat()
                folder = root / '.ag-monitor' / name
                folder.mkdir(parents=True, exist_ok=True)
                (folder / 'latest.json').write_text(json.dumps(raw))
        cache(False)
        old = sites['default']
        old.qsub = Result(stdout='123;fixture\n' if scheduler == 'slurm' else '123.fixture-server2.invalid\n')
        submit.submit(local, [path.name], old, autonomous=dict(c, object_id='water', job_class='main'))
        old.jobs[path.name] = manifest
        old.queued_at = int(at[0])
        old.mode = 'PENDING' if scheduler == 'slurm' else 'Q'
        sites['fast'].qsub = Result(stdout='124;fixture\n' if scheduler == 'slurm' else '124.fixture-server2.invalid\n')
        at[0] += 301
        cache(True)
        c['study_id'] = 'smoke'
        def run(source=True):
            return cancel.reroute_queue(local, 'smoke', c, source_id=path.name if source else None,
                                        factory=lambda entry, read_only: sites[entry['_cluster']])
        def next_wake():
            autonomy.change(local, 'smoke', 'finish', c['run_id'], c['token'], reason='Synthetic wake complete')
            at[0] += 1
            wake = autonomy.start(local, 'smoke', plan['plan_id'], 'next-fixture')
            c.update(run_id=wake['run_id'], token=wake['token'])
            cache(True)
        return SimpleNamespace(cfg=local, old=old, path=path, target=sites['fast'], run=run,
                               clock=at, log=log, next_wake=next_wake, context=c, cache=cache)
    return create


@pytest.mark.parametrize('scheduler', ['pbs', 'slurm'])
def test_bound_successor_before_cancel_and_separate_settlement(queue_case, scheduler):
    case = queue_case(scheduler, queue_source_cell=True)
    old = case.path
    def bound():
        paths = [p for p in old.parent.iterdir() if p.is_dir() and p != old]
        assert len(paths) == 1
        assert state.read(paths[0])['state'] == 'submitted'
        assert (paths[0] / 'submission.json').is_file()
        assert (old / 'manifest.json').read_bytes() == saved_bytes
    saved_bytes = (old / 'manifest.json').read_bytes()
    case.old.before_cancel = bound
    out = case.run()
    assert out['cleanup'] == 'departed'
    c = autonomy.status(case.cfg, 'smoke')['state']
    assert len(c['submissions']) == 2 and not c['paused']
    assert c['queue_handoffs'][old.name]['successor'] == out['successor']
    assert c['objects']['water']['attempt_id'] == out['successor']
    history = autonomy_submission._object_history(c, 'water', c['current_round'])
    assert science_owner(old.parent, c, history) == out['successor']
    assert state.read(old)['superseded_by'] == out['successor']
    assert state.read(old)['queue_handoff'] == 'departed'
    assert not (old / '.cancel-claim').exists()
    commands = [(name, text) for name, op, text in case.log if op == 'cancel']
    if scheduler == 'pbs':
        assert commands == [('default', 'qdel 123.fixture-server2.invalid')]
    else:
        assert len(commands) == 1 and commands[0][1].endswith(' --user=fixture --name=' + old.name + ' 123')
        ledger = budget.read(case.old.cfg)
        assert ledger['attempts'][old.name]['state'] == 'reserved'
        assert budget.unobserved_cores(case.old.cfg, [], ledger) == 0
        assert budget.read(case.old.cfg) == ledger
        case.old.final_accounting = f'123|{old.name}|fixture|CANCELLED|0:0|00:00:02|8\n'
        status.check(case.old.cfg, old, case.old)
        assert budget.read(case.old.cfg)['attempts'][old.name]['used'] == 16
    audited = autonomy_submission.audit_reservations(case.cfg)
    assert audited['ok'], audited
    placements = autonomy_submission.read_reservations(case.cfg)['placements']
    assert next(v for v in placements if v['attempt_id'] == old.name)['state'] == 'finished'


def test_pending_cancel_reobserves_exact_instance_next_wake(queue_case):
    case = queue_case()
    case.old.drop_cancel = True
    out = case.run()
    assert out['cleanup'] == 'superseded_cancel_pending'
    pending = autonomy.status(case.cfg, 'smoke')['state']['queue_handoffs'][case.path.name]
    assert pending['attempts'][-1]['response'] == 'response_lost'
    assert state.read(case.path)['queue_handoff'] == 'superseded_cancel_pending'
    case.run(False)
    assert sum(op == 'cancel' for _, op, _ in case.log) == 1
    case.next_wake()
    case.old.mode = 'R'
    assert case.run(False) == {out['successor']: 'departed'}
    current = autonomy.status(case.cfg, 'smoke')['state']
    assert not current['paused']
    assert current['queue_handoffs'][case.path.name]['attempts'][-1]['stage'] == 'superseded_started_before_cancel'
    assert sum(op == 'cancel' for _, op, _ in case.log) == 2


@pytest.mark.parametrize('cause', ['recent', 'started', 'missing_counter', 'capacity', 'unknown', 'upload_timeout'])
def test_failed_queue_handoff_preserves_old(queue_case, cause):
    case = queue_case()
    if cause == 'recent':
        case.clock[0] -= 30
    elif cause == 'started':
        case.old.mode = 'R'
    elif cause == 'missing_counter':
        case.old.counter = ''
    elif cause == 'capacity':
        case.cache(False)
    elif cause == 'upload_timeout':
        case.target.fail = 'upload_metadata'
    else:
        case.target.qsub = SSHConnectionError('Synthetic response lost')
    with pytest.raises((ValueError, OSError, submit.UnknownSubmission)):
        case.run()
    current = autonomy.status(case.cfg, 'smoke')['state']
    assert not current['paused'] and not current.get('queue_handoffs')
    assert all(op != 'cancel' for _, op, _ in case.log)
    assert state.read(case.path)['state'] == 'submitted'
    history = autonomy_submission._object_history(current, 'water', current['current_round'])
    assert science_owner(case.path.parent, current, history) == case.path.name
    if cause == 'unknown':
        assert len(history) == 2
        assert case.run(False) == {}
        assert all(op != 'cancel' for _, op, _ in case.log)
        assert current['objects']['water']['status'] == 'unknown_pending_reconcile'
        other = dict(case.context, object_id='other-water', job_class='main')
        del other['study_id']
        manifest = attempt.read_manifest(case.path)
        other_attempt = attempt.prepare(case.cfg, study_name='smoke', autonomous=other,
            template='gaussian', tier='simple', walltime=manifest['walltime'], label='other',
            method_basis=manifest['science']['method_basis'],
            input_path=case.path / 'inputs' / attempt.program_input_name(manifest))
        case.target.qsub = Result(stdout='125.fixture-server2.invalid\n')
        assert submit.submit(case.cfg, [other_attempt['attempt_id']], case.target, autonomous=other)[0]['state'] == 'submitted'
        current = autonomy.status(case.cfg, 'smoke')['state']
        assert current['objects']['water']['status'] == 'unknown_pending_reconcile' and not current['paused']


@pytest.mark.parametrize('limit', ['max_committed_cores', 'max_queued_cores'])
def test_shared_account_must_fit_both_attempts(queue_case, limit):
    case = queue_case(shared_limit=limit)
    with pytest.raises(submit.WaitingForRoute):
        case.run()
    current = autonomy.status(case.cfg, 'smoke')['state']
    assert len(current['submissions']) == 1 and not current['paused']
    assert all(op != 'cancel' for _, op, _ in case.log)
    events = [json.loads(line) for line in (case.path.parent.parent / 'journal.jsonl').read_text().splitlines()]
    assert events[-1]['action'] == 'reroute' and events[-1]['result'] == 'deferred'


def test_excluded_entry_cannot_receive_a_replacement(queue_case):
    case = queue_case('slurm', allowed=['default'])
    with pytest.raises(submit.WaitingForRoute):
        case.run()
    assert all(op != 'cancel' for _, op, _ in case.log)
    assert len(autonomy.status(case.cfg, 'smoke')['state']['submissions']) == 1


def test_recycled_job_number_stays_pending_without_another_cancel(queue_case):
    case = queue_case()
    case.old.drop_cancel = True
    result = case.run()
    case.next_wake()
    case.old.queued_at += 1
    assert case.run(False) == {result['successor']: 'identity_changed'}
    assert sum(op == 'cancel' for _, op, _ in case.log) == 1
    current = autonomy.status(case.cfg, 'smoke')['state']
    assert current['queue_handoffs'][case.path.name]['stage'] == 'superseded_cancel_pending'
    assert not current['paused']


def test_later_wake_recovers_crash_after_new_binding_and_accepts_prior_departure(queue_case, monkeypatch):
    case = queue_case('slurm')
    def crash(*args):
        raise InterruptedError('Synthetic process stopped after publishing the new binding')
    with monkeypatch.context() as patch:
        patch.setattr(cancel, 'cleanup_successor', crash)
        with pytest.raises(InterruptedError):
            case.run()
    current = autonomy.status(case.cfg, 'smoke')['state']
    assert not current.get('queue_handoffs') and len(current['submissions']) == 2
    history = autonomy_submission._object_history(current, 'water', current['current_round'])
    owner = science_owner(case.path.parent, current, history)
    assert owner != case.path.name
    case.old.jobs.clear()
    case.next_wake()
    assert case.run(False) == {owner: 'departed'}
    assert all(op != 'cancel' for _, op, _ in case.log)


def test_object_and_wake_limits_apply_to_consumed_handoffs_only():
    assert autonomy_policy.reroute_limits({}) is None
    limits = autonomy_policy.reroute_limits({'clusters': ['first'], 'reroute': {'entries': ['first']}})
    assert limits == dict(entries=['first'], min_queue_minutes=360, max_per_object=1, max_per_wake=2)
    source = dict(object_id='water', run_id='current', round_id='one')
    replacement = dict(source, queue_source='old')
    ordinary = dict(source)
    with pytest.raises(autonomy.ObjectRefused):
        autonomy.check_reroute_count([dict(replacement, run_id='previous')], source, limits)
    with pytest.raises(autonomy.ObjectRefused):
        autonomy.check_reroute_count([dict(replacement, object_id=n) for n in ('a', 'b')], source, limits)
    autonomy.check_reroute_count([ordinary, dict(replacement, round_id='past')], source, limits)


def test_read_only_late_binding_enables_cleanup_after_t237_reconciliation(queue_case):
    case = queue_case()
    case.target.qsub = SSHConnectionError('Synthetic response lost')
    with pytest.raises(submit.UnknownSubmission):
        case.run()
    current = autonomy.status(case.cfg, 'smoke')['state']
    new_id = current['objects']['water']['attempt_id']
    new = attempt.read_manifest(case.path.parent / new_id)
    case.target.qstat = Result(stdout=f"Job Id: 124.fixture-server2.invalid\n    Job_Name = {new['pbs_job_name']}\n"
                                      "    Job_Owner = fixture@fixture\n    job_state = Q\n    queue = batch\n    Resource_List.nodes = 1:ppn=8\n")
    case.next_wake()
    assert case.run(False) == {}
    context = case.context
    recovered = autonomy.reconcile_unknown(case.cfg, 'smoke', new_id, context['run_id'], context['token'],
                                           context['plan_sha256'], transport=case.target)
    assert recovered['status'] == 'tracking', recovered
    assert case.run(False) == {new_id: 'departed'}
    assert sum(op == 'cancel' for _, op, _ in case.log) == 1


def test_lost_target_capacity_after_upload_keeps_source_live(queue_case, monkeypatch):
    case = queue_case()
    original = case.target.upload
    def take_last_slot(*args):
        original(*args)
        case.cache(False)
    monkeypatch.setattr(case.target, 'upload', take_last_slot)
    with pytest.raises(autonomy.ObjectRefused):
        case.run()
    current = autonomy.status(case.cfg, 'smoke')['state']
    history = autonomy_submission._object_history(current, 'water', current['current_round'])
    assert len(history) == 2 and science_owner(case.path.parent, current, history) == case.path.name
    assert not current['paused'] and current['objects'].get('water', {}).get('status') != '需要你看'
    assert all(op != 'cancel' for _, op, _ in case.log)
