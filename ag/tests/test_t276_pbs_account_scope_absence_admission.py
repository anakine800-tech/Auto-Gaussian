"""T276: synthetic account isolation, evidence scope and live admission boundaries."""
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import time

import pytest

from ag import approval, attempt, budget, config, confirm, submit
from ag import autonomy_submission as records, node_targeting as nodes, pbs_retirement as retire
from ag import pbs_cutover_origin as origin, pbs_final_retirement as final
from ag.transport import Result
from test_core import cfg
from test_node_targeting import OwnListFake, policy, queue_site, pbs_step_count
from test_pbs_retirement import Account, foreign_job, historical, routine
from test_resource_flexibility import arguments, publish_named_pbs_node
from test_t263_pbs_history_review import older_sibling, separate_synthetic_writes
from test_t265_pbs_final_retirement import offline
from test_t266_pbs_cutover import original, _seal


KEY = '3' * 64
RAW = b'synthetic mixed receipt'


@pytest.fixture
def mixed(cfg, monkeypatch):
    base = {k: v for k, v in cfg.items() if k not in ('local', '_config_dir')}
    entries = {name: deepcopy(base) for name in ('default', 'peer', 'second')}
    entries['second']['ssh']['host'] = 'second'
    for name in ('peer', 'second'):
        entries[name]['node_targeting'] = policy()
        queue_site(entries[name])
    cfg = dict(local=cfg['local'], _config_dir=cfg['_config_dir'], clusters=entries)
    monkeypatch.setattr(config, 'ssh_identity', lambda c: (c['ssh']['host'], 22, 'fixture'))
    with records.machine_lock():
        pass
    registry = Path.home() / '.config/ag' / retire.REGISTRY
    registry.mkdir()
    (registry / (KEY + '.json')).write_bytes(RAW)
    jobs = [dict(cluster=name, attempt='closed-' + name, job_name='archived-' + name,
                 job_id=f'{n}.fixture') for n, name in enumerate(entries, 101)]
    scope = dict(study_path='/fixture/closed', jobs=jobs)
    sites = retire._sites(cfg, scope)
    assertions = dict(manual=[], departed=[dict(cluster='peer', job_id='104.fixture')])
    record = dict(proposal=dict(scope=scope, sites=sites, assertions=assertions))
    monkeypatch.setattr(retire, '_load', lambda key: (record, RAW))

    def forbidden(*args, **kwargs):
        pytest.fail('Unexpected remote retirement census')

    monkeypatch.setattr(retire, '_observe', forbidden)
    monkeypatch.setattr(retire, '_transports', forbidden)
    return cfg, record['proposal']


def sample(cfg, name='default', **changes):
    selected = config.select_cluster(cfg, name)
    group = config.pbs_account_group(selected, purpose='routine_target')
    job = foreign_job(selected, job='880.fixture', init_work_dir='/fixture/manual', Job_Name='external')
    census = retire.RoutineCensus(cfg, group, {job['job_id']: job}, time.monotonic(), None)
    return replace(census, **changes)


@pytest.mark.parametrize('name,sites,other', [('default', {'default', 'peer'}, 'second'),
                                              ('second', {'second'}, 'default')])
def test_same_suffix_isolation_and_exact_members(mixed, name, sites, other, monkeypatch):
    cfg, proposal = mixed
    observation = sample(cfg, name)
    # Reusing an independent login's number is not a conflict.
    job = next(j for j in proposal['scope']['jobs'] if j['cluster'] == other)
    row = dict(next(iter(observation.own.values())), job_id=job['job_id'])
    proof = retire.live_verifier(replace(observation, own={row['job_id']: row}))
    assert proof.group.peers == sites and not proof.live and not proof.checked
    coverage = proof.covered[KEY]
    assert coverage.sites == sites and coverage.digest == sha256(RAW).hexdigest()
    assert coverage.account == (proof.group.account_sha256, 'fixture')
    assert all(site in sites for site, *_ in coverage.members)
    with pytest.raises(ValueError):
        records.read_pbs_reservations(cfg, retirement=proof)
    for wrong in (set(), {other}, set(proposal['sites'])):
        with pytest.raises(ValueError):
            records.read_pbs_reservations(cfg, retirement=proof, target=wrong)
    monkeypatch.setattr(final, '_keys', lambda: [KEY])
    monkeypatch.setattr(origin, '_entries', lambda: {'origin.json'})
    with pytest.raises(ValueError, match='original census verifier'):
        final.VerifiedGroups(cfg, proof, diagnostic=False)
    with pytest.raises(ValueError, match='original census verifier'):
        origin.activate(cfg, proof, False, None)
    group = dict(group=KEY, sites=proposal['sites'], retirement_sha256=coverage.digest,
                 jobs=[dict(j, binding=dict(proposal['sites'][j['cluster']], job_id=j['job_id']))
                       for j in proposal['scope']['jobs']])
    with records._capture_reads() as reads:
        proof.consume(cfg, sites, reads)
        assert proof.exclusions(group) == {'closed-' + site for site in sites}
        with pytest.raises(ValueError):
            proof.exclusions(dict(group, retirement_sha256='0' * 64))
        next(j for j in group['jobs'] if j['cluster'] == name)['binding']['server'] = 'changed'
        with pytest.raises(ValueError):
            proof.exclusions(group)
        with pytest.raises(ValueError):
            proof.consume(cfg, sites, reads)


@pytest.mark.parametrize('damage', ['server', 'removed', 'login', 'unmerged', 'empty', 'drift', 'no-probe'])
def test_never_infer_independence_from_an_empty_inventory(mixed, monkeypatch, damage):
    cfg, _ = mixed
    transport = Account(config.select_cluster(cfg))
    census = sample(cfg, own={}, transport=transport)
    if damage == 'server':
        cfg['clusters']['peer']['node_targeting']['occupied_policy']['server'] = 'changed'
    elif damage == 'removed':
        del cfg['clusters']['second']
    elif damage == 'login':
        monkeypatch.setattr(config, 'ssh_identity', lambda _: None)
    elif damage == 'unmerged':
        monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    elif damage == 'empty':
        census = replace(census, group=replace(census.group, peers=frozenset()))
    elif damage == 'drift':
        transport.server = 'changed'
    else:
        census = replace(census, transport=None)
    with pytest.raises(ValueError) as refusal:
        retire.live_verifier(census)
    if damage == 'unmerged':
        assert refusal.value.diagnostic.issue == budget.Issue.ACCOUNT_IDENTITY_UNMERGED


def test_empty_endpoint_probe_once_and_no_duplicate_inventory(mixed, monkeypatch):
    cfg, _ = mixed
    calls = []

    def run(command):
        calls.append(command.operation)
        return Result(stdout='Server: fixture\n    pbs_version = 6.1.2\n')

    transport = Account(config.select_cluster(cfg))
    monkeypatch.setattr(transport, 'run', run)
    proof = retire.live_verifier(sample(cfg, own={}, transport=transport))
    assert proof.covered[KEY].sites == {'peer', 'default'}
    assert calls == ['pbs_evidence_server']


@pytest.mark.parametrize('change', [
    dict(job_id='102.fixture'), dict(job_id='104.fixture'), dict(Job_Name='archived-peer'),
    dict(init_work_dir='/outside/closed/work'), dict(Output_Path='fixture:/outside/closed/log'),
    dict(Variable_List='PBS_O_WORKDIR=/outside/other'), dict(Job_Name=None),
])
def test_conflicts_include_sibling_history(mixed, change):
    cfg, _ = mixed
    original = sample(cfg)
    row = dict(next(iter(original.own.values())), **change)
    with pytest.raises(ValueError) as caught:
        retire.live_verifier(replace(original, own={row['job_id']: row}))
    if 'job_id' in change or change.get('Job_Name'):
        assert caught.value.diagnostic == budget.Diagnostic(budget.Issue.RETIREMENT_CONFLICT, budget.Scope.PEER)


@pytest.mark.parametrize('damage', ['hash', 'depth', 'output', 'conflicting-workdir', 'missing-output'])
def test_malformed_live_ag_job_never_passes_full_admission(mixed, damage):
    cfg, _ = mixed
    selected = config.select_cluster(cfg)
    job = foreign_job(selected, job_state='Q')
    if damage == 'hash':
        job['Job_Name'] = 'ag' + sha256(b'another-001-sp').hexdigest()[:12]
    elif damage == 'depth':
        job['init_work_dir'] += '/extra'
    elif damage == 'output':
        job['Output_Path'] += '.wrong'
    elif damage == 'conflicting-workdir':
        job['Variable_List'] = 'PBS_O_WORKDIR=/fixture/other'
    else:
        del job['Output_Path']
    response = Result(stdout='AG_OWNER fixture\n202.fixture\nAG_END\n')
    result = nodes.observe_occupied_account(selected, [dict(own_slots_consistent=True)], [job],
                                             'fixture', None, response=response, source='full',
                                             census_started=time.monotonic())
    assert 'occupied_queue_error' in result and 'occupied_queue_account' not in result


def external_jobs(selected):
    fake = OwnListFake(selected)
    fake.qstat = Result(stdout=fake.qstat.stdout + (
        '    init_work_dir = /fixture/manual\n    Output_Path = fixture:/fixture/manual/output\n'
        'Job Id: 835.fixture\n    Job_Owner = fixture@fixture\n    Job_Name = repeated\n'
        '    job_state = Q\n    queue = other\n    Resource_List.nodes = 1:ppn=3\n'
        '    Variable_List = PBS_O_WORKDIR=/fixture/other\n'
        'Job Id: 836.fixture\n    Job_Owner = fixture@fixture\n    Job_Name = repeated\n'
        '    job_state = H\n    queue = other\n    Resource_List.nodes = 1:ppn=2\n'))
    fake.account = Result(stdout='AG_OWNER fixture\n833.fixture\n835.fixture\n836.fixture\nAG_END\n')
    return fake


@pytest.mark.parametrize('name,dialog,batch', [('peer', True, False), ('peer', False, False),
                                              ('default', True, True), ('default', False, True),
                                              ('second', False, False)])
def test_submit_external_jobs_across_accounts_and_approvals(mixed, tmp_path, monkeypatch, name, dialog, batch):
    cfg, _ = mixed
    selected = config.select_cluster(cfg, name)
    args = arguments(cfg, tmp_path)
    if not batch:
        publish_named_pbs_node(selected)
        args.update(target_node='compute-a', cores=8)
    manifests = [attempt.prepare(cfg, **args, cluster=name) for _ in range(2 if batch else 1)]
    ids = [m['attempt_id'] for m in manifests]
    fake = external_jobs(selected)
    fake.job = Result(stdout=f"Job Id: 501.fixture\n    Job_Name = {manifests[0]['pbs_job_name']}\n    job_state = Q\n")
    run = fake.run

    def distinct(command):
        if command.operation == 'submit':
            fake.qsub = Result(stdout=f"{501 + fake.operations().count('submit')}.fixture\n")
        return run(command)

    monkeypatch.setattr(fake, 'run', distinct)
    auth = None if dialog else approval.create(cfg, args['study_name'], ids, 'Synthetic approval')['id']
    calls = []
    verify = retire.live_verifier

    def census(request, **kwargs):
        calls.append(request.started)
        return verify(request, **kwargs)

    def click(text):
        assert not calls and '完整账号占用尚待核验' in text
        assert '已观测本人作业 9 核' in text
        return True

    monkeypatch.setattr(retire, 'live_verifier', census)
    monkeypatch.setattr(confirm, 'confirm', click)
    assert len(submit.submit(cfg, ids, fake, approval_id=auth)) == len(ids)
    assert len(calls) == pbs_step_count(fake, 'own_jobs') == len(ids) + (len(ids) if dialog else 1)
    assert fake.operations().count('submit') == len(ids)
    assert set(budget.Pending.open(selected).rows) == set(ids)


def test_autonomous_routine_fresh_check_and_strictest_caps(mixed, tmp_path, monkeypatch):
    cfg, _ = mixed
    selected = config.select_cluster(cfg)
    path = attempt.prepare(cfg, **arguments(cfg, tmp_path))
    fake = external_jobs(selected)
    fake.qsub = Result(255)
    monkeypatch.setattr(confirm, 'confirm', lambda _: True)
    with pytest.raises(submit.UnknownSubmission):
        submit.submit(cfg, [path['attempt_id']], fake)
    pending = budget.Pending.open(selected)
    assert set(pending.rows) == {path['attempt_id']}
    assert pending.rows[path['attempt_id']]['state'] == 'unknown'
    limits = cfg['clusters']['peer']['resources']
    limits.update(max_committed_cores=25, max_queued_cores=21)
    manifest = dict(cores=8)
    for _ in range(2):
        _, _, usage = nodes.fresh_check(selected, manifest, fake, manual=False)
        assert usage['occupied_queue_account'] == dict(source='full', server='fixture', committed=17, queued=13)
    for key in ('max_committed_cores', 'max_queued_cores'):
        limits[key] -= 1
        with pytest.raises(ValueError, match='core limit exceeded'):
            nodes.fresh_check(selected, manifest, fake, manual=False)
        limits[key] += 1
    assert budget.Pending.open(selected).rows == pending.rows


@pytest.mark.parametrize('phase', ['initial', 'upload'])
def test_census_ages_during_real_probe_batch(mixed, tmp_path, monkeypatch, phase):
    cfg, _ = mixed
    manifest = attempt.prepare(cfg, **arguments(cfg, tmp_path))
    aid = manifest['attempt_id']
    auth = approval.create(cfg, manifest['study_id'], [aid], 'Synthetic approval')
    fake = external_jobs(config.select_cluster(cfg))
    clock = time.monotonic
    run = fake.run

    def slow(command):
        result = run(command)
        if command.operation == 'pbs_target_probes' and ('upload' in fake.operations()) == (phase == 'upload'):
            monkeypatch.setattr(time, 'monotonic', lambda: clock() + final.CENSUS_SECONDS + 1)
        return result

    monkeypatch.setattr(fake, 'run', slow)
    with pytest.raises(ValueError) as refusal:
        submit.submit(cfg, [aid], fake, approval_id=auth['id'])
    assert refusal.value.diagnostic.issue == budget.Issue.CENSUS_STALE
    assert (attempt.find(cfg, aid) / '.submit-claim').exists() == (phase == 'upload')
    assert 'submit' not in fake.operations()


def test_unmapped_manual_hold_and_number_collision(mixed, tmp_path, monkeypatch):
    cfg, _ = mixed
    manifest = attempt.prepare(cfg, **arguments(cfg, tmp_path))
    selected = config.select_cluster(cfg)
    fake = external_jobs(selected)
    hold = dict(unmapped_manual_account=True, state='unknown', cores=7, job_id=None)
    read = records._read_pbs_account

    def foreign(*args, **kwargs):
        result = read(*args, **kwargs)
        result['placements'].append(hold)
        return result

    monkeypatch.setattr(records, '_read_pbs_account', foreign)
    _, _, usage = nodes.fresh_check(selected, manifest, fake)
    assert usage['occupied_queue_account'] == dict(source='full', server='fixture', committed=16, queued=12)
    hold['job_id'] = '835.fixture'
    with pytest.raises(ValueError, match='reservations could not be verified'):
        nodes.fresh_check(selected, manifest, fake)


def test_cutover_requires_scoped_single_use_and_original_time(cfg, original):
    args, _, _, _, account = original
    _seal(cfg, args)
    job = dict(account.active[0], init_work_dir='/fixture/manual')
    census = routine(cfg, {job['job_id']: job})
    proof = retire.live_verifier(census)
    assert not records.read_pbs_reservations(cfg, retirement=proof, target={'default'})['placements']
    with pytest.raises(ValueError):
        records.read_pbs_reservations(cfg, retirement=proof, target={'default'})
    with pytest.raises(ValueError, match='fresh'):
        retire.live_verifier(replace(census, started=time.monotonic() - final.CENSUS_SECONDS - 1))


def test_dialog_rechecks_the_full_batch_before_claiming(mixed, tmp_path, monkeypatch):
    cfg, _ = mixed
    args = arguments(cfg, tmp_path)
    ids = [attempt.prepare(cfg, **args)['attempt_id'] for _ in range(2)]
    cfg['clusters']['peer']['resources']['max_committed_cores'] = 24
    fake = external_jobs(config.select_cluster(cfg))
    after = fake.qstat
    fake.qstat = Result(stdout=after.stdout.replace('ppn=3', 'ppn=2'))

    def click(text):
        fake.qstat = after
        return True

    monkeypatch.setattr(confirm, 'confirm', click)
    with pytest.raises(ValueError, match='Core limit changed'):
        submit.submit(cfg, ids, fake)
    assert fake.qstat is after and 'submit' not in fake.operations()
    assert not any((attempt.find(cfg, aid) / '.submit-claim').exists() for aid in ids)


def test_untimed_or_replayed_inventory_cannot_supply_a_proof(mixed):
    cfg, _ = mixed
    selected = config.select_cluster(cfg)
    with pytest.raises(ValueError) as expired:
        nodes.fresh_check(selected, dict(cores=8), external_jobs(selected), sections={})
    assert expired.value.diagnostic.issue == budget.Issue.CENSUS_STALE
    with pytest.raises(ValueError, match='fresh'):
        retire.live_verifier(sample(cfg, started=None))
    proof = retire.live_verifier(sample(cfg))
    proof.census_started = time.monotonic() + 1
    with pytest.raises(ValueError, match='changed'):
        records.read_pbs_reservations(cfg, retirement=proof, target=proof.group.peers)
