"""T240 acceptance tests using synthetic studies, dialogs and schedulers."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
import json

import pytest

from ag import approval, cancel, cli, config, confirm, state, submission
from ag.transport import Result
from test_approval import policy as submission_policy, second
from test_autonomy_policy import rule as autonomous_policy
from test_cancel import RecordingFake
from test_core import cfg, prepared, write_config  # noqa: F401
from test_slurm import multi, prepare  # noqa: F401


QUOTE = '  批准取消这一个水分子验证 Attempt。\n保留记录。  '
STATES = ('submitted', 'running', 'stalled', 'finished', 'fetched')


def update_json(path, **changes):
    value = json.loads(path.read_text())
    value.update(changes)
    path.write_text(json.dumps(value), encoding='utf-8')


def bind(path, manifest, *, legacy=False):
    job = '123' if manifest['scheduler'] == 'slurm' else '123.fixture'
    if legacy:
        old = {key: value for key, value in manifest.items() if key not in ('cluster', 'scheduler')}
        (path / 'manifest.json').write_text(json.dumps(old), encoding='utf-8')
    else:
        submission.record(path, manifest, job)
    # Default PBS can have an unqualified status ID even with submission.json.
    state.write(path, 'submitting')
    state.write(path, 'submitted', job_id=job if manifest['cluster'] == 'default' else submission.qualified(manifest, job))
    return job


def move(path, state_name, *, residue=False):
    if state_name == 'fetched':
        state.write(path, 'finished')
    state.write(path, state_name, scheduler_residue=residue)


def set_policy(cfg, path, cluster='default', states=('submitted',)):
    value = dict(studies=[path.parent.parent.name], clusters=[cluster], allowed_states=list(states),
                 quote=QUOTE, set_at='2026-01-01T00:00:00Z')
    cfg.setdefault('approval', {}).setdefault('cancel_policies', {})['fixture'] = value
    return value


def last_cancel(path):
    rows = (path.parent.parent / 'journal.jsonl').read_text().splitlines()
    return next(row for row in map(json.loads, reversed(rows)) if row['action'] == 'cancel')


def approval_path(path, record):
    return path.parent.parent / 'approvals' / (record['id'] + '.json')


def approve_args(path, *args):
    return ['approve-cancel', '--study', path.parent.parent.name, '--attempt', path.name, '--quote', QUOTE, *args, '--json']


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail('Unexpected dialog or real transport')
    monkeypatch.setattr(confirm, 'confirm', blocked)
    monkeypatch.setattr('ag.transport.SSHTransport', blocked)


@pytest.fixture
def cli_transport(monkeypatch):
    def install(cfg):
        path = write_config(cfg)
        fake = RecordingFake(cfg)
        monkeypatch.setattr(cli, 'load_config', lambda **kw: config.load_config(path, **kw))

        def transport(_cfg, *, read_only):
            assert not read_only
            return fake

        monkeypatch.setattr('ag.transport.SSHTransport', transport)
        return fake
    return install


@pytest.fixture
def active(prepared):
    path, manifest = prepared
    bind(path, manifest)
    return path


@pytest.fixture(params=['pbs', 'slurm', 'legacy'])
def bound(multi, tmp_path, request):
    legacy = request.param == 'legacy'
    cluster = 'batch' if request.param == 'slurm' else 'default'
    path, manifest = prepare(multi, tmp_path, cluster=cluster)
    job = bind(path, manifest, legacy=legacy)
    return path, cluster, job, legacy


@pytest.mark.parametrize('accepted', [True, False])
def test_cancel_default_uses_dialog(cfg, active, cli_transport, capsys, monkeypatch, accepted):
    set_policy(cfg, active)
    fake = cli_transport(cfg)
    prompts = []
    monkeypatch.setattr(confirm, 'confirm', lambda *args: prompts.append(args) or accepted)
    assert cli.main(['cancel', active.name, '--json']) == (0 if accepted else 1)
    output = json.loads(capsys.readouterr().out)
    assert len(prompts) == 1 and active.name in prompts[0][0]
    assert fake.operations() == (['cancel'] if accepted else [])
    assert (active / '.cancel-claim').exists() == accepted
    if accepted:
        assert output['state'] == 'cancelled'
        assert output['cancellation']['authorization'] == {'method': 'dialog'}
    else:
        assert output == {'error': 'Cancellation declined', 'exit_code': 1}


def test_cancel_cli_rejects_both_flags(cfg, active, cli_transport):
    fake = cli_transport(cfg)
    with pytest.raises(SystemExit) as exc:
        cli.main(['cancel', active.name, '--approval', 'a', '--policy', 'b'])
    assert exc.value.code == 2
    assert not fake.calls and not (active / '.cancel-claim').exists()


@pytest.mark.parametrize('method', ['approval', 'policy'])
@pytest.mark.parametrize('state_name', STATES)
def test_cancel_authorization_states(multi, bound, cli_transport, capsys, monkeypatch, method, state_name):
    path, cluster, job, legacy = bound
    residue = state_name in ('finished', 'fetched')
    canonical = 'scheduler_residue' if residue else state_name
    move(path, state_name, residue=residue)
    if method == 'policy':
        set_policy(multi, path, cluster, (canonical,))
    fake = cli_transport(multi)
    expected = dict(method=method, quote=QUOTE)
    if method == 'approval':
        with monkeypatch.context() as creation:
            creation.setattr('ag.transport.SSHTransport', lambda *a, **kw: pytest.fail('approve-cancel is local'))
            assert cli.main(approve_args(path)) == 0
        record = json.loads(capsys.readouterr().out)
        assert record['schema'] == 'ag-cancel-approval/1' and record['action'] == 'cancel'
        assert (approval.timestamp(record['expires_at']) - approval.timestamp(record['created_at'])
                == timedelta(hours=24))
        assert record['study'] == path.parent.parent.name and record['attempt_id'] == path.name
        assert record['cluster'] == cluster and record['quote'] == QUOTE
        source = approval_path(path, record)
        original = source.read_bytes()
        marker = source.with_suffix('.used')
        assert record['binding_source'] == ('status.json' if legacy else 'submission.json')
        if legacy:
            assert 'manifest_sha256' not in record and record['job_id'] == job
        else:
            binding = json.loads((path / 'submission.json').read_text())
            assert all(record[key] == binding[key] for key in ('job_id', 'manifest_sha256'))
        expected.update(approval_id=record['id'], record_sha256=approval.digest(record))
        name = record['id']
    else:
        name = 'fixture'
        expected['policy_name'] = name

    def check_before_dispatch():
        assert (path / '.cancel-claim').is_file()
        if method == 'approval':
            assert json.loads(marker.read_text())['record_sha256'] == expected['record_sha256']

    fake.before_run = check_before_dispatch
    assert cli.main(['cancel', path.name, '--' + method, name, '--json']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['state'] == (state_name if residue else 'cancelled')
    assert [cmd.text for cmd in fake.calls] == [('scancel ' if cluster == 'batch' else 'qdel ') + job]
    if method == 'approval':
        assert source.read_bytes() == original
    audit = result['cancellation']
    assert audit['canonical_state'] == canonical and audit['outcome'] == 'cancelled'
    assert audit['job_id'] == state.read(path)['job_id'] and audit['cluster'] == cluster
    assert audit['authorization'] == expected
    row = last_cancel(path)
    assert row['result'] == 'succeeded' and row['detail'] == audit


@pytest.mark.parametrize('change,reason', [
    ('expired', 'expired'), ('used', 'already used'), ('claimed', 'no retry'), ('absent', 'missing or unreadable'),
    ('unreadable', 'missing or unreadable'),
    ('study', 'study mismatch'), ('attempt_id', 'attempt_id mismatch'), ('job_id', 'job_id mismatch'),
    ('cluster', 'cluster mismatch'), ('binding_source', 'binding_source mismatch'),
    ('manifest_sha256', 'manifest_sha256 mismatch'), ('action', 'action cancel'),
    ('schema', 'ag-cancel-approval/1'), ('id', 'fields or ID'), ('quote', 'quote must not be empty'),
    ('status', 'requires an active job'), ('binding', 'invalid submission binding'),
])
def test_cancel_rejects_bad_approval_before_writes(cfg, active, cli_transport, capsys, change, reason):
    record = approval.create_cancel(cfg, 'smoke', active.name, QUOTE)
    source = approval_path(active, record)
    marker = source.with_suffix('.used')
    claim = active / '.cancel-claim'
    if change == 'expired':
        update_json(source, created_at='2000-01-01T00:00:00Z', expires_at='2000-01-02T00:00:00Z')
    elif change == 'used':
        marker.write_text('existing consumption')
    elif change == 'claimed':
        claim.write_text('existing claim')
    elif change == 'status':
        move(active, 'finished')
    elif change == 'binding':
        update_json(active / 'submission.json', manifest_sha256='0' * 64)
    elif change == 'absent':
        source.unlink()
    elif change == 'unreadable':
        source.write_text('{')
    else:
        update_json(source, **{change: ' ' if change == 'quote' else 'wrong'})
    fake = cli_transport(cfg)
    assert cli.main(['cancel', active.name, '--approval', record['id'], '--json']) == 1
    assert reason in json.loads(capsys.readouterr().out)['error']
    assert not fake.calls
    assert (marker.read_text() if marker.exists() else None) == ('existing consumption' if change == 'used' else None)
    assert (claim.read_text() if claim.exists() else None) == ('existing claim' if change == 'claimed' else None)


@pytest.mark.parametrize('error', ['missing', 'wrong-study', 'prepared', 'finished', 'fetched', 'no-job',
                                   'multiple', 'zero', 'over-day', 'blank'])
def test_create_cancel_approval_rejects_ineligible_request(cfg, prepared, cli_transport, capsys, error):
    path, manifest = prepared
    args = approve_args(path)
    if error == 'missing':
        args[4] = 'missing-001-sp'
    elif error == 'wrong-study':
        args[2] = 'elsewhere'
    elif error in ('finished', 'fetched', 'no-job'):
        bind(path, manifest)
        if error != 'no-job':
            move(path, error)
        else:
            update_json(path / 'status.json', job_id=None)
    elif error == 'multiple':
        args.extend(('--attempt', path.name))
    elif error in ('zero', 'over-day'):
        args.extend(('--hours', '0' if error == 'zero' else '25'))
    elif error == 'blank':
        args[6] = ' '
    fake = cli_transport(cfg)
    assert cli.main(args) == 1
    assert json.loads(capsys.readouterr().out)['error']
    assert not fake.calls and not (path.parent.parent / 'approvals').exists()


@pytest.mark.parametrize('cancel_schema', ['ag-cancel-approval/1', 'ag-approval/1'])
def test_cancel_and_submit_approval_types_are_separate(cfg, prepared, tmp_path, cli_transport, capsys, cancel_schema):
    path, manifest = prepared
    record = approval.create(cfg, 'smoke', [path.name], QUOTE)
    bind(path, manifest)
    target = second(cfg, tmp_path)
    cancel_record = approval.create_cancel(cfg, 'smoke', path.name, QUOTE)
    # A record marked action=cancel stays isolated even if its schema was changed.
    update_json(approval_path(path, cancel_record), schema=cancel_schema)
    fake = cli_transport(cfg)
    assert cli.main(['cancel', path.name, '--approval', record['id'], '--json']) == 1
    assert 'ag-cancel-approval/1' in json.loads(capsys.readouterr().out)['error']
    assert cli.main(['submit', target.name, '--approval', cancel_record['id'], '--json']) == 1
    assert 'Cancel approval cannot authorize submission' in json.loads(capsys.readouterr().out)['error']
    assert not fake.calls
    assert not (path / '.cancel-claim').exists() and not (target / '.submit-claim').exists()
    assert not list((path.parent.parent / 'approvals').glob('*.used'))


@pytest.mark.parametrize('rule', ['missing', 'submit'])
def test_cancel_policy_namespace(cfg, active, cli_transport, capsys, rule):
    if rule == 'submit':
        submission_policy(cfg)
    fake = cli_transport(cfg)
    assert cli.main(['cancel', active.name, '--policy', 'validation', '--json']) == 1
    assert 'approval.cancel_policies' in json.loads(capsys.readouterr().out)['error']
    assert not fake.calls and not (active / '.cancel-claim').exists()


def test_cancel_does_not_accept_an_autonomous_policy(cfg, active):
    cfg['approval'] = {'autonomous_policies': {'fixture': autonomous_policy(cfg)}}
    config.validate_approval(cfg)
    fake = RecordingFake(cfg)
    with pytest.raises(ValueError, match='approval.cancel_policies'):
        cancel.cancel(cfg, active, fake, policy_name='fixture')
    assert not fake.calls and not (active / '.cancel-claim').exists()


@pytest.mark.parametrize('field,value', [
    ('studies', None), ('clusters', None), ('allowed_states', None), ('quote', None), ('set_at', None),
    ('studies', ['sm*']), ('studies', ['sm[ok]e']), ('clusters', ['def?ult']), ('clusters', ['*']),
    ('allowed_states', []), ('allowed_states', ['finished']), ('quote', ' '),
    ('set_at', '2026-01-01'), ('expires_at', 'bad'), ('expires_at', '2000-01-01T00:00:00Z'),
    ('studies', ['elsewhere']), ('clusters', ['elsewhere']), ('allowed_states', ['running']),
])
def test_cancel_invalid_or_mismatched_policy(cfg, active, cli_transport, capsys, field, value):
    policy = set_policy(cfg, active)
    if value is None:
        del policy[field]
    else:
        policy[field] = value
    fake = cli_transport(cfg)
    assert cli.main(['cancel', active.name, '--policy', 'fixture', '--json']) == 1
    assert field in json.loads(capsys.readouterr().out)['error']
    assert not fake.calls and not (active / '.cancel-claim').exists()


def test_cancel_policy_accepts_toml_offset_datetime(cfg, active, cli_transport, capsys):
    set_policy(cfg, active)
    fake = cli_transport(cfg)
    path = write_config(cfg)
    context = path.read_text().replace('"2026-01-01T00:00:00Z"', '2026-01-01T00:00:00Z')
    path.write_text(context + '\nexpires_at = 9999-01-01T00:00:00Z\n')
    assert cli.main(['cancel', active.name, '--policy', 'fixture']) == 0
    assert json.loads(capsys.readouterr().out)['cancellation']['authorization']['policy_name'] == 'fixture'
    assert fake.operations() == ['cancel']


def test_expired_cancel_policy_cannot_supply_submission_authorization(cfg, prepared, cli_transport, capsys):
    path, _ = prepared
    set_policy(cfg, path)['expires_at'] = '2000-01-01T00:00:00Z'
    fake = cli_transport(cfg)
    assert cli.main(['submit', path.name, '--policy', 'fixture', '--json']) == 1
    assert json.loads(capsys.readouterr().out)['error'] == 'Approval policy does not exist'
    assert not fake.calls and not (path / '.submit-claim').exists()


@pytest.mark.parametrize('method', ['approval', 'policy'])
@pytest.mark.parametrize('response', ['timeout', 'lost'])
def test_cancel_dispatch_failure_audits_and_keeps_claim(cfg, active, cli_transport, capsys, monkeypatch, method, response):
    if method == 'approval':
        record = approval.create_cancel(cfg, 'smoke', active.name, QUOTE)
        name = record['id']
    else:
        set_policy(cfg, active)
        name = 'fixture'
    fake = cli_transport(cfg)

    def fail(command):
        fake.calls.append(command)
        if response == 'timeout':
            raise TimeoutError('Synthetic cancellation timeout')
        return Result(255, '', 'Synthetic lost cancellation reply')

    monkeypatch.setattr(fake, 'run', fail)
    args = ['cancel', active.name, '--' + method, name, '--json']
    assert cli.main(args) == 2
    audit = json.loads(capsys.readouterr().out)['cancellation']
    row = last_cancel(active)
    assert row['result'] == audit['outcome'] == 'failed_or_unknown' and row['detail'] == audit
    assert audit['authorization']['method'] == method and audit['authorization']['quote'] == QUOTE
    assert audit['canonical_state'] == state.read(active)['state'] == 'submitted'
    assert audit['job_id'] == '123.fixture' and audit['cluster'] == 'default'
    assert (active / '.cancel-claim').is_file()
    if method == 'approval':
        assert approval_path(active, record).with_suffix('.used').is_file()
    assert cli.main(args) == 1
    assert 'no retry' in json.loads(capsys.readouterr().out)['error']
    assert fake.operations() == ['cancel']


@pytest.mark.parametrize('race', ['used', 'claim'])
def test_cancel_exclusive_write_races(cfg, active, monkeypatch, race):
    value = approval.create_cancel(cfg, 'smoke', active.name, QUOTE)
    marker = approval_path(active, value).with_suffix('.used')
    target = active / '.cancel-claim'
    fake = RecordingFake(cfg)
    if race == 'used':
        save = approval.exclusive_write

        def consume_elsewhere(root, path, data):
            assert path == marker and not target.exists()
            save(root, path, b'other process')
            save(root, path, data)

        monkeypatch.setattr(approval, 'exclusive_write', consume_elsewhere)
    else:
        claim = cancel.claim

        def claim_elsewhere(path):
            assert path == target and marker.is_file()
            claim(path)
            claim(path)

        monkeypatch.setattr(cancel, 'claim', claim_elsewhere)
    with pytest.raises(ValueError, match='already used' if race == 'used' else 'no retry'):
        cancel.cancel(cfg, active, fake, approval_id=value['id'])
    assert not fake.calls and marker.is_file()
    assert target.exists() == (race == 'claim')


def test_concurrent_approvals_for_one_attempt(cfg, active):
    records = [approval.create_cancel(cfg, 'smoke', active.name, QUOTE) for _ in range(2)]
    fake = RecordingFake(cfg)
    start = Barrier(2, timeout=5)

    def issue(value):
        start.wait()
        try:
            return cancel.cancel(cfg, active, fake, approval_id=value['id'])['state']
        except ValueError as exc:
            assert 'no retry' in str(exc)
            return 'refused'

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(issue, records)) == ['cancelled', 'refused']
    assert fake.operations() == ['cancel']
    assert sum(approval_path(active, record).with_suffix('.used').is_file() for record in records) == 1
