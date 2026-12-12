"""A live PBS owner observation may invalidate a resolved UNKNOWN at either named check."""
import pytest

from ag import attempt, autonomy, autonomy_submission, confirm, node_targeting, remote, route, state, study, submit
from ag.transport import Result
from test_autonomy_submission import actual_unknown_resolution, selector, unknown_monitor_sample
from test_core import cfg, prepared
from test_node_targeting import TargetFake, nodes, policy, queue_site, snapshot


class ConfirmedOwnerFake(TargetFake):
    def __init__(self, config, phase, name):
        super().__init__(config)
        self.phase = phase
        self.appeared = False
        self.name = name
        self.owner = 'synthetic-user'
        self.live_owner_checks = []
        self.node_text = nodes()

    def probe_reply(self, command, step):
        if step == 'own_jobs':
            self.live_owner_checks.append(self.appeared)
            ids = '77.fixture\n' if self.appeared else ''
            return Result(stdout=f'AG_OWNER {self.owner}\n{ids}AG_END\n')
        return super().probe_reply(command, step)

    def run(self, command):
        self.identity = Result(stdout=self.owner + '\n')
        if command.operation in ('pbs_inventory', 'pbs_target_probes') or command == remote.jobs():
            text = (f'Job Id: 77.fixture\n    Job_Name = {self.name}\n    '
                    f'Job_Owner = {self.owner}@fixture\n    job_state = Q\n    '
                    'queue = batch\n    Resource_List.nodes = 1:ppn=8\n') if self.appeared else ''
            self.qstat = Result(stdout=text)
        return super().run(command)

    def upload(self, *args):
        super().upload(*args)
        if self.phase == 'upload':
            self.appeared = True


@pytest.mark.parametrize('start_delta', [1, 601])
@pytest.mark.parametrize('phase', ['confirmation', 'upload'])
@pytest.mark.parametrize('form', ['exact', 'truncated', 'unrelated'])
def test_live_unknown_against_named_pbs_fresh_check(actual_unknown_resolution, monkeypatch, tmp_path, phase, form, start_delta):
    cfg, source, old, saved, clock, negative = actual_unknown_resolution
    source_id = old['attempt_id']
    autonomy.resolve_attempt(cfg, 'smoke', source_id, 'Synthetic explicit manual resolution')
    name = old['pbs_job_name']
    live_name = {'exact':name, 'truncated':name[:-3] + '+', 'unrelated':'independent-job'}[form]

    cfg['resources'].update(max_cores=32, max_committed_cores=32, max_queued_cores=32)
    cfg['resources']['tiers']['general'] = dict(cores=24, mem_gb=48)
    # Prepare the normal named 24-core candidate; install the queue policy before
    # both fresh checks. The source identity and monitored account remain fixed.
    cfg['node_targeting'] = policy()
    study.init(cfg, 'candidate')
    snapshot(cfg, node_targeting.strict_nodes(nodes(), []))
    candidate_input = tmp_path / 'candidate.gjf'
    candidate_input.write_text('%nprocshared=24\n%mem=40GB\n# HF/STO-3G SP\n\nSynthetic water\n\n0 1\nO 0.0 0.0 0.0\nH 0.0 0.0 1.0\nH 0.0 1.0 0.0\n\n')
    m = attempt.prepare(cfg, study_name='candidate', template='gaussian', input_path=candidate_input,
        target_node='compute-a', tier='general', label='named', walltime='00:10:00', method_basis='Synthetic')
    queue_site(cfg)

    # Replace the prepare helper's wall-clock cache, then publish adjacent fixture-time generations.
    for delta in (start_delta, 60, 60):
        clock[0] += delta
        unknown_monitor_sample(cfg, saved, clock[0])
    placements = autonomy_submission.read_reservations(cfg)['placements']
    assert len(placements) == 1 and placements[0]['state'] == 'finished'
    assert placements[0]['job_id'] is None and 'unknown_release' in placements[0]
    accounting = route.retain_live_unknowns(placements, {'default'}, [live_name])
    expected_hold = 0 if form == 'unrelated' else 8
    assert sum(p['cores'] for p in accounting if p['state'] == 'unknown') == expected_hold

    fake = ConfirmedOwnerFake(cfg, phase, live_name)
    fake.job = Result(stdout=f"Job Id: 123.fixture\n    Job_Name = {m['pbs_job_name']}\n    job_state = Q\n")
    def click(_):
        if phase == 'confirmation':
            fake.appeared = True
        return True
    monkeypatch.setattr(confirm, 'confirm', click)
    path = attempt.find(cfg, m['attempt_id'])
    if expected_hold:
        stage = 'after confirmation' if phase == 'confirmation' else 'after upload, before qsub'
        with pytest.raises(ValueError, match=stage + '.*limit exceeded'):
            submit.submit(cfg, [m['attempt_id']], fake)
        assert fake.operations().count('submit') == 0
        assert fake.live_owner_checks == ([True] if phase == 'confirmation' else [False, True])
        assert (path / '.submit-claim').exists() is (phase == 'upload')
        assert state.read(path)['state'] == ('failed_presubmit' if phase == 'upload' else 'prepared')
    else:
        submit.submit(cfg, [m['attempt_id']], fake)
        assert fake.operations().count('submit') == 1 and len(fake.live_owner_checks) == 2
        assert state.read(path)['state'] == 'submitted'
    assert state.read(source)['state'] == 'unknown'


@pytest.mark.parametrize('label,expected', [('sp', 'unknown'), ('different', 'finished')])
def test_unmapped_foreign_entry_cannot_disambiguate_unknown_name(
        actual_unknown_resolution, monkeypatch, tmp_path, label, expected):
    from test_core import Fake
    cfg, source, old, saved, clock, _ = actual_unknown_resolution
    autonomy.resolve_attempt(cfg, 'smoke', source.name, 'Synthetic resolution')
    other = dict(clusters={'foreign': cfg}, local={'studies_root': str(tmp_path / 'other-studies')},
                 _config_dir=str(tmp_path / 'other-config'))
    (tmp_path / 'other-config').mkdir()
    study.init(other, 'smoke')
    foreign = attempt.prepare(other, study_name='smoke', template='gaussian', input_path=tmp_path / 'water.gjf',
                              cluster='foreign', tier='simple', walltime='00:30:00',
                              label=label, method_basis='Synthetic method')
    monkeypatch.setattr(confirm, 'confirm', lambda _: True)
    submit.submit(other, [foreign['attempt_id']], Fake(other))
    assert (old['pbs_job_name'] == foreign['pbs_job_name']) is (label == 'sp')
    for delta in (601, 60, 60):
        clock[0] += delta
        unknown_monitor_sample(cfg, saved, clock[0])
    with autonomy_submission.machine_lock(create=False):
        placements = autonomy_submission.read_pbs_reservations(cfg)['placements']
    local, peer = sorted(placements, key=lambda p: p['cluster'])
    assert local['state'] == expected and local['job_id'] is None
    assert peer['unmapped_manual_account'] and peer['cores'] == 8


@pytest.mark.parametrize(('phase', 'outcome'), [
    (phase, outcome) for phase in ('confirmation', 'upload')
    for outcome in ('success', 'continued_rotation', 'capacity', 'identity', 'ssh', 'bad_generation')
] + [('explicit', 'success'), ('explicit', 'identity'), ('upload', 'upload_hash'), ('upload', 'bad_sample_shape')])
def test_pbs_admission_resamples_only_an_exact_publication(actual_unknown_resolution, tmp_path, monkeypatch, phase, outcome):
    cfg, source, old, saved, clock, _ = actual_unknown_resolution
    autonomy.resolve_attempt(cfg, 'smoke', source.name, 'Synthetic explicit manual resolution')
    cfg['resources'].update(max_cores=32, max_committed_cores=32, max_queued_cores=32)
    cfg['resources']['tiers']['general'] = dict(cores=24, mem_gb=48)
    cfg['node_targeting'] = policy()
    study.init(cfg, 'candidate')
    snapshot(cfg)
    candidate_input = tmp_path / 'candidate.gjf'
    from test_core import INPUT
    candidate_input.write_text(INPUT.replace('nprocshared=8', 'nprocshared=24'))
    manifest = attempt.prepare(cfg, study_name='candidate', template='gaussian', input_path=candidate_input,
        target_node='compute-a', tier='general', label='named', walltime='00:10:00', method_basis='Synthetic')
    queue_site(cfg)
    for offset in (1, 60, 60):
        clock[0] += offset
        unknown_monitor_sample(cfg, saved, clock[0])

    from ag import monitor
    from ag.transport import TransportError
    fake = ConfirmedOwnerFake(cfg, 'manual-injection', old['pbs_job_name'])
    fake.job = Result(stdout=f"Job Id: 123.fixture\n    Job_Name = {manifest['pbs_job_name']}\n    job_state = Q\n")
    path = attempt.find(cfg, manifest['attempt_id'])
    authorization = {}
    if phase == 'explicit':
        from ag import approval
        approved = approval.create(cfg, 'candidate', [path.name], 'Synthetic approval')
        authorization['approval_id'] = approved['id']
        monkeypatch.setattr(confirm, 'confirm', lambda _: pytest.fail('Unexpected dialog for explicit approval'))
    else:
        monkeypatch.setattr(confirm, 'confirm', lambda _: True)
    original_scan = autonomy_submission._scan_reservations
    target_probe = 2 if phase == 'upload' else 1
    rotations = []

    if outcome == 'upload_hash':
        upload = fake.upload
        fake.upload_corrupt = True

        def corrupt_upload(*args):
            upload(*args)
            rotations.append(target_probe)
            clock[0] += 1
            unknown_monitor_sample(cfg, saved, clock[0])

        fake.upload = corrupt_upload

    def rotate_after_read(*args, **kwargs):
        records = original_scan(*args, **kwargs)
        probe = len(fake.live_owner_checks)
        if kwargs.get('pbs_dirs') is None or probe != target_probe + len(rotations):
            return records
        if rotations and outcome != 'continued_rotation':
            return records
        rotations.append(probe)
        clock[0] += 1
        if outcome == 'bad_sample_shape':
            import json
            from datetime import datetime, timezone
            root = monitor.cache_dir(cfg)
            sample = json.loads((root / 'latest.json').read_text())
            sample['interval_seconds'] = True
            sample['sampled_at'] = datetime.fromtimestamp(clock[0], timezone.utc).isoformat()
            monitor.publish(root, sample, record_history=False)
        else:
            unknown_monitor_sample(cfg, saved, clock[0])
        if outcome == 'capacity':
            fake.appeared = True
        elif outcome == 'identity':
            fake.owner = 'synthetic-other-user'
        elif outcome == 'ssh':
            fake.fail = 'pbs_target_probes'
        elif outcome == 'bad_generation':
            (monitor.cache_dir(cfg) / 'latest.json').write_text('{')
        return records

    monkeypatch.setattr(autonomy_submission, '_scan_reservations', rotate_after_read)
    if outcome == 'success':
        submit.submit(cfg, [path.name], fake, **authorization)
        expected_upload, expected_submit, expected_probes = 1, 1, 3
    else:
        expected_error = {
            'continued_rotation': 'Monitor snapshot generation advanced',
            'capacity': 'limit exceeded',
            'identity': 'live login account changed',
            'ssh': 'Synthetic interrupted connection',
            'bad_generation': 'outside a continuous generation',
            'bad_sample_shape': 'outside a continuous generation',
            'upload_hash': 'Uploaded file hash mismatch',
        }[outcome]
        with pytest.raises(TransportError if outcome == 'ssh' else ValueError, match=expected_error):
            submit.submit(cfg, [path.name], fake, **authorization)
        expected_upload = int(phase == 'upload')
        expected_submit = 0
        expected_probes = target_probe + int(outcome not in ('bad_generation', 'bad_sample_shape', 'upload_hash'))
        assert state.read(path)['state'] == ('failed_presubmit' if expected_upload else 'prepared')
    assert fake.operations().count('upload') == expected_upload
    assert fake.operations().count('submit') == expected_submit
    assert fake.operations().count('pbs_target_probes') == expected_probes
    assert (path / '.submit-claim').exists() == bool(expected_upload)
    assert rotations == ([target_probe, target_probe + 1] if outcome == 'continued_rotation' else [target_probe])
    assert state.read(source)['state'] == 'unknown'
    if phase == 'explicit':
        assert (path.parent.parent / 'approvals' / f"{authorization['approval_id']}.used").exists() == bool(expected_upload)
