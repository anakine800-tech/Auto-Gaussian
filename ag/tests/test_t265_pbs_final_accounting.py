"""Formal PBS admission with isolated synthetic registrations, siblings, aliases and queue data."""
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path

import pytest

from ag import _autonomy_store as disk, approval, attempt, autonomy, config, state, study, submit
from ag import autonomy_submission as records, node_targeting as nodes, pbs_final_retirement as final
from ag import pbs_history_review as history, pbs_retirement as retire
from ag.transport import Result
from test_core import Fake, INPUT, allow, cfg  # noqa: F401
from test_node_targeting import OwnListFake, policy, queue_site
from test_pbs_retirement import foreign_job, historical  # noqa: F401
from test_t216_reservation_audit import forbid_writes_and_locks
from test_t233_pbs_audit import other_config, register
from test_t263_pbs_history_review import expired, older_sibling, separate_synthetic_writes  # noqa: F401
from test_t265_pbs_final_retirement import no_events, offline, read, seal  # noqa: F401


@pytest.mark.parametrize('expired', ['cohort'], indirect=True)
def test_independent_group_does_not_grant_sibling_coverage(cfg, older_sibling, expired, tmp_path, monkeypatch):
    folder, _ = older_sibling
    root, key, _, _, _ = expired
    seal(cfg, key)
    with pytest.raises(ValueError, match='Original PBS history'):
        read(cfg)
    with monkeypatch.context() as audit_only:
        forbid_writes_and_locks(audit_only)
        audit = records.audit_reservations(cfg, pbs_cluster='default')
    assert not audit['coverage']['complete'] and audit['pbs']['local_placements'] is None
    assert audit['pbs']['final_retirements'][0]['group'] == key
    assert audit['pbs']['retirement_requires_live_census'] and not audit['action_permitted']
    leaf = folder.parent.parent
    other_key = history._key(leaf)
    assert any(row.get('registration_group') == other_key and row['classification'] == 'refused'
               for row in audit['records'])
    (history._base() / 'manual-writers' / other_key).rename(tmp_path / 'gone')
    leaf.rename(tmp_path / 'also-gone')
    with pytest.raises(ValueError, match='disappeared'):
        read(cfg)


@pytest.mark.parametrize('older_sibling', [('peer', '123.fixture'), ('peer', '123.other')], indirect=True)
def test_duplicate_binding_across_aliases(cfg, older_sibling, expired):
    folder, _ = older_sibling
    if state.read(folder)['job_id'].endswith('123.fixture'):
        with pytest.raises(ValueError, match='Conflicting final PBS job'):
            final.review(cfg, expired[1])
    else:
        seal(cfg, expired[1])


def _new(cfg, name, tmp_path, monkeypatch, number, *, cluster='default'):
    study.init(cfg, name)
    source = tmp_path / (name + '.gjf')
    source.write_text(INPUT)
    manifest = attempt.prepare(cfg, study_name=name, input_path=source, template='gaussian', cluster=cluster,
                               tier='simple', walltime='00:30:00', label='sp', method_basis='Synthetic')
    fake = Fake(cfg)
    fake.qsub = Result(stdout=number + '\n')
    allow(monkeypatch)
    submit.submit(cfg, [manifest['attempt_id']], fake)
    return manifest, attempt.find(cfg, manifest['attempt_id'])


def _observe(selected, live):
    response = Result(stdout='\n'.join(['AG_OWNER fixture', *[job['job_id'] for job in live], 'AG_END', '']))
    return nodes.observe_occupied_account(selected, [dict(own_slots_consistent=True)], live,
                                          'fixture', None, shared_account=True, response=response)


def test_visible_unknown_and_foreign_unregistered_sibling(cfg, expired, tmp_path, monkeypatch):
    root, key, _, _, _ = expired
    seal(cfg, key)
    no_events(monkeypatch)
    entry = {k: deepcopy(v) for k, v in cfg.items() if k not in ('local', '_config_dir')}
    cfg['clusters'] = dict(default=entry, peer=deepcopy(entry))
    echo, _ = _new(cfg, 'echo', tmp_path, monkeypatch, '481.fixture', cluster='peer')
    _, unresolved = _new(cfg, 'unknown-water', tmp_path, monkeypatch, '482.fixture')
    state.write(unresolved, 'unknown')
    other = other_config(cfg, tmp_path / 'other-studies')
    register(other, 'registered')
    with monkeypatch.context() as old:
        old.setattr(autonomy, 'manual_write_guard', lambda *a, **kw: nullcontext())
        _new(other, 'early', tmp_path, old, '483.fixture')
    cfg['clusters']['peer']['resources'].update(max_committed_cores=32, max_queued_cores=24)
    entry['node_targeting'] = policy()
    queue_site(entry)
    selected = config.select_cluster(cfg)
    live = foreign_job(entry, job='481.fixture', Job_Name=echo['pbs_job_name'], exec_host='compute-a/0-7')
    placements = read(cfg)['placements']
    assert sorted((p['cluster'], p['state'], p['cores']) for p in placements) == [
        ('default', 'queued', 8), ('default', 'unknown', 8), ('peer', 'queued', 8)]
    assert sum(p['cores'] for p in placements if p.get('unmapped_manual_account')) == 8
    result = _observe(selected, [live])
    assert result['occupied_queue_account'] == dict(server='fixture', committed=24, queued=16)
    assert nodes.account_refusal(selected, result, 8) is None
    assert 'core limit exceeded' in nodes.account_refusal(selected, result, 9)
    external = dict(foreign_job(entry, job='493.fixture'), job_state='H')
    external.pop('init_work_dir')
    held = _observe(selected, [live, external])
    assert held['occupied_queue_account'] == dict(server='fixture', committed=32, queued=24)
    assert 'occupied_queue_error' in _observe(selected, [live, dict(external, job_id='483.fixture')])
    assert 'occupied_queue_error' in _observe(selected, [live, live])
    assert 'occupied_queue_error' in _observe(selected, [dict(live, Job_Name='different')])


@pytest.mark.parametrize('conflict', ['job', 'name', 'workdir', 'output', 'late', 'owner', 'clock', 'elapsed', 'changed-hash'])
def test_live_reappearance_and_late_changes(cfg, expired, monkeypatch, conflict):
    root, key, _, anchor, account = expired
    group = seal(cfg, key)['evidence']
    cfg['node_targeting'] = policy()
    queue_site(cfg)
    selected = config.select_cluster(cfg)
    job = dict(account.active[0], job_state='Q')
    if conflict == 'job':
        job['job_id'] = group['jobs'][0]['binding']['job_id']
    if conflict == 'name':
        job['Job_Name'] = group['jobs'][0]['job_name']
    if conflict == 'workdir':
        job['Variable_List'] = 'PBS_O_WORKDIR=/fixture/' + root.name
    if conflict == 'output':
        job['Output_Path'] = 'fixture:/group/' + root.name + '/out'
    if conflict in ('late', 'owner', 'clock', 'elapsed', 'changed-hash'):
        scan = records._read_pbs_account
        def change(*args, **kwargs):
            result = scan(*args, **kwargs)
            if conflict == 'late':
                next(root.glob('attempts/*/status.json')).touch()
            elif conflict == 'owner':
                monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'different'))
            elif conflict == 'clock':
                kwargs['retirement'].census_started -= final.CENSUS_SECONDS + 1
            elif conflict == 'elapsed':
                clock = final.time.monotonic
                monkeypatch.setattr(final.time, 'monotonic', lambda: clock() + final.CENSUS_SECONDS + 1)
            else:
                kwargs['retirement'].live[key] = '0' * 64
            return result
        monkeypatch.setattr(records, '_read_pbs_account', change)
    result = _observe(selected, [job])
    assert 'occupied_queue_error' in result and 'occupied_queue_account' not in result
    assert result['occupied_queue_diagnostic']['stage'] == 'reservation_registry'


@pytest.mark.parametrize('case', ['location', 'reservation', 'consumption'])
def test_autonomous_overlap_or_orphan_is_not_retired(cfg, expired, case, monkeypatch):
    root, key, _, _, _ = expired
    seal(cfg, key)
    if case == 'consumption':
        study.init(cfg, 'newer')
        load = records._load_state
        def orphan(path, *args, **kw):
            if path.name == 'newer':
                return dict(submissions={'unmatched': dict(ownership_sha256='a' * 64)})
            return load(path, *args, **kw)
        monkeypatch.setattr(records, '_load_state', orphan)
    else:
        if case == 'location':
            registry = history._base() / 'autonomy-studies'
            row = dict(study_key=key, study_path=str(root))
        else:
            registry = history._base() / 'autonomy-reservations'
            row = dict(study_key=key, studies_root=str(root.parent), study_id=root.name)
        registry.mkdir()
        (registry / (key + '.json')).write_bytes(disk.encode(row))
    with pytest.raises(ValueError, match='autonomous ownership|global reservation'):
        read(cfg)


@pytest.mark.parametrize('phase', ['confirmation', 'upload', 'success'])
def test_shared_submit_rechecks_at_both_boundaries(cfg, expired, tmp_path, monkeypatch, phase):
    root, key, _, _, _ = expired
    seal(cfg, key)
    no_events(monkeypatch)
    cfg['node_targeting'] = policy()
    queue_site(cfg)
    cfg['node_targeting']['occupied_policy'].update(queue_nodes=[], remaining_nodes=['compute-a'],
                                                   manual_account_nodes=['compute-a'])
    cfg['resources']['tiers']['simple'] = dict(cores=16, mem_gb=32)
    fake = OwnListFake(cfg)
    fake.node_text = fake.node_text.replace('np = 48', 'np = 64')
    fake.qsub = Result(stdout='482.fixture\n')
    monkeypatch.setattr(nodes, 'SSHTransport', lambda *a, **kw: fake)
    study.init(cfg, 'target')
    source = tmp_path / 'target.gjf'
    source.write_text(INPUT.replace('%nprocshared=8', '%nprocshared=16'))
    manifest = attempt.prepare(cfg, study_name='target', template='gaussian', method_basis='Synthetic',
                               input_path=source, tier='simple', walltime='00:30:00', label='sp',
                               target_node='compute-a', node_fraction='1/4')
    aid = manifest['attempt_id']
    folder = attempt.find(cfg, aid)
    auth = approval.create(cfg, 'target', [aid], 'Synthetic authorization')
    fake.job = Result(stdout=f"Job Id: 482.fixture\n    Job_Name = {manifest['pbs_job_name']}\n    job_state = Q\n")
    marker = folder.parent.parent / 'approvals' / (auth['id'] + '.used')
    verify = retire.live_verifier
    boundaries = []

    def observe(*args, **kwargs):
        observed = kwargs['observed_account']
        boundaries.append((marker.exists(), (folder / '.submit-claim').exists()))
        if phase == 'confirmation' or (phase == 'upload' and 'upload' in fake.operations()):
            historical = next(root.glob('attempts/*/manifest.json'))
            observed[2]['833.fixture']['Job_Name'] = disk.decode(historical.read_bytes())['pbs_job_name']
        return verify(*args, **kwargs)

    monkeypatch.setattr(retire, 'live_verifier', observe)
    if phase == 'success':
        submit.submit(cfg, [aid], fake, approval_id=auth['id'])
        assert fake.operations().count('submit') == 1
    else:
        with pytest.raises(ValueError, match='reservations could not be verified'):
            submit.submit(cfg, [aid], fake, approval_id=auth['id'])
        assert 'submit' not in fake.operations()
    assert marker.exists() is (phase != 'confirmation')
    assert (folder / '.submit-claim').exists() is (phase != 'confirmation')
    assert boundaries == ([(False, False)] if phase == 'confirmation' else [(False, False), (True, True)])


@pytest.mark.parametrize('audit', [True, False])
@pytest.mark.parametrize('source', ['status.json', '.submit-claim', 'writer'])
def test_mutation_after_general_read_verification(cfg, expired, monkeypatch, audit, source):
    root, key, bucket, _, _ = expired
    seal(cfg, key)
    target = next(bucket.glob('*.complete.json')) if source == 'writer' else next(root.glob('attempts/*/' + source))
    verify = records._EvidenceReads.verify
    changes = []

    def late(self, *args, **kwargs):
        verify(self, *args, **kwargs)
        if self.final_retirements is not None and not changes:
            target.write_bytes(target.read_bytes() + b' ')
            changes.append(True)

    monkeypatch.setattr(records._EvidenceReads, 'verify', late)
    if audit:
        result = records.audit_reservations(cfg, pbs_cluster='default')
        assert not result['ok'] and result['pbs']['local_placements'] is None
    else:
        with pytest.raises(ValueError, match='changed during accounting'):
            read(cfg)
    assert changes


def test_unrelated_open_writer_blocks_publication_but_not_later_admission(cfg, expired):
    root, key, _, _, _ = expired
    study.init(cfg, 'other')
    with autonomy.manual_write_guard(cfg, 'other', action='prepare'):
        with pytest.raises(ValueError, match='no completion'):
            final.review(cfg, key)
    seal(cfg, key)
    with autonomy.manual_write_guard(cfg, 'other', action='prepare'):
        assert read(cfg)['placements'] == []
