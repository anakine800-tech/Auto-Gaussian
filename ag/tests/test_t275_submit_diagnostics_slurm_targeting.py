"""Offline admission receipts, privacy and same-root scheduler accounting."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from ag import approval, attempt, autonomy, budget, cli, config, route, state, submit
from ag import autonomy_submission as records, node_targeting as targeting, pbs_retirement as retirement
from ag.transport import Result, TransportError
from test_core import Fake, allow, cfg
from test_node_targeting import TargetFake, policy, queue_site
from test_resource_flexibility import arguments, publish_named_pbs_node, slurm_target
from test_slurm import SlurmFake, multi, prepare


ALIAS = 'hidden-alias'
JOB = '8147265.hidden-server'
PRIVATE = f'/synthetic/private-directory hidden-user {JOB} hidden-output ' + 'b' * 64


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(config, 'ssh_identity', lambda entry: (entry['ssh']['host'], 22, 'fixture'))
    monkeypatch.setattr(retirement, 'SSHTransport', lambda *a, **kw: pytest.fail('unexpected transport'))
    allow(monkeypatch)


def pbs_case(multi, tmp_path, *, named):
    entries = multi['clusters']
    entry = entries[ALIAS] = entries.pop('default')
    site = entry if named else entries.setdefault('sibling', deepcopy(entry))
    site['node_targeting'] = policy()
    queue_site(site)
    selected = config.select_cluster(multi, ALIAS)
    args = arguments(multi, tmp_path)
    if named:
        publish_named_pbs_node(selected)
        args.update(target_node='compute-a', cores=8)
    manifest = attempt.prepare(multi, **args, cluster=ALIAS)
    fake = TargetFake(selected)
    fake.account = Result(stdout='AG_OWNER fixture\nAG_END\n')
    return attempt.find(multi, manifest['attempt_id']), fake


def receipt(cfg, path, fake, monkeypatch, capsys, *, exit_code=1):
    auth = approval.create(cfg, path.parent.parent.name, [path.name], 'Synthetic approval')
    monkeypatch.setattr(cli, 'load_config', lambda: cfg)
    monkeypatch.setattr('ag.transport.SSHTransport', lambda *a, **kw: fake)
    capsys.readouterr()
    code = cli.main(['submit', path.name, '--approval', auth['id'], '--json'])
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert code == data['exit_code'] == exit_code, data
    # Successful authorization evidence stays local. Inspect every failure note.
    events = (path.parent.parent / 'journal.jsonl').read_text().splitlines()
    failed = [row for row in map(json.loads, events) if row.get('result') in ('failed_presubmit', 'unknown')]
    public = captured.out + captured.err + json.dumps([failed, state.read(path).get('note')])
    for marker in (ALIAS, *PRIVATE.split(), str(path), attempt.read_manifest(path)['bundle_sha256'][:12]):
        assert marker not in public
    return data


def check(data, stage, reason, evidence, scope='target_account'):
    assert set(data) == {'error', 'exit_code', 'diagnostic'}
    assert data['diagnostic'] == dict(stage=stage, reason=reason, scope=scope, cluster=None, evidence_kind=evidence)


@pytest.mark.parametrize(('named', 'cluster', 'scope', 'conflict'), [
    (True, ALIAS, 'target_account', False),
    (False, ALIAS, 'target_account', True),
    (False, 'sibling', 'shared_peer', False),
    (True, 'other', 'unrelated_site', True),
])
def test_live_retirement_refusal(multi, tmp_path, monkeypatch, capsys, named, cluster, scope, conflict):
    path, fake = pbs_case(multi, tmp_path, named=named)
    if cluster == 'other':
        other = multi['clusters'][cluster] = deepcopy(multi['clusters'][ALIAS])
        other['ssh']['host'] = 'another-account'
    registry = Path.home() / '.config/ag' / retirement.REGISTRY
    registry.mkdir()
    (registry / ('a' * 64 + '.json')).touch()
    site = dict(ag_root='/synthetic/root')
    scope_record = dict(study_path='/synthetic/retired', jobs=[
        dict(cluster=cluster, job_id=JOB if conflict else '99.hidden-server', job_name='old')])
    data = dict(proposal=dict(scope=scope_record, sites={cluster: site}, assertions=dict(manual=[], departed=[])))
    row = dict(job_id=JOB, Job_Name='hidden-user', init_work_dir='/synthetic/private-directory',
               Output_Path='hidden-server:/synthetic/private-directory/hidden-output')
    monkeypatch.setattr(retirement, '_load', lambda key: (data, b'synthetic'))
    monkeypatch.setattr(retirement, '_sites', lambda *a: {cluster: site})
    monkeypatch.setattr(retirement, '_transports', lambda *a: {cluster: None})
    monkeypatch.setattr(retirement, '_observe', lambda *a: {JOB: row})
    result = receipt(multi, path, fake, monkeypatch, capsys)
    reason = 'retirement_conflict' if conflict else 'external_attribution_unverified'
    check(result, 'pbs_retirement', reason, 'live_census', scope)
    assert 'reservations could not be verified' in result['error']
    assert not (path / '.submit-claim').exists() and 'submit' not in fake.operations()


@pytest.mark.parametrize('named', [True, False])
def test_changed_receipt_after_upload(multi, tmp_path, monkeypatch, capsys, named):
    path, fake = pbs_case(multi, tmp_path, named=named)
    original = records._read_pbs_account

    def race(cfg, reads, **kwargs):
        result = original(cfg, reads, **kwargs)
        if 'upload' in fake.operations():
            reads.remember(path / 'hidden-user', (1,), (2,))
        return result

    monkeypatch.setattr(records, '_read_pbs_account', race)
    result = receipt(multi, path, fake, monkeypatch, capsys)
    check(result, 'reservation_registry', 'evidence_changed_concurrently', 'read_receipt', 'unknown')
    assert state.read(path)['state'] == 'failed_presubmit'
    assert (path / '.submit-claim').is_file() and 'submit' not in fake.operations()


@pytest.mark.parametrize('failure', [PermissionError, ValueError, TransportError])
def test_nested_exception_is_private(multi, tmp_path, monkeypatch, capsys, failure):
    path, fake = pbs_case(multi, tmp_path, named=True)
    error = failure(PRIVATE)

    def refuse(*args, **kwargs):
        raise error from ValueError('retirement_conflict ' + PRIVATE)

    monkeypatch.setattr(retirement, 'live_verifier', refuse)
    result = receipt(multi, path, fake, monkeypatch, capsys, exit_code=2 if failure == TransportError else 1)
    if failure == TransportError:
        assert set(result) == {'error', 'exit_code'}
        with pytest.raises(TransportError) as caught:
            targeting._unobserved_cores(fake.cfg, {}, 'fixture', None, [])
        assert caught.value is error and not hasattr(error, 'diagnostic')
    elif failure == PermissionError:
        check(result, 'local_io', 'local_io_failed', 'local_file', 'unknown')
    else:
        check(result, 'pbs_retirement', 'retirement_receipt_unverified', 'retirement_receipt', 'unknown')

        def invalid_writer(*args, **kwargs):
            raise ValueError('Manual writer evidence changed ' + PRIVATE)

        monkeypatch.setattr(retirement, 'live_verifier', lambda *a, **kw: None)
        monkeypatch.setattr(records, 'read_pbs_reservations', invalid_writer)
        with pytest.raises(ValueError, match='writer evidence') as caught:
            targeting._unobserved_cores(fake.cfg, {}, 'fixture', None, [])
        assert str(caught.value) == str(caught.value.__cause__)
        result = receipt(multi, path, fake, monkeypatch, capsys)
        check(result, 'reservation_registry', 'reservation_unverified', 'local_reservation', 'unknown')


@pytest.mark.parametrize('named', [True, False])
def test_live_scheduler_or_quota_failure(multi, tmp_path, monkeypatch, capsys, named):
    path, fake = pbs_case(multi, tmp_path, named=named)
    if named:
        fake.account = Result(stdout=PRIVATE)
    else:
        multi['clusters']['sibling']['resources']['max_queued_cores'] = 4
    result = receipt(multi, path, fake, monkeypatch, capsys)
    if named:
        check(result, 'scheduler_account', 'scheduler_account_unverified', 'scheduler_inventory')
    else:
        check(result, 'quota', 'quota_exceeded', 'scheduler_inventory')


@pytest.mark.parametrize('cluster', ['default', 'batch'])
@pytest.mark.parametrize('failure', ['corruption', 'validation', 'quota', 'settlement'])
def test_ordinary_submit(multi, tmp_path, monkeypatch, capsys, cluster, failure):
    entry = multi['clusters'][ALIAS] = multi['clusters'].pop(cluster)
    path, manifest = prepare(multi, tmp_path, ALIAS)
    selected = config.select_cluster(multi, ALIAS)
    fake = (Fake if cluster == 'default' else SlurmFake)(selected)
    pending = budget.Pending.open(selected, initialize=submit._initialize_pending)
    raw = budget.pending_directory(selected) / 'state.json'
    if failure == 'corruption':
        raw.write_text(PRIVATE)
    elif failure == 'validation':
        pending.add(manifest, job_id=JOB)
        pending.save()
    elif failure == 'quota':
        entry['resources']['max_committed_cores'] = 8
        if cluster == 'batch':
            fake.queue = Result(stdout='8147265|hidden-user|fixture|PENDING|1|00:00|other\n')
        else:
            from test_core import job_text
            fake.qstat = Result(stdout=job_text())
    else:
        dispatch = fake.run

        def damage(command):
            response = dispatch(command)
            if command.operation == 'submit':
                raw.write_text(PRIVATE)
            return response

        fake.run = damage
    result = receipt(multi, path, fake, monkeypatch, capsys, exit_code=3 if failure == 'settlement' else 1)
    if failure == 'quota':
        check(result, 'quota', 'quota_exceeded', 'scheduler_inventory')
    else:
        check(result, 'pending', 'pending_corrupt', 'pending_state')
    if failure == 'settlement':
        assert 'outcome unknown' in result['error'] and state.read(path)['state'] == 'unknown'
        assert fake.operations().count('submit') == 1 and (path / '.submit-claim').is_file()
    else:
        assert 'submit' not in fake.operations() and not (path / '.submit-claim').exists()


def test_shared_ledger_error_is_private(multi, tmp_path, monkeypatch, capsys):
    multi['clusters'][ALIAS] = deepcopy(multi['clusters']['batch'])
    path, _ = prepare(multi, tmp_path)
    budget.ledger_path(config.select_cluster(multi, ALIAS)).write_text(PRIVATE)
    fake = SlurmFake(config.select_cluster(multi, 'batch'))
    result = receipt(multi, path, fake, monkeypatch, capsys)
    check(result, 'budget', 'ledger_unverified', 'budget_ledger', 'shared_peer')
    assert not fake.calls


def test_named_slurm_and_pbs_same_root(slurm_target, tmp_path):
    cfg, args, slurm = slurm_target
    m = attempt.prepare(cfg, **args, target_node='node-a')
    assert m['node_target'] == {'name': 'node-a'}
    assert submit.submit(cfg, [m['attempt_id']], slurm)[0]['state'] == 'submitted'
    cfg['clusters']['alias'] = dict(deepcopy(cfg['clusters']['batch']), denied_nodes=['node-a'])
    with pytest.raises(ValueError, match='denied_nodes'):
        targeting.validate_binding(config.select_cluster(cfg, 'batch'), m)
    placement, = records.read_pbs_reservations(cfg)['placements']
    assert placement['target_node'] == 'node-a'
    assert route._placement_records(cfg, [placement])[0]['target_node'] == 'node-a'
    for invalid in ({'name': 'node-a'}, '', 1, 'node-a,node-b', 'node-a '):
        with pytest.raises(ValueError, match='Invalid target node'):
            route._placement_records(cfg, [dict(placement, target_node=invalid)])
    entry = cfg['clusters']['default']
    sibling = cfg['clusters']['pbs-policy'] = deepcopy(entry)
    sibling['node_targeting'] = policy()
    queue_site(sibling)
    entry['resources']['max_committed_cores'] = 8
    path, _ = prepare(cfg, tmp_path, 'default')
    fake = TargetFake(config.select_cluster(cfg))
    fake.account = Result(stdout='AG_OWNER fixture\nAG_END\n')
    auth = approval.create(cfg, 'water', [path.name], 'Synthetic approval')
    assert submit.submit(cfg, [path.name], fake, approval_id=auth['id'])[0]['state'] == 'submitted'
    report = records.audit_reservations(cfg, pbs_cluster='default')
    assert report['ok'] and report['coverage']['complete'] and not report['action_permitted']
    assert [p['attempt_id'] for p in report['pbs']['local_placements']] == [path.name]
    assert state.read(attempt.find(cfg, m['attempt_id']))['state'] == 'submitted'


@pytest.mark.parametrize('cluster', ['default', 'batch'])
def test_pending_hold_distinct_from_scheduler_usage(multi, tmp_path, monkeypatch, capsys, cluster):
    entry = multi['clusters'][cluster]
    entry['resources']['max_committed_cores'] = 8
    prior, _ = prepare(multi, tmp_path, cluster, 'first')
    path, _ = prepare(multi, tmp_path, cluster, 'next')
    selected = config.select_cluster(multi, cluster)
    fake = (Fake if cluster == 'default' else SlurmFake)(selected)
    fake.qsub = Result(255)
    with pytest.raises(submit.UnknownSubmission):
        submit.submit(multi, [prior.name], fake)
    fake.calls.clear()
    result = receipt(multi, path, fake, monkeypatch, capsys)
    check(result, 'quota', 'quota_exceeded', 'local_reservation')
    assert 'submit' not in fake.operations() and state.read(prior)['state'] == 'unknown'
    assert budget.Pending.open(selected).rows[prior.name]['state'] == 'unknown'


def test_unmerged_alias_stays_blocked(multi, tmp_path, monkeypatch, capsys):
    path, fake = pbs_case(multi, tmp_path, named=True)
    alias = multi['clusters']['other'] = deepcopy(multi['clusters'][ALIAS])
    alias['ssh']['host'] = 'distinct-alias'
    monkeypatch.setattr(config, 'ssh_identity', lambda cfg: ('fixture', 22, 'fixture'))
    result = receipt(multi, path, fake, monkeypatch, capsys)
    check(result, 'account_identity', 'account_identity_unmerged', 'account_binding', 'unknown')
    assert not (path / '.submit-claim').exists()


def test_queue_handoff_preserves_object_refusal(multi, tmp_path):
    path, fake = pbs_case(multi, tmp_path, named=True)
    fake.cfg['resources']['max_queued_cores'] = 4
    with pytest.raises(autonomy.ObjectRefused, match='queued core limit exceeded') as caught:
        submit._fresh_target_check(fake.cfg, attempt.read_manifest(path), fake, 'fixture',
                                   claimed=False, queue_handoff=True)
    assert caught.value.diagnostic.issue == budget.Issue.QUOTA_EXCEEDED
    assert caught.value.__cause__.diagnostic == caught.value.diagnostic


def test_settlement_pending_binding_mismatch(multi, tmp_path):
    path, manifest = prepare(multi, tmp_path)
    selected = config.select_cluster(multi, 'batch')
    submit.submit(multi, [path.name], SlurmFake(selected))
    ledger = budget.ledger_path(selected)
    before = ledger.read_bytes()
    pending = budget.Pending.open(selected)
    pending.rows[path.name]['job_id'] = JOB
    pending.save()
    with pytest.raises(ValueError, match='Pending submission') as caught:
        budget.settle(selected, manifest, '00:00:01', job_id='123')
    assert caught.value.diagnostic.issue == budget.Issue.PENDING_CORRUPT
    assert ledger.read_bytes() == before and path.name in budget.Pending.open(selected).rows


def test_only_typed_submit_diagnostics_are_serialized(monkeypatch, capsys):
    error = ValueError('Shared-account local reservations could not be verified')
    error.diagnostic = dict(reason=PRIVATE, cluster=ALIAS)

    def refuse(*args, **kwargs):
        raise error

    monkeypatch.setattr(cli, 'load_config', refuse)
    assert cli.main(['submit', 'synthetic', '--json']) == 1
    assert json.loads(capsys.readouterr().out) == dict(error=str(error), exit_code=1)
    error.diagnostic = budget.Diagnostic(budget.Issue.CENSUS_STALE, budget.Scope.UNKNOWN)
    assert cli.main(['nodes', '--json']) == 1
    assert json.loads(capsys.readouterr().out) == dict(error=str(error), exit_code=1)


def test_stale_final_census(multi, tmp_path, monkeypatch, capsys):
    from ag import pbs_final_retirement as final
    path, fake = pbs_case(multi, tmp_path, named=True)

    def expired(cfg, **kwargs):
        verifier = retirement.Verifier(cfg)
        verifier.census_started = final.time.monotonic() - final.CENSUS_SECONDS - 1
        return verifier

    monkeypatch.setattr(retirement, 'live_verifier', expired)
    monkeypatch.setattr(final, '_keys', lambda: ['a' * 64])
    result = receipt(multi, path, fake, monkeypatch, capsys)
    check(result, 'pbs_retirement', 'census_stale', 'live_census', 'unknown')
    assert 'submit' not in fake.operations()


def test_scheduler_rejection_never_echoes_remote_text(multi, tmp_path, monkeypatch, capsys):
    path, fake = pbs_case(multi, tmp_path, named=True)
    fake.qsub = Result(1, stderr='qsub: ' + PRIVATE)
    result = receipt(multi, path, fake, monkeypatch, capsys)
    assert 'explicitly rejected' in result['error']
    assert state.read(path)['node_rejection']['reason'] == 'qsub: submission rejected'
    assert fake.operations().count('submit') == 1
