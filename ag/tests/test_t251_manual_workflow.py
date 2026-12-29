"""T251 regressions with local studies and inert transport fixtures."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from threading import Barrier

import pytest

from ag import approval, attempt, autonomy, cancel, cli, config, confirm, fetch, monitor, state, study, submit
from ag.transport import Result, TransportError
from test_approval import record_path, second
from test_cancel_authorization import bind
from test_core import Fake, cfg, job_text, prepared, write_config
from test_incomplete_fetch import IncompleteFake, observe
from test_node_targeting import policy as node_policy
from test_slurm import SlurmFake, multi, prepare


QUOTE = '  Authorize this synthetic water calculation.\nExact words retained.  '


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Unexpected SSH transport or dialog')
    monkeypatch.setattr('ag.transport.SSHTransport', forbidden)
    monkeypatch.setattr(confirm, 'confirm', forbidden)


def range_record(cfg, name='smoke', **changes):
    scope = dict(clusters=['default'], templates=['gaussian'], max_cores_per_job=8,
                 max_walltime='02:00:00', max_attempts=2, hours=3)
    return approval.create_range(cfg, name, QUOTE, **(scope | changes))


def consumed(path, record):
    return record_path(path, record).with_suffix('.consumed')


def cli_status(cfg, fake, path, monkeypatch, capsys):
    selected = config.for_manifest(cfg, attempt.read_manifest(path))

    def transport(active_cfg, *, read_only):
        assert read_only and active_cfg == selected
        return fake

    monkeypatch.setattr(cli, 'load_config', lambda **kwargs: cfg)
    monkeypatch.setattr('ag.transport.SSHTransport', transport)
    code = cli.main(['status', path.name, '--json'])
    return code, json.loads(capsys.readouterr().out)


def test_range_cli_records_quote_and_submits_to_two_supported_clusters(multi, tmp_path, monkeypatch, capsys):
    study.init(multi, 'water')
    config_file = write_config(multi)
    monkeypatch.setattr(cli, 'load_config', lambda **kwargs: config.load_config(config_file, **kwargs))
    argv = ['approve', '--range', '--study', 'water', '--cluster', 'default', '--cluster', 'batch',
            '--template', 'gaussian', '--quote', QUOTE, '--max-cores-per-job', '8',
            '--max-walltime', '02:00:00', '--max-attempts', '2', '--hours', '3', '--json']
    assert cli.main(argv) == 0
    record = json.loads(capsys.readouterr().out)
    assert record['schema'] == 'ag-approval/2' and record['quote'] == QUOTE
    assert approval.timestamp(record['expires_at']) - approval.timestamp(record['created_at']) == timedelta(hours=3)
    pbs_path, _ = prepare(multi, tmp_path, 'default')
    slurm_path, _ = prepare(multi, tmp_path, 'batch', 'other')
    for path, fake in ((pbs_path, Fake(multi)), (slurm_path, SlurmFake(config.select_cluster(multi, 'batch')))):
        result, = submit.submit(multi, [path.name], fake, approval_id=record['id'])
        assert result['state'] == 'submitted'
        assert fake.operations().count('submit') == 1
        marker = json.loads((consumed(path, record) / (path.name + '.json')).read_text())
        archive = json.loads((path / 'submission-summary.json').read_text())
        assert marker['bundle_sha256'] == attempt.read_manifest(path)['bundle_sha256']
        assert marker['record_sha256'] == archive['authorization']['record_sha256'] == approval.digest(record)
        assert 'Charge / multiplicity:' in archive['summary'] and 'Route:' in archive['summary']
    next_path, _ = prepare(multi, tmp_path, 'default', 'more')
    fake = Fake(multi)
    with pytest.raises(ValueError, match='max_attempts'):
        submit.submit(multi, [next_path.name], fake, approval_id=record['id'])
    assert not fake.calls and not (next_path / '.submit-claim').exists()
    assert not record_path(pbs_path, record).with_suffix('.used').exists()


@pytest.mark.parametrize('change, problem', [
    ({'templates': ['xtb']}, 'templates'), ({'max_cores_per_job': 7}, 'max_cores_per_job'),
    ({'max_walltime': '00:29:59'}, 'max_walltime'),
    ({'allowed_nodes': {'default': ['compute-a']}}, 'allowed_nodes'),
])
def test_range_refuses_limits_without_fallback(cfg, prepared, change, problem):
    path, _ = prepared
    record = range_record(cfg, **change)
    fake = Fake(cfg)
    with pytest.raises(ValueError, match=problem):
        submit.submit(cfg, [path.name], fake, approval_id=record['id'])
    assert not fake.calls and not list(consumed(path, record).iterdir())


def test_range_expiry_cluster_and_relaxed_bounds(multi, tmp_path):
    path, m = prepare(multi, tmp_path)
    record = range_record(multi, 'water')
    with pytest.raises(ValueError, match='clusters'):
        approval.authorize(multi, [(path, m, {})], approval_id=record['id'])
    record = range_record(multi, 'water', clusters=['batch'])
    with pytest.raises(ValueError, match='allow_relaxed'):
        approval.authorize(multi, [(path, m | {'input_validation': {}}, {})], approval_id=record['id'])
    record['created_at'] = datetime(2000, 1, 1, 0, tzinfo=timezone.utc).isoformat()
    record['expires_at'] = datetime(2000, 1, 1, 1, tzinfo=timezone.utc).isoformat()
    record_path(path, record).write_text(json.dumps(record))
    with pytest.raises(ValueError, match='expired'):
        approval.authorize(multi, [(path, m, {})], approval_id=record['id'])


def test_range_partial_batch_preserves_unattempted_slot(cfg, prepared, tmp_path):
    path, _ = prepared
    other = second(cfg, tmp_path)
    record = range_record(cfg)
    fake = Fake(cfg)
    fake.fail = 'create_attempt'
    with pytest.raises(TransportError):
        submit.submit(cfg, [path.name, other.name], fake, approval_id=record['id'])
    assert sorted(p.stem for p in consumed(path, record).iterdir()) == [path.name]
    assert state.read(path)['state'] == 'failed_presubmit' and state.read(other)['state'] == 'prepared'
    assert submit.submit(cfg, [other.name], Fake(cfg), approval_id=record['id'])[0]['state'] == 'submitted'
    assert sorted(p.stem for p in consumed(path, record).iterdir()) == sorted([path.name, other.name])


def test_strict_manual_dialog_is_compact_but_archives_full_summary(cfg, prepared, monkeypatch):
    path, manifest = prepared
    prompts = []
    monkeypatch.setattr(confirm, 'confirm', lambda text: prompts.append(text) or True)
    assert submit.submit(cfg, [path.name], Fake(cfg))[0]['state'] == 'submitted'
    assert len(prompts) == 1 and manifest['science']['geometry'] not in prompts[0]
    archive = json.loads((path / 'submission-summary.json').read_text())
    assert manifest['science']['geometry'] in archive['summary']
    assert manifest['bundle_sha256'] in archive['summary']


def test_range_batch_archives_only_each_attempts_full_input(cfg, prepared, tmp_path, capsys):
    path, first = prepared
    source = tmp_path / 'water.gjf'
    source.write_text(source.read_text().replace('1.0', '1.1'))
    other = second(cfg, tmp_path)
    following = attempt.read_manifest(other)
    record = range_record(cfg)
    transport = Fake(cfg)
    submit.submit(cfg, [path.name, other.name], transport, approval_id=record['id'])
    printed = capsys.readouterr().err
    for target, own, peer in ((path, first, following), (other, following, first)):
        archive = json.loads((target / 'submission-summary.json').read_text())['summary']
        assert own['science']['geometry'] in archive
        assert peer['science']['geometry'] not in archive
        assert own['science']['geometry'] not in printed


def test_range_final_slot_has_one_winner_across_config_locks(cfg, prepared, tmp_path, monkeypatch):
    path, _ = prepared
    other = second(cfg, tmp_path)
    record = range_record(cfg, max_attempts=1)
    alternate_config = tmp_path / 'alternate-config'
    alternate_config.mkdir()
    barrier = Barrier(2, timeout=10)

    def submit_one(params):
        # The common study lock now precedes range consumption across configs.
        barrier.wait()
        options, target = params
        fake = Fake(options)
        try:
            submit.submit(options, [target.name], fake, approval_id=record['id'])
        except ValueError as exc:
            assert 'max_attempts' in str(exc) and 'create_attempt' not in fake.operations()
            return False
        assert fake.operations().count('submit') == 1
        return True

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sum(workers.map(submit_one, [(cfg, path), (cfg | {'_config_dir': str(alternate_config)}, other)])) == 1
    assert len(list(consumed(path, record).iterdir())) == 1
    assert sum((p / '.submit-claim').exists() for p in (path, other)) == 1


@pytest.mark.parametrize('latest', ['active', 'absent', 'error'])
def test_repeat_cancel_needs_latest_upgraded_exact_pbs_status_and_new_approval(
        cfg, prepared, latest, monkeypatch, capsys):
    path, manifest = prepared
    bind(path, manifest, legacy=True)
    initial = approval.create_cancel(cfg, 'smoke', path.name, QUOTE)
    unspent = approval.create_cancel(cfg, 'smoke', path.name, QUOTE)
    transport = Fake(cfg)
    transport.fail = 'cancel'
    with pytest.raises(TransportError):
        cancel.cancel(cfg, path, transport, approval_id=initial['id'])
    old = (path / '.cancel-claim').read_bytes()
    transport.fail = None
    transport.job = Result(stdout=job_text(manifest, state_='Q'))
    from ag import status
    status.check(cfg, path, transport)
    with pytest.raises(ValueError, match='fresh active ag status'):
        cancel.cancel(cfg, path, transport, approval_id=unspent['id'])
    assert cli_status(cfg, transport, path, monkeypatch, capsys)[0] == 0
    if latest == 'active':
        with pytest.raises(ValueError, match='retry_after mismatch'):
            cancel.cancel(cfg, path, transport, approval_id=unspent['id'])
        retry = approval.create_cancel(cfg, 'smoke', path.name, QUOTE)
        result = cancel.cancel(cfg, path, transport, approval_id=retry['id'])
        assert result['state'] == 'cancelled'
        assert json.loads((path / '.cancel-claim-1').read_text())['retry_after'] == '.cancel-claim'
        assert (path / '.cancel-claim').read_bytes() == old
        with pytest.raises(ValueError, match='fresh active ag status'):
            cancel.cancel(cfg, path, transport)
        assert transport.operations().count('cancel') == 2
    else:
        if latest == 'absent':
            transport.job = Result(153, '', 'qstat: Unknown Job Id')
        else:
            transport.fail = 'jobs'
        assert cli_status(cfg, transport, path, monkeypatch, capsys)[0] == (0 if latest == 'absent' else 2)
        with pytest.raises(ValueError, match='fresh active ag status|requires an active job'):
            cancel.cancel(cfg, path, transport)
        assert not (path / '.cancel-claim-1').exists() and transport.operations().count('cancel') == 1


@pytest.mark.parametrize('partition_configured', [True, False])
def test_slurm_accounting_alone_cannot_unlock_repeat_cancel(multi, tmp_path, monkeypatch, capsys, partition_configured):
    if not partition_configured:
        del multi['clusters']['batch']['partition']
    path, manifest = prepare(multi, tmp_path)
    bind(path, manifest)
    transport = SlurmFake(config.for_manifest(multi, manifest))
    transport.fail = 'cancel'
    initial = approval.create_cancel(multi, 'water', path.name, QUOTE)
    with pytest.raises(TransportError):
        cancel.cancel(multi, path, transport, approval_id=initial['id'])
    transport.fail = None
    transport.accounting = Result(stdout=f'123|{path.name}|fixture|PENDING|0:0|00:00:00|8\n')
    assert cli_status(multi, transport, path, monkeypatch, capsys)[0] == 0
    with pytest.raises(ValueError, match='fresh active ag status'):
        approval.create_cancel(multi, 'water', path.name, QUOTE)
    transport.exact = Result(stdout=f'123|{path.name}|fixture|PENDING|8|00:00:00|fixture\n')
    assert cli_status(multi, transport, path, monkeypatch, capsys)[0] == 0
    retry = approval.create_cancel(multi, 'water', path.name, QUOTE)
    assert cancel.cancel(multi, path, transport, approval_id=retry['id'])['state'] == 'cancelled'


def test_competing_repeat_cancels_can_use_fresh_evidence_only_once(cfg, prepared, tmp_path, monkeypatch, capsys):
    path, manifest = prepared
    bind(path, manifest)
    fake = Fake(cfg)
    initial = approval.create_cancel(cfg, 'smoke', path.name, QUOTE)
    assert cancel.cancel(cfg, path, fake, approval_id=initial['id'])['state'] == 'cancelled'
    fake.job = Result(stdout=job_text(manifest, state_='R'))
    assert cli_status(cfg, fake, path, monkeypatch, capsys)[0] == 0
    approvals = [approval.create_cancel(cfg, 'smoke', path.name, QUOTE) for _ in range(2)]
    alternate_config = tmp_path / 'parallel-config'
    alternate_config.mkdir()
    barrier = Barrier(2, timeout=10)

    def retry(request):
        options, record = request
        barrier.wait()
        try:
            cancel.cancel(options, path, fake, approval_id=record['id'])
        except ValueError as exc:
            assert 'fresh active ag status' in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as workers:
        options = (cfg, cfg | {'_config_dir': str(alternate_config)})
        assert sum(workers.map(retry, zip(options, approvals))) == 1
    assert fake.operations().count('cancel') == 2
    assert (path / '.cancel-claim-1').is_file() and not (path / '.cancel-claim-2').exists()


def test_incomplete_fetch_accepts_successful_retry_with_original_claim(cfg, prepared, monkeypatch, capsys):
    path, manifest = prepared
    bind(path, manifest)
    scheduling = Fake(cfg)
    scheduling.fail = 'cancel'
    first = approval.create_cancel(cfg, 'smoke', path.name, QUOTE)
    with pytest.raises(TransportError):
        cancel.cancel(cfg, path, scheduling, approval_id=first['id'])
    scheduling.fail = None
    scheduling.job = Result(stdout=job_text(manifest, state_='R'))
    assert cli_status(cfg, scheduling, path, monkeypatch, capsys)[0] == 0
    retry = approval.create_cancel(cfg, 'smoke', path.name, QUOTE)
    assert cancel.cancel(cfg, path, scheduling, approval_id=retry['id'])['state'] == 'cancelled'
    transfer = IncompleteFake(manifest)
    observe(cfg, path, transfer, monkeypatch, 1000)
    observe(cfg, path, transfer, monkeypatch, 1015)
    assert fetch.fetch(cfg, path, transfer, incomplete=True)['files'] == ['water.log']


def test_overview_reads_all_local_entries_and_never_constructs_transport(multi, monkeypatch, capsys, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail('Overview must not expand the SSH configuration or sample')
    monkeypatch.setattr(config, 'ssh_identity', forbidden)
    monkeypatch.setattr('ag.monitor.sample', forbidden)
    monkeypatch.setattr(autonomy, 'versions', lambda: {'git_commit': 'a' * 40, 'dirty': False})
    cfg_file = write_config(multi)
    monkeypatch.setattr(cli, 'load_config', lambda **kwargs: config.load_config(cfg_file, **kwargs))
    study.init(multi, 'water')
    selected = config.select_cluster(multi, 'default')
    sample = monitor.empty_snapshot(selected, interval=60)
    sample.update(ok=True, last_ok_at=sample['sampled_at'], error=None)
    cache = monitor.cache_dir(selected)
    (cache / 'latest.json').write_text(json.dumps(sample))
    skill_home = Path.home() / '.codex' / 'skills'
    skill_home.mkdir(parents=True)
    target = tmp_path / 'study-skill'
    target.mkdir()
    (target / 'SKILL.md').write_text('Synthetic skill')
    (skill_home / 'auto-g16-study').symlink_to(target, target_is_directory=True)
    (skill_home / 'auto-g16-recipes').symlink_to(tmp_path / 'missing', target_is_directory=True)
    console = str(tmp_path / 'bin' / 'ag')
    monkeypatch.setattr(sys, 'argv', [console])
    assert cli.main(['overview', '--study', 'water', '--json']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['schema'] == 'ag-overview/1'
    assert {row['name']: row['status'] for row in result['monitor']['entries']} == {'batch': 'unknown', 'default': 'success'}
    assert result['monitor']['entries'][0]['reason'] == 'missing'
    assert result['studies'] == [dict(study_id='water', phase='manual', lease=None, manual_writers=[], operation_active=False)]
    runtime = result['runtime']
    assert runtime['ag_executable'] == console and runtime['python_executable'] == sys.executable
    assert runtime['ag_file'].endswith('/ag/__init__.py') and runtime['git_commit'] == 'a' * 40
    links = {row['name']: row for row in runtime['deployed_skills']}
    assert links['auto-g16-study']['status'] == 'linked' and links['auto-g16-recipes']['status'] == 'broken'
    assert not (cache.parent / 'batch').exists()


def test_nodes_offline_returns_structured_disabled_and_cache_unavailable(cfg, monkeypatch, capsys):
    monkeypatch.setattr(cli, 'load_config', lambda **kwargs: cfg)
    assert cli.main(['nodes', '--json']) == 0
    output = json.loads(capsys.readouterr().out)
    assert output['status'] == 'disabled' and output['nodes'] == [] and output['reason']
    cfg['node_targeting'] = node_policy()
    assert cli.main(['nodes', '--json']) == 0
    output = json.loads(capsys.readouterr().out)
    assert output['status'] == 'cache_unavailable' and not output['fresh'] and output['reason']
    assert all(not item['selectable'] for item in output['nodes'])


def test_t271d_reverse_batch_status_and_duplicate_study(cfg, prepared, tmp_path, monkeypatch):
    import multiprocessing
    from ag import locks
    from test_autonomy import _join

    first, _ = prepared
    other = second(cfg, tmp_path)
    study.init(cfg, 'another')
    last = attempt.prepare(cfg, study_name='another', template='gaussian', method_basis='Synthetic',
                           input_path=tmp_path / 'water.gjf', tier='simple', walltime='00:30:00', label='sp')
    third = attempt.find(cfg, last['attempt_id'])
    for path in [first, other, third]:
        bind(path, attempt.read_manifest(path))
    ids = [first.name, other.name, third.name]
    ctx = multiprocessing.get_context('fork')
    gate = ctx.Barrier(2, timeout=10)
    original = locks._operation_file
    calls = []

    def record(root, identity, *, probe=False):
        if not probe:
            calls.append(root.name)
        return original(root, identity, probe=probe)

    monkeypatch.setattr(locks, '_operation_file', record)
    monkeypatch.setattr(cli, 'load_config', lambda: cfg)
    monkeypatch.setattr('ag.transport.SSHTransport', lambda *args, **kwargs: Fake(cfg))

    def inspect(order):
        gate.wait()
        assert cli.main(['status', *order, '--json']) == 0
        assert calls == ['another', 'smoke']

    workers = [ctx.Process(target=inspect, args=(order,)) for order in (ids, ids[::-1])]
    for worker in workers:
        worker.start()
    for worker in workers:
        _join(worker)
        assert worker.exitcode == 0
    assert not (Path.home() / '.config/ag/manual-writers').exists()


@pytest.mark.parametrize('binding,diagnostic', [(None, 'origin_unverified'), (False, 'invalid_evidence')])
def test_t271d_occupancy_does_not_mask_remount_history(cfg, prepared, monkeypatch, binding, diagnostic):
    from ag import autonomy_submission as records, overview
    path, _ = prepared
    root = path.parent.parent
    with autonomy.manual_write_guard(cfg, root.name, action='submit', attempt_ids=[path.name]):
        pass
    group = Path.home() / '.config/ag/manual-writers' / records.study_identity(root)['study_key']
    before = {p: p.read_bytes() for p in group.iterdir()}
    assert len(before) == 2
    original = records.study_identity

    def remount(directory, *, apfs=False):
        identity = original(directory)
        identity['study_device'] += 1
        if apfs:
            identity['apfs_directory_sha256'] = 'a' * 64
        return identity

    monkeypatch.setattr(records, 'study_identity', remount)
    monkeypatch.setattr(records._study_directory, 'matches_binding', lambda *_: True)
    with autonomy.manual_write_guard(cfg, root.name, action='status', attempt_ids=[path.name]):
        with monkeypatch.context() as damaged:
            damaged.setattr(records._study_directory, 'matches_binding', lambda *_: binding)
            row = overview._study_summary(cfg, root, 0)
            assert row['operation_active'] is True and row['manual_writers'] is None
            assert row['manual_writers_status'] == diagnostic
    assert overview._study_summary(cfg, root, 0)['operation_active'] is False
    assert {p: p.read_bytes() for p in group.iterdir()} == before
