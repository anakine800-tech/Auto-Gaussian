"""Progress is a local projection. It grants no status or scheduler authority."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess

import pytest

from ag import _autonomy_store as disk, attempt, budget, cli, config, monitor, monitor_view, study, transport
from ag.transport import Result
from test_core import cfg, prepared, Fake as StatusFake, job_text
from test_monitor import Fake, job
from test_shared_cluster_caps import SSH_CONFIG_CASES, shared
from test_slurm import multi, prepare, SlurmFake
from test_t254_workflow import _bind, _cli_fixture, _second


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('The progress view must not create a transport, probe, publish or invoke a subprocess')

    monkeypatch.setattr(config, 'ssh_identity', lambda entry: ('fixture', 22, 'fixture'))
    monkeypatch.setattr(monitor, 'ssh_identity', config.ssh_identity)
    monkeypatch.setattr(transport, 'SSHTransport', forbidden)
    monkeypatch.setattr(subprocess, 'run', forbidden)


def pbs_job(manifest, number='123.fixture', state='R'):
    return job(number, state=state).replace('Job_Name = water', 'Job_Name = ' + manifest['pbs_job_name'])


def latest(cfg):
    return monitor.cache_dir(cfg) / 'latest.json'


def observe(cfg, name, monkeypatch, capsys):
    monkeypatch.setattr(cli, 'load_config', lambda: cfg)
    assert cli.main(['list', '--study', name, '--with-monitor', '--json']) == 0
    return json.loads(capsys.readouterr().out)


def evidence(cfg):
    return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for root in (Path(cfg['local']['studies_root']), Path.home(), Path(cfg['_config_dir']))
            for p in root.rglob('*')}


def test_view_reads_existing_pbs_only(cfg, prepared, tmp_path, monkeypatch, capsys):
    first, fm = prepared
    second, sm = _second(cfg, tmp_path)
    _bind(first, fm, '123.fixture', 'running')
    _bind(second, sm, '124.fixture')
    jobs = pbs_job(fm) + pbs_job(sm, '124.fixture', 'Q') + job('125.fixture', owner='outsider')
    assert monitor.sample(cfg, Fake(jobs=jobs), 30)['ok']
    original = attempt.all_attempts(cfg, 'smoke')
    opened = []
    opening = disk.Store.open

    def count(self, name, *args, **kwargs):
        if name == 'latest.json':
            opened.append(name)
        return opening(self, name, *args, **kwargs)

    def forbidden(*args, **kwargs):
        pytest.fail('No writer, resampling or publication allowed')
    monkeypatch.setattr(disk.Store, 'open', count)
    monkeypatch.setattr(cli, 'observation_context', forbidden)
    monkeypatch.setattr(monitor, 'sample', forbidden)
    monkeypatch.setattr(monitor, 'publish', forbidden)
    monkeypatch.setattr(cli, 'load_config', lambda: cfg)
    before = evidence(cfg)
    assert cli.main(['list', '--study', 'smoke', '--json']) == 0
    assert json.loads(capsys.readouterr().out) == original and not opened
    assert cli.main(['list', '--with-monitor', '--json']) == 1
    assert '--study' in capsys.readouterr().out
    result = observe(cfg, 'smoke', monkeypatch, capsys)
    assert result == observe(cfg, 'smoke', monkeypatch, capsys)
    assert opened == ['latest.json'] * 2 and result['status_ids'] == []
    assert [r['monitor']['scheduler_state'] for r in result['attempts']] == ['R', 'Q']
    assert 'outsider' not in str(result) and '125.fixture' not in str(result)
    assert before == evidence(cfg)


@pytest.mark.parametrize('host', ['fixture', 'other'])
@pytest.mark.parametrize('directive,cacheable', SSH_CONFIG_CASES)
def test_static_config_monitor_json(cfg, prepared, monkeypatch, capsys, host, directive, cacheable):
    path, manifest = prepared
    _bind(path, manifest, '123.fixture', 'running')
    sample = monitor.sample(cfg, Fake(jobs=pbs_job(manifest)), 30)
    assert sample['ok']
    ssh = Path(cfg['ssh']['config_file'])
    ssh.write_text(f'Host {host}\n  {directive}\n')
    if not cacheable:
        monkeypatch.setattr(config, 'ssh_identity', lambda _: pytest.fail('unsafe expansion'))
    result = observe(cfg, 'smoke', monkeypatch, capsys)
    view = result['attempts'][0]['monitor']
    reason = None if cacheable else 'account_unverified'
    assert view['scheduler_state'] == ('R' if cacheable else None)
    assert view['reason'] == reason and not view['needs_status']
    assert result['status_ids'] == []
    assert result['unverified_ids'] == ([] if cacheable else [path.name])
    assert result['all_verified'] is cacheable
    assert result['monitor_clusters'] == {'default': dict(
        verification_state=reason or 'verified', reason=reason,
        sampled_at=datetime.fromisoformat(sample['sampled_at']).isoformat())}


def test_config_change_during_expansion_blocks_projection(multi, slurm_job, monkeypatch):
    path, _, _ = slurm_job
    ssh = Path(multi['clusters']['batch']['ssh']['config_file'])
    ssh.write_text('CanonicalizeHostname no\n')

    def replace_config(entry):
        ssh.write_text('Include other\n')
        return 'fixture', 22, 'fixture'

    monkeypatch.setattr(config, 'ssh_identity', replace_config)
    result = monitor_view.progress(multi, 'water')
    assert result['attempts'][0]['monitor']['scheduler_state'] is None
    assert result['monitor_clusters']['batch']['verification_state'] == 'account_unverified'
    assert result['unverified_ids'] == [path.name] and not result['status_ids']
    assert not result['all_verified']


def test_conflict_only_affects_the_ambiguous_job(cfg, prepared, tmp_path):
    first, fm = prepared
    second, sm = _second(cfg, tmp_path)
    _bind(first, fm, '123.fixture', 'running')
    _bind(second, sm, '124.fixture', 'running')
    sample = monitor.sample(cfg, Fake(jobs=pbs_job(fm) + pbs_job(sm, '124.fixture')), 30)
    assert sample['ok']
    original = next(job for job in sample['own']['jobs'] if job['attempt'] == first.name)
    original['user'] = 'different'
    latest(cfg).write_bytes(disk.encode(sample))
    projected = monitor_view.progress(cfg, 'smoke')
    assert projected['status_ids'] == [first.name]
    assert projected['attempts'][0]['monitor']['reason'] == 'ownership_conflict'
    assert projected['attempts'][1]['monitor']['scheduler_state'] == 'R'
    assert 'different' not in str(projected)


def test_mixed_view_then_formal_batch(cfg, prepared, tmp_path, monkeypatch, capsys):
    first, fm = prepared
    second, sm = _second(cfg, tmp_path)
    third, tm = _second(cfg, tmp_path, 'third')
    _bind(first, fm, '123.fixture', 'running')
    _bind(second, sm, '124.fixture')
    _bind(third, tm, '125.fixture', 'running')
    jobs = pbs_job(fm) + pbs_job(sm, '124.fixture')
    assert monitor.sample(cfg, Fake(jobs=jobs), 30)['ok']
    study.init(cfg, 'other')
    bad = study.locate(cfg, 'other') / 'attempts/other-001'
    bad.mkdir()
    (bad / 'manifest.json').write_text('{')
    before = evidence(cfg)
    view = observe(cfg, 'smoke', monkeypatch, capsys)
    assert before == evidence(cfg)
    assert 'other' not in str(view)
    assert [r['monitor']['reason'] for r in view['attempts']] == [None, 'state_changed', 'absent']
    assert view['status_ids'] == [second.name, third.name]
    fake = StatusFake(cfg)
    fake.job = Result(stdout=job_text(sm).replace('123.fixture', '124.fixture') +
                      job_text(tm).replace('123.fixture', '125.fixture'))
    _cli_fixture(cfg, fake, monkeypatch)
    assert cli.main(['status', *view['status_ids'], '--json']) == 0
    assert [r['state'] for r in json.loads(capsys.readouterr().out)] == ['running', 'running']
    assert fake.operations() == ['status_probes'] and '123.fixture' not in fake.calls[0].text


@pytest.fixture
def slurm_job(multi, tmp_path):
    path, manifest = prepare(multi, tmp_path)
    selected = config.select_cluster(multi, 'batch')
    budget.reserve(selected, manifest, dict(cluster='batch', attempts={}))
    _bind(path, manifest, '321', 'running')
    fake = SlurmFake(selected)
    fake.queue = Result(stdout=f'321|{path.name}|fixture|RUNNING|8|00:03|fixture\n')
    value = monitor.sample(selected, fake, 60)
    assert value['ok']
    return path, value, latest(selected)


@pytest.mark.parametrize('change', [
    'failed', 'stale', 'future', 'oneshot', 'last_ok', 'warning', 'removed', 'bad_schema',
    'scheduler', 'entry', 'different_account', 'owner', 'mine', 'name', 'attempt', 'study',
    'duplicate', 'wrong_prefix', 'missing_id', 'bare', 'missing_jobs', 'bad_json', 'duplicate_key',
    'oversize', 'symlink', 'hardlink', 'ssh_drift', 'local_drift', 'bad_manifest', 'bad_binding',
    'dynamic_config', 'missing_cache', 'missing_config', 'interval', 'bad_state', 'alias_duplicate',
    'oversize_status', 'duplicate_status', 'linked_status', 'incomplete_account'])
def test_uncertain_or_conflicting_sample_never_matches(multi, slurm_job, change, monkeypatch, tmp_path):
    path, value, cache = slurm_job
    job_row = value['own']['jobs'][0]
    now = datetime.now(timezone.utc)
    if change == 'failed':
        value.update(ok=False, error='private failure details')
    elif change in ('stale', 'future'):
        stamp = now + timedelta(seconds=-181 if change == 'stale' else 10)
        value.update(sampled_at=stamp.isoformat(), last_ok_at=stamp.isoformat())
    elif change == 'oneshot':
        value['interval_seconds'] = None
    elif change == 'last_ok':
        value['last_ok_at'] = (now - timedelta(seconds=1)).isoformat()
    elif change == 'warning':
        value['config_warning'] = 'private warning'
    elif change == 'removed':
        value['config_removed'] = True
    elif change == 'bad_schema':
        value['schema'] = 'other'
    elif change == 'scheduler':
        value['cluster']['scheduler'] = 'pbs'
    elif change == 'entry':
        value['cluster']['name'] = 'other'
    elif change == 'different_account':
        value['account_sha256'] = 'a' * 64
    elif change == 'owner':
        job_row['user'] = 'private'
    elif change == 'mine':
        job_row['mine'] = 1
    elif change in ('name', 'attempt', 'study'):
        job_row[change] = 'private'
    elif change == 'duplicate':
        value['own']['jobs'].append(dict(job_row, attempt='private', study='private'))
    elif change == 'alias_duplicate':
        value['own']['jobs'].append(dict(job_row, job_id='other:321', attempt='private', study='private'))
    elif change == 'wrong_prefix':
        job_row['job_id'] = 'other:321'
    elif change == 'missing_id':
        del job_row['job_id']
    elif change == 'bare':
        job_row['job_id'] = '321'
    elif change == 'missing_jobs':
        del value['own']['jobs']
    elif change == 'ssh_drift':
        monkeypatch.setattr(config, 'ssh_identity', lambda _: ('private', 22, 'fixture'))
    elif change == 'local_drift':
        local = json.loads((path / 'status.json').read_bytes())
        local['start_reconciliation'] = dict(account_sha256='b' * 64)
        (path / 'status.json').write_text(json.dumps(local))
    elif change == 'incomplete_account':
        status = path / 'status.json'
        status.write_bytes(disk.encode(dict(disk.decode(status.read_bytes()), start_reconciliation={})))
    elif change == 'oversize_status':
        status = path / 'status.json'
        status.write_bytes(status.read_bytes() + b' ' * (2 * 1024 * 1024))
    elif change == 'duplicate_status':
        status = path / 'status.json'
        status.write_bytes(b'{"state":"unknown",' + status.read_bytes()[1:])
    elif change == 'linked_status':
        os.link(path / 'status.json', tmp_path / 'extra')
    elif change in ('bad_manifest', 'bad_binding'):
        source = path / ('manifest.json' if change == 'bad_manifest' else 'submission.json')
        source.write_text('{}')
    elif change == 'dynamic_config':
        Path(multi['clusters']['batch']['ssh']['config_file']).write_text('Match exec "false"\n')
        monkeypatch.setattr(config, 'ssh_identity', lambda _: pytest.fail('dynamic alias'))
    elif change == 'missing_config':
        del multi['clusters']['batch']
    elif change == 'interval':
        multi['clusters']['batch']['monitor_interval_seconds'] = 90
    elif change == 'bad_state':
        job_row['state'] = 'SUSPENDED'
    cache.write_bytes(disk.encode(value))
    if change == 'oversize':
        cache.write_bytes(cache.read_bytes() + b' ' * (2 * 1024 * 1024))
    elif change == 'bad_json':
        cache.write_bytes(b'{')
    elif change == 'duplicate_key':
        cache.write_bytes(b'{"ok":true,' + cache.read_bytes()[1:])
    elif change == 'symlink':
        cache.rename(tmp_path / 'saved')
        cache.symlink_to(tmp_path / 'saved')
    elif change == 'hardlink':
        os.link(cache, tmp_path / 'saved')
    elif change == 'missing_cache':
        cache.unlink()
    view = monitor_view.progress(multi, 'water')
    projected = view['attempts'][0]['monitor']
    assert projected['scheduler_state'] is None and projected['reason']
    assert 'private' not in str(view)
    if change in ('failed', 'stale', 'oneshot', 'missing_cache', 'bad_json', 'different_account', 'ssh_drift'):
        assert not view['status_ids']
        assert view['unverified_ids'] == [path.name] and not view['all_verified']
        expected = {'stale': 'stale', 'different_account': 'account_mismatch', 'ssh_drift': 'account_mismatch'}
        assert view['monitor_clusters'] == {'batch': dict(
            verification_state=expected.get(change, 'unavailable'), reason=projected['reason'],
            sampled_at=projected['sampled_at'])}
    if change in ('bad_manifest', 'bad_binding', 'oversize_status', 'duplicate_status', 'linked_status'):
        assert projected['reason'] == 'invalid_local_record'
        assert view['unverified_ids'] == [path.name] and not view['all_verified']
        assert not view['monitor_clusters'] and not view['status_ids']


@pytest.mark.parametrize('case,reason', [
    ('cancelled', 'check_cancellation'), ('cancel_claim', 'check_cancellation'),
    ('unknown', 'unresolved'), ('finished', 'scheduler_residue'), ('terminal', 'possible_terminal'),
    ('ordinary', None)])
def test_slurm_lifecycle_is_never_published(multi, slurm_job, case, reason):
    path, value, cache = slurm_job
    status = path / 'status.json'
    if case == 'cancel_claim':
        (path / '.cancel-claim').touch()
    elif case == 'terminal':
        value['own']['jobs'][0]['state'] = 'COMPLETED'
        cache.write_bytes(disk.encode(value))
    elif case != 'ordinary':
        status.write_bytes(disk.encode(dict(json.loads(status.read_bytes()), state=case)))
    original = status.read_bytes()
    view = monitor_view.progress(multi, 'water')
    assert view['attempts'][0]['monitor']['reason'] == reason
    assert view['status_ids'] == ([path.name] if reason else [])
    assert status.read_bytes() == original


@pytest.mark.parametrize('case', [
    'unknown', 'submitting', 'cancelled', 'cancel_claim', 'stalled', 'interrupted', 'awaiting_second_observation'])
def test_required_status_survives_unverified_cluster(multi, slurm_job, case):
    path, _, cache = slurm_job
    cache.unlink()
    if case == 'cancel_claim':
        (path / '.cancel-claim').touch()
    else:
        status = path / 'status.json'
        status.write_bytes(disk.encode(dict(disk.decode(status.read_bytes()), state=case)))
    view = monitor_view.progress(multi, 'water')
    assert view['status_ids'] == [path.name] and not view['unverified_ids']
    assert not view['all_verified']
    assert view['monitor_clusters'] == {'batch': dict(
        verification_state='unavailable', reason='missing', sampled_at=None)}


@pytest.mark.parametrize('case', ['prepared', 'failed_presubmit', 'finished', 'fetched'])
def test_inactive_only_cluster_does_not_require_verification(cfg, prepared, case):
    path, manifest = prepared
    if case in ('finished', 'fetched'):
        _bind(path, manifest, '123.fixture')
    status = path / 'status.json'
    status.write_bytes(disk.encode(dict(disk.decode(status.read_bytes()), state=case)))
    result = monitor_view.progress(cfg, 'smoke')
    assert not result['status_ids'] and not result['unverified_ids']
    assert result['all_verified']
    assert result['monitor_clusters']['default']['verification_state'] == 'unavailable'


def test_mixed_clusters_and_unverified_ids_are_independent(multi, slurm_job, tmp_path):
    good, _, _ = slurm_job
    ordinary, manifest = prepare(multi, tmp_path, 'default', 'ordinary')
    _bind(ordinary, manifest, '123.fixture', 'running')
    unknown, _ = prepare(multi, tmp_path, 'default', 'pending')
    (unknown / 'status.json').write_bytes(disk.encode(dict(state='unknown')))
    result = monitor_view.progress(multi, 'water')
    assert result['attempts'][0]['attempt_id'] == good.name
    assert result['attempts'][0]['monitor']['scheduler_state'] == 'RUNNING'
    assert result['status_ids'] == [unknown.name]
    assert result['unverified_ids'] == [ordinary.name] and not result['all_verified']
    assert {key: entry['verification_state'] for key, entry in result['monitor_clusters'].items()} == {
        'batch': 'verified', 'default': 'unavailable'}


def test_autonomous_account_checks_only_the_selected_attempt(multi, slurm_job, monkeypatch):
    from ag import autonomy_submission as records
    path, sample, _ = slurm_job
    target = path / 'submission.json'
    binding = disk.decode(target.read_bytes())
    root = path.parent.parent
    owner = dict(schema=records.RESERVATION_SCHEMA, attempt_id=path.name, study_id=root.name,
                 config_path=str(Path(multi['_config_dir']) / 'config.toml'), studies_root=str(root.parent),
                 manifest_sha256=binding['manifest_sha256'], account_sha256=sample['account_sha256'],
                 **records.study_identity(root))
    folder = Path.home() / '.config/ag/autonomy-reservations'
    folder.mkdir(parents=True, exist_ok=True)
    source = folder / records._filename(path)

    def inspect(**changes):
        raw = disk.encode(dict(owner, **changes))
        source.write_bytes(raw)
        auth = dict(method='autonomy-policy', ownership_sha256=sha256(raw).hexdigest())
        target.write_bytes(disk.encode(dict(binding, authorization=auth)))
        return monitor_view.progress(multi, 'water')['attempts'][0]['monitor']

    assert inspect()['scheduler_state'] == 'RUNNING'
    assert inspect(account_sha256='b' * 64)['reason'] == 'account_mismatch'
    monkeypatch.setattr(records, '_record_path', lambda *a: pytest.fail('Unexpected study access'))
    assert inspect(study_id='other')['reason'] == 'account_mismatch'


def test_same_number_in_two_entries_is_not_a_match(shared, tmp_path):
    for name in ('batch', 'trial'):
        path, manifest = prepare(shared, tmp_path, name, name)
        entry = config.select_cluster(shared, name)
        budget.reserve(entry, manifest, dict(cluster=name, attempts={}))
        _bind(path, manifest, '321', 'running')
        # Supply two distinct entry snapshots without merging their accounts.
        value = monitor.empty_snapshot(entry, 60)
        value.update(ok=True, error=None, last_ok_at=value['sampled_at'],
                     account_sha256=monitor.approval.digest(dict(scheduler='slurm', ssh=['fixture', 22, 'fixture'])),
                     config_removed=False, config_warning=None)
        value['cluster']['name'] = name
        value['own']['jobs'] = [dict(job_id=name + ':321', study='water', attempt=path.name,
                                     name=path.name, mine=True, user='fixture', state='RUNNING')]
        latest(entry).write_bytes(disk.encode(value))
    result = monitor_view.progress(shared, 'water')
    assert len(result['status_ids']) == 2
    assert all(r['monitor']['reason'] == 'identity_conflict' for r in result['attempts'])
    assert result['all_verified'] and not result['unverified_ids']
    latest(config.select_cluster(shared, 'trial')).unlink()
    missing = monitor_view.progress(shared, 'water')
    assert missing['status_ids'] == result['status_ids']
    assert not missing['unverified_ids'] and not missing['all_verified']
    assert missing['monitor_clusters']['trial']['verification_state'] == 'unavailable'


def test_default_pbs_old_status_only_and_ambiguous_cache(cfg, prepared):
    path, manifest = prepared
    del manifest['cluster'], manifest['scheduler']
    (path / 'manifest.json').write_bytes(disk.encode(manifest))
    (path / 'status.json').write_bytes(disk.encode(dict(state='running', job_id='123.fixture')))
    value = monitor.sample(cfg, Fake(jobs=pbs_job(manifest)), 60)
    assert value['ok']
    view = monitor_view.progress(cfg, 'smoke')
    assert view['attempts'][0]['monitor']['scheduler_state'] == 'R'
    named = latest(cfg).parent / 'default'
    named.mkdir()
    (named / 'latest.json').write_bytes(disk.encode(value))
    assert monitor_view.progress(cfg, 'smoke')['attempts'][0]['monitor']['reason'] == 'ambiguous_cache'
